"""
research.py — scripted multi-query research pipeline.

Implements Stage 2 (query decomposition) of the research methodology:
one short, noun-led query per information category, plus a direct fetch
of the company's own site as a primary-source check (Stage 2d).

Web search uses Serper (google.serper.dev), keyed off SERPER_API_KEY.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List

from serper_client import get_serper_api_key, serper_search_sync

from . import site_crawler

_MAX_SNIPPET_CHARS = 6000
_MAX_FOLLOWUP_CHARS = 3000
_MAX_SITE_CHARS = 16000

# Signals that the company's corporate/product structure recently changed
# (merger, acquisition, rebrand, combination) — worth a targeted follow-up
# search rather than trusting the first broad query's framing. Matches both
# ordinary prose ("now part of Acme") and the URL-slug phrasing search
# results often surface instead ("...combination-of-genesis-kermit-and-meperia...").
_RESTRUCTURE_PROSE_RE = re.compile(
    r"(?:now part of|combined? with|combination of|merger of|merged with|"
    r"acquired by|acquisition of|rebrand(?:ed|ing)? (?:as|to)|backed by)\s+"
    r"([A-Z][\w&.\-]*(?:\s+[A-Z][\w&.\-]*){0,3})",
)
_RESTRUCTURE_SLUG_RE = re.compile(
    r"(?:combination-of|combines?-with|merger-of|merged?-with|acqui(?:res|red|sition)-of|"
    r"acquired-by|backed-by)-([\w-]+)",
    re.IGNORECASE,
)


def _build_query_categories(company_name: str) -> List[tuple]:
    """
    Category, query pairs. Beyond the company's own site/search snippets,
    add reviewer/marketplace/release-note sources so the model has multiple
    independent, cross-referenceable descriptions of the product lineup —
    not just one homepage's framing.
    """
    name = (company_name or "").strip()
    return [
        ("Product/feature overview", f"{name} products features"),
        ("Current product lineup", f"{name} product lineup 2026"),
        ("Recent product releases", f"{name} new product launch OR release"),
        ("Third-party reviews (G2/Capterra)", f"{name} review site:g2.com OR site:capterra.com"),
        ("Comparison/analyst coverage", f"{name} vs alternatives comparison"),
        ("Pricing/plans", f"{name} pricing plans"),
        ("Users & use cases", f"{name} customers use cases"),
    ]


def _serper_query(query: str, num_results: int = 6) -> List[Dict[str, Any]]:
    """Run one Serper search; returns [{snippet, link, title}, ...]."""
    api_key = get_serper_api_key()
    if not api_key:
        print("[products_users/research] SERPER_API_KEY not set — skipping search", flush=True)
        return []
    try:
        organic = serper_search_sync(query, api_key, num_results=num_results).get("organic_results", []) or []
        return [
            {
                "snippet": (r.get("snippet") or "").strip(),
                "link": (r.get("link") or "").strip(),
                "title": (r.get("title") or "").strip(),
            }
            for r in organic
        ]
    except Exception as exc:
        print(f"[products_users/research] Serper error for {query!r}: {exc}", flush=True)
        return []


def _run_searches(queries: List[str]) -> List[List[Dict[str, Any]]]:
    """Run category queries in parallel via Serper."""
    if len(queries) <= 1:
        return [_serper_query(q) for q in queries]

    results: List[List[Dict[str, Any]]] = [[] for _ in queries]
    with ThreadPoolExecutor(max_workers=min(len(queries), 7)) as pool:
        futures = {pool.submit(_serper_query, q): i for i, q in enumerate(queries)}
        for fut in as_completed(futures):
            idx = futures[fut]
            try:
                results[idx] = fut.result()
            except Exception:
                results[idx] = []
    return results


def _clean_entity_name(entity: str) -> str:
    return entity.strip().rstrip(".,;:")


_SLUG_STOPWORDS = {
    "to", "the", "a", "an", "of", "for", "with", "at", "in", "on", "create",
    "first", "end", "announces", "announcement", "launch", "launches",
    "new", "unified", "platform", "company", "companies", "group",
}


def _split_slug_entities(slug: str) -> List[str]:
    """'genesis-kermit-and-meperia-to-create-the-first' -> ['Genesis', 'Kermit', 'Meperia']
    — stops at the first generic filler word so trailing URL-title noise
    (marketing copy after the entity list) doesn't get treated as an entity."""
    parts = [p for p in re.split(r"-and-|-", slug) if p]
    result: List[str] = []
    for p in parts:
        if p.lower() in _SLUG_STOPWORDS:
            break
        result.append(p.capitalize())
    return result


def _detect_restructure_entities(text: str, company_name: str) -> List[str]:
    """Scan text for 'now part of X' / 'combined with Y' prose, and for the
    URL-slug equivalent ('combination-of-genesis-kermit-and-meperia') that
    search results often surface instead of clean prose. Returns distinct
    entity names mentioned, excluding the company itself."""
    name_lower = (company_name or "").strip().lower()

    candidates: List[str] = []
    for match in _RESTRUCTURE_PROSE_RE.finditer(text):
        candidates.append(_clean_entity_name(match.group(1)))
    for match in _RESTRUCTURE_SLUG_RE.finditer(text):
        candidates.extend(_split_slug_entities(match.group(1)))

    found: List[str] = []
    seen = set()
    for entity in candidates:
        key = entity.lower()
        if not entity or not key or key in seen:
            continue
        if key in name_lower or name_lower in key or len(key) < 3:
            continue
        seen.add(key)
        found.append(entity)
    return found[:4]


def _format_search_results(category: str, results: List[Dict[str, Any]]) -> str:
    if not results:
        return f"[{category}] — no search results found.\n"
    lines = [f"[{category}]"]
    for r in results[:6]:
        snippet = (r.get("snippet") or "").strip()
        link = (r.get("link") or "").strip()
        if snippet or link:
            lines.append(f"- {snippet} ({link})")
    return "\n".join(lines) + "\n"


def gather(company_name: str, website: str = "") -> str:
    """
    Multi-hop research pipeline:

      1. Run the scripted multi-category query decomposition (own site/search,
         current lineup, recent releases, third-party reviews, comparisons,
         pricing, use cases) plus a direct nav-aware site crawl.
      2. Scan everything gathered for a corporate-restructuring signal
         ("now part of X", "combined with Y", "acquired by Z", ...) — if the
         first pass surfaces one, chase it with a targeted second-hop search
         naming the company AND the other entity, mirroring how a human
         researcher follows up on a lead instead of trusting one query.

    Returns one consolidated research context string for the LLM prompt so
    it can cross-reference convergent evidence across independent sources
    rather than relying on a single page's framing.
    """
    category_queries = _build_query_categories(company_name)
    categories = [c for c, _ in category_queries]
    queries = [q for _, q in category_queries]

    search_batches = _run_searches(queries)
    parts = [
        _format_search_results(category, batch)
        for category, batch in zip(categories, search_batches)
    ]

    site_text = ""
    pages_fetched: List[str] = []
    dedicated_products: List[str] = []
    if website:
        try:
            site_text, pages_fetched, dedicated_products = site_crawler.crawl(website)
        except Exception as exc:
            print(f"[products_users/research] site crawl error for {website!r}: {exc}", flush=True)
            site_text, pages_fetched, dedicated_products = "", [], []

    coverage_directive = ""
    if len(dedicated_products) >= 4:
        if len(dedicated_products) > 8:
            # Listing every sub-page pulls the model to narrow names; ask for the
            # company's own top-level offerings instead.
            coverage_directive = (
                f"\n[COMPANY SITE NOTE — the site has {len(dedicated_products)} separately-paged offerings, "
                f"far more than the HARD LIMIT of 8 products]\n"
                f"Do not make one product per page. Build the list from the company's own TOP-LEVEL "
                f"offerings as named in the homepage and navigation text below: its product brands or "
                f"platforms and the headline service families its menu groups things under. Put the "
                f"individual sub-services into the description of the family they belong to. "
                f"Only use names that appear in the site text.\n"
            )
        else:
            coverage_directive = (
                f"\n[COMPANY SITE OFFERING LIST — {len(dedicated_products)} separately-paged names found "
                f"on the company's own site]\n"
                f"{', '.join(dedicated_products)}\n"
                f"These names are the evidence pool taken from the company's own site: do not add a product "
                f"that is not on the site. The product list has a HARD LIMIT of 8.\n"
            )

    site_block = ""
    if site_text:
        site_block = (
            f"\n[Primary source — company site, pages: {', '.join(pages_fetched)}]\n"
            f"{site_text[:_MAX_SITE_CHARS]}\n"
        )
    else:
        site_block = "\n[Primary source — company site]\nNot reachable or not provided.\n"

    first_pass_text = "\n".join(parts) + site_block
    entities = _detect_restructure_entities(first_pass_text, company_name)

    followup_block = ""
    if entities:
        entity_str = " OR ".join(f'"{e}"' for e in entities)
        followup_query = f'{company_name} {entity_str} products modules'
        print(
            f"[products_users/research] restructuring signal detected "
            f"({', '.join(entities)}) — running targeted follow-up: {followup_query!r}",
            flush=True,
        )
        followup_results = _serper_query(followup_query, num_results=8)
        followup_block = _format_search_results(
            f"Corporate structure follow-up (entities: {', '.join(entities)})",
            followup_results,
        )

    # Budget each block separately so the targeted follow-up (often the most
    # decisive evidence, e.g. a merger press release) never gets crowded out
    # by truncation of the earlier, broader-category snippets.
    context = coverage_directive + "\n".join(parts)[:_MAX_SNIPPET_CHARS]
    if followup_block:
        context += "\n" + followup_block[:_MAX_FOLLOWUP_CHARS]
    context += site_block
    return context.strip()
