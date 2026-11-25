"""
full_enrich.py — the "Full enrich" button of a new-event finding, on the CMS's existing data cascade.

The existing pattern (docs/CMS_ANALYZE_UI_ENDPOINTS.md, search-engine-v2-export/docs/DATA_MAPPING.json):

  event card → 🧠 Smart Enrich (POST /smart_enrich_event) → review / edit → ➕ Add to DB:
     create_corporate_event   (a funding amount goes to investment_data, M&A terms to deal_terms_data)
     create_counterparty      per party (company_id from check_counterpaty, or 0 to let Xano create it)
     individuals              lookup → assign_individual_to_counterparty, or create_individual then assign
     create_advisor           per adviser

A checker finding already holds most of that card. This module adds the missing step and the last one:
  1. full_enrich(): call the SAME smart enrich the CMS button calls, with the finding's own source as the page;
  2. merge(): the checker's verified fields WIN (source, parties after the role rules, dates it quoted); the enrichment
     fills the gaps (long description, status, amount, stage, missing sides). Everything it adds is listed in `additions`
     as unverified, so the reviewer sees what the cascade would write that nobody has confirmed;
  3. cascade_bodies(): the ready request bodies for create_corporate_event / create_counterparty / individuals / advisers.
The CMS then saves with its existing functions and marks the finding applied (created_event_id) through the accept endpoint.
Nothing here writes to Xano.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import amounts, drafts, matching as m, refine, roles

_FUNDING = ("investment", "grant", "debt financing", "accelerator", "employee tender offer")
_DEAL_TERMS = ("acquisition", "sale", "merger", "divestment", "mbo", "ipo", "closing", "reorganisation", "reorganization",
               "bankruptcy", "dual track", "strategic review", "rebrand", "partnership", "restructuring")
SmartEnrich = Callable[[str, dict], dict]


def routing(deal_type: str) -> Optional[str]:
    """Where the CMS stores the figures of this deal type (DATA_MAPPING.json: investment_data_routing)."""
    s = (deal_type or "").lower().strip()
    if any(s.startswith(t) or s == t for t in _FUNDING) or "series " in s or s.startswith("series"):
        return "investment_data"
    if any(s.startswith(k) or k in s for k in _DEAL_TERMS):
        return "deal_terms_data"
    return None


def default_smart_enrich(url: str, event: dict) -> dict:
    """The CMS button's own endpoint (server.smart_enrich_event), called in-process."""
    import asyncio
    import importlib
    server = importlib.import_module("server")
    resp = asyncio.run(server.smart_enrich_event({"url": url, "event": event}))
    body = json.loads(resp.body)
    if getattr(resp, "status_code", 200) >= 400 or "enriched_event" not in body:
        raise RuntimeError(body.get("error") or "smart enrich returned no event")
    return body


def _add(additions: List[dict], field: str, value: Any, note: str = "") -> None:
    additions.append({"field": field, "value": value, "from": "enrichment", "status": "unverified", **({"note": note} if note else {})})


def merge(payload: dict, enriched: dict, *, company: dict, fetch_text: Callable[[str], str]) -> Tuple[dict, List[dict], List[str]]:
    """→ (merged card, additions, warnings). The checker's verified fields win; the enrichment fills gaps."""
    card = copy.deepcopy(payload)
    additions: List[dict] = []
    warnings: List[str] = []
    route = routing(card.get("deal_type") or "")
    src = card.get("source_url") or ""
    doubtful = list(card.get("uncertain_fields") or [])
    text = fetch_text(src) if src else ""

    long_ = (enriched.get("long_description") or "").strip()
    if not (card.get("long_description") or "").strip() and len(long_) >= 100:
        card["long_description"] = long_
        _add(additions, "long_description", long_[:120] + "…")
    if not card.get("deal_status") and enriched.get("deal_status"):
        card["deal_status"] = enriched["deal_status"]
        _add(additions, "deal_status", card["deal_status"])
    for fld in ("announcement_date", "closed_date"):
        got = enriched.get(fld)
        if got and (not card.get(fld) or fld in doubtful):
            d, approx = m.parse_date(got)
            if d and not approx:
                card[fld] = m.iso(d)
                if fld in doubtful:
                    doubtful.remove(fld)
                _add(additions, fld, card[fld], "read from the page by the enrichment; check it")

    amount = card.setdefault("amount", {"value": None, "currency": None, "funding_stage": None})
    if route == "investment_data":
        raw = enriched.get("investment_amount_m", enriched.get("amount"))
        try:
            value = float(raw) if raw not in (None, "", "N/A") else None
        except (TypeError, ValueError):
            value = None
        if value and not amount.get("value"):
            quote = drafts.find_quote(text, amounts.amount_needles(value)) if text else ""
            if quote and not amounts._VALUATION.search(quote):
                amount["value"] = value
                amount["currency"] = amount.get("currency") or enriched.get("investment_currency") or enriched.get("currency")
                _add(additions, "amount", value, f"on the source page: “{quote[:90]}”")
            else:
                warnings.append(f"the enrichment offered an amount of {value}m that is not on the source page (or is a valuation): not added")
        stage = enriched.get("funding_stage") or enriched.get("stage")
        if stage and not amount.get("funding_stage"):
            amount["funding_stage"] = stage
            _add(additions, "funding_stage", stage)
    elif enriched.get("investment_amount_m") not in (None, "", "N/A"):
        warnings.append("an amount is not stored for this deal type (the CMS keeps M&A terms in deal_terms_data): not added")

    # parties: the checker's list stays; a side the enrichment names is added if the page names it; an investor only for a
    # funding deal (the role rules of the checker: the buyer's backers are not parties of an acquisition)
    have = list(card.get("counterparties") or [])
    page = refine._norm(text) if text else ""
    for p in enriched.get("counterparties") or enriched.get("parties") or []:
        name = (p.get("company_name") or p.get("name") or "").strip()
        if not name or m.cps_equal({"name": name}, company) or any(m.related_names(name, c.get("name", "")) for c in have):
            continue
        role = roles.category(p.get("type") or p.get("role"), p.get("type_id"))
        if route == "deal_terms_data" and role not in roles.SIDES:
            continue
        if role == "advisor" or (page and (" " + refine._norm(name).strip() + " ") not in page):
            continue  # an adviser is not a counterparty; a name the page does not show is not added
        have.append({"name": name, "type": p.get("type") or p.get("role") or "", "type_id": p.get("type_id"), "source_type": p.get("type") or "",
                     "source_type_id": p.get("type_id"), "company_id": None, "is_new": True, "key_people": [], "announcement_url": "", "added_by": "enrichment"})
        _add(additions, "counterparty", name, "named on the source page by the enrichment")
    card["counterparties"] = have
    card["uncertain_fields"] = doubtful
    return card, additions, warnings


def cascade_bodies(card: dict, company_id: int) -> Dict[str, Any]:
    """The request bodies the CMS sends, in order: create_corporate_event, create_counterparty × n, people, advisers."""
    route = routing(card.get("deal_type") or "")
    amount = card.get("amount") or {}
    event: Dict[str, Any] = {"company_id": company_id, "description": card.get("description") or "", "long_description": card.get("long_description") or "",
                             "announcement_date": card.get("announcement_date") or "", "closed_date": card.get("closed_date") or "",
                             "deal_type": card.get("deal_type") or "", "deal_status": card.get("deal_status") or "", "source_url": card.get("source_url") or ""}
    if route == "investment_data" and (amount.get("value") or amount.get("funding_stage")):
        event["investment_data"] = {"investment_amount_m": amount.get("value"), "currency": amount.get("currency"),  # currency_id: the CMS resolves it (currency_lookup)
                                    "Funding_stage": amount.get("funding_stage"), "investment_amount_source": card.get("source_url") or ""}
    cps, people = [], []
    for cp in card.get("counterparties") or []:
        cps.append({"company_id": cp.get("company_id") or 0, "company_name": cp.get("name"), "counterparty_type_id": cp.get("type_id") or cp.get("source_type_id"),
                    "company_url": "", "press_release_url": cp.get("announcement_url") or "", "linkedin_url": ""})
        for person in cp.get("key_people") or []:
            people.append({"counterparty": cp.get("name"), "name": person.get("name"), "title": person.get("title"),
                           "individual_id": person.get("individual_id"), "is_new": bool(person.get("is_new")),
                           "step": "assign_individual_to_counterparty" if person.get("individual_id") else "create_individual"})
    advisers = [{"name": a.get("name"), "role": a.get("role"), "company_id": a.get("company_id")} for a in card.get("advisors") or []]
    return {"event": event, "counterparties": cps, "individuals": people, "advisers": advisers,
            "order": ["create_corporate_event", "create_counterparty", "individuals", "create_advisor", "refresh company_events"]}


def full_enrich(payload: dict, company: dict, *, smart_enrich: Optional[SmartEnrich] = None,
                fetch_text: Optional[Callable[[str], str]] = None) -> Dict[str, Any]:
    from . import page
    smart_enrich = smart_enrich or default_smart_enrich
    fetch_text = fetch_text or page.fetch_text
    url = payload.get("source_url") or ""
    hint = {"title": payload.get("description") or "", "company": company.get("name"),
            "counterparties": [c.get("name") for c in payload.get("counterparties") or [] if c.get("name")],
            "announcement_date": payload.get("announcement_date"), "deal_type": payload.get("deal_type")}
    warnings: List[str] = []
    enriched: dict = {}
    if not url:
        warnings.append("the finding has no source page: nothing to enrich from")
    else:
        try:
            res = smart_enrich(url, hint)
            enriched = res.get("enriched_event") or {}
            warnings += [str(w) for w in res.get("warnings") or []]
        except Exception as exc:  # the card still opens, from the checker's own data
            warnings.append(f"full enrich failed ({str(exc)[:160]}): the card shows the checker's data only")
    card, additions, merge_warnings = merge(payload, enriched, company=company, fetch_text=fetch_text)
    bodies = cascade_bodies(card, company["id"])
    return {"card": card, "additions": additions, "warnings": warnings + merge_warnings, **bodies}
