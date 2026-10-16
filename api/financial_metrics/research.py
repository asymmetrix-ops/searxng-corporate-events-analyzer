"""research.py — Serper searches (parallel) feeding the facts-extraction LLM call."""

from __future__ import annotations

import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List

from serper_client import get_serper_api_key, serper_search_sync


def build_queries(name: str, year: int) -> List[str]:
    return [
        f"{name} funding round raised valuation",
        f"{name} revenue ARR annual report",
        f"{name} revenue growth {year}",
        f"{name} number of customers clients",
        f"{name} employees headcount",
        f"{name} pricing plans",
        f"{name} revenue grew times fold year over year",
        f"{name} ARR growth tripled OR doubled OR sixfold OR 10x",
    ]


_SERPER_GATE = threading.BoundedSemaphore(int(os.getenv("FINANCIAL_METRICS_SERPER_CONCURRENCY", "4")))


def _one(query: str) -> List[Dict[str, str]]:
    """One Serper query with retry/backoff; the process-wide gate keeps concurrent jobs from
    tripping Serper's rate limit (which otherwise silently shrinks the result set)."""
    key = get_serper_api_key()
    if not key:
        return []
    for attempt in range(4):
        with _SERPER_GATE:
            try:
                res = serper_search_sync(query, key, num_results=6)
            except Exception as exc:
                res = {"error": repr(exc), "organic_results": []}
        if not res.get("error"):
            return [
                {"query": query, "title": r.get("title", ""), "link": r.get("link", ""), "snippet": r.get("snippet", "")}
                for r in (res.get("organic_results", []) or [])
            ]
        print(f"[financial_metrics/research] Serper error for {query!r} (attempt {attempt + 1}/4): {res['error']}", flush=True)
        time.sleep(2 * (attempt + 1) + random.uniform(0, 1))
    return []


def search(name: str, year: int) -> List[Dict[str, str]]:
    queries = build_queries(name, year)
    with ThreadPoolExecutor(max_workers=min(len(queries), 4)) as pool:
        batches = list(pool.map(_one, queries))
    seen, out = set(), []
    for batch in batches:
        for r in batch:
            if r["link"] and r["link"] not in seen:
                seen.add(r["link"])
                out.append(r)
    return out


def format_snippets(results: List[Dict[str, str]], limit_chars: int = 9000) -> str:
    lines, total = [], 0
    for i, r in enumerate(results, 1):
        line = f"[{i}] {r['title']} — {r['link']}\n    {r['snippet']}"
        total += len(line)
        if total > limit_chars:
            break
        lines.append(line)
    return "\n".join(lines) or "(no search results)"


_GROWTH_RE = re.compile(
    r"(?:\b\d+(?:\.\d+)?\s?x\b|\b\w+-?fold\b|\btripled\b|\bdoubled\b|\bquadrupled\b|\bgrew\s+\d+%|\b\d+%\s+(?:growth|increase))",
    re.IGNORECASE,
)


def growth_hints(results: List[Dict[str, str]], max_lines: int = 8) -> str:
    """Pre-scan snippets for revenue-growth statements so a miss by the extractor is less likely.
    Only candidates — the model must still verify each against the snippet."""
    lines = []
    for r in results:
        text = f"{r['title']}. {r['snippet']}"
        if re.search(r"revenue|ARR|sales|turnover", text, re.IGNORECASE) and _GROWTH_RE.search(text):
            lines.append(f"- {r['link']}: {r['snippet'][:240]}")
        if len(lines) >= max_lines:
            break
    return ("\n\nCandidate revenue-growth statements (verify; use for ltm_growth_multiple):\n" + "\n".join(lines)) if lines else ""


_WORD_NUM = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
             "doubled": 2, "tripled": 3, "quadrupled": 4}
_MULT_RE = re.compile(
    r"\b(?:(?P<word>two|three|four|five|six|seven|eight|nine|ten)[\s-]?(?:fold|times)"
    r"|(?P<num>\d+(?:\.\d+)?)\s?(?:x|-?fold|times)\b|(?P<verb>doubled|tripled|quadrupled))",
    re.IGNORECASE,
)


def find_growth_multiple(results: List[Dict[str, str]]) -> Dict[str, Any]:
    """Deterministic fallback: revenue/ARR growth multiple stated in snippets (e.g. 'sixfold', '6x').
    Takes the most frequent value among sentences that mention revenue-like words."""
    found: List[tuple] = []
    for r in results:
        text = f"{r['title']}. {r['snippet']}"
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            if not re.search(r"revenue|ARR|sales|turnover", sentence, re.IGNORECASE):
                continue
            for m in _MULT_RE.finditer(sentence):
                if m.group("num"):
                    val = float(m.group("num"))
                else:
                    val = float(_WORD_NUM[(m.group("word") or m.group("verb")).lower()])
                if 1.5 <= val <= 50:
                    found.append((val, r["link"]))
    if not found:
        return {}
    best = max({v for v, _ in found}, key=lambda v: sum(1 for x, _ in found if x == v))
    return {"value": best, "url": next(u for v, u in found if v == best)}
