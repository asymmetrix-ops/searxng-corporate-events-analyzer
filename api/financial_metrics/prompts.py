"""LLM prompts. Two calls: (1) extract disclosed facts from search snippets, (2) propose judgment inputs.
V2 adds: analyst context (pre-run chat) injected into both, a context extractor, and a refine prompt (post-run chat)."""

PROMPT_VERSION = "fin-metrics-v2.0"


FACTS_PROMPT = """You extract DISCLOSED financial facts about a company from web search snippets.

Company: {name}
Known description: {description}
Financial year of interest: FY{year}
{analyst_context}
Rules:
- Use ONLY figures explicitly stated in the snippets below or in the ANALYST CONTEXT above. Never infer, never use memory.
- ANALYST CONTEXT comes from a trusted human analyst (interview, news, deal documents). Treat a figure stated there as disclosed (url "analyst"), and honour any instruction in it to ignore certain years or figures.
- If a figure is not stated, return null for it.
- GMV, AUM, trading volume, cumulative funding and valuation of a different company are NOT revenue.
- A growth statement like "revenue grew 6x" or "grew sixfold" -> ltm_growth_multiple = 6. "up 40%" -> 1.4.
- revenue must be the company's own or a credible-press-reported figure for FY{year}; estimates from aggregators (Growjo, Zoominfo, Craft, Owler, etc.) must be null.
- Every extracted figure needs the url of the snippet it came from.
- Amounts in millions of the stated currency (ISO code).

Return ONLY JSON:
{{
 "reporting_currency": "ISO code or null",
 "fy_end_month": "month name or null",
 "revenue": {{"value_m": number, "currency": "ISO", "year": number, "url": "..."}} or null,
 "ltm_growth_multiple": {{"value": number, "url": "..."}} or null,
 "employees": {{"value": number, "date": "YYYY-MM", "url": "...", "from_company": true if the company itself (website, press release/boilerplate, filing) states it, false for aggregators/directories}} or null,
 "clients": {{"value": number, "url": "..."}} or null,
 "ev_m": {{"value": number, "currency": "ISO", "url": "..."}} or null,
 "latest_round": {{"amount_m": number, "currency": "ISO", "date": "YYYY-MM-DD", "post_money_m": number or null, "url": "..."}} or null,
 "total_funding_m": number or null,
 "ownership_note": "string or null",
 "pricing_note": "string or null"
}}

Snippets:
{snippets}
"""

JUDGMENT_PROMPT = """You are a financial research analyst proposing INPUT ASSUMPTIONS for a deterministic valuation model. You do not compute final metrics; you choose inputs and justify them briefly.

Company: {name}
Country/HQ: {country}
Ownership type (DB): {ownership}
Year founded: {founded}
Description: {description}
Reporting currency: {currency}
Financial year: FY{year}
LinkedIn employees (DB): {li_emp}, 1-year growth: {li_growth}%
Employees used: {employees}   Clients used (may be null): {clients}
Disclosed facts (found on the web): {facts}
Reviewer overrides: {overrides}
Existing database events: {events}
{analyst_context}

Choose values with these house heuristics:
- Revenue per FTE (run-rate, thousands of {currency}): young SME-weighted SaaS 80-100; mature enterprise software/data 170-230; services-heavy lower. Give [low, high].
- client_profile: "sme_mix" if clients are mostly small/mid businesses and a minority enterprise/public (the model then applies fixed house values for ACV, upsell, cross-sell and price increase — you only classify); "enterprise" if clients are mostly large institutions.
- For sme_mix also give: seat_or_tier_pricing (bool), addon_or_geo_count (number of add-on products or new geographies), incumbent_prices_rising (bool).
- Client mix (enterprise profile only): smb_share_pct of clients are SME (acv ~7-9k in EUR terms, scale to {currency}); the rest enterprise/public/international (acv ~20-25k). Use smb_acv_k / ent_acv_k in thousands of {currency}. Scale ACV to the real client type: SME software ~7-9k, but institutional/enterprise clients (banks, asset managers, hedge funds) pay hundreds of thousands to millions per year (e.g. ent_acv_k 1000-9000). If "Clients used" is null you MUST give a numeric clients_estimate (e.g. from product tiers, customer logos, AUM served).
- subscription_pct: share of revenue that is recurring.
- churn_pct: 8 for a young, SME-weighted, sticky product; lower (3-5) for enterprise books of record.
- upsell_pct: 15 if seat/tier pricing, lower (3-8) otherwise; cross_sell_pct: 10 for 3+ add-ons or new geographies, 5 for 1-2; price_increase_pct: 3 if incumbent prices rise, else 2.
- new_client_growth_pct: growth from new clients (used only when no total growth was disclosed).
- ebitda_margin_pct: profitable-company margin (15-40 for mature data/software). The model overrides it with a headcount cost build for young venture-backed companies.
- Do not invent figures that contradict the disclosed facts.

Return ONLY JSON:
{{
 "smb_share_pct": number, "smb_acv_k": number, "ent_acv_k": number,
 "client_profile": "sme_mix" or "enterprise", "seat_or_tier_pricing": true/false, "addon_or_geo_count": number, "incumbent_prices_rising": true/false,
 "clients_estimate": number or null,
 "fte_rev_band_k": [low, high],
 "subscription_pct": number, "churn_pct": number,
 "upsell_pct": number, "cross_sell_pct": number, "price_increase_pct": number,
 "new_client_growth_pct": number,
 "ebitda_margin_pct": number,
 "rationale": {{"revenue": "...", "subscription": "...", "retention": "...", "expansion": "...", "ebitda": "..."}},
 "analyst_summary": "3-5 plain-English sentences for a non-technical manager: what the business is, which facts are best supported, which numbers are shakiest. Do NOT quote revenue, EV or valuation figures (the table shows them) and avoid jargon",
 "contradictions": ["any conflicts between DB data and the web facts"]
}}
"""


CONTEXT_PROMPT = """An analyst gave notes before a financial-metrics run for {name} (FY{year}). Extract only HARD figures they state for this company and year, as overrides, and any instruction to ignore data.

Notes (chronological):
{context}

Return ONLY JSON:
{{
 "overrides": {{"revenue_m": number or null, "ev_m": number or null, "employees": number or null, "clients": number or null,
               "churn_pct": number or null, "ebitda_margin_pct": number or null, "currency": "ISO code or null"}},
 "ignore": ["short description of anything to disregard, e.g. 2023 figures"],
 "summary": "one short sentence describing what the analyst added, e.g. Revenue based on CEO interview, Oct 2026"
}}
Only set a value when the notes state it for FY{year} (revenue_m and ev_m in millions of the stated currency). Otherwise null.
"""

REFINE_PROMPT = """You help a research analyst correct estimated financial metrics for {name} (FY{year}, {currency}, amounts in millions unless stated).

Current proposed metrics (key | label | value | source):
{table}

Derived metrics are recalculated automatically from the others (do NOT set them unless the analyst gives an explicit figure): subscription_revenue_m, grr_pct, revenue_expansion_pct, nrr_pct, ebitda_m, ebit_m, rule_of_40, revenue_per_client, revenue_per_employee, and either (new_client_growth_pct or revenue_growth_pct) and (ev_m or revenue_multiple).

Conversation so far:
{history}

Analyst's new message:
{message}

Decide the MINIMUM set of metrics to change. Use only the keys listed above.
- "changes": metrics to set to a specific new value (value null clears it). Give a short factual "reason" for each, quoting the analyst's input.
- "recalculate": metric keys the analyst asked to recalculate without giving a figure.
- If the request is ambiguous or contradicts itself, change nothing and ask in "reply".
- If a stated figure is implausible, still apply it if the analyst clearly asked, but mention the concern in "reply".

Return ONLY JSON:
{{"reply": "1-3 plain sentences to the analyst", "changes": [{{"key": "...", "value": number or null, "reason": "..."}}], "recalculate": ["key"], "context_note": "short note on what basis the analyst added (or null)"}}
"""
