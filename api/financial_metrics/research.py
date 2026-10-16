"""research.py — Serper searches (parallel) feeding the facts-extraction LLM call."""

from __future__ import annotations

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
    ]


def _one(query: str) -> List[Dict[str, str]]:
    key = get_serper_api_key()
    if not key:
        return []
    try:
        organic = serper_search_sync(query, key, num_results=6).get("organic_results", []) or []
    except Exception as exc:
        print(f"[financial_metrics/research] Serper error for {query!r}: {exc}", flush=True)
        return []
    return [
        {"query": query, "title": r.get("title", ""), "link": r.get("link", ""), "snippet": r.get("snippet", "")}
        for r in organic
    ]


def search(name: str, year: int) -> List[Dict[str, str]]:
    queries = build_queries(name, year)
    with ThreadPoolExecutor(max_workers=len(queries)) as pool:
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
