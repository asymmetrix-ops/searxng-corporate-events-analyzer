"""
advisors.py — checks for `advisors` findings ("the matched web event names advisers the record lacks").

Names alone used to pass through, and a law firm could be one of them. Now:
  * a law firm is never an adviser to ask for (the skill's ruling: financial advisers only; the same filter as
    drafts.build_payload), by its name or by its adviser type;
  * each adviser is looked up on the event's source page: a sentence that names the adviser together with a party of
    the deal is the quote. An adviser the page does not name is KEPT with no quote (verify marks it UNSURE, "not named
    on the source page"): a possible adviser for the reviewer, not a fix to apply.
A finding whose advisers are all law firms is dropped.
"""

from __future__ import annotations

from typing import Callable, Dict, List, Tuple

from . import drafts, matching as m


def is_advisor_finding(f: dict) -> bool:
    return f.get("finding_type") == "data_issue" and f.get("field") == "advisors" and f.get("issue_type") == "missing_data"


def verify_advisors(findings: List[dict], db_events: List[dict], ai_for_db: Dict[int, dict], *,
                    fetch_text: Callable[[str], str], company: dict = None) -> Tuple[List[dict], List[dict], Dict[str, int]]:
    by_id = {e["id"]: e for e in db_events if e.get("id") is not None}
    stats = {"checked": 0, "kept": 0, "dropped": 0, "law_firms_removed": 0, "not_advisers": 0, "advisors_named": 0, "advisors_unverified": 0}
    out: List[dict] = []
    dropped: List[dict] = []
    for f in findings:
        if not is_advisor_finding(f):
            out.append(f)
            continue
        db = by_id.get(f.get("corporate_event_id"))
        ai = ai_for_db.get(id(db)) if db is not None else None
        if ai is None:
            out.append(f)
            continue
        stats["checked"] += 1
        text = fetch_text(ai["source_url"]) if ai.get("source_url") else ""
        parties = [c["name"] for c in ai["counterparties"] if c["name"]] + list(ai.get("aliases") or [])
        entries: List[dict] = []
        for a in ai["advisors"]:
            name = (a.get("advisor_name") or a.get("name") or "").strip()
            kind = str(a.get("advisor_type", ""))
            if not name:
                continue
            if company and (m.cps_equal({"name": name}, company) or any(m.cps_equal({"name": name}, c) for c in ai["counterparties"])):
                stats["not_advisers"] += 1  # the company itself, its former name or a party of the deal (found live: Datos Insights)
                continue
            if drafts.LAW_FIRM.search(name) or drafts.LAW_FIRM.search(kind):
                stats["law_firms_removed"] += 1
                continue
            quote = drafts.find_quote(text, [name], require_any=parties + ["advis"]) if text else ""
            entries.append({"field": "advisors", "advisor": name, "advisor_type": kind, "source_url": ai.get("source_url") or "",
                            "quote": quote, **({} if quote else {"note": "the adviser is not named on the source page" if text
                                                                else "the source page could not be read"})})
        if not entries:
            dropped.append({"corporate_event_id": f.get("corporate_event_id"), "field": "advisors",
                            "reason": "only law firms or parties of the deal: no adviser to ask for"})
            stats["dropped"] += 1
            continue
        f["suggested_value"] = [e["advisor"] for e in entries]
        f["evidence"] = entries
        stats["kept"] += 1
        stats["advisors_named"] += sum(1 for e in entries if e["quote"])
        stats["advisors_unverified"] += sum(1 for e in entries if not e["quote"])
        out.append(f)
    return out, dropped, stats
