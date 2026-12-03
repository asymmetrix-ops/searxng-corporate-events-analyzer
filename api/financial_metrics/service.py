"""
service.py — orchestrates the Financial Metrics job.

Phases: anchors (Xano) → block check → web research → LLM facts → LLM judgment
→ deterministic calc → validation → result JSON. Read-only: nothing is written to Xano.
"""

from __future__ import annotations

import json
import os
import re
import statistics
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from typing import Any, Dict, List, Optional

import requests

from api.competitors import xano
from api.competitors.http_retry import post_with_retry

from . import calc, job_store, research
from .prompts import CONTEXT_PROMPT, FACTS_PROMPT, JUDGMENT_PROMPT, PROMPT_VERSION

_OPENROUTER_KEY = (os.getenv("OPENROUTER_API_KEY") or os.getenv("OPEN_ROUTER_KEY") or "").strip()
_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_MODEL = os.getenv("MODEL_FINANCIAL_METRICS", "deepseek/deepseek-chat")
_CURRENCY_URL = f"{xano._BASE}/api:8Bv5PK4I/currency_lookup"

# A row is "analyst-entered" if any core field carries a source label other than these.
_ESTIMATE_LABELS = {"", "estimate", "estimated", "model", "ai"}
_CORE_LABEL_FIELDS = ("rev_source_label", "rev_growth_source_label", "ebitda_source_label", "ev_source_label")

_METRIC_ORDER = [
    ("revenue_m", "Revenue (m)"), ("subscription_pct", "Subscription Revenue %"),
    ("subscription_revenue_m", "Subscription Revenue (m)"), ("churn_pct", "Churn %"), ("grr_pct", "GRR %"),
    ("upsell_pct", "Upsell %"), ("cross_sell_pct", "Cross-sell %"), ("price_increase_pct", "Price increase %"),
    ("revenue_expansion_pct", "Revenue expansion %"), ("nrr_pct", "NRR %"),
    ("new_client_growth_pct", "New client revenue growth %"), ("revenue_growth_pct", "Revenue Growth %"),
    ("ebitda_margin_pct", "EBITDA margin %"), ("ebitda_m", "EBITDA (m)"), ("ebit_m", "EBIT (m)"),
    ("rule_of_40", "Rule of 40"), ("revenue_multiple", "Revenue multiple"), ("ev_m", "EV (m)"),
    ("clients", "Number of clients"), ("revenue_per_client", "Revenue per client"),
    ("employees", "Number of employees"), ("revenue_per_employee", "Revenue per employee"),
]
_LOW_CONFIDENCE = {"churn_pct", "grr_pct", "upsell_pct", "cross_sell_pct", "price_increase_pct",
                   "revenue_expansion_pct", "nrr_pct", "ebitda_margin_pct", "ebitda_m", "ebit_m", "rule_of_40"}

# metric key -> Financial_Metrics field name (as returned by get_financial_metrics)
_XANO_FIELD = {
    "revenue_m": "Revenue_m", "revenue_growth_pct": "Rev_Growth_PC", "subscription_revenue_m": "ARR_m",
    "ebitda_m": "EBITDA_m", "ebitda_margin_pct": "EBITDA_margin", "ebit_m": "EBIT_m", "ev_m": "EV",
    "revenue_multiple": "Revenue_multiple", "rule_of_40": "Rule_of_40", "nrr_pct": "NRR", "grr_pct": "GRR_pc",
    "churn_pct": "Churn_pc", "clients": "No_of_Clients", "revenue_per_client": "Rev_per_client",
    "employees": "No_Employees", "revenue_per_employee": "Revenue_per_employee",
}
_XANO_OLD_FIELD = dict(_XANO_FIELD, churn_pct="Churn_pc")


def current_year() -> int:
    return date.today().year


# ---------------------------------------------------------------- LLM
def _extract_json(raw: str) -> Dict[str, Any]:
    text = (raw or "").strip()
    if text.startswith("```"):
        parts = text.split("```")
        text = parts[1] if len(parts) > 1 else text
        if text.startswith("json"):
            text = text[4:]
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        raise ValueError(f"LLM returned no JSON object: {raw[:200]!r}")
    return json.loads(m.group(0))


def _llm_json(prompt: str, label: str, max_tokens: int = 1800, temperature: float = 0.0) -> Dict[str, Any]:
    if not _OPENROUTER_KEY:
        raise RuntimeError("OPENROUTER_API_KEY is not set")
    resp = post_with_retry(
        _OPENROUTER_URL, label=f"openrouter:{label}",
        headers={"Authorization": f"Bearer {_OPENROUTER_KEY}", "Content-Type": "application/json"},
        json={"model": _MODEL, "messages": [{"role": "user", "content": prompt}],
              "temperature": temperature, "max_tokens": max_tokens, "response_format": {"type": "json_object"}},
        timeout=(5, 90),
    )
    if resp.status_code != 200:
        raise RuntimeError(f"OpenRouter {label} failed: HTTP {resp.status_code} {resp.text[:200]}")
    return _extract_json(resp.json()["choices"][0]["message"]["content"] or "")



# ---------------------------------------------------------------- self-consistency
_VOTES = int(os.getenv("FINANCIAL_METRICS_VOTES", "3"))
_VOTE_TEMP = float(os.getenv("FINANCIAL_METRICS_VOTE_TEMP", "0.3"))


def _sample(prompt: str, label: str, max_tokens: int) -> List[Dict[str, Any]]:
    """Run the same prompt _VOTES times in parallel; failed samples are dropped."""
    if _VOTES <= 1:
        return [_llm_json(prompt, label, max_tokens)]
    out: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=_VOTES) as pool:
        futs = [pool.submit(_llm_json, prompt, label, max_tokens, _VOTE_TEMP) for _ in range(_VOTES)]
        for f in futs:
            try:
                out.append(f.result())
            except Exception as exc:
                print(f"[financial_metrics] {label} sample failed: {exc!r}", flush=True)
    if not out:
        raise RuntimeError(f"All {_VOTES} {label} samples failed")
    return out


def _mode(vals: List[Any]) -> Any:
    c = Counter(json.dumps(v, sort_keys=True) for v in vals)
    best = max(c.values())
    for v in vals:  # first value among the most common (stable)
        if c[json.dumps(v, sort_keys=True)] == best:
            return v


def _vote_facts(runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Facts are recall-limited (a sample can miss a disclosure), so any sample that FOUND a
    figure counts; among found values the most common wins, ties to the first."""
    out: Dict[str, Any] = {}
    for key in {k for r in runs for k in r}:
        vals = [r[key] for r in runs if r.get(key) not in (None, "")]
        if not vals:
            out[key] = None
        elif isinstance(vals[0], dict):
            main = next((f for f in ("value", "value_m", "amount_m") if f in vals[0]), None)
            if main:
                pick = _mode([v.get(main) for v in vals])
                out[key] = next(v for v in vals if v.get(main) == pick)
            else:
                out[key] = vals[0]
        else:
            out[key] = _mode(vals)
    return out


def _vote_judgment(runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key in {k for r in runs for k in r}:
        vals = [r[key] for r in runs if r.get(key) is not None]
        if not vals:
            continue
        first = vals[0]
        if isinstance(first, bool):
            out[key] = sum(1 for v in vals if v) * 2 > len(vals)
        elif isinstance(first, (int, float)):
            nums = [float(v) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
            out[key] = statistics.median(nums)
        elif isinstance(first, list) and all(isinstance(x, (int, float)) for x in first):
            lists = [v for v in vals if isinstance(v, list) and len(v) == len(first)]
            out[key] = [statistics.median(float(v[i]) for v in lists) for i in range(len(first))]
        elif key == "contradictions":
            seen: List[str] = []
            for v in vals:
                for c in (v if isinstance(v, list) else [v]):
                    if c and c not in seen:
                        seen.append(c)
            out[key] = seen
        elif isinstance(first, str) and key in ("client_profile",):
            out[key] = _mode(vals)
        else:
            out[key] = first
    out["_votes"] = len(runs)
    return out

# ---------------------------------------------------------------- lookups
_currency_cache: Dict[str, int] = {}


def currency_id(iso: str) -> Optional[int]:
    if not _currency_cache:
        try:
            for row in requests.get(_CURRENCY_URL, timeout=15).json():
                _currency_cache[str(row["Currency"]).upper()] = row["id"]
        except Exception as exc:
            print(f"[financial_metrics] currency_lookup failed: {exc!r}", flush=True)
    return _currency_cache.get((iso or "").upper())


def usd_per_unit(iso: str) -> float:
    iso = (iso or "USD").upper()
    if iso == "USD":
        return 1.0
    try:
        r = requests.get("https://api.frankfurter.dev/v1/latest", params={"from": iso, "to": "USD"}, timeout=8)
        r.raise_for_status()
        return float(r.json()["rates"]["USD"])
    except Exception:
        return calc.FALLBACK_USD_PER_UNIT.get(iso, 1.0)


def _num(v: Any) -> Optional[float]:
    return calc._num(v)


def _val(d: Any, key: str) -> Optional[float]:
    return _num(d.get(key)) if isinstance(d, dict) else None


# ---------------------------------------------------------------- anchors
def _parse_date(s: Any) -> Optional[date]:
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except Exception:
        return None


def _near_fy(rd: Optional[date], year: int) -> bool:
    if not rd:
        return False
    fy_end = date(year, 12, 31)
    months_before = (fy_end.year - rd.year) * 12 + (fy_end.month - rd.month)
    return 0 <= months_before <= calc.PARAMS["round_proximity_months"]


def _db_round(events: List[Dict[str, Any]], year: int) -> Optional[Dict[str, Any]]:
    """Latest completed Investment event with an amount, near the FY. Carries known EV if recorded."""
    best = None
    for ev in events:
        if str(ev.get("deal_type", "")).lower() != "investment":
            continue
        inv = ev.get("investment_data") or {}
        amount = _num(inv.get("investment_amount_m"))
        if amount is None:
            continue
        d = _parse_date(ev.get("closed_date") or ev.get("announcement_date"))
        if best is None or (d and (best["_d"] is None or d > best["_d"])):
            ev_data = ev.get("ev_data") or {}
            best = {"_d": d, "amount_m": amount, "date": str(d) if d else None,
                    "currency": (inv.get("currency") or {}).get("Currency"),
                    "stage": inv.get("Funding_stage"), "ev_m": _num(ev_data.get("enterprise_value_m")), "is_investment": True,
                    "description": ev.get("description"), "event_id": ev.get("id")}
    if best:
        best["_near_fy"] = _near_fy(best.pop("_d"), year)
    return best


def _is_analyst_row(row: Dict[str, Any]) -> bool:
    for f in _CORE_LABEL_FIELDS:
        label = str(row.get(f) or "").strip().lower()
        if label not in _ESTIMATE_LABELS:
            return True
    return False


# ---------------------------------------------------------------- main
def run_job(job_id: str, company_id: int, year: int, year_explicit: bool, overrides: Dict[str, Any], context: str = "") -> None:
    def progress(msg: str, **extra: Any) -> None:
        print(f"[financial_metrics:{job_id[:8]}] {msg}", flush=True)
        job_store.update_job(job_id, progress=msg, **extra)

    try:
        job_store.update_job(job_id, status="running")
        result = _run(company_id, year, year_explicit, overrides, progress, context)
        status = "blocked" if result.get("status") == "blocked" else "completed"
        job_store.update_job(job_id, status=status, progress="Done", result=result)
    except Exception as exc:
        traceback.print_exc()
        job_store.update_job(job_id, status="failed", error=str(exc), progress="Failed")


def _context_block(context: str, ignore: List[str]) -> str:
    if not context.strip():
        return ""
    ign = ("\nThe analyst asked to IGNORE: " + "; ".join(ignore)) if ignore else ""
    return f"\nANALYST CONTEXT (trusted, from the human analyst):\n{context.strip()[:4000]}{ign}\n"


def _run(company_id: int, year: int, year_explicit: bool, overrides: Dict[str, Any], progress, context: str = "") -> Dict[str, Any]:
    missing: List[str] = []

    progress("Phase 1: loading Asymmetrix anchors…")
    details = xano.get_company_details(company_id)
    if not details:
        raise ValueError(f"Company {company_id} not found in Asymmetrix")
    name = details.get("name") or f"company {company_id}"
    try:
        fm_rows = xano.get_financial_metrics(company_id)
    except Exception as exc:
        fm_rows, _ = [], missing.append(f"financial_metrics ({exc})")
    try:
        events = xano.get_all_corporate_events([company_id], max_pages=2)
    except Exception as exc:
        events, _ = [], missing.append(f"corporate_events ({exc})")
    missing.append("transaction_comps (not fetched in this version)")

    existing = next((r for r in fm_rows if str(r.get("financial_year")) == str(year)), None)
    company_block = {
        "id": company_id, "name": name, "country": details.get("country"),
        "ownership_type": details.get("ownership_type"), "year_founded": details.get("year_founded"),
        "linkedin_employees": details.get("linkedin_employee"),
        "linkedin_growth_1y_pct": _num(details.get("linkedin_growth_1y_pct")),
    }
    base = {"company": company_block, "financial_year": year, "anchors_missing": missing}

    if existing and year_explicit and _is_analyst_row(existing):
        return {**base, "status": "blocked", "workflow": None,
                "reason": f"FY{year} already has analyst-entered financial metrics; not generating over them.",
                "existing_row": existing}

    # Rule 1: values a person deliberately labelled (not Estimate) are kept, never "corrected".
    prior_work = None
    if existing:
        kept = {}
        for field, label_field, key in (("No_of_Clients", "no_clients_source_label", "clients"),
                                        ("No_Employees", "no_employees_source_label", "employees")):
            label = str(existing.get(label_field) or "").strip()
            if label.lower() not in _ESTIMATE_LABELS and _num(existing.get(field)) is not None and key not in overrides:
                overrides[key] = _num(existing.get(field))
                kept[key] = {"value": _num(existing.get(field)), "label": label}
        prior_work = {"existing_row_id": existing.get("id"), "data_entry_notes": existing.get("Data_entry_notes"),
                      "kept_deliberate_values": kept}
    base["prior_work"] = prior_work

    context = (context or "").strip()
    ctx_info: Dict[str, Any] = {}
    ignore: List[str] = []
    if context:
        progress("Reading the analyst's notes…")
        try:
            ctx_info = _llm_json(CONTEXT_PROMPT.format(name=name, year=year, context=context[:4000]), "context", 600)
            for k, v in (ctx_info.get("overrides") or {}).items():
                if v is not None and k not in overrides:
                    overrides[k] = v
            ignore = [str(x) for x in (ctx_info.get("ignore") or []) if x]
        except Exception as exc:
            print(f"[financial_metrics] context extraction failed: {exc!r}", flush=True)
    analyst_context = _context_block(context, ignore)

    progress("Phase 2: web research…")
    snippets = research.search(name, year)
    progress(f"Phase 2: extracting facts from {len(snippets)} search results…")
    facts_prompt = FACTS_PROMPT.format(
        name=name, description=(details.get("description") or "")[:800], year=year,
        snippets=research.format_snippets(snippets) + research.growth_hints(snippets),
        analyst_context=analyst_context)
    facts_runs = _sample(facts_prompt, "facts", 1500)
    facts_raw = _vote_facts(facts_runs)
    facts = _clean_facts(facts_raw, year)
    if facts.get("ltm_growth_multiple") is None:
        regex_growth = research.find_growth_multiple(snippets)
        if regex_growth:
            facts["ltm_growth_multiple"] = regex_growth["value"]
            facts_raw["ltm_growth_multiple"] = dict(regex_growth, note="regex fallback from search snippets")

    db_round = _db_round(events, year)
    cur = (overrides.get("currency") or (db_round or {}).get("currency") or facts.get("reporting_currency")
           or (existing or {}).get("rev_currency") or "USD").upper()
    fx = usd_per_unit(cur)

    employees_used = overrides.get("employees") or facts.get("employees") or details.get("linkedin_employee")
    clients_used = overrides.get("clients") or facts.get("clients")
    progress("Phase 3: estimating judgment inputs…")
    judgment_prompt = (JUDGMENT_PROMPT.format(
        name=name, country=details.get("country") or "unknown", ownership=details.get("ownership_type") or "unknown",
        founded=details.get("year_founded") or "unknown", description=(details.get("description") or "")[:900],
        currency=cur, year=year, li_emp=details.get("linkedin_employee"), li_growth=details.get("linkedin_growth_1y_pct"),
        employees=employees_used, clients=clients_used, facts=json.dumps(facts_raw), overrides=json.dumps(overrides),
        events=json.dumps([{k: v for k, v in (db_round or {}).items()}]) if db_round else "none",
        analyst_context=analyst_context))
    judgment = _vote_judgment(_sample(judgment_prompt, "judgment", 1800))

    facts_in = dict(facts)
    lr = facts_in.get("latest_round")
    if lr:
        lr["_near_fy"] = _near_fy(_parse_date(lr.get("date")), year)
    progress("Phase 3: computing metrics…")
    out = calc.compute({
        "currency": cur, "usd_per_unit": fx, "financial_year": year,
        "anchors": {"linkedin_employees": details.get("linkedin_employee"),
                    "linkedin_growth_1y_pct": _num(details.get("linkedin_growth_1y_pct")),
                    "year_founded": details.get("year_founded"), "ownership_type": details.get("ownership_type"),
                    "country": details.get("country")},
        "usd_per_eur": usd_per_unit("EUR"), "overrides": overrides, "facts": facts_in, "judgment": judgment, "db_event_round": db_round,
        "known_total_funding_m": facts.get("total_funding_m"),
    })
    res = {**base, **_assemble(out, base, facts_raw, judgment, existing, cur, db_round, details, snippets)}
    res["prompt_version"] = PROMPT_VERSION
    if context:
        res["analyst_context"] = {"text": context, "overrides_applied": ctx_info.get("overrides"), "ignore": ignore,
                                  "note": ctx_info.get("summary")}
    return res


def _clean_facts(raw: Dict[str, Any], year: int) -> Dict[str, Any]:
    """Flatten the LLM facts block into what calc.compute expects."""
    def pick(key: str, sub: str = "value") -> Optional[float]:
        blk = raw.get(key)
        return _val(blk, sub) if isinstance(blk, dict) else None
    rev = raw.get("revenue") if isinstance(raw.get("revenue"), dict) else None
    ev = raw.get("ev_m") if isinstance(raw.get("ev_m"), dict) else None
    rnd = raw.get("latest_round") if isinstance(raw.get("latest_round"), dict) else None
    return {
        "reporting_currency": raw.get("reporting_currency"),
        "revenue_m": _val(rev, "value_m") if rev and str(rev.get("year")) == str(year) else None,
        "revenue_year": rev.get("year") if rev else None,
        "ltm_growth_multiple": pick("ltm_growth_multiple"),
        "employees": pick("employees") if isinstance(raw.get("employees"), dict) and raw["employees"].get("from_company") else None,
        "clients": pick("clients"),
        "ev_m": _val(ev, "value") if ev else None,
        "latest_round": ({"amount_m": _val(rnd, "amount_m"), "date": rnd.get("date"), "post_money_m": _val(rnd, "post_money_m"),
                          "currency": rnd.get("currency")} if rnd and _val(rnd, "amount_m") is not None else None),
        "total_funding_m": _num(raw.get("total_funding_m")),
    }


def _assemble(out: Dict[str, Any], base: Dict[str, Any], facts_raw: Dict[str, Any], judgment: Dict[str, Any],
              existing: Optional[Dict[str, Any]], cur: str, db_round: Optional[Dict[str, Any]],
              details: Dict[str, Any], snippets: List[Dict[str, str]]) -> Dict[str, Any]:
    m, srcs, basis = out["metrics"], out["sources"], out["basis"]
    metrics = []
    for key, label in _METRIC_ORDER:
        val = m.get(key)
        s = srcs.get(key, "derived")
        conf = "High" if s in ("found", "human", "db_anchor") else ("Low" if key in _LOW_CONFIDENCE or key in ("ev_m", "revenue_multiple") else "Medium")
        metrics.append({"key": key, "metric": label, "value": calc._r(val, 4) if val is not None else None,
                        "source": s, "basis": basis.get(key) or ("found" if s == "found" else s), "confidence": conf})
    currency_fields = {"subscription_revenue_currency": cur, "ebitda_currency": cur, "ebit_currency": cur, "ev_currency": cur}

    notes = [f"EV ({out['ev_detail'].get('case')}): "
             + (f"round {out['ev_detail'].get('round_amount_m')}m ÷ {out['ev_detail'].get('dilution_pct')}% dilution; range {out['ev_detail'].get('range_m')}; cash-adjusted {out['ev_detail'].get('cash_adjusted_ev_m')}m."
                if out["ev_detail"].get("case") == "A_priced_round" and out["ev_detail"].get("dilution_pct") else out["ev_detail"].get("note") or f"Stage 8 grid {m['revenue_multiple']}x.")]
    rm = out["revenue_methods"]
    if rm.get("recognised"):
        notes.append(f"Revenue: run-rate {rm['recognised']['run_rate_m']}m × {rm['recognised']['factor']} recognition factor.")
    if m.get("employees"):
        notes.append(f"Employees {m['employees']:.0f} ({srcs['employees']}); DB LinkedIn {details.get('linkedin_employee')}.")
    notes += [f"{v['check']}: {v['result']} — {v['detail']}" for v in out["validation"] if v["result"].startswith("FAIL") or v["result"] == "PASS (justified)"]
    notes += out["notes"]

    contradictions = [str(c) for c in (judgment.get("contradictions") or []) if c]
    li = _num(details.get("linkedin_employee"))
    if li and m.get("employees") and srcs.get("employees") != "db_anchor" and abs(m["employees"] - li) / li > 0.10:
        contradictions.append(f"Headcount: DB LinkedIn {li:.0f} vs {m['employees']:.0f} used ({srcs['employees']}).")

    workflow = "PATCH" if existing else "POST"
    old_vs_new = None
    if existing:
        old_vs_new = [{"key": k, "metric": lbl, "old": _num(existing.get(_XANO_OLD_FIELD[k])) if k in _XANO_OLD_FIELD else None,
                       "new": calc._r(m.get(k), 4)} for k, lbl in _METRIC_ORDER if k in _XANO_OLD_FIELD]

    xano_fields = {_XANO_FIELD[k]: calc._r(m[k], 4) for k in _XANO_FIELD if m.get(k) is not None}
    xano_fields.update({"Financial_Year": base["financial_year"], "Rev_Currency": cur,
                        "Rev_Currency_id": currency_id(cur), "Data_entry_notes": " | ".join(notes)})
    return {
        "status": "completed", "workflow": workflow, "currency": cur, "currency_id": currency_id(cur),
        "fy_end_month": (facts_raw.get("fy_end_month") or (existing or {}).get("fy_year_end") or "December"),
        "ownership_type": details.get("ownership_type"),
        "metrics": metrics, "currencies": currency_fields,
        "analyst_summary": judgment.get("analyst_summary"), "contradictions": contradictions,
        "validation": out["validation"], "old_vs_new": old_vs_new,
        "working": {"revenue_methods": rm, "cost_build": out["cost_build"], "ev": out["ev_detail"],
                    "da_pct_of_revenue": out["da_pct"], "usd_per_unit": out["usd_per_unit"],
                    "judgment_inputs": judgment, "disclosed_facts": facts_raw},
        "xano_fields": xano_fields, "data_entry_notes": " | ".join(notes),
        "db_round_anchor": db_round,
        "evidence": [{"url": r["link"], "title": r["title"]} for r in snippets[:20]],
    }
