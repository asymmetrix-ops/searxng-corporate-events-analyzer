"""
run_analysis.py
Full I&A pipeline orchestrator — standalone CLI wrapper.

Flow:
  1. Fetch company context from Xano
  2. Generate search queries (Claude via OpenRouter) — 6 key sections × 2 queries
  3. Fetch Exa research — 6 sections (type: auto)
  4. Write all 12 sections (Claude via OpenRouter)
  5. Output markdown + optional JSON

Usage:
  python run_analysis.py --company_id 3222
  python run_analysis.py --company_id 3222 --save_json
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import requests
from exa_py import Exa

from section_writer import (
    generate_full_analysis,
    results_to_markdown,
)

# ─── CONFIG ───────────────────────────────────────────────────────────────────

XANO_BASE_URL   = os.environ.get("XANO_BASE_URL", "https://xdil-abvj-o7rq.e2.xano.io")
XANO_AUTH_TOKEN = os.environ.get("XANO_AUTH_TOKEN", "")
EXA_API_KEY     = os.environ.get("EXA_API_KEY", "")
OPENROUTER_KEY  = os.environ.get("OPENROUTER_API_KEY") or os.environ.get("OPEN_ROUTER_KEY", "")

EXA_SECTIONS = {
    "overview",
    "product",
    "competitive_landscape",
    "potential_acquirors",
    "valuation",
    "transaction_activity",
}

# ─── Exa output schemas (simplified — max 10 properties total) ────────────────

EXA_SCHEMAS = {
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

# ─── Query generation prompt (6 sections × 2 queries) ────────────────────────

_QUERY_PROMPT = """You are a research strategist for Asymmetrix, a B2B intelligence platform \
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


# ─── Step 1: Fetch Xano context ───────────────────────────────────────────────

def fetch_xano_context(company_id: int) -> dict:
    print(f"\n[1/4] Fetching Xano context for company_id={company_id}...")
    url = f"{XANO_BASE_URL}/api:ya8I3lQX/get_company_analysis_context/{company_id}"
    headers = {}
    if XANO_AUTH_TOKEN:
        headers["Authorization"] = f"Bearer {XANO_AUTH_TOKEN}"
    resp = requests.get(url, headers=headers, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    company_name = data.get("company", {}).get("name", "Unknown")
    print(f"    ✓ Fetched context for '{company_name}'")
    return data


# ─── Step 2: Generate search queries ─────────────────────────────────────────

def generate_search_queries(context: dict) -> dict:
    print("\n[2/4] Generating search queries (6 sections × 2 queries = 12 total)...")
    if not OPENROUTER_KEY:
        raise RuntimeError("OPENROUTER_API_KEY / OPEN_ROUTER_KEY not set.")

    c       = context.get("company", {})
    sectors = [s.get("name", "") for s in c.get("sectors", [])]

    financials  = context.get("financials", [])
    fin_summary = ""
    if financials:
        latest = financials[0]
        fin_summary = (
            f"Latest financials ({latest.get('Year', 'N/A')}): "
            f"Revenue ~{latest.get('Revenue_m', 'unknown')}m {latest.get('rev_currency', '')}"
        )

    events       = context.get("corporate_events", [])
    event_summary = ", ".join([
        f"{e.get('deal_type')} ({(e.get('announcement_date') or '')[:4]})"
        for e in events[:5]
    ])

    current_people = context.get("individuals", {}).get("current", [])
    executives = ", ".join([
        f"{p.get('name')} ({', '.join([t.get('title','') for t in p.get('job_titles',[])[:1]])})"
        for p in current_people[:4]
    ])

    company_context_str = (
        f"Company: {c.get('name')}\n"
        f"Website: {c.get('url')}\n"
        f"Description: {(c.get('description') or '')[:500]}\n"
        f"Founded: {c.get('year_founded')}\n"
        f"Location: {c.get('location', {}).get('city')}, {c.get('location', {}).get('country')}\n"
        f"Ownership: {c.get('ownership_type')} / {c.get('ownership_status')}\n"
        f"Sectors: {', '.join(sectors)}\n"
        f"Key executives: {executives or 'not available'}\n"
        f"{fin_summary}\n"
        f"Recent events: {event_summary or 'none recorded'}"
    )

    prompt = _QUERY_PROMPT.format(
        company_context=company_context_str,
        company_name=c.get("name", ""),
    )

    resp = requests.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {OPENROUTER_KEY}",
            "Content-Type": "application/json",
            "X-Title": f"iA-QueryGen-{c.get('name', '')[:30]}",
        },
        json={
            "model": "anthropic/claude-sonnet-4-5",
            "max_tokens": 1500,
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=60,
    )
    resp.raise_for_status()
    raw = resp.json()["choices"][0]["message"]["content"].strip()

    if raw.startswith("```"):
        parts = raw.split("```")
        raw = parts[1] if len(parts) > 1 else raw
        if raw.startswith("json"):
            raw = raw[4:]
    raw = raw.strip()

    queries = json.loads(raw)
    total = sum(len(v) for v in queries["sections"].values())
    print(f"    ✓ Generated {total} queries across {len(queries['sections'])} sections")
    return queries


# ─── Step 3: Fetch Exa research ───────────────────────────────────────────────

def _fetch_exa_section(exa: Exa, section: str, section_queries: list) -> dict:
    schema = EXA_SCHEMAS.get(section)
    all_results = []

    for query in section_queries:
        search_kwargs: dict = {
            "type":        "auto",
            "num_results": 5,
            "contents":    {"highlights": True},
        }
        if schema:
            search_kwargs["output_schema"] = schema

        try:
            result = exa.search(query, **search_kwargs)
            entry: dict = {
                "query": query,
                "sources": [
                    {
                        "title":      r.title,
                        "url":        r.url,
                        "highlights": getattr(r, "highlights", []),
                    }
                    for r in result.results
                ],
                "structured": None,
            }
            if hasattr(result, "output") and result.output:
                entry["structured"] = {
                    "content":   result.output.content,
                    "grounding": result.output.grounding,
                }
            all_results.append(entry)
        except Exception as exc:
            print(f"    ✗ Exa error on '{query[:50]}...': {exc}")
            all_results.append({"query": query, "sources": [], "structured": None})

    return {"section": section, "results": all_results}


def fetch_exa_research(queries: dict) -> dict:
    if not EXA_API_KEY:
        raise RuntimeError("EXA_API_KEY not set.")
    exa = Exa(api_key=EXA_API_KEY)
    sections = queries.get("sections", {})
    total_q = sum(len(v) for v in sections.values())
    print(f"\n[3/4] Fetching Exa research: {len(sections)} sections, {total_q} queries...")
    exa_results = {}
    for section, section_queries in sections.items():
        print(f"    → {section} ({len(section_queries)} queries)...")
        exa_results[section] = _fetch_exa_section(exa, section, section_queries)
    print("    ✓ Exa research complete")
    return {"results": exa_results}


# ─── Main ─────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Generate I&A analysis for a company")
    parser.add_argument("--company_id", type=int, required=True, help="Xano company ID")
    parser.add_argument("--output",    type=str, default=None,  help="Output .md file path")
    parser.add_argument("--save_json", action="store_true",     help="Also save raw JSON")
    args = parser.parse_args()

    # 1. Xano context
    xano_context = fetch_xano_context(args.company_id)
    company_name = xano_context.get("company", {}).get("name", f"company_{args.company_id}")

    # 2. Query generation
    queries = generate_search_queries(xano_context)

    # 3. Exa research (6 sections)
    exa_research = fetch_exa_research(queries)

    # 4. Write all 12 sections
    print(f"\n[4/4] Writing sections for '{company_name}'...")
    results = generate_full_analysis(
        xano_context=xano_context,
        exa_research=exa_research,
        exa_sections=EXA_SECTIONS,
    )

    # 5. Save outputs
    output_path = args.output or f"{company_name.lower().replace(' ', '_')}_analysis.md"
    md = results_to_markdown(company_name, results)
    with open(output_path, "w", encoding="utf-8") as fh:
        fh.write(md)
    print(f"\n✓ Analysis saved to: {output_path}")

    if args.save_json:
        json_path = output_path.replace(".md", ".json")
        with open(json_path, "w", encoding="utf-8") as fh:
            json.dump(results, fh, indent=2, ensure_ascii=False)
        print(f"✓ Raw JSON saved to: {json_path}")

    sections_written = sum(1 for v in results.values() if v)
    total_chars = sum(len(v) for v in results.values())
    print(f"\n{'='*50}")
    print(f"Analysis complete for {company_name}")
    print(f"Sections written: {sections_written}/12")
    print(f"Total length: ~{total_chars:,} chars (~{total_chars // 5:,} words)")


if __name__ == "__main__":
    main()
