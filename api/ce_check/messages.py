"""
messages.py — paste-ready Catalyst messages for Data Fix findings, in the Data Steward /datafix format.

Rules taken from the plugin's /datafix skill: plain English, priority one by default, one message per defect,
every record named with its full platform URL at the end of its line, one `Source:` line where evidence exists,
no reasoning, no provenance, no long dash. The engine writes nothing; these texts are for the reviewer to forward.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional
from urllib.parse import urlparse

PLATFORM = "https://www.asymmetrixintelligence.com"
PRIORITY = "Priority one."

FIELD_WORDS = {
    "announcement_date": "announcement date",
    "closed_date": "closed date",
    "deal_type": "deal type",
    "deal_status": "deal status",
    "counterparties": "counterparties",
    "investment_amount_m": "investment amount",
    "advisors": "advisers",
    "key_people": "key people",
}


def company_url(cid) -> str:
    return f"{PLATFORM}/company/{cid}"


def event_url(eid) -> str:
    return f"{PLATFORM}/corporate-event/{eid}"


def _headline(ev: Optional[dict], eid) -> str:
    return (ev or {}).get("title") or f"Corporate event {eid}"


def _source_line(evidence: List[dict]) -> str:
    for e in evidence or []:
        url = e.get("source_url") or ""
        if url:
            host = (urlparse(url).netloc or url).removeprefix("www.")
            return f"Source: {host} – {url}"
    return ""


def _val(v) -> str:
    if isinstance(v, list):
        return ", ".join(str(x) for x in v if x)
    if v is None:
        return ""
    s = str(v)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):  # the desk writes dates as DD.MM.YYYY
        return f"{s[8:]}.{s[5:7]}.{s[:4]}"
    return s


def _clean(text: str) -> str:
    return text.replace("—", "–")  # house rule: no long dash


def render(finding: dict, company: dict, db_by_id: Dict[int, dict]) -> Optional[dict]:
    """→ {"title", "block", "finding_dedupe_key"} for one data_issue finding, or None."""
    if finding.get("finding_type") != "data_issue" or finding.get("issue_type") == "possible_issue":
        return None
    eid = finding["corporate_event_id"]
    ev = db_by_id.get(eid)
    kind, field = finding["issue_type"], finding["field"]
    word = FIELD_WORDS.get(field, field.replace("_", " "))
    cur, sug = _val(finding.get("current_value")), _val(finding.get("suggested_value"))
    headline = _headline(ev, eid)
    lines: List[str] = [PRIORITY, ""]

    if kind == "duplicate":
        keep = db_by_id.get(finding["suggested_value"])
        title = f"{headline} is on the platform twice."
        lines += [f"The same deal is on the platform twice. Please merge the two copies.", "",
                  f"Copy to keep: “{_headline(keep, finding['suggested_value'])}” – {event_url(finding['suggested_value'])}",
                  f"Copy to delete: “{headline}” – {event_url(eid)}", "",
                  "Please:", "1. Carry over anything the copy to delete holds and the copy to keep lacks.",
                  "2. Delete the other copy.", "", f"{company['name']} – {company_url(company['id'])}"]
    elif kind == "missing_data":
        title = f"{headline} has no {word}."
        ask = (f"Please add these {word} to this deal record: {sug}" if sug and isinstance(finding.get("suggested_value"), list)
               else f"Please add the {word}" + (f" {sug}" if sug else "") + " to this deal record:")
        if sug and isinstance(finding.get("suggested_value"), list):
            ask = f"Please add these {word} to this deal record. {sug}."
        lines += [ask, f"“{headline}” – {event_url(eid)}", f"{company['name']} – {company_url(company['id'])}"]
    elif kind == "wrong_data":
        title = f"{headline} shows a wrong {word}."
        lines += [f"Please change the {word} on this deal record from {cur or 'empty'} to {sug}:",
                  f"“{headline}” – {event_url(eid)}", f"{company['name']} – {company_url(company['id'])}"]
    else:  # inconsistency
        title = f"{headline} has an inconsistent {word}."
        fix = f"Please check the {word} on this deal record" + (f". It shows {cur}, and a related completed record shows {sug}:" if cur and sug else ":")
        lines += [fix, f"“{headline}” – {event_url(eid)}", f"{company['name']} – {company_url(company['id'])}"]

    src = _source_line(finding.get("evidence"))
    if src:
        lines.append(src)
    return {"title": _clean(f"**{title}**"), "block": _clean("\n".join(lines)),
            "finding_dedupe_key": finding["dedupe_key"]}


def render_all(findings: List[dict], company: dict, db_events: List[dict]) -> List[dict]:
    by_id = {e["id"]: e for e in db_events if e["id"] is not None}
    out = [render(f, company, by_id) for f in findings]
    return [x for x in out if x]
