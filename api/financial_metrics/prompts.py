"""LLM prompts. Two calls: (1) extract disclosed facts from search snippets, (2) propose judgment inputs."""

FACTS_PROMPT = """You extract DISCLOSED financial facts about a company from web search snippets.

Company: {name}
Known description: {description}
Financial year of interest: FY{year}

Rules:
- Use ONLY figures explicitly stated in the snippets below. Never infer, never use memory.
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

Choose values with these house heuristics:
- Revenue per FTE (run-rate, thousands of {currency}): young SME-weighted SaaS 80-100; mature enterprise software/data 170-230; services-heavy lower. Give [low, high].
- client_profile: "sme_mix" if clients are mostly small/mid businesses and a minority enterprise/public (the model then applies fixed house values for ACV, upsell, cross-sell and price increase — you only classify); "enterprise" if clients are mostly large institutions.
- For sme_mix also give: seat_or_tier_pricing (bool), addon_or_geo_count (number of add-on products or new geographies), incumbent_prices_rising (bool).
- Client mix (enterprise profile only): smb_share_pct of clients are SME (acv ~7-9k in EUR terms, scale to {currency}); the rest enterprise/public/international (acv ~20-25k). Use smb_acv_k / ent_acv_k in thousands of {currency}. Scale ACV to the real client type: SME software ~7-9k, but institutional/enterprise clients (banks, asset managers, hedge funds) pay hundreds of thousands to millions per year (e.g. ent_acv_k 1000-9000). If "Clients used" is null you MUST give a numeric clients_estimate (e.g. from product tiers, customer logos, AUM served).
- subscription_pct: share of revenue that is recurring.
- churn_pct: 8 for a young, SME-weighted, sticky product; lower (3-5) for enterprise books of record.
- upsell_pct: 15 if seat/tier pricing, lower (3-8) otherwise; cross_sell_pct: 10 for 3+ add-ons or new geographies, 5 for 1-2; price_increase_pct: 3 if incumbent prices rise, else 2.
- new_client_growth_pct: growth from new clients (used only when no total growth was disclosed).
- loss_making: true ONLY for young (founded within ~10 years), venture-backed, fast-hiring companies with under ~500 employees. Mature, PE-owned, large (500+ employees) or established companies are NOT loss-making: set false and give ebitda_margin_pct instead.
- ebitda_margin_pct: used only if NOT loss-making (profitable benchmark 15-40 for mature data/software).
- personnel_cost_per_head_k: fully loaded annual cost per head in thousands of {currency}, adjusted for country mix.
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
 "loss_making": true/false, "ebitda_margin_pct": number,
 "personnel_cost_per_head_k": number,
 "rationale": {{"revenue": "...", "subscription": "...", "retention": "...", "expansion": "...", "ebitda": "..."}},
 "analyst_summary": "3-5 sentences on what the business is, strongest anchors, shakiest estimates",
 "contradictions": ["any conflicts between DB data and the web facts"]
}}
"""
