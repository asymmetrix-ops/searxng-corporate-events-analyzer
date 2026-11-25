"""
verify.py — the Data Steward fact gate, run on findings before they go to Xano.

For every evidence entry ({field, source_url, quote}) of a finding:
  1. source tier  — company page / wire / register / trade press / own news; a competitor database is blocked
  2. hard rules   — Completed needs a completion quote (an announcement is not enough); a date needs the date in the quote
  3. judge        — a second model tries to disprove the claim from the quote alone
                    (SUPPORTED / NOT_SUPPORTED / UNSURE + one-line reason)

The result is written INTO each evidence entry (tier, verdict, reason, verified_by), so the Xano schema does not change.
A finding is dropped (and listed in meta.dropped) when a rule fails or the judge says NOT_SUPPORTED on a fact the
finding stands on. A new event (missing_event) must also have its deal confirmed: no SUPPORTED deal_type quote, no event. UNSURE is kept and shown to the reviewer. A judge outage gives UNSURE, never a silent pass or a drop.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import drafts, matching as m, roles, sources

SUPPORTED, NOT_SUPPORTED, UNSURE = "SUPPORTED", "NOT_SUPPORTED", "UNSURE"
JUDGE_UNAVAILABLE = "judge unavailable"

COMPLETION_RE = re.compile(r"\b(complet(?:e|es|ed|ion)|clos(?:e|es|ed|ing)|has acquired|have acquired|finali[sz]ed|"
                           r"has been acquired|acquired)\b", re.I)
ANNOUNCE_ONLY_RE = re.compile(r"\b(to acquire|agreed to|agrees to|will acquire|plans to|subject to|expected to close|"
                              r"pending|proposed)\b", re.I)

DEAL_SIDE_RE = re.compile(r"\s*(target|acquir|buyer|seller|vendor|merg|partner)", re.I)

# A press release on the company's own site or a wire carries its publication date in the page metadata, and that
# date is the announcement date. The judge was inconsistent on this: same quote, SUPPORTED one time, UNSURE the next.
META_DATE_TIERS = ("company", "wire", "register")
META_DATE_HINT = (" Context: the quote is the publication date from the page metadata of a press release published by "
                  "the company itself or on a news wire; for such a page the publication date is the announcement date.")

DIGEST_URL = re.compile(r"(round-?up|week-of|weekly|digest|newsletter)", re.I)
DIGEST_TEXT = re.compile(r"\b(week of|news roundup|weekly (?:news|roundup|digest))\b", re.I)

MAX_WORKERS = 8
Judge = Callable[[str, str, str], Dict[str, str]]  # (claim, quote, url) -> {"verdict", "reason"}


# ── 1. source tier (api/ce_check/sources.py) ───────────────────────────────

source_tier = sources.source_tier


# ── 2. hard rules ──────────────────────────────────────────────────────────

def _suggested_is_completed(finding: dict) -> bool:
    field, value = finding.get("field"), finding.get("suggested_value")
    if field == "deal_status":
        return str(value or "").strip().lower() == "completed"
    return field == "closed_date" and bool(value)


def rule_failure(finding: dict, entry: dict, tier: str) -> Optional[str]:
    """A reason the entry cannot support the fact, from rules alone. None = passes the rules."""
    if tier == "blocked":
        return "source is a competitor database or a deal-rumour service, never a source"
    quote = entry.get("quote") or ""
    if not quote:
        return None  # no quote is UNSURE, handled by the caller
    if entry.get("field") == "announcement_date" and tier in ("trade_press", "adviser", "own_news"):
        digest = bool(DIGEST_URL.search(entry.get("source_url") or "") or DIGEST_TEXT.search(quote))
        metadata = quote.startswith("Published:") and "(page metadata)" in quote
        if digest or metadata:
            return "a news page's publication date or a weekly digest is not the date of the deal"
    if finding.get("finding_type") == "data_issue" and _suggested_is_completed(finding):
        if not COMPLETION_RE.search(quote) or (ANNOUNCE_ONLY_RE.search(quote) and not re.search(
                r"\b(completed|has completed|closed|has closed|finali[sz]ed)\b", quote, re.I)):
            return "Completed needs a completion source; this quote only announces the deal"
    if entry.get("field") == "announcement_date" and finding.get("finding_type") == "data_issue":
        want = finding.get("suggested_value")
        d = m.parse_date(want)[0] if want else None
        if d and not any(n.lower() in quote.lower() for n in drafts.date_needles(d, exact=True)):
            return f"the quote does not contain the date {m.iso(d)}"
    return None


# ── 3. judge ───────────────────────────────────────────────────────────────

JUDGE_PROMPT = """You are a strict fact checker for an M&A database. Try to DISPROVE the claim using ONLY the quote.

Check ONLY what the claim says; ignore details the claim does not mention (other investors, advisers, amounts).
Check: is it the same deal (the parties the claim names), the same date, and the right status? A deal announced as "to acquire" or
"agreed to acquire" is NOT completed. Say NOT_SUPPORTED if the quote contradicts the claim or is about another event.
Say UNSURE if the quote is related but does not state the exact fact. Say SUPPORTED only if the quote states it.

A company may appear in the quote under a former name that the claim gives in brackets ("formerly ..."): that is the same company.

Claim: {claim}
Source URL: {url}
Quote: "{quote}"

Answer with JSON only: {{"verdict": "SUPPORTED" | "NOT_SUPPORTED" | "UNSURE", "reason": "<one short sentence>"}}"""


def parse_verdict(raw: str) -> Dict[str, str]:
    match = re.search(r"\{.*\}", raw or "", re.S)
    if not match:
        return {"verdict": UNSURE, "reason": "judge gave no usable answer"}
    try:
        data = json.loads(match.group(0))
    except Exception:
        return {"verdict": UNSURE, "reason": "judge gave no usable answer"}
    verdict = str(data.get("verdict", "")).strip().upper().replace(" ", "_").replace("-", "_")
    if verdict not in (SUPPORTED, NOT_SUPPORTED, UNSURE):
        verdict = UNSURE
    return {"verdict": verdict, "reason": str(data.get("reason", "")).strip()[:300]}


def default_judge() -> Judge:
    from llm_profiles import MODEL_FACT_JUDGE, MODEL_FACT_JUDGE_FALLBACK, MODEL_FACT_JUDGE_FALLBACK2
    from searxng_analyzer import openrouter_chat
    chain = (MODEL_FACT_JUDGE, MODEL_FACT_JUDGE_FALLBACK, MODEL_FACT_JUDGE_FALLBACK2)

    def judge(claim: str, quote: str, url: str) -> Dict[str, str]:
        prompt = JUDGE_PROMPT.format(claim=claim, quote=quote, url=url)
        for model in chain:  # a provider outage of one model must not turn every verdict into "unavailable"
            raw = openrouter_chat(model, prompt, "ce_check fact judge", timeout=30)
            if raw:
                res = parse_verdict(raw)
                if res["reason"] != "judge gave no usable answer":
                    return res
        return {"verdict": UNSURE, "reason": JUDGE_UNAVAILABLE}

    return judge


# ── claims ─────────────────────────────────────────────────────────────────

def claim_for_issue(finding: dict, company: str, db_events: Dict[Any, dict]) -> str:
    ev = db_events.get(finding.get("corporate_event_id")) or {}
    title = ev.get("title") or f"event {finding.get('corporate_event_id')}"
    return (f"For {company}'s corporate event \"{title}\": the field '{finding.get('field')}' should be "
            f"{finding.get('suggested_value')!r} (the database now has {finding.get('current_value')!r}).")


def claim_for_missing(finding: dict, company: str, field: str) -> str:
    """Only what this evidence entry can prove: the date for the date entry; for the deal entry, that the company took
    part in a deal of this type with its main counterparty. The full list of investors or advisers is not claimed
    here (a press release rarely names them all), so the judge cannot fail a quote for leaving them out."""
    p = finding.get("payload") or {}
    if field == "announcement_date":
        return f"{company}'s {p.get('deal_type')} was announced on {p.get('announcement_date')}."
    # only the sides of the deal itself; an investor in the company's own funding is not part of an acquisition
    others = [c.get("name") for c in p.get("counterparties") or []
              if c.get("name") and m.normalize_name(c["name"]) != m.normalize_name(company)
              and roles.of(c) in roles.SIDES][:2]
    with_ = f" with {' and '.join(others)}" if others else ""
    return f"{company} took part in a deal ({p.get('deal_type')}){with_}."


# ── the gate ───────────────────────────────────────────────────────────────

def _check_entry(finding: dict, entry: dict, claim: str, company_url: Optional[str], judge: Judge,
                 parties: Optional[List[str]] = None) -> None:
    """Writes tier, verdict, reason and verified_by into the entry."""
    if entry.get("verified_by") == "design_rule":
        return  # a platform rule, not a page: nothing to fetch or judge
    tier = sources.source_tier(entry.get("source_url", ""), company_url, parties)
    entry["tier"] = tier
    if entry.get("found_by") == "linkedin_search":  # a name search is no proof of a role: shown, never auto-supported
        entry.update(verdict=UNSURE, verified_by="rules",
                     reason="profile found by a name and company search; the role was not read from the profile")
        return
    fail = rule_failure(finding, entry, tier)
    if fail:
        entry.update(verdict=NOT_SUPPORTED, reason=fail, verified_by="rules")
        return
    if not entry.get("quote"):
        entry.update(verdict=UNSURE, reason=entry.get("note") or "no quote found on the page", verified_by="rules")
        return
    quote = entry["quote"]
    if (entry.get("field") == "announcement_date" and quote.startswith("Published:") and "(page metadata)" in quote
            and tier in META_DATE_TIERS):
        claim += META_DATE_HINT
    try:
        res = judge(claim, quote, entry.get("source_url", ""))
    except Exception as exc:  # a judge failure must not look like a pass
        res = {"verdict": UNSURE, "reason": f"judge failed: {str(exc)[:120]}"}
    entry.update(verdict=res["verdict"], reason=res["reason"], verified_by="judge")


def _firm(e: dict) -> bool:
    """Evidence that stands: SUPPORTED, with a quote (or a platform rule)."""
    return e.get("verdict") == SUPPORTED and bool(e.get("quote") or e.get("verified_by") == "design_rule")


def _set_confidence(f: dict, entries: List[dict]) -> None:
    """Confidence follows the evidence and its source tier, not a number set elsewhere (found live: 'medium' with a
    'Priority one' message, and 'low' for a deal confirmed twice by the company's own release)."""
    if not entries:
        return  # a rule that needs no page keeps its own confidence
    firm = [e for e in entries if _firm(e)]
    best = min((sources.TIER_RANK.get(e.get("tier"), 9) for e in firm), default=9)
    if f.get("finding_type") == "missing_event":
        deal = any(_firm(e) for e in entries if e.get("field") == "deal_type")
        others = [e for e in entries if e.get("field") != "deal_type"]
        conf = "high" if deal and all(_firm(e) for e in others) and best <= 2 else "medium" if deal else "low"
        if (f.get("payload") or {}).get("uncertain_fields"):
            conf = "medium" if conf == "high" else conf
    elif f.get("issue_type") == "wrong_data":
        conf = "high" if firm and best <= 2 else "medium" if firm else "low"
    else:
        conf = "medium" if firm else "low"
    f["confidence"] = conf


def verify_findings(findings: List[dict], company: dict, db_events: List[dict], *, judge: Judge,
                    company_url: Optional[str] = None) -> Tuple[List[dict], List[dict]]:
    """→ (findings kept, dropped [{...reason}]). Findings with no evidence (code-only checks) pass unchanged."""
    name = company.get("name") or ""
    former = [str(a) for a in (company.get("aliases") or []) if a]
    label = name + (f" (formerly {', '.join(former)})" if former else "")  # what the judge reads: the old name is the same company
    pre_dropped: List[dict] = []
    fresh: List[dict] = []
    for f in findings:  # the platform already shows the proposed value: no card for work that is done
        if f.get("finding_type") == "data_issue" and f.get("suggested_value") not in (None, "") \
                and str(f.get("suggested_value")) == str(f.get("current_value")):
            pre_dropped.append({"corporate_event_id": f.get("corporate_event_id"), "field": f.get("field"),
                                "reason": "the platform already shows this value"})
        else:
            fresh.append(f)
    findings = fresh
    by_id = {e["id"]: e for e in db_events if e.get("id") is not None}
    def parties_of(f: dict) -> List[str]:
        """The names of the deal's parties: their own websites are a tier of their own (a release by the investor)."""
        if f.get("finding_type") == "missing_event":
            cps = (f.get("payload") or {}).get("counterparties") or []
        else:
            cps = (by_id.get(f.get("corporate_event_id")) or {}).get("counterparties") or []
        return [c.get("name") for c in cps if c.get("name")] + [name] + former

    jobs: List[Tuple[dict, dict, str]] = []
    for f in findings:
        for entry in f.get("evidence") or []:
            if not isinstance(entry, dict):
                continue
            if entry.get("advisor"):
                claim = (f"{entry['advisor']} acted as an adviser to a party of {label}'s corporate event "
                         f"(to {label} or to the other side of the deal).")
            elif entry.get("person"):
                claim = f"{entry['person']} is {entry.get('title')} at {entry.get('company')}."
            elif f.get("finding_type") == "data_issue":
                claim = claim_for_issue(f, label, by_id)
            else:
                claim = claim_for_missing(f, label, entry.get("field", ""))
            jobs.append((f, entry, claim))

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        list(pool.map(lambda j: _check_entry(j[0], j[1], j[2], company_url, judge, parties_of(j[0])), jobs))

    kept: List[dict] = []
    dropped: List[dict] = []
    for f in findings:
        entries = [e for e in f.get("evidence") or [] if isinstance(e, dict)]
        bad = [e for e in entries if e.get("verdict") == NOT_SUPPORTED]
        if f.get("finding_type") == "missing_event":
            # The fact gate: a new event stands on a source that states the deal. Without a SUPPORTED deal_type
            # quote there is no event to show (NOT_SUPPORTED, UNSURE with no quote, or no evidence at all).
            deal = [e for e in entries if e.get("field") == "deal_type"]
            if not any(e.get("verdict") == SUPPORTED for e in deal):
                why = (deal[0].get("reason") if deal else None) or "no source evidence for the deal"
                kind = "not supported" if any(e.get("verdict") == NOT_SUPPORTED for e in deal) else "deal not confirmed"
                dropped.append({"dedupe_key": f.get("dedupe_key"), "field": "deal_type", "reason": f"{kind}: {why}"})
                continue
            # the deal is confirmed; a date that is not becomes a doubtful field the reviewer sees
            weak = [e for e in entries if e.get("field") != "deal_type" and e.get("verdict") != SUPPORTED]
            if weak:
                payload = f.setdefault("payload", {})
                doubtful = list(payload.get("uncertain_fields") or [])
                for e in weak:
                    if e.get("field") not in doubtful:
                        doubtful.append(e.get("field"))
                payload["uncertain_fields"] = doubtful
        elif bad:
            dropped.append({"corporate_event_id": f.get("corporate_event_id"), "field": f.get("field"),
                            "reason": f"not supported: {bad[0].get('reason')}"})
            continue
        elif f.get("issue_type") == "wrong_data" and not any(_firm(e) for e in entries):
            # The hard gate for a CORRECTION: it replaces a value the platform holds, so only a SUPPORTED verdict with a
            # quote may carry the new value. Else it is a lead, with no value to apply (found live: a month-only source
            # offered to replace the right day 16.09.2019 with 01.09.2019).
            f["issue_type"], f["suggested_value"], f["confidence"] = "possible_issue", None, "low"
            f["dedupe_key"] = f"{f.get('dedupe_key', '').rsplit('|', 1)[0]}|possible_issue"
        _set_confidence(f, entries)
        kept.append(f)
    return kept, pre_dropped + dropped
