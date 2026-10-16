"""
calc.py — deterministic Financial Metrics engine (stages 1-8 + validation).

The LLM only proposes *inputs* (facts + judgment values, see prompts.py).
Every derived number here is plain arithmetic so the same inputs always give
the same outputs. Pinned parameters live in PARAMS — change them in one place.

Source labels per metric: "found" | "derived" | "db_anchor" | "human" (override).
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional, Tuple

_GRID_PATH = os.path.join(os.path.dirname(__file__), "stage8_grid.json")
with open(_GRID_PATH, "r", encoding="utf-8") as _fh:
    GRID: Dict[str, Any] = json.load(_fh)

# Pinned parameters ("new rules"). Defaults reflect the Pandektes/Arcesium work;
# edit here once the final rule text is confirmed.
PARAMS: Dict[str, Any] = {
    "fte_rev_band_k_default": (80.0, 100.0),   # run-rate revenue per FTE, thousands
    "recognition_factors": [(5.0, 0.75), (2.0, 0.85), (0.0, 0.95)],  # (min LTM growth multiple, factor)
    "default_churn_pct": 8.0,
    "sme_mix": {"smb_share_pct": 80.0, "smb_acv_eur_k": 8.0, "ent_acv_eur_k": 22.5},  # midpoints of 7-9k / 20-25k
    "upsell_tiered_pct": 15.0, "upsell_other_pct": 5.0,
    "cross_sell_pct_by_addons": [(3, 10.0), (1, 5.0), (0, 0.0)],
    "price_rising_pct": 3.0, "price_flat_pct": 2.0,
    "personnel_cost_per_head_eur_k": 80.0,     # fully loaded, before country factor
    "country_cost_factor": {"united states": 1.5, "usa": 1.5, "united kingdom": 1.1, "switzerland": 1.4,
                            "germany": 1.0, "denmark": 1.0, "sweden": 1.0, "norway": 1.1, "france": 0.95,
                            "netherlands": 1.0, "ireland": 1.1, "singapore": 1.1, "india": 0.4, "poland": 0.5,
                            "portugal": 0.6, "spain": 0.7, "italy": 0.8},
    "loss_making_max_employees": 500, "loss_making_max_age_years": 10,
    "other_cost_share": 0.30,                  # of total costs
    "da_pct_of_revenue": 4.0,
    "default_dilution_pct": 22.5,
    "dilution_range_pct": (25.0, 20.0),
    "round_proximity_months": 12,              # round counts as "in or near" the FY if within this window
    "rev_per_emp_flag_usd": (50_000, 600_000),
    "rev_per_emp_fail_usd": (30_000, 800_000),
    "ev_multiple_fail": (0.5, 30.0),
}

# Last-resort FX to USD when the live lookup is unavailable (approximate).
FALLBACK_USD_PER_UNIT = {
    "USD": 1.0, "EUR": 1.17, "GBP": 1.34, "CHF": 1.25, "DKK": 0.157, "SEK": 0.105,
    "NOK": 0.10, "CAD": 0.73, "AUD": 0.65, "JPY": 0.0067, "INR": 0.012, "SGD": 0.75,
    "HKD": 0.128, "NZD": 0.60, "ZAR": 0.055, "BRL": 0.18, "KRW": 0.00072, "RM": 0.22,
}


# ------------------------------------------------------------------ helpers
def _num(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(str(v).replace(",", "").strip().rstrip("xX%"))
    except (TypeError, ValueError):
        return None


def _r(v: Optional[float], nd: int = 2) -> Optional[float]:
    return None if v is None else round(v, nd)


def stage8_multiple(revenue_usd_m: float, growth_pct: float) -> Dict[str, Any]:
    rows = GRID["revenue_bands"]
    row = rows[-1]
    for cand in rows:
        if cand["min_m"] <= revenue_usd_m < cand["max_m"]:
            row = cand
            break
    bands = GRID["growth_bands"]
    idx = len(bands) - 1
    if growth_pct < 0:
        idx = 0
    elif growth_pct < 90:
        idx = 1 + int(growth_pct // 5)
    return {
        "multiple": row["multiples"][idx],
        "revenue_band": row["label"],
        "growth_band": bands[idx]["label"],
        "cap_for_row": row["multiples"][-1],
    }


def recognition_factor(ltm_multiple: float) -> float:
    for threshold, factor in PARAMS["recognition_factors"]:
        if ltm_multiple >= threshold:
            return factor
    return PARAMS["recognition_factors"][-1][1]


def _pick(*pairs: Tuple[Optional[float], str]) -> Tuple[Optional[float], Optional[str]]:
    """First non-None (value, source) pair."""
    for val, src in pairs:
        if val is not None:
            return val, src
    return None, None


# ------------------------------------------------------------------ engine
def compute(inputs: Dict[str, Any]) -> Dict[str, Any]:
    """
    inputs (all optional unless noted):
      currency (ISO, required), usd_per_unit (FX of reporting currency → USD),
      financial_year, fy_end_month,
      anchors:   {linkedin_employees, linkedin_growth_1y_pct}
      overrides: {employees, clients, revenue_m, ev_m, ...}   (source "human")
      facts:     {revenue_m, ltm_growth_multiple, employees, clients, ev_m,
                  latest_round: {amount_m, date, post_money_m}}  (source "found")
      judgment:  {smb_share_pct, smb_acv_k, ent_acv_k, fte_rev_band_k:[lo,hi],
                  subscription_pct, churn_pct, upsell_pct, cross_sell_pct,
                  price_increase_pct, new_client_growth_pct, loss_making(bool),
                  ebitda_margin_pct, personnel_cost_per_head_k, clients_estimate}
      db_event_round: {amount_m, date, post_money_m, ev_m}   (db_anchor)
    """
    cur = inputs["currency"]
    fx = inputs.get("usd_per_unit") or FALLBACK_USD_PER_UNIT.get(cur, 1.0)
    anchors = inputs.get("anchors") or {}
    ov = inputs.get("overrides") or {}
    facts = inputs.get("facts") or {}
    jd = inputs.get("judgment") or {}
    notes: List[str] = []
    src: Dict[str, str] = {}
    basis: Dict[str, str] = {}

    # ---- employees: override > company-disclosed > LinkedIn anchor
    li_emp = _num(anchors.get("linkedin_employees"))
    found_emp = _num(facts.get("employees"))
    if found_emp and li_emp and abs(found_emp - li_emp) / li_emp > 0.25:
        notes.append(f"Web headcount {found_emp:.0f} differs >25% from LinkedIn {li_emp:.0f}; LinkedIn anchor kept (likely stale/misdated web figure).")
        found_emp = None
    emp, emp_src = _pick(
        (_num(ov.get("employees")), "human"),
        (found_emp, "found"),
        (li_emp, "db_anchor"),
    )
    li_growth = _num(anchors.get("linkedin_growth_1y_pct"))
    clients, clients_src = _pick(
        (_num(ov.get("clients")), "human"),
        (_num(facts.get("clients")), "found"),
        (_num(jd.get("clients_estimate")), "derived"),
    )

    # ---- Stage 1: revenue
    methods: Dict[str, Any] = {}
    run_rate = None
    ltm_mult = _num(facts.get("ltm_growth_multiple"))
    revenue, rev_src = _pick((_num(ov.get("revenue_m")), "human"), (_num(facts.get("revenue_m")), "found"))
    if revenue is None:
        m1 = None
        smb, a_smb, a_ent = _num(jd.get("smb_share_pct")), _num(jd.get("smb_acv_k")), _num(jd.get("ent_acv_k"))
        if jd.get("client_profile") == "sme_mix":
            pin = PARAMS["sme_mix"]
            eur_to_cur = (inputs.get("usd_per_eur") or FALLBACK_USD_PER_UNIT["EUR"]) / fx
            smb, a_smb, a_ent = pin["smb_share_pct"], pin["smb_acv_eur_k"] * eur_to_cur, pin["ent_acv_eur_k"] * eur_to_cur
            notes.append("Segment ACV pinned: 80% SME at EUR 8k, 20% enterprise at EUR 22.5k (rule defaults).")
        if clients and None not in (smb, a_smb, a_ent):
            blended_k = (smb / 100.0) * a_smb + (1 - smb / 100.0) * a_ent
            m1 = clients * blended_k / 1000.0
            methods["segment_acv"] = {"run_rate_m": _r(m1), "blended_acv_k": _r(blended_k)}
        m2 = None
        band = jd.get("fte_rev_band_k") or list(PARAMS["fte_rev_band_k_default"])
        if emp:
            lo, hi = float(band[0]), float(band[1])
            m2 = emp * (lo + hi) / 2.0 / 1000.0
            methods["fte"] = {"run_rate_m": _r(m2), "low_m": _r(emp * lo / 1000), "high_m": _r(emp * hi / 1000), "band_k": [lo, hi]}
        if m1 is not None and m2 is not None:
            bracket = methods["fte"]["low_m"] <= m1 <= methods["fte"]["high_m"]
            methods["fte"]["brackets_segment_acv"] = bracket
            ratio = max(m1, m2) / max(min(m1, m2), 1e-9)
            if bracket:
                run_rate = m1
            elif ratio > 2.5:
                run_rate = m2
                methods["segment_acv"]["discarded"] = True
                notes.append(f"Segment-ACV run-rate {m1:.1f}m differs {ratio:.1f}x from FTE method {m2:.1f}m; ACV method discarded, run-rate from FTE method.")
            else:
                run_rate = (m1 + m2) / 2.0
                notes.append("FTE cross-check does not bracket segment-ACV run-rate; run-rate = mean of both methods.")
        else:
            run_rate = m1 if m1 is not None else m2
        if run_rate is None:
            raise ValueError("Cannot estimate revenue: no disclosed revenue, no clients+ACV, and no employee count.")
        if ltm_mult is None and li_growth is not None:
            ltm_mult = 1.0 + li_growth / 100.0
            notes.append("LTM growth multiple not disclosed; approximated from LinkedIn 1y headcount growth.")
        factor = recognition_factor(ltm_mult if ltm_mult is not None else 1.0)
        revenue = run_rate * factor
        rev_src = "derived"
        methods["recognised"] = {"run_rate_m": _r(run_rate), "factor": factor, "ltm_growth_multiple": _r(ltm_mult)}
        basis["revenue_m"] = f"run-rate {run_rate:.2f} × recognition factor {factor}"
    else:
        basis["revenue_m"] = "disclosed" if rev_src == "found" else "reviewer override"

    # ---- Stage 2: subscription
    sub_pct = _num(jd.get("subscription_pct"))
    if sub_pct is None:
        sub_pct = 90.0
        notes.append("subscription_pct missing from model output; defaulted to 90.")
    sub_rev = revenue * sub_pct / 100.0

    # ---- Stages 3-4: GRR / NRR
    churn = _num(ov.get("churn_pct"))
    churn_src = "human" if churn is not None else "derived"
    if churn is None:
        churn = _num(jd.get("churn_pct"))
    if churn is None:
        churn = PARAMS["default_churn_pct"]
    grr = 100.0 - churn
    upsell = _num(jd.get("upsell_pct")) or 0.0
    cross = _num(jd.get("cross_sell_pct")) or 0.0
    price = _num(jd.get("price_increase_pct")) or 0.0
    if jd.get("client_profile") == "sme_mix":
        upsell = PARAMS["upsell_tiered_pct"] if jd.get("seat_or_tier_pricing") else PARAMS["upsell_other_pct"]
        n_add = int(_num(jd.get("addon_or_geo_count")) or 0)
        cross = next(v for th, v in PARAMS["cross_sell_pct_by_addons"] if n_add >= th)
        price = PARAMS["price_rising_pct"] if jd.get("incumbent_prices_rising") else PARAMS["price_flat_pct"]
        if _num(ov.get("churn_pct")) is None:
            churn = PARAMS["default_churn_pct"]
    expansion = upsell + cross + price
    nrr = grr + expansion

    # ---- Stage 5: growth identity
    disclosed_growth_pct = (ltm_mult - 1.0) * 100.0 if (ltm_mult is not None and facts.get("ltm_growth_multiple") is not None) else None
    if disclosed_growth_pct is not None:
        growth = disclosed_growth_pct
        new_client = growth - (nrr - 100.0)
        growth_src, new_src = "found", "derived"
    else:
        if li_growth is not None:
            growth = li_growth          # no disclosed growth: headcount growth is the deterministic proxy
            new_client = growth - (nrr - 100.0)
            notes.append(f"Revenue growth not disclosed; LinkedIn 1y headcount growth {li_growth:.0f}% used as proxy, new-client growth is the balancing figure.")
        else:
            new_client = _num(jd.get("new_client_growth_pct")) or 0.0
            growth = (nrr - 100.0) + new_client
        growth_src, new_src = "derived", "derived"

    # ---- Stage 6: EBITDA / EBIT
    ebitda_margin = _num(ov.get("ebitda_margin_pct"))
    ebitda_src = "human" if ebitda_margin is not None else "derived"
    cost_build = None
    if ebitda_margin is None:
        age = (inputs.get("financial_year") or 0) - int(_num(anchors.get("year_founded")) or 0)
        venture = "venture" in str(anchors.get("ownership_type") or "").lower()
        loss_making = bool(emp and emp <= PARAMS["loss_making_max_employees"] and venture
                           and 0 < age <= PARAMS["loss_making_max_age_years"])
        if loss_making and emp:
            hc_prior = emp / (1.0 + (li_growth or 0.0) / 100.0)
            avg_hc = (emp + hc_prior) / 2.0
            eur_to_cur = (inputs.get("usd_per_eur") or FALLBACK_USD_PER_UNIT["EUR"]) / fx
            factor = PARAMS["country_cost_factor"].get(str(anchors.get("country") or "").strip().lower(), 1.0)
            per_head_k = PARAMS["personnel_cost_per_head_eur_k"] * factor * eur_to_cur
            personnel = avg_hc * per_head_k / 1000.0
            total_cost = personnel / (1.0 - PARAMS["other_cost_share"])
            cost_build = {"avg_headcount": _r(avg_hc, 1), "personnel_cost_m": _r(personnel), "total_cost_m": _r(total_cost),
                          "per_head_k": _r(per_head_k), "country_factor": factor, "other_cost_share": PARAMS["other_cost_share"]}
            basis["ebitda_margin"] = "loss-making cost build: avg headcount × EUR 80k × country factor, other = 30% of costs"
            ebitda_margin = (revenue - total_cost) / revenue * 100.0
        else:
            ebitda_margin = _num(jd.get("ebitda_margin_pct"))
            if ebitda_margin is None:
                ebitda_margin = 20.0
                notes.append("ebitda_margin_pct missing from model output; defaulted to 20.")
            basis["ebitda_margin"] = "model estimate (profitable-company benchmark)"
    ebitda = revenue * ebitda_margin / 100.0
    da_pct = PARAMS["da_pct_of_revenue"]
    ebit = ebitda - revenue * da_pct / 100.0
    ro40 = growth + ebitda_margin

    # ---- Stage 8: EV
    rev_usd = revenue * fx
    grid = stage8_multiple(rev_usd, growth)
    ev: Optional[float] = None
    ev_case = None
    ev_detail: Dict[str, Any] = {"stage8_grid": grid}
    ev_ov, db_round = _num(ov.get("ev_m")), inputs.get("db_event_round") or {}
    known_ev = None
    known_src = None
    if ev_ov is not None:
        known_ev, known_src = ev_ov, "human"
    elif _num(db_round.get("ev_m")) is not None and not db_round.get("is_investment"):
        known_ev, known_src = _num(db_round["ev_m"]), "db_anchor"
    elif _num(facts.get("ev_m")) is not None:
        known_ev, known_src = _num(facts["ev_m"]), "found"
    rnd = None
    web_round = facts.get("latest_round")
    web_has_post = bool(web_round and _num(web_round.get("post_money_m")) is not None)
    order = ((web_round, "found"), (db_round, "db_anchor")) if web_has_post else ((db_round, "db_anchor"), (web_round, "found"))
    for cand, s in order:
        if cand and _num(cand.get("amount_m")) is not None and cand.get("_near_fy"):
            rnd = dict(cand, _source=s)
            break
    if web_round and db_round and _num(web_round.get("amount_m")) and _num(db_round.get("amount_m")):
        a, b = _num(web_round["amount_m"]), _num(db_round["amount_m"])
        if abs(a - b) / b > 0.2:
            notes.append(f"Web round amount {a:.1f}m differs from DB round {b:.1f}m; DB anchor used.")
    if known_ev is not None:
        ev, ev_case, ev_src = known_ev, "B_known_ev", known_src
        ev_detail["note"] = "EV taken as found; multiple back-solved."
    elif rnd is not None:
        amount = _num(rnd["amount_m"])
        post = _num(rnd.get("post_money_m"))
        if post is not None:
            ev, ev_src = post, rnd["_source"]
            ev_detail["note"] = "Disclosed post-money used as EV."
        else:
            dil = PARAMS["default_dilution_pct"]
            ev = amount / (dil / 100.0)
            ev_src = "derived"
            lo_d, hi_d = PARAMS["dilution_range_pct"]
            ev_detail.update({
                "dilution_pct": dil,
                "range_m": [_r(amount / (lo_d / 100.0)), _r(amount / (hi_d / 100.0))],
                "range_dilution_pct": [lo_d, hi_d],
                "cash_adjusted_ev_m": _r(ev - amount),
                "round_amount_m": amount,
            })
        ev_case = "A_priced_round"
    else:
        ev = revenue * grid["multiple"]
        ev_case, ev_src = "C_stage8_grid", "derived"
    multiple = ev / revenue if revenue else None
    if ev_case == "C_stage8_grid":
        multiple = grid["multiple"]
    ev_detail["case"] = ev_case
    ev_detail["stage8_cross_check"] = {"grid_multiple": grid["multiple"], "grid_ev_m": _r(revenue * grid["multiple"]),
                                        "used_ev_m": _r(ev), "implied_multiple": _r(multiple)}
    if db_round.get("ev_m") is not None and db_round.get("is_investment"):
        ev_detail["db_recorded_round_ev_m_ignored"] = db_round["ev_m"]

    # ---- per-client / per-employee
    rev_per_client = revenue * 1e6 / clients if clients else None
    rev_per_emp = revenue * 1e6 / emp if emp else None

    metrics = {
        "revenue_m": revenue, "subscription_pct": sub_pct, "subscription_revenue_m": sub_rev,
        "churn_pct": churn, "grr_pct": grr, "upsell_pct": upsell, "cross_sell_pct": cross,
        "price_increase_pct": price, "revenue_expansion_pct": expansion, "nrr_pct": nrr,
        "new_client_growth_pct": new_client, "revenue_growth_pct": growth,
        "ebitda_margin_pct": ebitda_margin, "ebitda_m": ebitda, "ebit_m": ebit,
        "rule_of_40": ro40, "revenue_multiple": multiple, "ev_m": ev,
        "clients": clients, "revenue_per_client": rev_per_client,
        "employees": emp, "revenue_per_employee": rev_per_emp,
    }
    sources = {
        "revenue_m": rev_src, "subscription_pct": "derived", "subscription_revenue_m": "derived",
        "churn_pct": churn_src, "grr_pct": "derived", "upsell_pct": "derived", "cross_sell_pct": "derived",
        "price_increase_pct": "derived", "revenue_expansion_pct": "derived", "nrr_pct": "derived",
        "new_client_growth_pct": new_src, "revenue_growth_pct": growth_src,
        "ebitda_margin_pct": ebitda_src, "ebitda_m": "derived", "ebit_m": "derived",
        "rule_of_40": "derived", "revenue_multiple": "derived", "ev_m": ev_src,
        "clients": clients_src or "n/a", "revenue_per_client": "derived",
        "employees": emp_src or "n/a", "revenue_per_employee": "derived",
    }
    basis.update({
        "subscription_revenue_m": "revenue × subscription %", "grr_pct": "100 − churn",
        "revenue_expansion_pct": "upsell + cross-sell + price increase", "nrr_pct": "GRR + expansion",
        "new_client_growth_pct": "growth − (NRR − 100)" if disclosed_growth_pct is not None else "model estimate",
        "revenue_growth_pct": "disclosed LTM multiple − 1" if disclosed_growth_pct is not None else "(NRR − 100) + new-client growth",
        "ebitda_m": "revenue × EBITDA margin", "ebit_m": f"EBITDA − {da_pct}% D&A of revenue",
        "rule_of_40": "revenue growth + EBITDA margin", "revenue_multiple": "EV ÷ revenue" if ev_case != "C_stage8_grid" else "Stage 8 grid",
        "ev_m": {"A_priced_round": "round ÷ dilution (or disclosed post-money)", "B_known_ev": "known EV",
                 "C_stage8_grid": "revenue × Stage 8 multiple"}[ev_case],
        "revenue_per_client": "revenue ÷ clients", "revenue_per_employee": "revenue ÷ employees",
    })

    validation = _validate(metrics, ev_case, grid, fx, methods, bool(inputs.get("known_total_funding_m")), inputs.get("known_total_funding_m"))
    return {
        "metrics": metrics, "sources": sources, "basis": basis, "validation": validation,
        "revenue_methods": methods, "cost_build": cost_build, "ev_detail": ev_detail,
        "da_pct": da_pct, "usd_per_unit": fx, "notes": notes,
    }


# -------------------------------------------------------------- validation
def _chk(name: str, ok: Optional[bool], detail: str, justified: bool = False) -> Dict[str, str]:
    result = "N-A" if ok is None else ("PASS" if ok else "FAIL")
    if ok is False and justified:
        result = "PASS (justified)"
    return {"check": name, "result": result, "detail": detail}


def _validate(m: Dict[str, Any], ev_case: str, grid: Dict[str, Any], fx: float, methods: Dict[str, Any],
              _has_funding: bool, total_funding_m: Optional[float]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    tol = 0.011
    rpe_usd = (m["revenue_per_employee"] or 0) * fx if m["revenue_per_employee"] else None
    if rpe_usd is None:
        out.append(_chk("Rev/employee", None, "no employee count"))
    else:
        lo_f, hi_f = PARAMS["rev_per_emp_fail_usd"]
        lo_w, hi_w = PARAMS["rev_per_emp_flag_usd"]
        hard = not (lo_f <= rpe_usd <= hi_f)
        flag = not (lo_w <= rpe_usd <= hi_w)
        res = _chk("Rev/employee", not hard, f"${rpe_usd/1000:.1f}k per employee" + (" (outside $50-600k flag band)" if flag and not hard else ""))
        out.append(res)
    out.append(_chk("Subscription bound", m["subscription_revenue_m"] <= m["revenue_m"] + tol and abs(m["revenue_m"] * m["subscription_pct"] / 100 - m["subscription_revenue_m"]) < tol,
                    f"{m['revenue_m']:.2f} × {m['subscription_pct']:.0f}% = {m['subscription_revenue_m']:.2f}"))
    out.append(_chk("GRR identity", abs(100 - m["churn_pct"] - m["grr_pct"]) < tol, f"100 − {m['churn_pct']:.1f} = {m['grr_pct']:.1f}"))
    out.append(_chk("NRR identity", abs(m["grr_pct"] + m["upsell_pct"] + m["cross_sell_pct"] + m["price_increase_pct"] - m["nrr_pct"]) < tol,
                    f"{m['grr_pct']:.1f} + {m['upsell_pct']:.1f} + {m['cross_sell_pct']:.1f} + {m['price_increase_pct']:.1f} = {m['nrr_pct']:.1f}"))
    out.append(_chk("Growth identity", abs((m["nrr_pct"] - 100) + m["new_client_growth_pct"] - m["revenue_growth_pct"]) < tol,
                    f"({m['nrr_pct']:.1f} − 100) + {m['new_client_growth_pct']:.1f} = {m['revenue_growth_pct']:.1f}"))
    out.append(_chk("Rule of 40 identity", abs(m["revenue_growth_pct"] + m["ebitda_margin_pct"] - m["rule_of_40"]) < tol,
                    f"{m['revenue_growth_pct']:.1f} + {m['ebitda_margin_pct']:.1f} = {m['rule_of_40']:.1f}"))
    out.append(_chk("EBITDA arithmetic", abs(m["revenue_m"] * m["ebitda_margin_pct"] / 100 - m["ebitda_m"]) < tol,
                    f"{m['revenue_m']:.2f} × {m['ebitda_margin_pct']:.1f}% = {m['ebitda_m']:.2f}"))
    out.append(_chk("EBIT ≤ EBITDA", m["ebit_m"] <= m["ebitda_m"] + 1e-9, f"{m['ebit_m']:.2f} ≤ {m['ebitda_m']:.2f}"))
    if ev_case in ("A_priced_round", "B_known_ev"):
        mult, cap = m["revenue_multiple"], grid["cap_for_row"]
        lo, hi = PARAMS["ev_multiple_fail"]
        within_grid = mult <= cap
        if not (lo <= mult <= hi):
            out.append(_chk("Implied multiple", False, f"{mult:.1f}x outside plausible {lo}-{hi}x"))
        elif within_grid:
            out.append(_chk("Implied multiple", True, f"{mult:.1f}x ≤ Stage 8 cap {cap}x for band {grid['revenue_band']}"))
        else:
            out.append(_chk("Implied multiple", False, f"{mult:.1f}x vs Stage 8 cap {cap}x (band {grid['revenue_band']}); priced-round multiples above the table are kept with justification", justified=True))
    else:
        out.append(_chk("Implied multiple", True, f"Stage 8 grid {m['revenue_multiple']}x (band {grid['revenue_band']}, growth {grid['growth_band']})"))
    if total_funding_m:
        out.append(_chk("Funding sanity", m["revenue_m"] <= total_funding_m * 3, f"revenue {m['revenue_m']:.1f} vs total funding {total_funding_m:.1f}"))
    else:
        out.append(_chk("Funding sanity", None, "total funding not available"))
    out.append(_chk("Rev/client", None if not m["clients"] else True,
                    f"{m['revenue_per_client']:,.0f} per client" if m["clients"] else "no client count"))
    if "fte" in methods and "brackets_segment_acv" in methods["fte"]:
        out.append(_chk("FTE cross-check", methods["fte"]["brackets_segment_acv"],
                        "FTE band brackets segment-ACV run-rate" if methods["fte"]["brackets_segment_acv"]
                        else "FTE band does NOT bracket segment-ACV run-rate; run-rate taken as mean of both methods"))
    return out
