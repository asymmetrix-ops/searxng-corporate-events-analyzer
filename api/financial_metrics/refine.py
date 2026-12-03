"""
refine.py — post-run chat for the Financial Metrics Generator (V2).

The analyst says what looks wrong; the LLM (OpenRouter, same helper as the generator) picks the minimum set of
metrics to change; derived metrics are then recalculated deterministically (same formulas as the CMS review
screen) and the result reports, per metric: previous value, new value and why. Read-only: nothing is written to Xano.
"""

from __future__ import annotations

import copy
import json
import traceback
from typing import Any, Dict, List, Optional

from . import job_store
from .prompts import PROMPT_VERSION, REFINE_PROMPT
from .service import _METRIC_ORDER, _XANO_FIELD, _llm_json, _num

_LABELS = dict(_METRIC_ORDER)
_KEYS = set(_LABELS)
_INT_KEYS = {"clients", "employees", "revenue_per_client", "revenue_per_employee"}
_DERIVED_ORDER = [
    "subscription_revenue_m", "grr_pct", "revenue_expansion_pct", "nrr_pct", "new_client_growth_pct",
    "revenue_growth_pct", "ebitda_m", "ebit_m", "rule_of_40", "ev_m", "revenue_multiple",
    "revenue_per_client", "revenue_per_employee",
]


def _g(v: Dict[str, Optional[float]], k: str) -> float:
    return v.get(k) or 0.0


def _formulas(result: Dict[str, Any], da: float, growth_fixed: bool = False) -> Dict[str, Any]:
    f = {
        "subscription_revenue_m": lambda v: _g(v, "revenue_m") * _g(v, "subscription_pct") / 100,
        "grr_pct": lambda v: 100 - _g(v, "churn_pct"),
        "revenue_expansion_pct": lambda v: _g(v, "upsell_pct") + _g(v, "cross_sell_pct") + _g(v, "price_increase_pct"),
        "nrr_pct": lambda v: _g(v, "grr_pct") + _g(v, "revenue_expansion_pct"),
        "ebitda_m": lambda v: _g(v, "revenue_m") * _g(v, "ebitda_margin_pct") / 100,
        "ebit_m": lambda v: _g(v, "ebitda_m") - _g(v, "revenue_m") * da / 100,
        "rule_of_40": lambda v: _g(v, "revenue_growth_pct") + _g(v, "ebitda_margin_pct"),
        "revenue_per_client": lambda v: (_g(v, "revenue_m") * 1e6 / v["clients"]) if v.get("clients") else None,
        "revenue_per_employee": lambda v: (_g(v, "revenue_m") * 1e6 / v["employees"]) if v.get("employees") else None,
    }
    growth = next((m for m in result.get("metrics", []) if m["key"] == "revenue_growth_pct"), None)
    if growth_fixed or (growth and growth.get("source") == "found"):
        f["new_client_growth_pct"] = lambda v: _g(v, "revenue_growth_pct") - (_g(v, "nrr_pct") - 100)
    else:
        f["revenue_growth_pct"] = lambda v: (_g(v, "nrr_pct") - 100) + _g(v, "new_client_growth_pct")
    if (result.get("working", {}).get("ev") or {}).get("case") == "C_stage8_grid":
        f["ev_m"] = lambda v: _g(v, "revenue_m") * _g(v, "revenue_multiple")
    else:
        f["revenue_multiple"] = lambda v: (_g(v, "ev_m") / v["revenue_m"]) if v.get("revenue_m") else None
    return f


def _recompute(result: Dict[str, Any], values: Dict[str, Optional[float]], fixed: set) -> Dict[str, Optional[float]]:
    """Recalculate derived metrics from `values`, leaving metrics in `fixed` (analyst-set) untouched."""
    da = _num((result.get("working") or {}).get("da_pct_of_revenue"))
    da = 4.0 if da is None else da
    formulas = _formulas(result, da, "revenue_growth_pct" in fixed)
    out = dict(values)
    for k in _DERIVED_ORDER:
        if k in fixed or k not in formulas:
            continue
        out[k] = formulas[k](out)
    return out


def _round(k: str, v: Optional[float]) -> Optional[float]:
    if v is None:
        return None
    return float(round(v)) if k in _INT_KEYS else round(float(v), 4)


def refine(result: Dict[str, Any], message: str, history: List[Dict[str, Any]]) -> Dict[str, Any]:
    metrics = result.get("metrics") or []
    if not metrics:
        raise ValueError("The result has no metrics to refine")
    cur = {m["key"]: _num(m.get("value")) for m in metrics}
    table = "\n".join(f"{m['key']} | {m['metric']} | {m.get('value')} | {m.get('source')}" for m in metrics)
    hist = "\n".join(f"{h.get('role', 'user')}: {str(h.get('content', ''))[:600]}" for h in history[-12:]) or "(none)"
    ctx = (result.get("analyst_context") or {}).get("text")
    if ctx:
        hist = f"[analyst context before the run] {ctx[:1500]}\n" + hist
    llm = _llm_json(REFINE_PROMPT.format(
        name=(result.get("company") or {}).get("name", "the company"), year=result.get("financial_year"),
        currency=result.get("currency"), table=table, history=hist, message=message[:2000]), "refine", 900)

    reasons: Dict[str, str] = {}
    direct: Dict[str, Optional[float]] = {}
    for ch in llm.get("changes") or []:
        k = ch.get("key")
        if k not in _KEYS:
            continue
        direct[k] = _num(ch.get("value"))
        reasons[k] = str(ch.get("reason") or "Changed on analyst request.")
    force = {k for k in (llm.get("recalculate") or []) if k in _KEYS}

    values = dict(cur)
    values.update(direct)
    values = _recompute(result, values, fixed=set(direct))

    new_result = copy.deepcopy(result)
    changes: List[Dict[str, Any]] = []
    by_key = {m["key"]: m for m in new_result["metrics"]}
    for k, _label in _METRIC_ORDER:
        if k not in by_key:
            continue
        old, new = _round(k, cur.get(k)), _round(k, values.get(k))
        is_direct = k in direct
        # Without any change, only report forced recalculations that actually moved
        if old is not None and new is not None and abs(old - new) < 1e-6 and not (is_direct and old != new):
            continue
        if old is None and new is None:
            continue
        m = by_key[k]
        m["value"] = new
        if is_direct:
            m["source"], m["confidence"] = "human", "High"
            m["basis"] = f"Analyst instruction: {reasons[k]}"
            why = reasons[k]
        else:
            m["basis"] = f"{m.get('basis') or ''} (recalculated after analyst change)".strip()
            why = "Recalculated from the changed inputs." if not (k in force) else "Recalculated on request."
        changes.append({"key": k, "metric": _LABELS[k], "previous": old, "new": new, "reason": why, "direct": is_direct})

    for row in new_result.get("old_vs_new") or []:
        if row.get("key") in values:
            row["new"] = _round(row["key"], values[row["key"]])
    xf = new_result.get("xano_fields")
    if isinstance(xf, dict):
        for k, field in _XANO_FIELD.items():
            if values.get(k) is not None:
                xf[field] = _round(k, values[k])
    note = llm.get("context_note")
    if note:
        new_result["data_entry_notes"] = f"{new_result.get('data_entry_notes') or ''} | Analyst: {note}".strip(" |")
    new_result["prompt_version"] = PROMPT_VERSION
    new_result["refine"] = {"reply": llm.get("reply") or ("No change needed." if not changes else "Updated."),
                            "changes": changes, "context_note": note, "message": message}
    return new_result


def run_refine_job(job_id: str, result: Dict[str, Any], message: str, history: List[Dict[str, Any]]) -> None:
    try:
        job_store.update_job(job_id, status="running", progress="Updating the affected metrics…")
        out = refine(result, message, history)
        job_store.update_job(job_id, status="completed", progress="Done", result=out)
    except Exception as exc:
        traceback.print_exc()
        job_store.update_job(job_id, status="failed", error=str(exc), progress="Failed")
