"""
dedupe.py — a finding that Xano already holds is not stored again, whatever its dedupe_key looks like.

Xano skips a finding whose dedupe_key it knows. That fails when the key changes (a year in it, a date the search reads
differently on every run): E Source got StrategyWise three times, the same acquisition under 2020, 2021 and 2022.
So before the job posts, the new findings are compared with the findings stored for the company, by what they SAY:

  missing_event : the same deal. Both payloads become events, and the layered matcher (matching.classify: target,
                  principals, amount, round, description words) decides, so a different date or different investors
                  do not make a new deal.
  data_issue    : the same record and the same field and kind of issue.

A stored finding counts in every status but applied / reverted: one that was discarded or is still waiting is not
asked for again; one that was applied changed the data, so a new difference is a new question.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from . import matching as m

SKIP_STATUSES = ("applied", "reverted")
SAME_DEAL_SCORE = m.ID_STRONG


def payload_event(payload: Optional[dict]) -> dict:
    """A stored missing_event payload as a normalized event, so matching.classify can compare it."""
    p = payload or {}
    amount = p.get("amount") or {}
    return m.normalize_ai_event({
        "Event (short)": p.get("description") or "", "description": p.get("description") or "",
        "long_description": p.get("long_description") or "",
        "announcement_date": p.get("announcement_date") or "", "closed_date": p.get("closed_date") or "",
        "deal_type": p.get("deal_type") or "", "deal_status": p.get("deal_status") or "",
        "counterparties": [{"company_name": c.get("name"), "type": c.get("source_type") or c.get("type"),
                            "company_id": c.get("company_id")} for c in p.get("counterparties") or []],
        "advisors": [], "investment_amount_m": amount.get("value"), "funding_stage": amount.get("funding_stage") or "",
    })


def _as_dict(value: Any) -> dict:
    if isinstance(value, str):
        import json
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _target_and_principals(ev: dict) -> Tuple[Optional[dict], List[dict]]:
    return m._tagged_target(ev), m._principals(ev)


def same_event(a: dict, b: dict, company: dict, idf: Optional[Dict[str, float]] = None) -> bool:
    """Two normalized events are one deal (amount, round, sides, words; a written-two-ways name does not split a deal)."""
    res = m.classify(a, b, company, idf)
    if res["status"] == "matched" or (res["status"] == "uncertain" and (res.get("score") or 0.0) >= SAME_DEAL_SCORE):
        return True
    # one company written two ways (a short and a full name) in the SAME acquisition by the same buyer
    if a["deal_type"] == b["deal_type"] == "acquisition":
        (ta, pa), (tb, pb) = _target_and_principals(a), _target_and_principals(b)
        if ta and tb and m.related_names(ta["name"], tb["name"]) and any(m.cps_equal(x, y) for x in pa for y in pb):
            return True
    return False


def same_deal(new_payload: dict, stored_payload: dict, company: dict, idf: Optional[Dict[str, float]] = None) -> bool:
    return same_event(payload_event(new_payload), payload_event(stored_payload), company, idf)


class StoredIndex:
    """What Xano already holds for a company, ready to be asked before any expensive work is done for a finding."""

    def __init__(self, stored: Optional[List[dict]] = None):
        live = [s for s in (stored or []) if s.get("status") not in SKIP_STATUSES]
        self.events = [(s, payload_event(_as_dict(s.get("payload")))) for s in live if s.get("finding_type") == "missing_event"]
        self.idf = m.build_idf([e for _, e in self.events]) if self.events else None
        self.issues = {(s.get("corporate_event_id"), s.get("field"), s.get("issue_type")) for s in live if s.get("finding_type") == "data_issue"}
        self.issue_fields = {(eid, field) for eid, field, _ in self.issues}

    def holds_event(self, ai_event: dict, company: dict) -> Optional[dict]:
        for s, ev in self.events:
            if same_event(ai_event, ev, company, self.idf):
                return s
        return None

    def holds_issue(self, f: dict) -> bool:
        return (f.get("corporate_event_id"), f.get("field"), f.get("issue_type")) in self.issues


def drop_stored(findings: List[dict], stored: List[dict], company: dict) -> Tuple[List[dict], List[dict]]:
    """→ (findings Xano does not hold yet, [{finding, same_as}] already held)."""
    live = [s for s in stored if s.get("status") not in SKIP_STATUSES]
    stored_events = [(s, payload_event(_as_dict(s.get("payload")))) for s in live if s.get("finding_type") == "missing_event"]
    idf = m.build_idf([e for _, e in stored_events]) if stored_events else None
    kept: List[dict] = []
    dropped: List[dict] = []
    for f in findings:
        twin = None
        if f.get("finding_type") == "missing_event":
            for s, _ev in stored_events:
                if same_deal(f.get("payload") or {}, _as_dict(s.get("payload")), company, idf):
                    twin = s
                    break
        else:
            for s in live:
                if (s.get("finding_type") == "data_issue" and s.get("corporate_event_id") == f.get("corporate_event_id")
                        and s.get("field") == f.get("field") and (s.get("issue_type") or f.get("issue_type")) == f.get("issue_type")):
                    twin = s
                    break
        if twin is not None:
            dropped.append({"dedupe_key": f.get("dedupe_key"), "same_as": twin.get("id")})
        else:
            kept.append(f)
    return kept, dropped
