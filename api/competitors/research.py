"""
research.py — web search fallback (workflow step 7): find peer
candidates not surfaced by Xano's search_competitors, then confirm each
candidate's DB presence/absence via xano.search_companies before it can be
labelled "not in Asymmetrix database" — never asserted from model memory.

Also: suggest_named_peers() — a candidate SEED, not a matching signal.
search_competitors' own scoring is plain sector-tag-overlap (no embeddings),
which systematically buries true scale peers behind long-tail companies that
happen to share more manually-entered secondary-sector tags (e.g. WPP/Omnicom
never surfacing near the top of Publicis Groupe's candidate pool). The LLM's
world knowledge is used only to propose real company NAMES to check — every
name still has to resolve against Xano and pass the exact same size/ownership/
dedup gates in matching.py as any other candidate before it can appear in
either output list.
"""

from __future__ import annotations

import json
import os
import random
import re
import time
from typing import Any, Dict, List

import requests

from serper_client import get_serper_api_key, serper_search_sync

from . import xano
from .http_retry import post_with_retry
from .prompts import NAMED_PEER_PROMPT_TEMPLATE
_OPENROUTER_KEY = (os.getenv("OPENROUTER_API_KEY") or os.getenv("OPEN_ROUTER_KEY") or "").strip()
_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_MODEL_NAMED_PEERS = os.getenv("MODEL_COMPETITORS", "deepseek/deepseek-chat")


def _openrouter_chat(prompt: str, model: str = _MODEL_NAMED_PEERS) -> str:
    if not _OPENROUTER_KEY:
        return ""
    try:
        resp = post_with_retry(
            _OPENROUTER_URL,
            label="openrouter:named-peers",
            headers={"Authorization": f"Bearer {_OPENROUTER_KEY}", "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.1,
                "max_tokens": 400,
            },
            timeout=(3, 30),
        )
        if resp.status_code != 200:
            return ""
        return resp.json()["choices"][0]["message"]["content"] or ""
    except Exception as exc:
        print(f"[competitors/research] named-peer LLM call failed: {exc}", flush=True)
        return ""


def _extract_json_array(raw: str) -> List[str]:
    text = (raw or "").strip()
    if text.startswith("```"):
        parts = text.split("```")
        text = parts[1] if len(parts) > 1 else text
        if text.startswith("json"):
            text = text[4:]
    text = text.strip()
    if not text.startswith("["):
        m = re.search(r"\[.*\]", text, re.DOTALL)
        text = m.group(0) if m else "[]"
    try:
        parsed = json.loads(text)
        return [str(x).strip() for x in parsed if str(x).strip()] if isinstance(parsed, list) else []
    except Exception:
        return []


def suggest_named_peers(
    company_name: str, sector_hint: str = "", limit: int = 8, description: str = ""
) -> List[str]:
    """
    Ask the LLM for real, well-known company names widely recognized as
    scale peers/competitors of `company_name`. This is a CANDIDATE SEED ONLY
    — nothing here is trusted as fact. The caller must resolve every name
    against Xano (search_companies / get_company_details) and run it through
    the same gates as any other candidate before it can be included.
    """
    if not _OPENROUTER_KEY:
        return []
    sector_clause = f" (sector: {sector_hint})" if sector_hint else ""
    desc = " ".join(str(description or "").replace("\\n", " ").split())[:700]
    description_clause = f" What it does: {desc}" if desc else ""
    prompt = NAMED_PEER_PROMPT_TEMPLATE.format(
        limit=limit,
        company_name=company_name,
        sector_clause=sector_clause,
        description_clause=description_clause,
    )
    raw = _openrouter_chat(prompt)
    names = _extract_json_array(raw)
    return names[:limit]


def _serper_query(query: str, num_results: int = 8) -> List[Dict[str, Any]]:
    api_key = get_serper_api_key()
    if not api_key:
        return []
    for attempt in range(3):
        try:
            res = serper_search_sync(query, api_key, num_results=num_results)
        except Exception as exc:
            res = {"error": repr(exc), "organic_results": []}
        if not res.get("error"):
            return res.get("organic_results", []) or []
        print(f"[competitors/research] Serper error for {query!r} (attempt {attempt + 1}/3): {res['error']}", flush=True)
        if attempt < 2:
            time.sleep(2 * (attempt + 1) + random.uniform(0, 1))
    return []


_NAME_LIKE_RE = re.compile(r"\b([A-Z][\w&.\-]{1,30}(?:\s+[A-Z][\w&.\-]{1,30}){0,2})\b")

# Filler words that show up capitalized in headlines but are never company names
_STOPWORDS = {
    "The", "This", "That", "These", "Those", "What", "Why", "How", "Top",
    "Best", "New", "Group", "Companies", "Competitors", "Alternatives", "Vs",
}


def _extract_name_candidates(text: str) -> List[str]:
    found = []
    for m in _NAME_LIKE_RE.finditer(text or ""):
        name = m.group(1).strip()
        if name and name.split()[0] not in _STOPWORDS and len(name) > 2:
            found.append(name)
    return found


def find_web_candidates(company_name: str, limit: int = 8, mode: str = "peers") -> List[Dict[str, Any]]:
    """
    Runs a couple of targeted queries, extracts plausible company-name
    mentions, and resolves each against Xano's search_companies so the
    caller can label db-presence honestly instead of guessing.

    Returns [{"name": str, "in_db": bool, "company_id": int | None}], deduped,
    capped at `limit`.
    """
    if mode == "acquisition_targets":
        queries = [f"{company_name} acquisition targets 2026", f"{company_name} bolt-on acquisitions gap"]
    else:
        queries = [f"{company_name} competitors", f"{company_name} vs alternatives"]

    seen_names: set = set()
    candidates: List[Dict[str, Any]] = []
    for q in queries:
        for r in _serper_query(q):
            snippet = f"{r.get('title', '')} {r.get('snippet', '')}"
            for name in _extract_name_candidates(snippet):
                key = name.lower()
                if key in seen_names or name.lower() in company_name.lower():
                    continue
                seen_names.add(key)
                candidates.append({"name": name})
                if len(candidates) >= limit * 3:  # over-fetch, will filter down after DB resolution
                    break

    resolved: List[Dict[str, Any]] = []
    for cand in candidates:
        if len(resolved) >= limit:
            break
        matches = xano.search_companies(cand["name"], per_page=3)
        exact = next(
            (m for m in matches if m.get("name", "").strip().lower() == cand["name"].strip().lower()),
            None,
        )
        if exact:
            resolved.append({"name": exact["name"], "in_db": True, "company_id": exact["id"]})
        else:
            resolved.append({"name": cand["name"], "in_db": False, "company_id": None})

    return resolved
