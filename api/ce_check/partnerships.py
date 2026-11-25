"""
partnerships.py — a partnership is not an integration.

  partnership : a data & analytics company with another data & analytics company (Asymmetrix and PitchBook).
  integration : a data company puts its data into a software platform, a CRM, a tool. That is not a partnership.
                Asymmetrix may track integrations later, so they are not thrown away: they are listed in
                meta["integrations"] of the run, and they do not become Partnership findings.

The ROLE the event gives the other side is read first (roles.py): an investor, a buyer / target / seller or an
adviser is no partner, so the finding stays with a doubtful deal type and a suggested type (Investment, Acquisition,
Sale) and nothing is searched. Only a partner / unknown role goes on to the D&A classifier.
The other side of a found "Partnership" event is classified with the existing D&A classifier
(api/da_classifier: verdict da / not_da / uncertain, the Asymmetrix D&A framework).
  da         → stays a partnership
  not_da     → an integration: leaves the findings, goes to meta["integrations"]
               EXCEPT when the other side is an investor (a PE / VC firm, a fund): that is no integration but most
               likely an Investment or an Acquisition that the search typed as a partnership. It stays, with
               "deal_type" among the doubtful fields and a note, so the reviewer can retype it (found live:
               "acquisition partnership with Alpine Investors", 2019)
  uncertain  → stays, and "partnership_kind" is added to the doubtful fields the reviewer sees
The verdict, confidence and reasoning are kept in payload["counterparty_da"] for the reviewer.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import matching as m, roles

MAX_CHECKS = 20  # D&A classifications per run (each reads the web and calls a model); run side by side
CLASSIFY_WORKERS = 6
Classify = Callable[[str, Optional[str]], Dict[str, Any]]  # (counterparty name, description) -> classifier result


_INVESTOR_REASON = re.compile(r"private equity|venture capital|\bvc\b|investment firm|financial investment|investment vehicle|"
                              r"asset manag|hedge fund|growth equity|buyout|capital allocation", re.I)
_INVESTOR_NAME = re.compile(r"\b(investors?|capital|ventures?|equity|funds?|holdings)\b", re.I)


def looks_like_investor(name: str, reasoning: Optional[str]) -> bool:
    """The classifier's own words (PE firm, venture capital…) or the name (… Investors, … Capital, … Ventures)."""
    return bool(_INVESTOR_REASON.search(reasoning or "") or _INVESTOR_NAME.search(name or ""))


def default_classify() -> Classify:
    def classify(name: str, description: Optional[str]) -> Dict[str, Any]:
        from api.da_classifier.service import classify_company
        return classify_company(name, description)

    return classify


def is_partnership_finding(f: dict) -> bool:
    return f.get("finding_type") == "missing_event" and m.canon_deal_type((f.get("payload") or {}).get("deal_type")) == "partnership"


def other_cp(f: dict, company: dict) -> Optional[dict]:
    """The side of the partnership that is not the company we check (its payload record, with the role the search gave it)."""
    for cp in (f.get("payload") or {}).get("counterparties") or []:
        name = (cp.get("name") or "").strip()
        if not name or cp.get("company_id") == company.get("id") or m.cps_equal({"name": name}, company):
            continue
        return cp
    return None


def other_cps(f: dict, company: dict) -> List[dict]:
    """Every side of the partnership that is not the company we check."""
    out = []
    for cp in (f.get("payload") or {}).get("counterparties") or []:
        name = (cp.get("name") or "").strip()
        if not name or cp.get("company_id") == company.get("id") or m.cps_equal({"name": name}, company):
            continue
        out.append(cp)
    return out


def other_party(f: dict, company: dict) -> Optional[str]:
    cp = other_cp(f, company)
    return (cp.get("name") or "").strip() if cp else None


# What the other side's ROLE says about a "partnership" (roles.py: the role comes from the event itself, not from a name):
#   investor            → probably an Investment            · acquirer / target → an Acquisition      · seller → a Sale
#   advisor             → an adviser is no party of a partnership
ROLE_VERDICT = {"investor": ("investor", "Investment", "{other} is an investor in this event: probably an Investment, not a partnership."),
                "acquirer": ("deal_side", "Acquisition", "{other} acquires or is acquired in this event: probably an Acquisition, not a partnership."),
                "target": ("deal_side", "Acquisition", "{other} acquires or is acquired in this event: probably an Acquisition, not a partnership."),
                "seller": ("deal_side", "Sale", "{other} sells in this event: probably a Sale, not a partnership."),
                "advisor": ("advisor", None, "{other} is an adviser in this event, not a party to a partnership.")}


def _flag(payload: dict, field: str) -> None:
    doubtful = list(payload.get("uncertain_fields") or [])
    if field not in doubtful:
        doubtful.append(field)
    payload["uncertain_fields"] = doubtful


def split_integrations(findings: List[dict], company: dict, classify: Classify, max_checks: int = MAX_CHECKS
                       ) -> Tuple[List[dict], List[dict], Dict[str, int]]:
    """→ (findings without the integrations, the integrations, stats).

    EVERY other side with a partner / unknown role is classified (reviewers rejected partnerships where one side was no
    D&A company: only the first side used to be checked, and only 6 per run). The classifications run side by side,
    once per company name. One not_da side makes the finding an integration; all sides da keeps it a partnership."""
    from concurrent.futures import ThreadPoolExecutor

    kept: List[dict] = []
    integrations: List[dict] = []
    stats = {"checked": 0, "partnership": 0, "integration": 0, "investor": 0, "deal_side": 0, "advisor": 0, "uncertain": 0, "skipped": 0}

    # 1. which sides need the classifier: partner / unknown role of every finding
    pending: Dict[str, Optional[str]] = {}
    for f in findings:
        if not is_partnership_finding(f):
            continue
        cp = other_cp(f, company)
        if not cp or roles.of(cp) in ROLE_VERDICT:
            continue
        for c in other_cps(f, company):
            if roles.of(c) not in ROLE_VERDICT:
                pending.setdefault(c["name"].strip(), (f.get("payload") or {}).get("long_description") or (f.get("payload") or {}).get("description") or None)
    names = list(pending)[:max_checks]

    def run(name: str) -> Dict[str, Any]:
        try:
            return classify(name, pending[name]) or {}
        except Exception as exc:  # a classifier failure must not turn a partnership into an integration
            print(f"[ce_check] D&A classify failed for {name!r}: {exc}", flush=True)
            return {"verdict": "uncertain", "confidence": "low", "reasoning": "the D&A classifier failed"}

    with ThreadPoolExecutor(max_workers=CLASSIFY_WORKERS) as pool:
        results = dict(zip(names, pool.map(run, names)))
    stats["checked"] = len(results)

    for f in findings:
        if not is_partnership_finding(f):
            kept.append(f)
            continue
        cp = other_cp(f, company)
        other = (cp.get("name") or "").strip() if cp else ""
        if not other:
            stats["skipped"] += 1
            kept.append(f)  # no second side to judge
            continue
        payload = f.setdefault("payload", {})
        # the role the event gives the other side decides first: no web search, no model call
        role = roles.of(cp)
        if role in ROLE_VERDICT:
            key, retype, note = ROLE_VERDICT[role]
            stats[key] += 1
            _flag(payload, "deal_type")
            payload["review_note"] = note.format(other=other)
            if retype:
                payload["suggested_deal_type"] = retype
            payload["counterparty_role"] = role
            kept.append(f)
            continue
        sides = [c["name"].strip() for c in other_cps(f, company) if roles.of(c) not in ROLE_VERDICT]
        verdicts = []
        for name in sides:
            res = results.get(name)
            if res is None:
                continue  # over the cap: left for the reviewer
            verdicts.append((name, (res.get("verdict") or "uncertain").lower(), res))
        if not verdicts:
            stats["skipped"] += 1
            _flag(payload, "partnership_kind")
            kept.append(f)
            continue
        rows = [{"company": n, "verdict": v, "confidence": r.get("confidence"), "reasoning": r.get("reasoning")} for n, v, r in verdicts]
        payload["counterparty_da"] = rows[0]  # same shape as before: the first side checked
        if len(rows) > 1:
            payload["counterparty_da_all"] = rows
        bad = [(n, r) for n, v, r in verdicts if v == "not_da"]
        if bad:
            n, r = bad[0]
            if looks_like_investor(n, r.get("reasoning")):
                stats["investor"] += 1  # the event did not say so, but the classifier does: an investor, not software
                _flag(payload, "deal_type")
                payload["suggested_deal_type"] = "Investment"
                payload["review_note"] = ROLE_VERDICT["investor"][2].format(other=n)
                kept.append(f)
                continue
            stats["integration"] += 1
            integrations.append({"company": company.get("name"), "counterparty": n, "deal_type": "Integration",
                                 "announcement_date": payload.get("announcement_date"), "source_url": payload.get("source_url"),
                                 "description": payload.get("description"), "reasoning": r.get("reasoning")})
            continue
        if all(v == "da" for _, v, _ in verdicts) and len(verdicts) == len(sides):
            stats["partnership"] += 1
        else:
            stats["uncertain"] += 1
            _flag(payload, "partnership_kind")
        kept.append(f)
    return kept, integrations, stats
