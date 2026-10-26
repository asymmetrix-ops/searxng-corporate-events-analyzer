"""
Company Classification Generator service.

Produces a draft classification (Product Type, Data Collection Method,
Revenue Model) for a Data & Analytics company, following the Asymmetrix
mapping rules (R1-R10 / P1-P5 / D1-D10). Output is a draft Change Request
for human review only — this module never writes to Xano.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from llm_profiles import MODEL_COMPANY_CLASSIFY, MODEL_COMPANY_CLASSIFY_FALLBACK
from searxng_analyzer import openrouter_chat
from serper_client import get_serper_api_key, serper_search_sync

from .taxonomy import (
    CONFIDENCE_LEVELS,
    DATA_COLLECTION_METHODS,
    PRODUCT_TYPES,
    REVENUE_MODELS,
)
from .xano import get_company_details, search_companies

SERPER_KEY = get_serper_api_key()

_SKIP_DOMAINS = (
    "linkedin.com", "facebook.com", "twitter.com", "x.com", "instagram.com",
    "youtube.com", "glassdoor.com", "indeed.com", "yelp.com", "yellowpages.com",
)


# ── Company resolution ───────────────────────────────────────────────────────

def resolve_company(company_id: Optional[int], company_name: Optional[str]) -> Dict[str, Any]:
    """Returns {"status": "resolved", "id": int} or
    {"status": "ambiguous", "candidates": [...]} or
    {"status": "not_found"}."""
    if company_id:
        return {"status": "resolved", "id": int(company_id)}

    name = (company_name or "").strip()
    if not name:
        return {"status": "not_found"}

    rows = search_companies(name, per_page=10)
    if not rows:
        return {"status": "not_found"}

    exact = [r for r in rows if (r.get("name") or "").strip().lower() == name.lower()]
    if len(exact) == 1:
        return {"status": "resolved", "id": int(exact[0]["id"])}
    if len(rows) == 1:
        return {"status": "resolved", "id": int(rows[0]["id"])}

    return {
        "status": "ambiguous",
        "candidates": [
            {
                "id": r.get("id"),
                "name": r.get("name", ""),
                "linkedin_employee": r.get("linkedin_employee"),
            }
            for r in rows
        ],
    }


# ── Research (Phase 2) ───────────────────────────────────────────────────────

def _domain_of(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url if "://" in url else f"https://{url}")
    return parsed.netloc.lower().replace("www.", "")


def _should_skip(url: str) -> bool:
    domain = _domain_of(url)
    return not domain or any(skip in domain for skip in _SKIP_DOMAINS)


def _build_queries(company_name: str, domain: str, is_public: bool) -> List[str]:
    site_clause = f" site:{domain}" if domain else ""
    if is_public:
        return [
            f'"{company_name}" 10-K OR "annual report" segment revenue',
            f'"{company_name}" investor presentation revenue by segment product',
            f'"{company_name}" business description products services',
            f'"{company_name}"{site_clause} pricing OR subscription OR license',
            f'"{company_name}" how does it charge customers pricing model',
            f'"{company_name}" data sourced OR data collection methodology',
        ]
    return [
        f'"{company_name}"{site_clause} pricing OR plans OR subscription',
        f'"{company_name}" products services overview',
        f'"{company_name}" press release revenue model funding',
        f'"{company_name}" data sourced OR methodology OR data collection',
        f'"{company_name}" how does it charge customers pricing model',
    ]


def _run_query(query: str) -> List[Dict[str, Any]]:
    if not SERPER_KEY:
        return []
    try:
        return serper_search_sync(query, SERPER_KEY, num_results=6).get("organic_results", []) or []
    except Exception as e:  # noqa: BLE001
        print(f"[CompanyClassify] Serper error for '{query}': {e}")
        return []


def gather_research_context(company_name: str, website: str, is_public: bool) -> str:
    if not SERPER_KEY:
        return "No search results available (SERPER_API_KEY not set)."

    domain = _domain_of(website)
    queries = _build_queries(company_name, domain, is_public)

    sections: List[str] = []
    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = {executor.submit(_run_query, q): q for q in queries}
        for future in as_completed(futures):
            for r in future.result():
                link = (r.get("link") or "").strip()
                if not link or _should_skip(link):
                    continue
                title = r.get("title", "")
                snippet = r.get("snippet", "")
                if title or snippet:
                    sections.append(f"[{title}]\nURL: {link}\n{snippet}")

    if not sections:
        return "No usable search results returned."
    # de-dupe while preserving order
    seen = set()
    deduped = []
    for s in sections:
        key = s.split("\n")[1] if "\n" in s else s
        if key in seen:
            continue
        seen.add(key)
        deduped.append(s)
    return "\n---\n".join(deduped[:24])


# ── Classification framework (Phase 3 ruleset) ───────────────────────────────

_FRAMEWORK = f"""
You are a research analyst producing draft classification tags for a Data & Analytics
(D&A) company across three fields. You do NOT produce financial metrics.

TAXONOMY (must match exactly — no other values, no spelling/punctuation changes)
Product Type (one or more; shares should sum to ~100%): {", ".join(PRODUCT_TYPES)}
Data Collection Method (only if Product Type includes "Data"; one or more): {", ".join(DATA_COLLECTION_METHODS)}
Revenue Model (one or more; at most one is_main = true): {", ".join(REVENUE_MODELS)}

SOURCING PRINCIPLE
Prioritize public disclosure (10-K/annual report segment revenue, IR breakdowns,
explicit public statements about pricing/data sourcing) over inference from
generic service descriptions. Only infer from descriptions when no disclosure
exists, and mark confidence accordingly (medium if inferred from a primary
source, low if from an aggregator or pure inference).

MAPPING RULES — cite the rule id in each rationale when a rule decided the value
Revenue Model:
R1 Per-unit/per-hour/per-task/volume-priced work -> Consumption-Based / Usage-Based
R2 AUM- or asset-linked fees -> Consumption-Based / Usage-Based
R3 API calls, credits, seats, data volume pricing -> Consumption-Based / Usage-Based
R4 One-off fee per discrete deal/issuance/rating/report/ticket -> Transaction Fees
R5 Fixed recurring fee under annual/multi-year contract -> Subscription
R6 Tiered free + paid-upgrade pricing -> Freemium
R7 Ad-supported access -> Advertising; paid brand placement/underwriting -> Sponsorship
R8 IP/content/technology licensed for others' use/resale -> Licensing
R9 Billed by hours/project delivered to client spec -> Consulting
R10 Pricing mechanism not disclosed -> pick closest of R1-R9, confidence=low, note "pricing not disclosed"
Main/Predominance (high bar — only with full certainty): mark exactly one Revenue
Model is_main=true only if the company explicitly discloses its primary/dominant
model, OR disclosed metrics make it unambiguous, OR effectively all revenue runs
through one model with no materially significant secondary line. Never mark Main
by default, elimination, or "seems most likely". Genuine ambiguity/co-dominance
means no Main at all.

Product Type:
P1 Map each reported segment/product line to a type; sum segment revenues for shares.
P2 Revenue mainly from human services to client spec (annotation, custom research,
   consulting, expert/executive networks, training delivery) -> classify under the
   closest matching named category (Consulting/Training/Expert Networks/Executive
   Networks) rather than forcing into Data — flag TAXONOMY_GAP only if truly no
   category fits.
P3 Pure software/workflow tool test: only select "Software" when the software
   itself is the thing sold (standalone licensed/SaaS product, separate fee line).
   A portal/dashboard/viewer/tracker wrapping a Data/Research subscription is NOT
   Software. Default to NOT selecting Software when evidence is absent.
P4 No segment split available (typical for private companies) -> estimate shares,
   note as estimate, confidence=low.
P5 "Other" vs "News / Other Media": use "News / Other Media" only when the line's
   core identity is producing/publishing/distributing media/content itself. Use
   "Other" as the catch-all for revenue matching no named category. When unclear,
   "Other" is the safer default.
P6 Every company here is in the D&A database, so "Data" MUST be included in Product
   Type for every company, even if only a small share (e.g. 5-15%), with a
   rationale for what data/analytics/insight product they sell. Never return 100%
   Software (or any set with no "Data"). If the evidence points to no data
   product at all, still include "Data" at a small share with confidence=low and
   add a flag starting "NO_DATA_PRODUCT:" explaining why, so an analyst can review.
Include only values genuinely material to the business (no fixed count; most
companies land at 1-3 lines). Leave out anything you'd only be ~5% confident
belongs.

Data Collection Method:
D1 Human annotation/labelling, field audits, store visits, crowd workforce -> Manual
   (reserve for genuine hands-on human collection)
D2 Source data supplied/generated by the client while using the product ->
   Customer Data, only if explicitly stated; otherwise do not include it
D3 Automatically generated by software/systems/apps (usage logs, product
   analytics, automated performance streams) -> Telemetry, not Manual, even if a
   human eventually reviews it
D4 Government/regulatory filings or registries (incl. bought through a vendor) ->
   Public Filings / Government Data
D5 Data bought/licensed from third parties not covered by D4 -> Purchased Data
D6 Automated collection from public websites -> Web Scraping
D7 Contributed in exchange for aggregated access -> Give-to-Get / Contributory or
   Data Co-op as applicable
D8 Physical sensors/IoT/satellite imagery -> Sensor / IoT Data or Satellite Data
D9 Solicited questionnaires/panels -> Surveys
D10 By-product of transactions the company facilitates/observes -> Transaction-Generated
Include only the most defensible, dominant methods (1-3 typical). No
Main/predominance badge on this field — never mark one as predominant.
""".strip()

_PROMPT_TEMPLATE = """
{framework}

---

TASK
Classify the following company according to the framework above.

Company name: {company_name}
Ownership: {ownership}
Existing DB values (mode = {mode}):
  Product Type: {existing_product_type}
  Revenue Model: {existing_revenue_model}
  Data Collection Method: {existing_data_collection_method}

Research context:
{context}

---

Return ONLY valid JSON (no markdown, no extra text) with this exact shape:
{{
  "product_type": [
    {{"value": "<taxonomy value>", "revenue_share_pc": <number 0-100>, "confidence": "high|medium|low", "rationale": "<<=15 words, cite rule id>", "source_url": "<url or empty>"}}
  ],
  "revenue_model": [
    {{"value": "<taxonomy value>", "is_main": <true|false>, "confidence": "high|medium|low", "rationale": "<<=15 words, cite rule id>", "source_url": "<url or empty>"}}
  ],
  "data_collection_method": [
    {{"value": "<taxonomy value>", "confidence": "high|medium|low", "rationale": "<<=15 words, cite rule id>", "source_url": "<url or empty>"}}
  ],
  "flags": ["<CONGLOMERATE|TAXONOMY_GAP|SEGMENT_DATA_ISSUE|NO_DATA_PRODUCT: ...>"],
  "evidence": [{{"field": "Product_Type|Revenue_Model|Data_Collection_Method", "url": "<url>", "figure": "<<=25 words>", "date": "<period>"}}],
  "notes": "<<=2 sentences: key assumption + rule ids that decided borderline values>"
}}

Rules:
- Use ONLY taxonomy values, exact spelling. Do not invent values.
- "data_collection_method" must be empty [] unless "product_type" includes "Data".
- Do not invent facts, sources, or URLs not present in the research context.
- If REVIEW mode, keep existing DB values unless there is clear evidence against them.
"""


def _call_llm(prompt: str, company_name: str) -> dict:
    raw = openrouter_chat(
        MODEL_COMPANY_CLASSIFY,
        prompt,
        f"CompanyClassify:{company_name[:40]}",
        timeout=90,
    )
    if not raw or len(raw.strip()) < 10:
        raw = openrouter_chat(
            MODEL_COMPANY_CLASSIFY_FALLBACK,
            prompt,
            f"CompanyClassify-fallback:{company_name[:40]}",
            timeout=90,
        ) or ""

    cleaned = raw.strip()
    cleaned = re.sub(r"^```[a-z]*\n?", "", cleaned)
    cleaned = re.sub(r"\n?```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except (json.JSONDecodeError, TypeError):
        return {}


# ── Validation + normalization (Phase 4) ────────────────────────────────────

def _clip_confidence(value: Any) -> str:
    v = str(value or "low").strip().lower()
    return v if v in CONFIDENCE_LEVELS else "low"


def _normalize_product_type(raw_items: list) -> tuple[list, list]:
    flags: List[str] = []
    kept = []
    for item in raw_items or []:
        if not isinstance(item, dict):
            continue
        value = str(item.get("value", "")).strip()
        if value not in PRODUCT_TYPES:
            if value:
                flags.append(f"TAXONOMY_GAP: unrecognized Product Type '{value}' dropped")
            continue
        confidence = _clip_confidence(item.get("confidence"))
        source_url = str(item.get("source_url") or "").strip()
        # "Data" is exempt from the low-confidence/no-source drop: every D&A
        # company must carry it (rule P6), flagged for review instead.
        if confidence == "low" and not source_url and value != "Data":
            flags.append(f"NOT_INCLUDED: Product_Type={value} (low confidence, no source)")
            continue
        kept.append(
            {
                "value": value,
                "revenue_share_pc": item.get("revenue_share_pc"),
                "confidence": confidence,
                "rationale": str(item.get("rationale") or "")[:200],
                "source_url": source_url,
            }
        )

    total_share = sum(
        (i["revenue_share_pc"] or 0) for i in kept if isinstance(i.get("revenue_share_pc"), (int, float))
    )
    if kept and not (85 <= total_share <= 115):
        flags.append(f"SEGMENT_DATA_ISSUE: Product Type shares sum to {total_share}%, not ~100%")

    return kept, flags


def _normalize_revenue_model(raw_items: list) -> tuple[list, list]:
    flags: List[str] = []
    kept = []
    main_seen = False
    for item in raw_items or []:
        if not isinstance(item, dict):
            continue
        value = str(item.get("value", "")).strip()
        if value not in REVENUE_MODELS:
            if value:
                flags.append(f"TAXONOMY_GAP: unrecognized Revenue Model '{value}' dropped")
            continue
        confidence = _clip_confidence(item.get("confidence"))
        source_url = str(item.get("source_url") or "").strip()
        if confidence == "low" and not source_url:
            flags.append(f"NOT_INCLUDED: Revenue_Model={value} (low confidence, no source)")
            continue
        is_main = bool(item.get("is_main")) and not main_seen
        if bool(item.get("is_main")) and main_seen:
            is_main = False  # V2: at most one Main
        if is_main:
            main_seen = True
        kept.append(
            {
                "value": value,
                "is_main": is_main,
                "confidence": confidence,
                "rationale": str(item.get("rationale") or "")[:200],
                "source_url": source_url,
            }
        )
    return kept, flags


def _normalize_data_collection_method(raw_items: list, has_data_product_type: bool) -> tuple[list, list]:
    flags: List[str] = []
    if not has_data_product_type:
        if raw_items:
            flags.append("NOT_INCLUDED: Data_Collection_Method cleared (Product Type has no 'Data')")
        return [], flags

    kept = []
    for item in raw_items or []:
        if not isinstance(item, dict):
            continue
        value = str(item.get("value", "")).strip()
        if value not in DATA_COLLECTION_METHODS:
            if value:
                flags.append(f"TAXONOMY_GAP: unrecognized Data Collection Method '{value}' dropped")
            continue
        confidence = _clip_confidence(item.get("confidence"))
        source_url = str(item.get("source_url") or "").strip()
        if confidence == "low" and not source_url:
            flags.append(f"NOT_INCLUDED: Data_Collection_Method={value} (low confidence, no source)")
            continue
        kept.append(
            {
                "value": value,
                "confidence": confidence,
                "rationale": str(item.get("rationale") or "")[:200],
                "source_url": source_url,
            }
        )
    return kept, flags


def _diff_field(field_label: str, old_values: list, new_values: list) -> List[dict]:
    old_set = {str(v.get("value") if isinstance(v, dict) else v) for v in (old_values or [])}
    new_set = {v["value"] for v in new_values}
    rows = []
    for v in sorted(new_set - old_set):
        rows.append({"field": field_label, "change": "+", "value": v})
    for v in sorted(old_set - new_set):
        rows.append({"field": field_label, "change": "-", "value": v})
    for v in sorted(new_set & old_set):
        rows.append({"field": field_label, "change": "=", "value": v})
    return rows


# ── Orchestration ────────────────────────────────────────────────────────────

def classify_company(company_id: int) -> Dict[str, Any]:
    db_row = get_company_details(company_id)
    if db_row is None:
        return {"error": f"Company id {company_id} not found in Xano."}

    company_name = db_row.get("name", "")
    website = db_row.get("url") or ""
    ownership = db_row.get("ownership_type") or "Unknown"
    is_public = ownership.strip().lower() == "public"

    old_product_type = db_row.get("product_type")
    old_revenue_model = db_row.get("revenue_model")
    old_data_collection_method = db_row.get("data_collection_method")

    missing_keys = [
        name
        for name, val in (
            ("product_type", old_product_type),
            ("revenue_model", old_revenue_model),
            ("data_collection_method", old_data_collection_method),
        )
        if val is None
    ]

    any_existing = bool(old_product_type) or bool(old_revenue_model) or bool(old_data_collection_method)
    mode = "REVIEW" if (any_existing or missing_keys) else "NEW"

    context = gather_research_context(company_name, website, is_public)

    prompt = _PROMPT_TEMPLATE.format(
        framework=_FRAMEWORK,
        company_name=company_name,
        ownership=ownership,
        mode=mode,
        existing_product_type=json.dumps(old_product_type or []),
        existing_revenue_model=json.dumps(old_revenue_model or []),
        existing_data_collection_method=json.dumps(old_data_collection_method or []),
        context=context,
    )

    llm_result = _call_llm(prompt, company_name)

    product_type, pt_flags = _normalize_product_type(llm_result.get("product_type", []))
    revenue_model, rm_flags = _normalize_revenue_model(llm_result.get("revenue_model", []))
    has_data = any(p["value"] == "Data" for p in product_type)
    data_collection_method, dcm_flags = _normalize_data_collection_method(
        llm_result.get("data_collection_method", []), has_data
    )

    flags: List[str] = list(llm_result.get("flags") or [])
    flags = [str(f) for f in flags if str(f).strip()]
    flags.extend(pt_flags)
    flags.extend(rm_flags)
    flags.extend(dcm_flags)
    # Highest priority: surfaced first so the [:3] cap below never drops it.
    data_row = next((p for p in product_type if p["value"] == "Data"), None)
    if not has_data:
        flags.insert(0, "NO_DATA_PRODUCT: no 'Data' product type returned — D&A company, manual check required")
    elif data_row and data_row["confidence"] == "low" and not data_row["source_url"]:
        flags.insert(0, "NO_DATA_PRODUCT: 'Data' share is unsourced/low confidence — verify manually")
    elif all(p["value"] in ("Data",) or p["value"] == "Software" for p in product_type) and \
            (data_row or {}).get("revenue_share_pc") is not None and data_row["revenue_share_pc"] < 5:
        flags.insert(0, "NO_DATA_PRODUCT: 'Data' share under 5% against Software — verify manually")
    if missing_keys:
        flags.append(f"MCP_MISSING_FIELDS: {', '.join(missing_keys)}")
    flags = flags[:3]

    diff: List[dict] = []
    if mode == "REVIEW":
        diff = (
            _diff_field("Product_Type", old_product_type, product_type)
            + _diff_field("Revenue_Model", old_revenue_model, revenue_model)
            + _diff_field("Data_Collection_Method", old_data_collection_method, data_collection_method)
        )
        if not diff:
            diff = [{"field": "all", "change": "=", "value": "no changes"}]

    main_count = sum(1 for r in revenue_model if r["is_main"])
    total_share = sum(
        (p["revenue_share_pc"] or 0) for p in product_type if isinstance(p.get("revenue_share_pc"), (int, float))
    )
    validation_failures = []
    if product_type and not (85 <= total_share <= 115):
        validation_failures.append(f"V1 failed: Product Type shares sum to {total_share}%")
    if main_count > 1:
        validation_failures.append("V2 failed: more than one Revenue Model marked Main")
    if data_collection_method and not has_data:
        validation_failures.append("V3 failed: Data Collection Method present without Product Type 'Data'")

    validation = {
        "passed": not validation_failures,
        "failures": validation_failures,
    }

    evidence = [
        e
        for e in (llm_result.get("evidence") or [])
        if isinstance(e, dict) and e.get("url")
    ][:5]

    workflow = "PATCH" if (mode == "REVIEW") else "POST"

    change_request_payload = {
        "entity_type": "company_classification",
        "workflow": workflow,
        "new_company_id": company_id,
        "old": {
            "Product_Type": old_product_type if old_product_type is not None else ([] if "product_type" not in missing_keys else None),
            "Revenue_Model": old_revenue_model if old_revenue_model is not None else ([] if "revenue_model" not in missing_keys else None),
            "Data_Collection_Method": old_data_collection_method if old_data_collection_method is not None else ([] if "data_collection_method" not in missing_keys else None),
        },
        "new": {
            "Product_Type": [
                {"value": p["value"], "revenue_share_pc": p["revenue_share_pc"], "confidence": p["confidence"]}
                for p in product_type
            ],
            "Revenue_Model": [
                {"value": r["value"], "is_main": r["is_main"], "confidence": r["confidence"]}
                for r in revenue_model
            ],
            "Data_Collection_Method": [
                {"value": d["value"], "confidence": d["confidence"]}
                for d in data_collection_method
            ],
        },
        "evidence": evidence,
        "flags": flags,
        "notes": str(llm_result.get("notes") or "")[:400],
    }

    return {
        "company_id": company_id,
        "company_name": company_name,
        "mode": mode,
        "db_now": {
            "Product_Type": old_product_type,
            "Revenue_Model": old_revenue_model,
            "Data_Collection_Method": old_data_collection_method,
        },
        "product_type": product_type,
        "revenue_model": revenue_model,
        "data_collection_method": data_collection_method,
        "diff": diff,
        "flags": flags,
        "validation": validation,
        "evidence": evidence,
        "notes": str(llm_result.get("notes") or "")[:400],
        "workflow": workflow,
        "change_request_payload": change_request_payload,
    }
