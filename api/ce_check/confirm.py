"""
confirm.py — try to confirm the value the platform holds BEFORE calling it wrong.

A web event whose date differs from the record is only a candidate. Before it becomes a correction, the engine looks for
a source that states the date the platform holds now: first the page the web event came from, then one search for the
held date ("Datassential ... September 16, 2019"). If a source at least as strong as the correcting source (a company,
wire, register or party release is stronger than trade press or an adviser page) states the held date with a quote, the
record is right and the candidate is dropped. A weaker source never overrides a stronger one that disagrees with it.
(Found live: a record held 16.09.2019, an adviser page said "September 2019", the PRNewswire release said "Sept. 16, 2019".)
"""

from __future__ import annotations

from typing import Callable, Dict, List, Optional

from . import drafts, matching as m, sources

MAX_PAGES = 3


def confirm_current_date(db: dict, ai: dict, company: dict, *, fetch_text: Callable[[str], str],
                         search: Callable[[str], List[str]], company_url: Optional[str] = None) -> Optional[Dict[str, str]]:
    """→ {"url", "quote", "tier"} when a source at least as strong as the correction states the held date, else None."""
    held = db.get("announcement_date")
    if not held or not ai.get("source_url"):
        return None
    needles = drafts.date_needles(held, exact=True)
    others = [c["name"] for c in ai["counterparties"] if c["name"] and not m.cps_equal(c, company)][:2]
    parties = [c["name"] for c in db["counterparties"] + ai["counterparties"] if c["name"]]
    names = [company.get("name", ""), *(company.get("aliases") or []), *others]
    rank_of_correction = sources.source_rank(ai["source_url"], company_url, parties)

    urls: List[str] = [ai["source_url"]]
    try:
        query = " ".join([f'"{company.get("name", "")}"', *others, f"{held.strftime('%B')} {held.day}, {held.year}"])
        found = [u for u in search(query) or [] if u not in urls]
        urls += sorted(found, key=lambda u: sources.source_rank(u, company_url, parties))  # the strongest release is read first
    except Exception as exc:  # the search is a bonus: no search, no confirmation, the candidate goes on
        print(f"[ce_check] confirm search failed: {exc}", flush=True)
    for url in urls[:MAX_PAGES + 1]:
        tier = sources.source_tier(url, company_url, parties)
        if tier == "blocked" or sources.TIER_RANK[tier] > rank_of_correction:
            continue  # a source weaker than the one that disagrees cannot settle it
        quote = drafts.find_quote(fetch_text(url), needles, require_any=names)
        if quote:
            return {"url": url, "quote": quote, "tier": tier}
    return None
