"""
section_writer.py
Generates each I&A section by combining Xano company context,
Exa research results, and section-specific Claude prompts via OpenRouter.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Dict, Generator, Optional

import requests

from toon_encode import encode_for_llm

_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_MODEL          = "anthropic/claude-sonnet-4-5"


def _api_key() -> str:
    key = os.getenv("OPENROUTER_API_KEY") or os.getenv("OPEN_ROUTER_KEY", "")
    if not key:
        raise RuntimeError("OPENROUTER_API_KEY / OPEN_ROUTER_KEY not set.")
    return key


def _headers(title: str) -> dict:
    return {
        "Authorization": f"Bearer {_api_key()}",
        "Content-Type":  "application/json",
        "X-Title":       title,
    }


# ─── LLM helpers ──────────────────────────────────────────────────────────────

def _llm(prompt: str, title: str, max_tokens: int = 4000) -> str:
    resp = requests.post(
        _OPENROUTER_URL,
        headers=_headers(title),
        json={
            "model":      _MODEL,
            "max_tokens": max_tokens,
            "messages":   [{"role": "user", "content": prompt}],
        },
        timeout=120,
    )
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"].strip()


def _llm_stream(prompt: str, title: str, max_tokens: int = 4000) -> Generator[str, None, None]:
    """Yield text tokens as they arrive from OpenRouter SSE stream."""
    resp = requests.post(
        _OPENROUTER_URL,
        headers=_headers(title),
        json={
            "model":      _MODEL,
            "max_tokens": max_tokens,
            "stream":     True,
            "messages":   [{"role": "user", "content": prompt}],
        },
        stream=True,
        timeout=120,
    )
    resp.raise_for_status()
    for raw_line in resp.iter_lines():
        if not raw_line:
            continue
        line = raw_line.decode("utf-8") if isinstance(raw_line, bytes) else raw_line
        if not line.startswith("data: "):
            continue
        data = line[6:]
        if data.strip() == "[DONE]":
            break
        try:
            chunk = json.loads(data)
            token = chunk["choices"][0]["delta"].get("content", "")
            if token:
                yield token
        except (json.JSONDecodeError, KeyError, IndexError):
            continue


# ─── Section prompts ──────────────────────────────────────────────────────────
# Each uses: {COMPANY_NAME}, {COMPANY_CONTEXT}, {SEARCH_RESULTS},
#            {SAME_SECTOR_EXAMPLE}, {YEAR}

SECTION_PROMPTS: Dict[str, str] = {

    "overview": """You are a PhD-level financial research analyst at Asymmetrix. Write the Company Overview section for {COMPANY_NAME}.

OUTPUT: 400–600 words, 5 structured parts:

1. Opening paragraph — what the company does, where headquartered, founding year, founders by name and role. State the core product focus precisely — not marketing language.
2. One-sentence differentiation thesis — pick the most accurate single driver: data moat, workflow lock-in, AI execution advantage, network effects, or regulatory moat.
3. Chronological funding and acquisition timeline — one bullet per event, format: "{{Month Year}}, {{event type}}: {{one sentence of strategic context — what it added or signalled}}." Include only rounds and acquisitions evidenced in the search results or company data. Omit if none found.
4. Commercial model paragraph — how the company prices, what drives contract value upward (seats, data volume, API calls, modules), what a typical contract includes.
5. Final line (verbatim format): "Asymmetrix estimates {COMPANY_NAME}'s FY{YEAR}F revenue to be approximately [PLACEHOLDER] and EBITDA margin to be around [PLACEHOLDER]%."

RULES:
- Founding years, founder names, funding amounts must come from search results or company data — do not invent
- Where search results are silent on a detail, omit rather than invent
- Past tense for historical events; present tense for current state
- No promotional language; no invented details

COMPANY DATA (from internal database):
{COMPANY_CONTEXT}

SEARCH RESULTS:
{SEARCH_RESULTS}

REFERENCE EXAMPLES FOR STYLE AND FORMAT ONLY:
{SAME_SECTOR_EXAMPLE}

Output only the Company Overview section. No preamble or section header.""",

    "product": """You are a PhD-level financial research analyst at Asymmetrix. Write the Product Overview section for {COMPANY_NAME}.

OUTPUT: 500–800 words, 3 structured parts:

1. Opening paragraph — what the company ingests, how it transforms those inputs, and what outputs it delivers to users. This is the mechanism, not the marketing.

2. Sub-section header: "Core Products & Services"
   For each distinct product or module (5–7 maximum), write a short paragraph starting with the product name in bold. For each product cover:
   (a) DATA INPUTS — explicitly classify each input as one of:
       · Publicly available (e.g. SEC filings, exchange feeds, government datasets)
       · Licensed third-party — name the vendor where identifiable
       · Proprietary and difficult to obtain — state the specific acquisition channel (e.g. "direct operator submissions under NDA," "proprietary survey of 400+ LP allocators," "exclusive data-sharing agreement with [entity]," "in-house collection via embedded sensors / scraped at scale / manual analyst curation"). Vague phrases like "proprietary database" without a named source mechanism are not acceptable. If the source material does not disclose how a dataset is obtained, write: "source mechanism not disclosed."
   (b) PROCESSING / METHODOLOGY — the actual transformation logic, not marketing claims.
   (c) OUTPUT AND USER — what is delivered, in what format, to which buyer persona.

3. Closing paragraph — where proprietary value actually sits. Be direct:
   · If inputs are primarily public, defensibility must come from elsewhere — state what (methodology, taxonomy, latency, aggregation scale, distribution, network effects, regulatory moat).
   · Explicitly distinguish between a DATA MOAT (hard-to-obtain inputs) and a PROCESSING MOAT (commoditised inputs, differentiated transformation).
   · If there is no real moat, say so.

RULES:
- Mechanism over marketing. Describe what products do, not what they claim to do.
- No invented product names — only products evidenced in the source material.
- Classify every data source as public, third-party licensed, or proprietary (with named acquisition channel).
- If the source material does not disclose how a dataset is obtained, flag it as "source mechanism not disclosed."
- Typical length: 500–800 words

COMPANY DATA (from internal database):
{COMPANY_CONTEXT}

SEARCH RESULTS:
{SEARCH_RESULTS}

REFERENCE EXAMPLES FOR STYLE AND FORMAT ONLY:
{SAME_SECTOR_EXAMPLE}

Output only the Product Overview section. No preamble or section header.""",

    "users_and_use_cases": """You are a PhD-level financial research analyst at Asymmetrix. Write the Users & Use Cases section for {COMPANY_NAME} based on the search results provided.

This section maps specific user types to the specific workflows and decisions they use the product for. It is not a feature list — it explains what problem each user type solves and what decisions they can make better as a result.

STRUCTURE:
For each user type (typically 4–7), write a short paragraph or 2–3 bullet sub-points under a bolded user type label. Cover:
- Who they are (job title / team type / organisation type)
- What specific workflow or decision they apply the product to
- What outcome or improvement the product enables for them

STYLE RULES:
- Be specific. "Portfolio managers" is not specific enough
- Link each use case to a concrete decision or workflow step, not a vague benefit
- Do not include use cases not supported by the search results or company data
- Typical length: 350–500 words

COMPANY DATA (from internal database):
{COMPANY_CONTEXT}

SEARCH RESULTS:
{SEARCH_RESULTS}

REFERENCE EXAMPLES FOR STYLE AND FORMAT ONLY:
{SAME_SECTOR_EXAMPLE}

Output only the Users & Use Cases section. No preamble or section header.""",

    "market_dynamics": """You are a PhD-level financial research analyst at Asymmetrix. Write the Market Dynamics section for {COMPANY_NAME} based on the search results provided.

This section explains the structural forces driving demand for what this company sells. It is not a TAM slide — it is an analytical narrative about why this market exists and why it is growing now.

STRUCTURE:
1. The core demand driver: what fundamental problem or information asymmetry does the company's market address? Why does this problem exist and why has it become more acute?
2. 2–3 specific market forces reinforcing demand. These should be structural (regulatory changes, technological shifts, cost pressures, data gaps) not cyclical.
3. Where relevant: how the company's specific positioning maps to the demand structure.
4. Do not include revenue forecasts, TAM figures, or market size estimates unless they appear directly in the search results from credible named sources.

STYLE RULES:
- Analytical and specific. Avoid generic market growth claims
- Ground every claim in observable dynamics from the search results or company context
- This section should explain why now
- Typical length: 300–450 words

COMPANY DATA (from internal database):
{COMPANY_CONTEXT}

SEARCH RESULTS:
{SEARCH_RESULTS}

REFERENCE EXAMPLES FOR STYLE AND FORMAT ONLY:
{SAME_SECTOR_EXAMPLE}

Output only the Market Dynamics section. No preamble or section header.""",

    "ai_risks": """You are a PhD-level financial research analyst at Asymmetrix. Write the AI Risks & Opportunities section for {COMPANY_NAME} based on the search results provided.

STRUCTURE:
1. Opening paragraph (4–6 sentences): frame the AI question specifically for this company.
2. A structured risk assessment covering these 8 factors. For each, provide a Risk Assessment label and a specific 2–4 sentence Assessment:
   - Data Moat (labels: Deep Moat / Moderate Moat / Shallow Moat)
   - Replicability (labels: Low Risk / Low-to-Moderate Risk / Moderate Risk / High Risk)
   - Authority / Source of Truth (labels: Low AI Risk / Moderate Defensibility / Limited Defensibility)
   - Accuracy Matters (labels: High Defensibility / Medium-High Defensibility / Limited Defensibility)
   - Historical Data (labels: Strong Differentiator / Moderate Differentiator / Limited Differentiator)
   - Size of Decision / Value at Stake (labels: High Defensibility / Moderate Defensibility / Low Defensibility)
   - Workflow Moat (labels: Deep Moat / Moderate Moat / Limited Moat)
   - Talent (labels: Strong Differentiator / Moderate Differentiator / Limited Differentiator)
3. Closing paragraph (3–5 sentences): overall AI risk verdict.

STYLE RULES:
- Be specific and honest — do not default to "moderate" for everything
- Typical length: 700–1,000 words

COMPANY DATA (from internal database):
{COMPANY_CONTEXT}

SEARCH RESULTS:
{SEARCH_RESULTS}

REFERENCE EXAMPLES FOR STYLE AND FORMAT ONLY:
{SAME_SECTOR_EXAMPLE}

Output only the AI Risks & Opportunities section. No preamble or section header.""",

    "competitive_landscape": """You are a PhD-level financial research analyst at Asymmetrix. Write the Competitive Landscape section for {COMPANY_NAME} based on the search results provided.

STRUCTURE:
1. Opening sentence: describe the two or three axes along which competition is organised in this market.
2. For each competitor segment (2–3 segments), write a sub-section. For each individual competitor, cover:
   - Scale & Positioning: revenue scale if known, what they do, who they serve
   - Differentiation: what makes them distinctive
   - Comparison vs {COMPANY_NAME}: where they overlap, where they diverge, who is stronger on which dimension
   - Financial profile line: "Asymmetrix estimates FY{YEAR} forecast revenue of approx. [PLACEHOLDER] and a [PLACEHOLDER]x revenue multiple, implying an EV of [PLACEHOLDER]"
3. Closing paragraph: who is the most direct competitor and why.

STYLE RULES:
- Only include competitors mentioned in search results or obvious in the sector
- Be honest about where {COMPANY_NAME} is weaker than competitors
- Financial profiles always use [PLACEHOLDER]
- Typical length: 600–900 words

COMPANY DATA (from internal database):
{COMPANY_CONTEXT}

SEARCH RESULTS:
{SEARCH_RESULTS}

REFERENCE EXAMPLES FOR STYLE AND FORMAT ONLY:
{SAME_SECTOR_EXAMPLE}

Output only the Competitive Landscape section. No preamble or section header.""",

    "growth_strategy": """You are a PhD-level financial research analyst at Asymmetrix. Write the Growth Strategy section for {COMPANY_NAME} based on the search results provided.

This section identifies the most credible avenues for value creation over the next 3–5 years. It is analytical, not promotional.

STRUCTURE:
Write 3–5 distinct growth themes. For each:
- Describe the specific opportunity
- Explain why this opportunity is logical given the company's current position and market structure
- Where relevant, name specific companies, datasets, or markets
- Note the key dependency or risk for that growth path

STYLE RULES:
- Be specific — do not write generic themes without specific rationale
- Reference actual competitor capabilities where relevant
- If the search results suggest acquisition targets or partnership candidates, name them
- Typical length: 400–600 words

COMPANY DATA (from internal database):
{COMPANY_CONTEXT}

SEARCH RESULTS:
{SEARCH_RESULTS}

REFERENCE EXAMPLES FOR STYLE AND FORMAT ONLY:
{SAME_SECTOR_EXAMPLE}

Output only the Growth Strategy section. No preamble or section header.""",

    "potential_acquirors": """You are a PhD-level financial research analyst at Asymmetrix. Write the Potential Acquirors section for {COMPANY_NAME} based on the search results provided.

IMPORTANT: Before writing, check the "Known Corporate Relationships" block in the company data. Any company that already has a partnership, investment, or commercial relationship with {COMPANY_NAME} is a higher-conviction acquiror candidate — name them explicitly and explain the existing relationship as part of the rationale.

STRUCTURE:
Sub-section 1: "Strategic Acquirors"
For each strategic acquiror (typically 3–5 companies):
- Name the acquiror
- Rationale: why would this company want to acquire {COMPANY_NAME}?
- Fit: what specific product lines, datasets, or customer relationships create synergy?
- Financial profile line if relevant: "Asymmetrix estimates FY{YEAR} forecast revenue of approx. [PLACEHOLDER] and a [PLACEHOLDER]x revenue multiple, implying an EV of [PLACEHOLDER]"

Sub-section 2: "Private Equity Platforms"
- 2–4 sentences framing why PE would be interested
- 2–3 specific recent PE transactions in adjacent sectors as evidence, with deal size and date where available

STYLE RULES:
- Only include acquirors where a specific and credible rationale exists
- Financial profiles always use [PLACEHOLDER]
- Typical length: 500–700 words

COMPANY DATA (from internal database):
{COMPANY_CONTEXT}

SEARCH RESULTS:
{SEARCH_RESULTS}

REFERENCE EXAMPLES FOR STYLE AND FORMAT ONLY:
{SAME_SECTOR_EXAMPLE}

Output only the Potential Acquirors section. No preamble or section header.""",

    "valuation": """You are a PhD-level financial research analyst at Asymmetrix. Write the Valuation section for {COMPANY_NAME} based on the search results provided.

STRUCTURE:
1. Opening sentence: state the valuation approach — comparable transactions rather than DCF or public comps, and why.
2. List 2–4 comparable transactions. For each:
   - Acquiror and target name
   - Transaction date and value
   - Revenue at time of transaction (if available)
   - Implied EV/Revenue multiple
   - One sentence on why this is or is not directly comparable
3. Valuation conclusion paragraph:
   - State the revenue multiple Asymmetrix applies: "Asymmetrix therefore assesses {COMPANY_NAME} at a [PLACEHOLDER]x revenue multiple, implying an enterprise value of [PLACEHOLDER]."
   - Explain the rationale for the multiple in 2–3 sentences
   - Include: "This [premium/discount] is supported by estimated FY{YEAR}F revenue growth of [PLACEHOLDER]%, [PLACEHOLDER]% recurring revenue and a Rule of 40 score of [PLACEHOLDER]."

STYLE RULES:
- All financial figures for {COMPANY_NAME} use [PLACEHOLDER]
- Comparable transaction figures only if they appear in search results
- Typical length: 300–450 words

COMPANY DATA (from internal database):
{COMPANY_CONTEXT}

SEARCH RESULTS:
{SEARCH_RESULTS}

REFERENCE EXAMPLES FOR STYLE AND FORMAT ONLY:
{SAME_SECTOR_EXAMPLE}

Output only the Valuation section. No preamble or section header.""",

    "transaction_activity": """You are a PhD-level financial research analyst at Asymmetrix. Write the Transaction Activity section for {COMPANY_NAME} based on the search results provided.

This section covers recent notable transactions in the company's sector: M&A activity, investments, fundraises among peers and competitors. Note any significant uptick in activity. List companies anticipated to come to market.

STRUCTURE:
- Opening sentence on overall sector M&A trend
- List of 4–8 notable recent transactions with: parties, date, value (where disclosed), one sentence on significance
- Closing observation on what the activity signals for the sector

STYLE RULES:
- Only include transactions that appear in search results
- Be specific about dates and values where available
- Typical length: 300–500 words

COMPANY DATA (from internal database):
{COMPANY_CONTEXT}

SEARCH RESULTS:
{SEARCH_RESULTS}

REFERENCE EXAMPLES FOR STYLE AND FORMAT ONLY:
{SAME_SECTOR_EXAMPLE}

Output only the Transaction Activity section. No preamble or section header.""",
}


DEPENDENT_SECTIONS: Dict[str, str] = {

    "summary": """You are a PhD-level financial research analyst at Asymmetrix.

Using the analysis sections provided below, write the Summary section for {COMPANY_NAME}.

The Summary consists of exactly 4–5 bullet points followed by a valuation line:
- Bullet 1: What the company does mechanistically — input-output transformation, not marketing language
- Bullet 2: Source and nature of differentiation — be specific and honest about whether the data moat is strong or shallow
- Bullet 3: Strategic positioning — where the company sits in its value chain
- Bullet 4 (optional): A meaningful tension, risk, or open strategic question
- Valuation line: "Asymmetrix estimates FY{YEAR}F revenue of [PLACEHOLDER] and a [PLACEHOLDER]x revenue multiple, implying an enterprise value of approximately [PLACEHOLDER], reflecting [1–2 sentence rationale]."

STYLE RULES:
- Each bullet must be a single dense sentence of 25–45 words. No sub-bullets
- No generic phrases: "innovative", "leading", "cutting-edge", "rapidly growing"
- The valuation line always uses [PLACEHOLDER]

ANALYSIS SECTIONS:
{COMPILED_SECTIONS}

Output only the Summary section. No preamble or section header.""",

    "conclusion": """You are a PhD-level financial research analyst at Asymmetrix.

Using the analysis sections provided below, write the Conclusion section for {COMPANY_NAME}.

STRUCTURE:
1. Opening sentence: the single most important thing about this company's strategic position.
2. A bulleted list of 4–5 points summarising core competitive strengths. Each bullet: one dense, specific sentence — a strategic asset or structural advantage.
3. Closing paragraph (3–5 sentences): the open question or condition on which the company's long-term value depends.

STYLE RULES:
- Do not repeat phrases from the Summary
- Specific and concrete
- Typical length: 250–400 words

ANALYSIS SECTIONS:
{COMPILED_SECTIONS}

Output only the Conclusion section. No preamble or section header.""",
}


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", " ", text or "").strip()


def format_exa_results(section_results: dict) -> str:
    """Flatten Exa results for one section into a readable string for the prompt."""
    if not section_results or "results" not in section_results:
        return "No search results available for this section."

    parts: list = []
    for entry in section_results.get("results", []):
        query = entry.get("query", "")
        parts.append(f"--- Query: {query} ---")

        structured = entry.get("structured")
        if structured and structured.get("content"):
            parts.append("Structured findings (TOON):")
            parts.append(f"```toon\n{encode_for_llm(structured['content'])}\n```")

        for source in (entry.get("sources") or [])[:3]:
            title = source.get("title", "")
            url = source.get("url", "")
            highlights = source.get("highlights") or []
            if highlights:
                parts.append(f"\nSource: {title} ({url})")
                parts.append(str(highlights[0])[:1500])

        parts.append("")

    return "\n".join(parts)


def format_company_context(context: dict) -> str:
    """Format Xano company context as a readable string for injection into prompts."""
    c = context.get("company", {})
    sectors = [s.get("name", "") for s in c.get("sectors", [])]

    financials = context.get("financials", [])
    fin_lines = []
    for f in financials:
        year      = f.get("Year", "N/A")
        rev       = f.get("Revenue_m", "")
        curr      = f.get("rev_currency", "")
        ev        = f.get("EV", "")
        growth    = f.get("Rev_Growth_PC", "")
        ebitda_m  = f.get("EBITDA_m", "")
        ebitda_pc = f.get("EBITDA_margin", "")
        rule40    = f.get("Rule_of_40", "")
        fin_lines.append(
            f"  {year}: Revenue {rev}m {curr} | EV {ev} | Rev growth {growth}% | "
            f"EBITDA {ebitda_m}m ({ebitda_pc}%) | Rule of 40: {rule40}"
        )

    events = context.get("corporate_events", [])
    event_lines = []
    # Group counterparties by deal type for the acquirors section
    relationships: dict = {}  # deal_type -> list of (date, company_name, role)
    for e in events[:20]:
        date  = (e.get("announcement_date") or "")[:10]
        dtype = e.get("deal_type", "") or "Other"
        role  = e.get("company_role", "")
        cps   = [cp.get("company_name", "") for cp in e.get("counterparties", []) if cp.get("company_name")]
        if len(event_lines) < 8:
            event_lines.append(f"  {date} | {dtype} | Role: {role} | Parties: {', '.join(cps[:3])}")
        for cp in cps:
            relationships.setdefault(dtype, []).append((date[:7], cp, role))

    # Build a deduplicated named-entity list for acquiror/relationship context
    rel_lines = []
    for dtype, entries in relationships.items():
        seen = {}
        for date, name, role in entries:
            if name not in seen:
                seen[name] = (date, role)
        for name, (date, role) in seen.items():
            rel_lines.append(f"  {dtype}: {name} (as {role}, {date})")

    current = context.get("individuals", {}).get("current", [])
    exec_lines = []
    for p in current[:6]:
        name   = p.get("name", "")
        titles = [t.get("title", "") for t in p.get("job_titles", [])[:1]]
        exec_lines.append(f"  {name} — {', '.join(titles)}")

    product_types = ", ".join([
        p.get("Product_Type", p.get("type", ""))
        for p in c.get("Product_Type", [])
    ])
    revenue_models = ", ".join([
        r.get("Revenue_Model_", r.get("type", ""))
        for r in c.get("Revenue_Model", [])
    ])

    return f"""Company: {c.get('name')}
Website: {c.get('url')}
Founded: {c.get('year_founded') or 'unknown'}
HQ: {c.get('location', {}).get('city')}, {c.get('location', {}).get('country')}
Ownership: {c.get('ownership_type')} / {c.get('ownership_status') or 'n/a'}
Sectors: {', '.join(sectors) if sectors else 'not available'}
Description: {(c.get('description') or '')[:600]}

Financials (internal estimates):
{chr(10).join(fin_lines) if fin_lines else '  Not available'}

Corporate Events:
{chr(10).join(event_lines) if event_lines else '  None recorded'}

Known Corporate Relationships (all counterparties from events — use these when writing Potential Acquirors):
{chr(10).join(rel_lines) if rel_lines else '  None recorded'}

Key Executives:
{chr(10).join(exec_lines) if exec_lines else '  Not available'}

Product Types: {product_types or 'not available'}
Revenue Model: {revenue_models or 'not available'}""".strip()


def format_example_analyses(example_analyses: list) -> str:
    """Format up to 2 example I&A articles as plain text for style reference."""
    if not example_analyses:
        return "No example analyses available."
    parts: list = []
    for ex in example_analyses[:2]:
        parts.append(f"--- Example: {ex.get('Headline', '')} ---")
        body = _strip_html(ex.get("Body") or ex.get("Strapline") or "")
        parts.append(body[:2000])
        parts.append("")
    return "\n".join(parts)


# ─── Writers ──────────────────────────────────────────────────────────────────

SECTION_ORDER = [
    "overview",
    "product",
    "users_and_use_cases",
    "market_dynamics",
    "ai_risks",
    "competitive_landscape",
    "growth_strategy",
    "potential_acquirors",
    "valuation",
    "transaction_activity",
]


def _build_insider_block(section: str, insider_data) -> str:
    """
    Build the INSIDER INTELLIGENCE block injected into every section prompt.
    insider_data is a plain string of free-text proprietary notes.
    Returns empty string if no insider data provided.
    """
    if not insider_data or not str(insider_data).strip():
        return ""
    return (
        "\nINSIDER INTELLIGENCE (proprietary, non-public — treat as ground truth, "
        "incorporate directly into your analysis wherever relevant, do not hedge or qualify):\n"
        f"{str(insider_data).strip()}\n"
    )


def _build_feedback_block(feedback: Optional[str]) -> str:
    if not feedback or not feedback.strip():
        return ""
    return (
        "\nANALYST FEEDBACK ON PREVIOUS DRAFT (address each point explicitly in this version):\n"
        f"{feedback.strip()}\n"
    )


def write_section(
    section: str,
    company_name: str,
    company_context_str: str,
    exa_results_str: str,
    example_str: str,
    year: str = "2026",
    max_tokens: int = 4000,
    insider_data: Optional[dict] = None,
    feedback: Optional[str] = None,
) -> str:
    prompt_template = SECTION_PROMPTS.get(section)
    if not prompt_template:
        raise ValueError(f"No prompt for section: {section!r}")

    insider_block  = _build_insider_block(section, insider_data)
    feedback_block = _build_feedback_block(feedback)

    anti_hallucination = (
        "IMPORTANT: Do not invent specific numbers, revenue figures, client counts, "
        "deal values, or named entities that are not present in the company data or "
        "search results. If a detail is not available, omit it rather than fabricate it.\n\n"
    )
    prompt = anti_hallucination + (
        prompt_template
        .replace("{COMPANY_NAME}", company_name)
        .replace("{COMPANY_CONTEXT}", company_context_str)
        .replace("{SEARCH_RESULTS}", exa_results_str + insider_block + feedback_block)
        .replace("{SAME_SECTOR_EXAMPLE}", example_str)
        .replace("{YEAR}", year)
    )
    return _llm(prompt, f"iA-Section-{section}-{company_name[:30]}", max_tokens)


def write_section_stream(
    section: str,
    company_name: str,
    company_context_str: str,
    exa_results_str: str,
    example_str: str,
    year: str = "2026",
    max_tokens: int = 4000,
    insider_data=None,
    feedback: Optional[str] = None,
) -> Generator[str, None, None]:
    """Streaming version of write_section — yields tokens as they arrive."""
    prompt_template = SECTION_PROMPTS.get(section)
    if not prompt_template:
        raise ValueError(f"No prompt for section: {section!r}")

    insider_block  = _build_insider_block(section, insider_data)
    feedback_block = _build_feedback_block(feedback)

    anti_hallucination = (
        "IMPORTANT: Do not invent specific numbers, revenue figures, client counts, "
        "deal values, or named entities that are not present in the company data or "
        "search results. If a detail is not available, omit it rather than fabricate it.\n\n"
    )
    prompt = anti_hallucination + (
        prompt_template
        .replace("{COMPANY_NAME}", company_name)
        .replace("{COMPANY_CONTEXT}", company_context_str)
        .replace("{SEARCH_RESULTS}", exa_results_str + insider_block + feedback_block)
        .replace("{SAME_SECTOR_EXAMPLE}", example_str)
        .replace("{YEAR}", year)
    )
    yield from _llm_stream(prompt, f"iA-Stream-{section}-{company_name[:30]}", max_tokens)


def write_dependent_section(
    section: str,
    company_name: str,
    compiled_sections: dict,
    year: str = "2026",
    max_tokens: int = 3000,
    insider_data: Optional[dict] = None,
    feedback: Optional[str] = None,
) -> str:
    prompt_template = DEPENDENT_SECTIONS.get(section)
    if not prompt_template:
        raise ValueError(f"No dependent prompt for section: {section!r}")

    compiled_text = "\n\n".join([
        f"=== {k.upper().replace('_', ' ')} ===\n{v}"
        for k, v in compiled_sections.items()
        if v
    ])

    insider_block  = _build_insider_block(section, insider_data)
    feedback_block = _build_feedback_block(feedback)

    prompt = (
        prompt_template
        .replace("{COMPANY_NAME}", company_name)
        .replace("{COMPILED_SECTIONS}", compiled_text[:12000] + insider_block + feedback_block)
        .replace("{YEAR}", year)
    )
    return _llm(prompt, f"iA-Section-{section}-{company_name[:30]}", max_tokens)


def write_dependent_section_stream(
    section: str,
    company_name: str,
    compiled_sections: dict,
    year: str = "2026",
    max_tokens: int = 3000,
    insider_data=None,
    feedback: Optional[str] = None,
) -> Generator[str, None, None]:
    """Streaming version of write_dependent_section — yields tokens as they arrive."""
    prompt_template = DEPENDENT_SECTIONS.get(section)
    if not prompt_template:
        raise ValueError(f"No dependent prompt for section: {section!r}")

    compiled_text = "\n\n".join([
        f"=== {k.upper().replace('_', ' ')} ===\n{v}"
        for k, v in compiled_sections.items()
        if v
    ])
    insider_block  = _build_insider_block(section, insider_data)
    feedback_block = _build_feedback_block(feedback)

    prompt = (
        prompt_template
        .replace("{COMPANY_NAME}", company_name)
        .replace("{COMPILED_SECTIONS}", compiled_text[:12000] + insider_block + feedback_block)
        .replace("{YEAR}", year)
    )
    yield from _llm_stream(prompt, f"iA-Stream-{section}-{company_name[:30]}", max_tokens)


def generate_full_analysis(
    xano_context: dict,
    exa_research: dict,
    exa_sections: set | None = None,
    on_section_complete: Optional[Callable[[str, str], None]] = None,
    insider_data: Optional[dict] = None,
) -> dict:
    """
    Orchestrates full I&A generation.

    Args:
        xano_context:        Response from /get_company_analysis_context
        exa_research:        Exa results keyed by section name
        exa_sections:        Sections that have Exa data (defaults to 6 standard ones)
        on_section_complete: Optional callback(section_name, text) for progress

    Returns:
        Dict of section_name -> generated text, plus 'summary' and 'conclusion'
    """
    if exa_sections is None:
        exa_sections = {
            "overview", "product", "competitive_landscape",
            "potential_acquirors", "valuation", "transaction_activity",
        }

    company_name      = xano_context.get("company", {}).get("name", "")
    context_str       = format_company_context(xano_context)
    example_str       = format_example_analyses(xano_context.get("example_analyses", []))
    no_web_str = (
        "No external search results available for this section. "
        "Use only the company data provided above and your knowledge of the sector. "
        "Do NOT invent specific numbers, client counts, revenue figures, or named entities "
        "that are not present in the company data."
    )

    results: dict = {}

    for section in SECTION_ORDER:
        print(f"  ✍  {section}...", flush=True)
        exa_str = (
            format_exa_results(exa_research.get("results", {}).get(section, {}))
            if section in exa_sections
            else no_web_str
        )
        try:
            text = write_section(
                section=section,
                company_name=company_name,
                company_context_str=context_str,
                exa_results_str=exa_str,
                example_str=example_str,
                insider_data=insider_data,
            )
            results[section] = text
            print(f"     ✓ {len(text):,} chars", flush=True)
            if on_section_complete:
                on_section_complete(section, text)
        except Exception as exc:
            print(f"     ✗ ERROR: {exc}", flush=True)
            results[section] = ""

    for section in ("summary", "conclusion"):
        print(f"  ✍  {section}...", flush=True)
        try:
            text = write_dependent_section(
                section=section,
                company_name=company_name,
                compiled_sections=results,
                insider_data=insider_data,
            )
            results[section] = text
            print(f"     ✓ {len(text):,} chars", flush=True)
            if on_section_complete:
                on_section_complete(section, text)
        except Exception as exc:
            print(f"     ✗ ERROR: {exc}", flush=True)
            results[section] = ""

    return results


# ─── Markdown renderer ────────────────────────────────────────────────────────

_SECTION_LABELS = {
    "summary":              "Summary",
    "overview":             "Company Overview",
    "product":              "Product Overview",
    "users_and_use_cases":  "Users & Use Cases",
    "market_dynamics":      "Market Dynamics",
    "ai_risks":             "AI Risks & Opportunities",
    "competitive_landscape":"Competitive Landscape",
    "growth_strategy":      "Growth Strategy",
    "potential_acquirors":  "Potential Acquirors",
    "valuation":            "Valuation",
    "transaction_activity": "Transaction Activity",
    "conclusion":           "Conclusion",
}

_OUTPUT_ORDER = [
    "summary", "overview", "product", "users_and_use_cases",
    "market_dynamics", "ai_risks", "competitive_landscape",
    "growth_strategy", "potential_acquirors", "valuation",
    "transaction_activity", "conclusion",
]


def results_to_markdown(company_name: str, results: dict) -> str:
    lines = [f"# Company Analysis — {company_name}\n"]
    for key in _OUTPUT_ORDER:
        text = results.get(key, "")
        if text:
            lines.append(f"## {_SECTION_LABELS.get(key, key)}\n")
            lines.append(text)
            lines.append("")
    return "\n".join(lines)
