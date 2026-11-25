"""
datafix.py — Data Fix flags for events that already exist in the DB.

missing_data / duplicate / inconsistency are pure code checks (no web, no LLM).
wrong_data compares a DB event with its matched AI event and is only emitted
when evidence (source_url + quote) can be built for it.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional

from . import drafts, matching as m, roles

WRONG_DATE_TOLERANCE_DAYS = 7  # matched events may differ by up to 90 days; flag only real date disagreements

COMPLETED = "completed"

EvidenceFn = Callable[[dict, str, Any], List[dict]]


def issue(company_id: int, event_id: Any, issue_type: str, field: str, current: Any, suggested: Any,
          confidence: str, evidence: Optional[List[dict]] = None) -> Dict[str, Any]:
    return {
        "finding_type": "data_issue",
        "issue_type": issue_type,
        "confidence": confidence,
        "corporate_event_id": event_id,
        "field": field,
        "current_value": current,
        "suggested_value": suggested,
        "dedupe_key": f"{company_id}|issue|{event_id}|{field}|{issue_type}",
        "evidence": evidence or [],
    }


def _status(ev: dict) -> str:
    return ev["deal_status"].strip().lower()


# ── missing_data ───────────────────────────────────────────────────────────

def check_missing_data(company_id: int, db: dict, ai: Optional[dict]) -> List[dict]:
    """
    Date, type and counterparties are always required. Amount, advisors and key people are
    flagged only when a matched AI event supplies a value (they are not public for every deal).
    """
    out: List[dict] = []
    eid = db["id"]
    if not db["announcement_date"]:
        out.append(issue(company_id, eid, "missing_data", "announcement_date", None,
                         m.iso(ai["announcement_date"]) if ai and ai["announcement_date"] else None, "high"))
    if not db["deal_type"]:
        out.append(issue(company_id, eid, "missing_data", "deal_type", None,
                         ai["deal_type_raw"] if ai and ai["deal_type_raw"] else None, "high"))
    if not db["counterparties"]:
        out.append(issue(company_id, eid, "missing_data", "counterparties", None,
                         [c["name"] for c in ai["counterparties"]] if ai and ai["counterparties"] else None, "high"))
    elif db["deal_type"] == "acquisition" and not any(m._is_target(c) for c in db["counterparties"]):
        # an acquisition is listed, but only one side (e.g. the buyer): the target is missing. The proposed value
        # is the target of the matched web event, only when there is one.
        target = next((c["name"] for c in ai["counterparties"] if m._is_target(c)), None) if ai else None
        out.append(issue(company_id, eid, "missing_data", "counterparties",
                         [c["name"] for c in db["counterparties"]], [target] if target else None, "high"))
    if ai:
        # investment_amount_m is the funding-round amount. An acquisition's value is no investment amount (found live:
        # "PLACE acquires Remine" was offered 1.5), so it is proposed for investments only.
        if db["deal_type"] == "investment" and db["amount"] in (None, "", 0) and ai["amount"] not in (None, "", 0):
            out.append(issue(company_id, eid, "missing_data", "investment_amount_m", None, ai["amount"], "medium"))
        if not db["advisors"] and ai["advisors"]:
            out.append(issue(company_id, eid, "missing_data", "advisors", None,
                             [a.get("advisor_name") for a in ai["advisors"]], "medium"))
        db_people = any(c["individuals"] for c in db["counterparties"])
        ai_people = [i.get("name") for c in ai["counterparties"] for i in c["individuals"] if m.plausible_person(i.get("name", ""))]
        if not db_people and ai_people:
            out.append(issue(company_id, eid, "missing_data", "key_people", None, ai_people, "medium"))
    return out


# ── inconsistency ──────────────────────────────────────────────────────────

def check_inconsistency(company_id: int, db: dict, all_db: List[dict], company: dict) -> List[dict]:
    out: List[dict] = []
    eid = db["id"]
    ann, closed = db["announcement_date"], db["closed_date"]
    if _status(db) == COMPLETED and not closed:
        if db["deal_type"] == "investment" and ann:
            # Platform design: a funding round closes on the day it is announced. So the fix is known and needs no search
            # (found live: Datassential's growth investments 605 and 690 were asked for with "please check", no date).
            f = issue(company_id, eid, "inconsistency", "closed_date", None, m.iso(ann), "medium")
            f["evidence"] = [{"field": "closed_date", "source_url": "", "quote": "", "tier": "record", "verdict": "SUPPORTED",
                              "verified_by": "design_rule", "reason": "platform rule: a funding round closes on its announcement date"}]
            out.append(f)
        else:  # an acquisition closes later than it is announced: the date has to be found (resolve.py)
            out.append(issue(company_id, eid, "inconsistency", "closed_date", None, None, "high"))
    if ann and closed and closed < ann:
        out.append(issue(company_id, eid, "inconsistency", "closed_date", db["closed_raw"], db["announcement_raw"], "high"))
    if _status(db) != COMPLETED and db["deal_status"]:
        # status contradicts a later event of the same deal that is already completed
        for other in all_db:
            if other is db or _status(other) != COMPLETED:
                continue
            if m.sides_match(db, other, company) is not True or not m.types_compatible(db["deal_type"], other["deal_type"]):
                continue
            later = other["announcement_date"] and ann and other["announcement_date"] >= ann
            if later:
                out.append(issue(company_id, eid, "inconsistency", "deal_status", db["deal_status"],
                                 other["deal_status"], "medium"))
                break
    return out


# ── duplicate ──────────────────────────────────────────────────────────────

# Data Steward ruling: earlier-stage records ("X launches stake sale", "owners consider sale") are not duplicates
# of the later deal. They are closed out by hand in the CMS, never merged.
SALE_STAGE = re.compile(r"\b(launch|consider|explor|weigh|seek|plan|mull|prepar|kick)\w*\b.{0,60}\b(sale|sell|stake)\b", re.I)


def _sale_stage(ev: dict) -> bool:
    return bool(SALE_STAGE.search(ev.get("title") or ""))


def check_duplicates(company_id: int, all_db: List[dict], company: dict) -> List[dict]:
    out: List[dict] = []
    for a, b in m.find_duplicates(all_db, company):
        if _sale_stage(a) != _sale_stage(b) or (_sale_stage(a) and _sale_stage(b)):
            continue
        # flag the newer record (higher id) as the duplicate of the older one
        older, newer = sorted((a, b), key=lambda e: (e["id"] is None, e["id"] or 0))
        out.append(issue(company_id, newer["id"], "duplicate", "corporate_event", newer["id"], older["id"], "high"))
    return out


# ── wrong_data ─────────────────────────────────────────────────────────────

def check_wrong_data(company_id: int, db: dict, ai: dict, match: Dict[str, Any], company: dict,
                     evidence_fn: EvidenceFn, skip: Optional[set] = None,
                     confirm_fn: Optional[Callable[[dict, dict], Optional[dict]]] = None) -> Dict[str, List[dict]]:
    """→ {"findings": [...], "dropped": [...]}; findings without source+quote go to dropped."""
    candidates: List[tuple] = []
    eid = db["id"]
    reason = match.get("reason")

    d_db, d_ai = db["announcement_date"], ai["announcement_date"]
    diff = m.date_diff_days(d_db, d_ai)
    placeholder = bool(d_ai and d_ai.month == 1 and d_ai.day == 1)  # "2025-01-01" is a year the search could not narrow down
    facts_db, facts_ai = m.event_facts(db), m.event_facts(ai)
    # A round is told by its amount and stage. When the record states one and the article states neither, the article may
    # be about ANOTHER round of the same company (found live: Experian's July investment offered as the date of Resistant AI's
    # October Series B), so its date is no correction.
    other_round = bool((facts_db["amount"] or facts_db["round"]) and not (facts_ai["amount"] or facts_ai["round"])) or m.facts_conflict(db, ai)
    date_change = bool(d_ai and not ai["announcement_approx"] and not placeholder and (
        reason == "date" or (diff is not None and diff > WRONG_DATE_TOLERANCE_DAYS)))
    pre_dropped: List[dict] = []
    if date_change and other_round and db["deal_type"] == "investment":
        pre_dropped.append({"corporate_event_id": eid, "field": "announcement_date",
                            "reason": "the article does not state the recorded round (amount or stage): it may describe another round"})
        date_change = False
    if date_change:
        candidates.append((issue(company_id, eid, "wrong_data", "announcement_date",
                                 m.iso(d_db) or None, m.iso(d_ai), "medium"), m.iso(d_ai)))
    seller_viewpoint = (db["deal_type"] == "investment" and ai["deal_type"] in ("sale",)
                        and any(m.cps_equal(c, company) and roles.of(c) == "target" for c in db["counterparties"]))
    # An investor selling its stake is the investor's divestment. For the company that received the investment the event
    # stays an Investment (found live: Spectrum Equity's "sale of Datassential" would have retyped Datassential's own
    # investment as a Divestment, against its own release).
    if reason == "type" and ai["deal_type_raw"] and not seller_viewpoint:
        candidates.append((issue(company_id, eid, "wrong_data", "deal_type",
                                 db["deal_type_raw"] or None, ai["deal_type_raw"], "medium"), ai["deal_type_raw"]))
    if reason == "sides_swapped":
        candidates.append((issue(company_id, eid, "wrong_data", "counterparties",
                                 "target/acquirer as in DB", "target and acquirer are reversed", "medium"), None))

    findings, dropped = [], list(pre_dropped)
    for f, needle in candidates:
        if skip and (eid, f["field"]) in skip:
            continue  # Xano already holds a finding for this record and field: no page is fetched for it again
        if f["field"] == "announcement_date" and confirm_fn:
            held = confirm_fn(db, ai)  # does a source at least as strong state the date the platform holds?
            if held:
                dropped.append({"corporate_event_id": eid, "field": f["field"],
                                "reason": f"the platform's value is confirmed by {held['url']}"})
                continue
        ev = evidence_fn(ai, f["field"], needle)
        quote_low = ((ev[0].get("quote") or "") if ev else "").lower()
        month_only = [n.lower() for n in drafts.date_needles(d_ai) if n not in drafts.date_needles(d_ai, exact=True)]
        if (f["field"] == "announcement_date" and quote_low and any(n in quote_low for n in month_only)
                and not any(n.lower() in quote_low for n in drafts.date_needles(d_ai, exact=True))):
            # the quote only gives the month ("September 2019"): it agrees with the record's day, so it is no correction
            dropped.append({"corporate_event_id": eid, "field": f["field"], "reason": "the quote gives a month, not the day"})
            continue
        if ev and all(e.get("source_url") and e.get("quote") for e in ev):
            f["evidence"] = ev
            findings.append(f)
        elif ai.get("source_url") and not (f["field"] == "announcement_date" and (
                (m.date_diff_days(db["announcement_date"], ai["announcement_date"]) or 0) > 365
                or (ai["announcement_date"] and ai["announcement_date"].day == 1))):  # the 1st of a month: month-only, a guess
            # The web event differs from the record but its page gave no quote: not a fix to ask for, but not nothing
            # (a date that moved by more than a year needs a quote: without one it is a guess, so it is dropped)
            # either (found live: a recorded acquisition typed Investment). It stays as a possible issue for the reviewer.
            f["issue_type"] = "possible_issue"
            f["confidence"] = "low"
            f["suggested_value"] = None  # a lead, not a fix: with no quote there is no value to propose
            f["dedupe_key"] = f"{company_id}|issue|{eid}|{f['field']}|possible_issue"
            f["evidence"] = [{"field": f["field"], "source_url": ai["source_url"], "quote": "",
                              "note": "no quote found on the page: possible issue"}]
            findings.append(f)
        else:
            dropped.append({"corporate_event_id": eid, "field": f["field"], "reason": "no source/quote"})
    return {"findings": findings, "dropped": dropped}


# ── possible_issue: the record contradicts itself (code only, no source needed) ─

def check_roles(company_id: int, db: dict) -> List[dict]:
    """Roles and type that do not fit each other, read from the record alone.

    Platform design (not errors): a Partnership stores both of its parties as Target, with no buyer. Found live: the first
    version flagged that (E Source / Claritas, Datassential / Circana) and a reviewer rightly called it noise."""
    out: List[dict] = []
    eid = db["id"]
    cats = [roles.of(c) for c in db["counterparties"]]
    if db["deal_type"] == "investment" and "acquirer" in cats and "target" in cats:
        # recorded as an investment, but one party is the Acquirer of the other. When the record's own title says it was an
        # acquisition the fix is known ("Datassential acquires CHD Expert" is an Acquisition); else it stays a lead.
        text = f"{db.get('title') or ''} {db.get('description') or ''}"
        says_acquisition = bool(re.search(r"\b(acquir\w*|acquisition|acquires|buys|bought)\b", text, re.I))
        f = issue(company_id, eid, "possible_issue", "deal_type", db["deal_type_raw"] or None,
                  "Acquisition" if says_acquisition else None, "medium")
        if says_acquisition:
            f["evidence"] = [{"field": "deal_type", "source_url": "", "quote": (db.get("title") or db.get("description") or "")[:200], "tier": "record",
                              "verdict": "SUPPORTED", "verified_by": "design_rule",
                              "reason": "the record's own title and its roles (an Acquirer and a Target) say it is an acquisition"}]
        out.append(f)
    return out
