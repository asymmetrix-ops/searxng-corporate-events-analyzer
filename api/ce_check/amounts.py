"""
amounts.py — an `investment_amount_m` finding needs its figure on the source page.

The amount suggested for an investment record came from the matched web event alone. Now the event's source page is
searched for the figure in the forms a page writes it ("$75 million", "$75M", "$75,000,000", "$1.5 billion"). The sentence
is the quote. A figure the page does not show, or shows as a valuation, is NOT proposed: an unconfirmed number in a right field is the
costliest error (found live on Exiger: the valuation $1.2bn offered as the investment amount).
"""

from __future__ import annotations

import re
from typing import Callable, Dict, List, Tuple

from . import drafts


def amount_needles(value_m: float) -> List[str]:
    v = float(value_m)
    out: List[str] = []
    if v >= 1000:
        b = v / 1000
        out += [f"${b:g} billion", f"${b:g}B", f"${b:g}bn", f"{b:g} billion"]
    out += [f"${v:g} million", f"${v:g}M", f"${v:g}m", f"{v:g} million", f"${v:g}mn", f"${int(round(v * 1_000_000)):,}"]
    return out


def is_amount_finding(f: dict) -> bool:
    return f.get("finding_type") == "data_issue" and f.get("field") == "investment_amount_m" and f.get("issue_type") == "missing_data"


_VALUATION = re.compile(r"\b(valu(?:es|ed|ation|ing)|worth|enterprise value|market cap)\b", re.I)


def verify_amounts(findings: List[dict], db_events: List[dict], ai_for_db: Dict[int, dict], *,
                   fetch_text: Callable[[str], str]) -> Tuple[List[dict], Dict[str, int]]:
    """→ (findings, stats). An amount finding survives only if its figure is on the source page and is the amount of the
    deal, not the company's valuation. Found live: "$1.2bn" for Carlyle and Insight's control deal was the valuation
    (WSJ), not in the release, and it was still proposed. A wrong number in a right field is the costliest error."""
    by_id = {e["id"]: e for e in db_events if e.get("id") is not None}
    stats = {"checked": 0, "on_page": 0, "not_on_page": 0, "valuation": 0}
    out: List[dict] = []
    for f in findings:
        if not is_amount_finding(f):
            out.append(f)
            continue
        db = by_id.get(f.get("corporate_event_id"))
        ai = ai_for_db.get(id(db)) if db is not None else None
        if ai is None:
            out.append(f)
            continue
        stats["checked"] += 1
        url = ai.get("source_url") or ""
        text = fetch_text(url) if url else ""
        parties = [c["name"] for c in ai["counterparties"] if c["name"]] + list(ai.get("aliases") or [])
        try:
            needles = amount_needles(f["suggested_value"])
        except (TypeError, ValueError):
            out.append(f)
            continue
        quote = drafts.find_quote(text, needles, require_any=parties) if text else ""
        if not quote:
            stats["not_on_page"] += 1
            continue  # no figure on the page: no value to propose, and no lead worth a card
        if _VALUATION.search(quote):
            stats["valuation"] += 1
            continue  # the page gives the figure as a valuation: it is not the amount invested
        f["evidence"] = [{"field": "investment_amount_m", "source_url": url, "quote": quote}]
        stats["on_page"] += 1
        out.append(f)
    return out, stats
