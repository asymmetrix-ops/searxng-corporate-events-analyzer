from __future__ import annotations

import json
import os
import re
import traceback
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests

from api.auth import xano_client
from exa_py import Exa

from searxng_analyzer import (
    _parse_company_details_markdown,
    detect_ownership_from_description,
    enrich_with_yahoo_finance,
    generate_description,
    generate_summary,
    get_wikipedia_summary,
    openrouter_chat,
)

from section_writer import (
    format_company_context,
    format_example_analyses,
    format_exa_results,
    generate_full_analysis,
    results_to_markdown,
    write_dependent_section,
    write_dependent_section_stream,
    write_section,
    write_section_stream,
)

from .schemas import (
    ExaQueryResult,
    ExaSectionResult,
    ExaSource,
    FullAnalysisRequest,
    FullAnalysisResponse,
    IAWriterOptions,
    IAWriterRequest,
    IAWriterResponse,
    QueryGenerationRequest,
    QueryGenerationResponse,
    QueryGenerationSections,
    RegenerateRequest,
    RegenerateResponse,
    ResearchFetchRequest,
    ResearchFetchResponse,
    RunResearchRequest,
    RunResearchResponse,
)


def _strip_marketing_phrases(text: str) -> str:
    if not text:
        return text
    patterns = [
        r"\s*for more information[^.\n]*[.\n]?",
        r"\s*for further information[^.\n]*[.\n]?",
        r"\s*visit (the )?company website[^.\n]*[.\n]?",
        r"\s*more information can be found on (their )?official website[^.\n]*[.\n]?",
    ]
    cleaned = text
    for pat in patterns:
        cleaned = re.sub(pat, "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def _resolve_query(query: str) -> Tuple[str, str, str]:
    """Return (search_query, company_name_hint, website)."""
    raw = (query or "").strip()
    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        domain = parsed.netloc.replace("www.", "")
        name_hint = domain.split(".")[0].replace("-", " ").title()
        website = raw.rstrip("/")
        if not website.startswith(("http://", "https://")):
            website = f"https://{website}"
        return raw, name_hint, website
    return raw, raw, ""


def _yahoo_lookup_name(query: str) -> str:
    if query.startswith(("http://", "https://")):
        domain = urlparse(query).netloc.replace("www.", "")
        return domain.split(".")[0]
    return query


def run_ia_writer(payload: IAWriterRequest) -> IAWriterResponse:
    options: IAWriterOptions = payload.options
    search_query, company_name, website = _resolve_query(payload.query)

    print(f"[iA Writer] Starting for {search_query!r}…", flush=True)

    wiki_text = get_wikipedia_summary(search_query)
    yahoo_data = None
    if options.include_yahoo_finance:
        yahoo_name = _yahoo_lookup_name(search_query)
        yahoo_data = enrich_with_yahoo_finance(yahoo_name, website)
        if yahoo_data:
            print(
                f"[iA Writer] Yahoo: EV=${yahoo_data.get('enterprise_value_m')}M, "
                f"Rev=${yahoo_data.get('revenue_m')}M",
                flush=True,
            )

    summary_md = ""
    description = ""
    try:
        if options.include_summary:
            summary_md = generate_summary(
                search_query,
                text=wiki_text,
                yahoo_data=yahoo_data,
            ) or ""

        if options.include_description:
            description_raw = generate_description(
                search_query,
                text=wiki_text,
                company_details=summary_md,
            )
            description = _strip_marketing_phrases(description_raw or "")
    except Exception as exc:
        print(f"[iA Writer] Generation error: {exc}", flush=True)
        traceback.print_exc()

    parsed_fields: Dict[str, Any] = _parse_company_details_markdown(summary_md)
    if parsed_fields.get("company name"):
        company_name = parsed_fields["company name"]

    ownership = None
    if options.include_ownership and description:
        ownership = detect_ownership_from_description(description)

    print(f"[iA Writer] Done for {company_name!r}", flush=True)

    return IAWriterResponse(
        query=payload.query.strip(),
        company_name=company_name,
        website=website,
        summary_markdown=summary_md or None,
        description=description or None,
        parsed_fields=parsed_fields,
        ownership=ownership,
        yahoo_finance=yahoo_data,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Step 1 of the iA Writer analysis pipeline: fetch Xano context → Claude queries
# ─────────────────────────────────────────────────────────────────────────────

_XANO_BASE_URL = os.getenv("XANO_BASE_URL", "https://xdil-abvj-o7rq.e2.xano.io")
def _fetch_company_analysis_context(company_id: int) -> dict:
    """GET /api:n-D6fQ66/get_company_analysis_context/{company_id} with bearer auth."""
    url = f"{_XANO_BASE_URL}/api:n-D6fQ66/get_company_analysis_context/{company_id}"

    resp = xano_client.request("GET", url, timeout=20)
    resp.raise_for_status()
    return resp.json()


_QUERY_GENERATION_PROMPT = """You are a research strategist for Asymmetrix, a B2B intelligence platform \
specializing in M&A activity in the Data & Analytics sector.

Given the company profile below, generate precise Exa web search queries for each analysis section.
Queries must be specific to this company — never generic.
Use the company's actual name, sector, competitors, and known characteristics.
Return ONLY valid JSON, no preamble, no markdown.

COMPANY PROFILE:
{company_context}

Generate 3 search queries per section. Each query should target different angles of the same topic.

SECTION REQUIREMENTS:

overview:
- Founding story, founders by name, HQ location, year founded
- Funding history with dates and amounts, key acquisitions with strategic rationale
- Commercial model: how the company charges customers

product:
- Core product mechanics: what data it ingests, how it processes it, what outputs it delivers
- Data sources: proprietary vs public, collection methodology
- Specific product names and modules

users_and_use_cases:
- Specific client types and job titles who use the product
- Workflows and decisions the product plugs into
- Named customer examples or case studies

market_dynamics:
- Structural market forces driving demand for this type of data/product
- Regulatory changes, technological shifts relevant to this sector
- Why this market is growing now vs 5 years ago

ai_risks:
- AI disruption risk to this company's data moat and workflow
- Competitors using AI to replicate similar outputs
- Company's own AI capabilities and investments

competitive_landscape:
- Direct competitors by name, their positioning and differentiation
- Revenue scale of competitors where known
- Where each competitor overlaps or diverges from this company

growth_strategy:
- Geographic expansion opportunities
- Product extension or adjacent dataset opportunities
- Named acquisition targets or partnership candidates

potential_acquirors:
- Strategic acquirors who would benefit from this company's data or customer base
- Recent PE transactions in adjacent sectors as evidence of appetite
- Previous relationships between this company and potential acquirors

valuation:
- Comparable transactions in this sector with deal values and EV/Revenue multiples
- Recent M&A deals involving similar data or analytics companies
- Public company trading multiples in this sector

transaction_activity:
- Recent M&A activity and investments in this company's sector (last 12-18 months)
- Companies in this sector anticipated to come to market
- Notable fundraises or exits among peers and competitors

Return this exact JSON structure:
{{
  "company_name": "{company_name}",
  "sections": {{
    "overview":               ["query1", "query2", "query3"],
    "product":                ["query1", "query2", "query3"],
    "users_and_use_cases":    ["query1", "query2", "query3"],
    "market_dynamics":        ["query1", "query2", "query3"],
    "ai_risks":               ["query1", "query2", "query3"],
    "competitive_landscape":  ["query1", "query2", "query3"],
    "growth_strategy":        ["query1", "query2", "query3"],
    "potential_acquirors":    ["query1", "query2", "query3"],
    "valuation":              ["query1", "query2", "query3"],
    "transaction_activity":   ["query1", "query2", "query3"]
  }}
}}"""


def _build_company_context_string(context: dict) -> str:
    """Flatten the Xano company context payload into a readable string for Claude."""
    c = context.get("company", {})

    sectors = [s.get("name", "") for s in c.get("sectors", [])]

    financials = context.get("financials", [])
    fin_summary = ""
    if financials:
        latest = financials[0]
        fin_summary = (
            f"Latest financials ({latest.get('Year', 'N/A')}): "
            f"Revenue ~{latest.get('Revenue_m', 'unknown')}m {latest.get('rev_currency', '')}, "
            f"EV ~{latest.get('EV', 'unknown')} {latest.get('ev_currency', '')}"
        )

    events = context.get("corporate_events", [])
    event_summary = ", ".join([
        f"{e.get('deal_type')} ({(e.get('announcement_date') or '')[:4] or 'N/A'})"
        for e in events[:5]
    ])

    current_people = context.get("individuals", {}).get("current", [])
    executives = ", ".join([
        f"{p.get('name')} ({', '.join([t.get('title', '') for t in p.get('job_titles', [])][:1])})"
        for p in current_people[:5]
    ])

    product_types = ", ".join([
        p.get("Product_Type", p.get("type", ""))
        for p in c.get("Product_Type", [])[:3]
    ])
    revenue_models = ", ".join([
        r.get("Revenue_Model_", r.get("type", ""))
        for r in c.get("Revenue_Model", [])[:3]
    ])

    return f"""Company: {c.get('name')}
Website: {c.get('url')}
Description: {c.get('description')}
Founded: {c.get('year_founded') or 'unknown'}
Location: {c.get('location', {}).get('city')}, {c.get('location', {}).get('country')}
Ownership: {c.get('ownership_type')} / {c.get('ownership_status') or 'n/a'}
Sectors: {', '.join(sectors) if sectors else 'not available'}
Key executives: {executives if executives else 'not available'}
{fin_summary}
Recent events: {event_summary if event_summary else 'none recorded'}
Product types: {product_types if product_types else 'not available'}
Revenue model: {revenue_models if revenue_models else 'not available'}""".strip()


def _call_claude_for_queries(company_context_str: str, company_name: str) -> dict:
    """Send the context to Claude via OpenRouter and return parsed JSON with search queries."""
    prompt = _QUERY_GENERATION_PROMPT.format(
        company_context=company_context_str,
        company_name=company_name,
    )

    print(f"[iA Writer] Sending context to Claude via OpenRouter for {company_name!r}…", flush=True)
    raw = openrouter_chat(
        "anthropic/claude-sonnet-4-5",
        prompt,
        f"iA-Writer-QueryGen-{company_name[:40]}",
    )

    if not raw:
        raise RuntimeError("OpenRouter returned an empty response for query generation.")

    # Strip markdown fences if the model wraps its output
    if raw.startswith("```"):
        parts = raw.split("```")
        raw = parts[1] if len(parts) > 1 else raw
        if raw.startswith("json"):
            raw = raw[4:]
    raw = raw.strip()

    return json.loads(raw)


def run_generate_queries(payload: QueryGenerationRequest) -> QueryGenerationResponse:
    """
    Step 1 of the iA Writer analysis pipeline:
      1. Fetch company context from Xano.
      2. Build a flat context string.
      3. Ask Claude to generate 3 Exa search queries per analysis section.
    """
    company_id = payload.company_id
    print(f"[iA Writer] Fetching Xano context for company_id={company_id}…", flush=True)

    context = _fetch_company_analysis_context(company_id)
    company_name = context.get("company", {}).get("name", f"company_{company_id}")

    print(f"[iA Writer] Context fetched for {company_name!r}", flush=True)

    context_str = _build_company_context_string(context)
    result = _call_claude_for_queries(context_str, company_name)

    raw_sections = result.get("sections", {})
    sections = QueryGenerationSections(
        overview=raw_sections.get("overview", []),
        product=raw_sections.get("product", []),
        users_and_use_cases=raw_sections.get("users_and_use_cases", []),
        market_dynamics=raw_sections.get("market_dynamics", []),
        ai_risks=raw_sections.get("ai_risks", []),
        competitive_landscape=raw_sections.get("competitive_landscape", []),
        growth_strategy=raw_sections.get("growth_strategy", []),
        potential_acquirors=raw_sections.get("potential_acquirors", []),
        valuation=raw_sections.get("valuation", []),
        transaction_activity=raw_sections.get("transaction_activity", []),
    )

    print(
        f"[iA Writer] Query generation complete for {company_name!r} "
        f"({sum(len(v) for v in raw_sections.values())} queries total)",
        flush=True,
    )

    return QueryGenerationResponse(
        company_id=company_id,
        company_name=company_name,
        sections=sections,
        company_context=context_str,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Step 2: Exa research — fetch results for every section's queries
# ─────────────────────────────────────────────────────────────────────────────

# Sections that receive Exa web research in the full-analysis pipeline
_EXA_SECTIONS = {
    "overview",
    "product",
    "competitive_landscape",
    "potential_acquirors",
    "valuation",
    "transaction_activity",
}

# Per-section output schemas for Exa structured extraction (6 sections only)
_EXA_SECTION_SCHEMAS: Dict[str, Dict] = {
    "overview": {
        "type": "object",
        "required": ["founding", "commercial_model"],
        "properties": {
            "founding":         {"type": "string", "description": "Founding year, founders, HQ, origin story"},
            "funding_history":  {"type": "string", "description": "Funding rounds and acquisitions with dates and amounts"},
            "commercial_model": {"type": "string", "description": "How the company charges customers"},
        },
    },
    "product": {
        "type": "object",
        "required": ["core_function", "products"],
        "properties": {
            "core_function": {"type": "string"},
            "data_sources":  {"type": "string"},
            "proprietary":   {"type": "string"},
            "products": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name":        {"type": "string"},
                        "description": {"type": "string"},
                    },
                },
            },
        },
    },
    "competitive_landscape": {
        "type": "object",
        "required": ["competitors"],
        "properties": {
            "competition_axes": {"type": "string"},
            "competitors": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name":            {"type": "string"},
                        "positioning":     {"type": "string"},
                        "differentiation": {"type": "string"},
                        "vs_target":       {"type": "string"},
                    },
                },
            },
        },
    },
    "potential_acquirors": {
        "type": "object",
        "required": ["strategic"],
        "properties": {
            "strategic": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name":      {"type": "string"},
                        "rationale": {"type": "string"},
                        "fit":       {"type": "string"},
                    },
                },
            },
            "private_equity": {"type": "string"},
        },
    },
    "valuation": {
        "type": "object",
        "required": ["comps", "conclusion"],
        "properties": {
            "comps": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "acquiror":        {"type": "string"},
                        "target":          {"type": "string"},
                        "date":            {"type": "string"},
                        "ev":              {"type": "string"},
                        "ev_revenue_mult": {"type": "string"},
                        "comparability":   {"type": "string"},
                    },
                },
            },
            "conclusion": {"type": "string"},
        },
    },
    "transaction_activity": {
        "type": "object",
        "required": ["transactions", "sector_trend"],
        "properties": {
            "transactions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "date":         {"type": "string"},
                        "acquiror":     {"type": "string"},
                        "target":       {"type": "string"},
                        "value":        {"type": "string"},
                        "significance": {"type": "string"},
                    },
                },
            },
            "sector_trend": {"type": "string"},
        },
    },
}


def _fetch_section_results(exa: Exa, section: str, queries: List[str]) -> ExaSectionResult:
    """Run all queries for one section and return combined Exa results."""
    query_results: List[ExaQueryResult] = []
    schema = _EXA_SECTION_SCHEMAS.get(section)

    for query in queries:
        search_kwargs: Dict[str, Any] = {
            "type": "auto",
            "num_results": 5,
            "contents": {"highlights": True},
        }
        if schema:
            search_kwargs["output_schema"] = schema

        try:
            result = exa.search(query, **search_kwargs)
        except Exception as exc:
            print(f"[iA Writer / Exa] Error on section={section!r} query={query!r}: {exc}", flush=True)
            query_results.append(ExaQueryResult(query=query, sources=[], structured=None))
            continue

        sources = [
            ExaSource(
                title=r.title or "",
                url=r.url or "",
                highlights=list(getattr(r, "highlights", None) or []),
            )
            for r in result.results
        ]

        structured = None
        if hasattr(result, "output") and result.output:
            structured = {
                "content":   result.output.content,
                "grounding": result.output.grounding,
            }

        query_results.append(ExaQueryResult(query=query, sources=sources, structured=structured))

    return ExaSectionResult(section=section, results=query_results)


def run_fetch_research(payload: ResearchFetchRequest) -> ResearchFetchResponse:
    """
    Step 2 of the iA Writer analysis pipeline.

    Takes the sections dict from QueryGenerationResponse, runs every query
    through Exa deep search (with per-section outputSchema), and returns
    all sources + structured extractions keyed by section.

    Runs sequentially — parallelise with ThreadPoolExecutor once quality
    is validated.
    """
    api_key = os.getenv("EXA_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("EXA_API_KEY not set in environment.")

    exa = Exa(api_key=api_key)
    sections = payload.sections
    total_queries = sum(len(qs) for qs in sections.values())

    print(
        f"[iA Writer / Exa] Starting research: {len(sections)} sections, "
        f"{total_queries} queries total…",
        flush=True,
    )

    results: Dict[str, ExaSectionResult] = {}
    for section, queries in sections.items():
        print(f"[iA Writer / Exa] Fetching section: {section!r} ({len(queries)} queries)…", flush=True)
        results[section] = _fetch_section_results(exa, section, queries)

    queries_run = sum(len(r.results) for r in results.values())
    print(f"[iA Writer / Exa] Research complete — {queries_run} queries executed.", flush=True)

    return ResearchFetchResponse(
        sections_fetched=len(results),
        queries_run=queries_run,
        results=results,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Combined pipeline: Steps 1 + 2 in a single call
# ─────────────────────────────────────────────────────────────────────────────

def run_research_pipeline(payload: RunResearchRequest) -> RunResearchResponse:
    """
    Runs the full Step 1 → Step 2 pipeline from a single company_id:
      1. Fetch Xano context and generate queries via Claude (Step 1).
      2. Fetch Exa search results for all sections (Step 2).
    """
    step1 = run_generate_queries(QueryGenerationRequest(company_id=payload.company_id))
    sections_dict = step1.sections.dict()
    step2 = run_fetch_research(ResearchFetchRequest(sections=sections_dict))

    return RunResearchResponse(
        company_id=step1.company_id,
        company_name=step1.company_name,
        company_context=step1.company_context,
        queries=step1.sections,
        research=step2,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Full analysis pipeline: Steps 1–4 (queries → Exa → write all 12 sections)
# ─────────────────────────────────────────────────────────────────────────────

# 6 sections × 2 queries prompt (used only in the full-analysis pipeline)
_QUERY_GEN_PROMPT_6 = """You are a research strategist for Asymmetrix, a B2B intelligence platform \
specialising in M&A activity in the Data & Analytics sector.

Given the company profile below, generate precise Exa web search queries for each analysis section.
Queries must be specific to this company — never generic.
Use the company's actual name, sector, and known characteristics.
Return ONLY valid JSON, no preamble, no markdown.

COMPANY PROFILE:
{company_context}

Generate 2 search queries per section (different angles of the same topic).

SECTION REQUIREMENTS:

overview:
- Founding story, founders by name, HQ, year founded, key acquisitions
- Funding history with dates and amounts, commercial model

product:
- Core product mechanics: what data it ingests, how it processes, what outputs
- Specific product names, modules, data sources, proprietary technology

competitive_landscape:
- Direct competitors by name, their positioning and differentiation vs this company
- Revenue scale of competitors where known, recent competitive moves

potential_acquirors:
- Strategic acquirors who would benefit from this company's data or customer base
- Previous relationships between this company and potential acquirors
- Recent PE transactions in adjacent sectors

valuation:
- Comparable transactions in this sector with deal values and EV/Revenue multiples
- Recent M&A deals involving similar data or analytics companies

transaction_activity:
- Recent M&A activity and investments in this company's sector (last 12-18 months)
- Notable fundraises or exits among peers and competitors

Return this exact JSON structure:
{{
  "company_name": "{company_name}",
  "sections": {{
    "overview":               ["query1", "query2"],
    "product":                ["query1", "query2"],
    "competitive_landscape":  ["query1", "query2"],
    "potential_acquirors":    ["query1", "query2"],
    "valuation":              ["query1", "query2"],
    "transaction_activity":   ["query1", "query2"]
  }}
}}"""


def _generate_6_section_queries(context: dict) -> dict:
    """Generate 6-section × 2-query search queries via Claude/OpenRouter."""
    c = _build_company_context_string(context)
    company_name = context.get("company", {}).get("name", "")

    prompt = _QUERY_GEN_PROMPT_6.format(
        company_context=c,
        company_name=company_name,
    )

    print(f"[iA Writer] Generating 6-section queries for {company_name!r}…", flush=True)
    raw = openrouter_chat(
        "anthropic/claude-sonnet-4-5",
        prompt,
        f"iA-FullAnalysis-QueryGen-{company_name[:40]}",
    )

    if not raw:
        raise RuntimeError("OpenRouter returned empty response for query generation.")

    if raw.startswith("```"):
        parts = raw.split("```")
        raw = parts[1] if len(parts) > 1 else raw
        if raw.startswith("json"):
            raw = raw[4:]
    raw = raw.strip()

    queries = json.loads(raw)
    total = sum(len(v) for v in queries["sections"].values())
    print(f"[iA Writer] Generated {total} queries across {len(queries['sections'])} sections", flush=True)
    return queries


def run_full_analysis(
    payload: FullAnalysisRequest,
    _progress_cb=None,
) -> FullAnalysisResponse:
    """
    Complete 4-step I&A pipeline:
      1. Fetch company context from Xano
      2. Generate search queries (Claude) — 6 Exa sections × 2 queries
      3. Fetch Exa research — 6 sections (type: auto)
      4. Write all 12 sections + summary + conclusion (Claude)

    _progress_cb: optional callable(msg: str) called after each major step.
    """
    def _progress(msg: str) -> None:
        print(f"[iA Writer / FullAnalysis] {msg}", flush=True)
        if _progress_cb:
            _progress_cb(msg)

    company_id = payload.company_id

    # Step 1: Xano context
    _progress(f"Step 1/4 — Fetching Xano context for company_id={company_id}…")
    xano_context = _fetch_company_analysis_context(company_id)
    company_name = xano_context.get("company", {}).get("name", f"company_{company_id}")
    _progress(f"Context fetched for {company_name!r}")

    # Step 2: Generate 6-section queries
    _progress("Step 2/4 — Generating search queries…")
    queries = _generate_6_section_queries(xano_context)

    # Step 3: Exa research (6 sections)
    api_key = os.getenv("EXA_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("EXA_API_KEY not set in environment.")
    exa = Exa(api_key=api_key)

    sections_to_fetch = queries.get("sections", {})
    total_queries = sum(len(v) for v in sections_to_fetch.values())
    _progress(f"Step 3/4 — Exa research: {len(sections_to_fetch)} sections, {total_queries} queries…")

    exa_raw: Dict[str, Any] = {}
    for i, (section, section_queries) in enumerate(sections_to_fetch.items(), 1):
        _progress(f"  Exa {i}/{len(sections_to_fetch)}: {section}…")
        section_result = _fetch_section_results(exa, section, section_queries)
        exa_raw[section] = {
            "section": section_result.section,
            "results": [
                {
                    "query": qr.query,
                    "sources": [
                        {"title": s.title, "url": s.url, "highlights": s.highlights}
                        for s in qr.sources
                    ],
                    "structured": qr.structured,
                }
                for qr in section_result.results
            ],
        }
    _progress("Exa research complete.")

    # Step 4: Write all 12 sections
    _progress(f"Step 4/4 — Writing sections for {company_name!r}…")

    def _on_section(section: str, text: str) -> None:
        _progress(f"  ✓ {section} ({len(text):,} chars)")

    sections_text = generate_full_analysis(
        xano_context=xano_context,
        exa_research={"results": exa_raw},
        exa_sections=_EXA_SECTIONS,
        on_section_complete=_on_section,
        insider_data=payload.insider_data or None,
    )

    markdown = results_to_markdown(company_name, sections_text)
    sections_written = sum(1 for v in sections_text.values() if v)
    total_chars = sum(len(v) for v in sections_text.values())

    _progress(f"Done — {sections_written}/12 sections, ~{total_chars:,} chars")

    return FullAnalysisResponse(
        company_id=company_id,
        company_name=company_name,
        sections_written=sections_written,
        total_chars=total_chars,
        sections=sections_text,
        markdown=markdown,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Single-section regeneration
# ─────────────────────────────────────────────────────────────────────────────

def run_regenerate_section(payload: RegenerateRequest) -> RegenerateResponse:
    """
    Regenerate one section with fresh Xano context + optional Exa research
    + analyst feedback + insider data.

    Synchronous — single section takes ~15-30s, well within HTTP timeout.
    """
    section    = payload.section
    company_id = payload.company_id

    # 1. Fetch Xano context
    print(f"[iA Writer / Regen] Fetching context for company_id={company_id}, section={section!r}…", flush=True)
    xano_context = _fetch_company_analysis_context(company_id)
    company_name = xano_context.get("company", {}).get("name", f"company_{company_id}")
    context_str  = format_company_context(xano_context)
    example_str  = format_example_analyses(xano_context.get("example_analyses", []))

    # 2. Exa research — only for sections in _EXA_SECTIONS
    exa_str = (
        "No external search results available for this section. "
        "Use company data and your knowledge of the sector. "
        "Do NOT invent specific numbers, client counts, revenue figures, or named entities "
        "that are not present in the company data."
    )
    if section in _EXA_SECTIONS:
        api_key = os.getenv("EXA_API_KEY", "").strip()
        if api_key:
            print(f"[iA Writer / Regen] Running Exa queries for {section!r}…", flush=True)
            exa = Exa(api_key=api_key)
            queries = _generate_6_section_queries(xano_context)
            section_queries = queries.get("sections", {}).get(section, [])
            if section_queries:
                result = _fetch_section_results(exa, section, section_queries)
                exa_dict = {
                    "section": result.section,
                    "results": [
                        {
                            "query": qr.query,
                            "sources": [
                                {"title": s.title, "url": s.url, "highlights": s.highlights}
                                for s in qr.sources
                            ],
                            "structured": qr.structured,
                        }
                        for qr in result.results
                    ],
                }
                exa_str = format_exa_results(exa_dict)

    # 3. Write the section
    print(f"[iA Writer / Regen] Writing {section!r} with feedback={bool(payload.feedback)}…", flush=True)

    if section in ("summary", "conclusion"):
        compiled = payload.compiled_sections or {}
        text = write_dependent_section(
            section=section,
            company_name=company_name,
            compiled_sections=compiled,
            insider_data=payload.insider_data,
            feedback=payload.feedback,
        )
    else:
        text = write_section(
            section=section,
            company_name=company_name,
            company_context_str=context_str,
            exa_results_str=exa_str,
            example_str=example_str,
            insider_data=payload.insider_data,
            feedback=payload.feedback,
        )

    print(f"[iA Writer / Regen] Done — {len(text):,} chars", flush=True)
    return RegenerateResponse(
        company_id=company_id,
        company_name=company_name,
        section=section,
        text=text,
    )


def run_regenerate_section_stream(payload: RegenerateRequest):
    """
    Streaming version of run_regenerate_section.
    Yields SSE-formatted strings: token chunks then a final [DONE] event.
    """
    import json as _json

    section    = payload.section
    company_id = payload.company_id

    # 1. Xano context
    xano_context = _fetch_company_analysis_context(company_id)
    company_name = xano_context.get("company", {}).get("name", f"company_{company_id}")
    context_str  = format_company_context(xano_context)
    example_str  = format_example_analyses(xano_context.get("example_analyses", []))

    # Send company_name as first event so FE knows who this is for
    yield f"data: {_json.dumps({'type': 'meta', 'company_name': company_name, 'section': section})}\n\n"

    # 2. Exa research (for Exa-backed sections)
    exa_str = (
        "No external search results available for this section. "
        "Use company data and your knowledge of the sector. "
        "Do NOT invent specific numbers, client counts, revenue figures, or named entities "
        "that are not present in the company data."
    )
    if section in _EXA_SECTIONS:
        api_key = os.getenv("EXA_API_KEY", "").strip()
        if api_key:
            yield f"data: {_json.dumps({'type': 'progress', 'text': 'Fetching web research…'})}\n\n"
            exa = Exa(api_key=api_key)
            queries = _generate_6_section_queries(xano_context)
            section_queries = queries.get("sections", {}).get(section, [])
            if section_queries:
                result = _fetch_section_results(exa, section, section_queries)
                exa_dict = {
                    "section": result.section,
                    "results": [
                        {
                            "query": qr.query,
                            "sources": [
                                {"title": s.title, "url": s.url, "highlights": s.highlights}
                                for s in qr.sources
                            ],
                            "structured": qr.structured,
                        }
                        for qr in result.results
                    ],
                }
                exa_str = format_exa_results(exa_dict)

    yield f"data: {_json.dumps({'type': 'progress', 'text': 'Writing section…'})}\n\n"

    # 3. Stream the section tokens
    if section in ("summary", "conclusion"):
        compiled = payload.compiled_sections or {}
        token_gen = write_dependent_section_stream(
            section=section,
            company_name=company_name,
            compiled_sections=compiled,
            insider_data=payload.insider_data,
            feedback=payload.feedback,
        )
    else:
        token_gen = write_section_stream(
            section=section,
            company_name=company_name,
            company_context_str=context_str,
            exa_results_str=exa_str,
            example_str=example_str,
            insider_data=payload.insider_data,
            feedback=payload.feedback,
        )

    for token in token_gen:
        yield f"data: {_json.dumps({'type': 'token', 'text': token})}\n\n"

    yield f"data: {_json.dumps({'type': 'done', 'section': section, 'company_name': company_name, 'company_id': company_id})}\n\n"
