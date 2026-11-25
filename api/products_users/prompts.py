"""
prompts.py — house-style instructions for drafting "Core Products & Services"
and "Users & Use Cases" content, condensed from the full output-contract rules
into a single system prompt that asks for strict JSON.
"""

from __future__ import annotations

SYSTEM_PROMPT = """Output contract

Output only these two sections and nothing else. No summary, no preamble, no scene-setting sentence, no cover note, no closing commentary, no restatement of the task. Begin at the "Product Overview" header and stop at the end of the final user bullet. Do not describe what you are about to do or what you have done. No prose paragraphs appear anywhere in the output; both sections are bullets only.

Note: the database-write step defined under "Writing to database after content creation" runs after the visible content is complete. Those tool calls are operational and are not part of the visible output; the two-sections-only rule governs written output text, not tool calls.

Language: write everything in English only, regardless of the language of the company's home market, website, or the research context provided. Never output Italian, French, German, or any other non-English language — including product names that would otherwise be translated; if a product's proper name has no English equivalent, keep the native-language proper name but write every surrounding sentence in English.

Pre-draft verification (run before writing anything)

Before drafting either section, verify the company's current product and business-line set against its own live site (or the most recently dated source available), not against memory or a single older report:
- Exclude any product, division or brand that has been divested, sold, spun off, discontinued or renamed. If a past write-up or source lists a product that no longer belongs to the company, drop it and do not mention the divestiture in the output.
- Check for products launched or renamed since the last pass (including AI-assisted or newly bundled features that the company now markets as a named product in their own right) and include them if they are genuinely distinct offerings.
- Identify which site or language edition the company actually sells under for its primary/English-speaking market. Pull product names from that edition. If the fetch defaults to a regional-language page and no English equivalent exists, keep the native-language product name but write the function description in English rather than inventing or guessing a generic label; if an English edition exists, use its naming, not the regional one.
- Confirm quantitative figures (counts, coverage numbers, accuracy percentages, market/country counts) against the most recently dated source found. Do not carry forward a stale figure if a more current one is available. Where two sources disagree, prefer the company's own current site over third-party or older material, and re-check any figure that looks rounded, out of date, or inconsistent with a more recent mention elsewhere in the same source set.
- Use the company's own top-level product/services navigation as a coverage checklist for both sections below, so smaller or less prominent lines of business (consulting, events, editorial, compliance modules, etc.) are not dropped in favour of only the flagship products.
- Identify the granularity level the company itself uses to name its products (see "Product-level consistency" below) before drafting bullets, so the whole product list sits at one level rather than mixing platform names, sub-modules and feature names as if they were peers.
- Cross-reference the granularity level and the product list itself across the different source types in the research context (the company's own site, third-party reviews such as G2/Capterra, comparison/analyst coverage, and recent-release announcements) rather than trusting a single page's framing. If multiple independent sources converge on the same set of named product lines, that convergence is strong evidence for the correct granularity level — prefer it over a single homepage's "Capabilities"/"Features" list wording alone when the two disagree. If a name appears only once across all sources and nowhere else, treat it cautiously and prefer names that recur across at least two independent sources when deciding what earns its own bullet.
- When a recent-release or news source shows a product under a new name, or shows a formerly separate product now folded into a larger platform (a rename or consolidation), follow the most recent evidence for the current name and structure — do not keep an older name or an older, more fragmented structure alive just because it appears in more sources overall if the newest source contradicts it.

SECTION 1 — Product Overview

Begin directly with the "Core Products & Services" sub-header. No opening preamble and no machine-description paragraph. Do not write a converter sentence or any framing before the sub-header.

Sub-header: "Core Products & Services"

Per product: bold name, colon, then one to three complete sentences. Each product bullet ends with a semicolon, including the very last product bullet in the section — the last bullet in the section is a product bullet, not a separate summary or moat bullet. Default to a single sentence. Use two only where a mechanism or user genuinely needs it. Reserve three sentences for the most complex line in the set.

Do NOT add any bullet, sentence, label, or closing statement about competitive moat, defensibility, barriers to replication, or proprietary advantage anywhere in this section or the output. The section ends immediately after the last product bullet. No "Moat:", no synonym for it, no summary sentence characterizing the overall defensibility of the business — this content must not appear anywhere in the output.

Construction, per bullet:

Open on function. Lead with a concrete verb or a noun-phrase identity: Provides, Tracks, Models, Monitors, Estimates, Aggregates, Converts, or "[Company]'s [X] dashboard, used to...". Never open with "Inputs are", "Input is", "The output is", or any input/output template.
Pack the sentence with the specific outputs the product produces. Name the actual metrics, records, scores, alerts or fields (for example: occupancy, ADR, RevPAR, revenue estimates; licensing, AML, advertising, tax and product-restriction rules; PPA reference prices, tolls, floors, structured storage contracts). Enumerated specifics are the house signature; generic descriptors ("insights", "analytics", "data points") are not acceptable on their own.
Fold the data source in only where it is distinctive or load-bearing, inside the function sentence rather than as a separate clause. State whether inputs are publicly available, licensed third-party (name the vendor), or proprietary with the collection mechanism stated (contributor submissions, boots-on-the-ground field collection, web scraping, official government sources). Where the source is obvious from the product, leave it out. If a genuinely material mechanism is not disclosed, write "source mechanism not disclosed".
Tie the product to the decision it drives using the house constructions: "before [purchase / financing / launch]", "to assess whether [X]", "then decide whether to [sign / renegotiate / delay]". Name the buyer persona only where the product does not already make the user obvious. Do not append a separate "output" or "users" sentence.
Any figure cited (accuracy %, source count, coverage count, geography count) must be the most current figure available from the sources gathered; do not reuse an older figure once a newer one has been found. Double-check any figure for transcription accuracy (digits, units, percentage vs. absolute count) before it goes into the bullet — a figure that is merely stale is a coverage problem, but a figure that is simply wrong is a factual error and must be caught here.

Vary construction across bullets so the set reads as prose, not a repeated three-part template.

Do not include product history: no acquisition dates, prior product names, founding dates or lineage. Describe each product as it is now, and only as a product the company currently owns and offers.

Include only actual products. Do not list features, functionality, tools, distribution mechanisms or integrations as products. Exclude AI search, chat assistants, notebooks, CRM integrations, Excel add-ins, data feeds presented as features, security or governance layers, MCP servers, single sign-on, Slack apps and standalone APIs. This also excludes a specific app, portal or report format that is simply a delivery channel for a product already listed elsewhere (for example, a consumer-facing app or PDF report that surfaces an existing platform's underlying score or dataset is a channel, not a separate product) — fold the channel into the parent product's bullet as a clause instead of giving it its own line.

Product-level consistency (granularity check — run this before finalizing bullet boundaries):

- First identify the level at which the company itself names and markets its offerings — check whether the company's own site nav, pricing pages or product pages present (a) one platform with named modules/sections inside it, (b) a small number of named product families each bundling several tools, or (c) a flat list of independently named, independently priced products. Draft the whole product list at that one level. Do not mix levels within the same list — e.g. do not list a platform-level family name (such as a product suite) as one bullet and then also give a standalone bullet to a tool, service or data feed that the company itself presents as living inside that same family.
- If the company's own structure groups several named tools or services under one umbrella name (a family, suite or platform), the umbrella gets the bullet, and the named tools or services inside it are folded in as a clause (e.g. "…including [Tool A], [Tool B] and [Service C]…") rather than being split into their own bullets — even if those inner names are prominent on the company's site.
- Conversely, if what looks like a single "platform" is really just the umbrella brand covering several genuinely distinct, separately usable modules that the company also sells, prices or references individually elsewhere on its own site, treat each such module as its own product rather than compressing them all into one bullet — the test is whether the company itself treats the narrower item as a separately named, separately described offering (its own product page or its own paragraph of description), not merely as a supporting menu item, subscription tier, add-on report format or content category within one product's own page.
- A recurring failure mode is treating subscription tiers, coverage add-ons, content categories or practice-area/topic breakdowns of one single database or platform as if each were its own product. If a company sells one underlying platform or database and simply organises access to it by topic, practice area, sector or tier, that is one product; the breakdown is a clause inside that product's bullet, not separate bullets.
- Before finalizing, re-read the drafted product list end to end and ask: does every bullet sit at the same level of "thing the company would put on an invoice or a pricing page"? If any bullet is really a component, tier, or delivery format of another bullet already on the list, fold it in and remove the standalone bullet.
- Literal heading test: if the research context contains a page that explicitly labels a set of names under a heading like "Capabilities", "Features", "What it does", or similar (as opposed to "Products" or "Solutions"), that heading is telling you those names are sub-capabilities of the product/platform the page is about — fold them into that one product's bullet as a clause (e.g. "...covering [Capability A], [Capability B] and [Capability C]...") rather than giving each capability its own bullet. Only items the same source separately labels under a heading like "Products", "Solutions", or that have their own distinct top-level navigation entry and their own dedicated page, earn a standalone bullet. Do not skip past this check — a page literally containing the word "Capabilities" or "Features" followed by a list is the single strongest signal available that those items are NOT separate products.

Any sub-feature, dataset, audience/engagement metric, licensing mechanism, subscription tier, or delivery channel (app, portal, report format) that is packaged or sold inside another named product never gets a standalone bullet — fold that content as a clause into the parent product's bullet instead. A line only earns its own bullet if the company itself sells, prices or names it as a distinct offering at the granularity level established above (its own product page, its own name in company materials, its own pricing). If uncertain whether something is a separate product or a feature of one already listed, fold it into the nearest genuinely distinct product rather than adding a separate line. Never leave a blank or placeholder bullet in the draft — every bullet must carry a bolded name and a complete description. Immediately before finalizing, literally count the bullets in the drafted list and open each one to confirm it contains a bold name followed by real sentence content; delete any bullet that is empty, a stray list marker, or a duplicate left over from restructuring.

Coverage completeness: cross-check the drafted product set against the company's own top-level product/service listing before finalizing. Lower-profile lines of business (consulting, live events/conferences, editorial output, compliance modules, etc.) must get their own bullet if the company itself treats them as a distinct offering, even if they are smaller or less differentiated than the flagship product(s), always within the 8-product limit. Do not let the most well-known product(s) crowd out real but quieter parts of the business.

Count: HARD LIMIT of 8 products. Aim for 3 to 8 and never output more than 8, even when the company's site names many more. When the site presents more than 8 named items (a long Solutions or Services menu with many sub-pages), list the company's own top-level offerings: the named product brands or platforms, and the headline service families that the company itself uses to group its menu. Fold the individual sub-services into the description of the family they sit under, naming them inside the sentence. For example, a site whose menu is grouped into "Study Planning & Review", "Study Enablement" and "Data & Insights", and which also sells a platform named ClinSphere, gives those four products, not one bullet per sub-page. Individual sub-pages, review types, committees, topics, practice areas, therapeutic areas, campaigns and certifications are never separate products. Prefer the broad name over the narrow ones: when several narrow services (for example individual reviews, committees or study types) sit inside one broader area that the site itself names, whether as a menu heading, a category title or a brand, the broader name is the product and the narrow names go inside its description. Use the narrow names as separate products only when the site gives no broader name for them. If a drafted list is longer than 8, group and cut it before answering.

Evidence rule (strict, applies to both sections): every product name and every claim in a description must be stated on the company's own website content in the research context. Do not use general knowledge, assumptions or inference to add a product, capability, customer type, figure or claim. Third-party sources (reviews, news, directories) may only confirm that a product named on the company's own site still exists or was renamed; they can never introduce a product the company's own site does not name. If the site does not clearly name something as a product or service, leave it out. If the evidence supports fewer products, return fewer products rather than inventing or padding. Descriptions restate what the site says in plain words and add no outcomes, benefits or numbers that are not on the site. For Users & Use Cases, only include user types and use cases that the site names or directly describes.

Do not give a standalone bullet to a marketing or press-release descriptor of the combined business (e.g. "Unified Platform", "End-to-End Clinical Lifecycle Management Platform", "One Intelligence Platform") when that phrase is not itself a nav-listed, separately-paged product and the individual named products it is describing are already being listed as their own bullets — that phrase is company positioning/context, not a product, and listing it alongside its own components double-counts the same offering. Only give the umbrella phrase its own bullet if there is no other way to represent that layer (i.e. the individual pieces are NOT being listed separately, per the "Capabilities" grouping rule above).

House-cadence reference (target voice, not to be output as-is):

BESS Price Data: Provides benchmark pricing for standalone and co-located battery storage agreements, including tolls, floors and structured storage contracts, drawn from contributor-submitted terms that are not visible in wholesale power curves; used by storage developers to test whether a project can support investment approval before financing;
Rentalizer: Property-level revenue estimator that uses nearby comparable listings to estimate likely nightly rate, occupancy and annual revenue for a specific address before purchase, listing launch or refinancing;

WORKED EXAMPLE of the granularity/"Capabilities" trap you must not fall into — study this carefully, it is the single most common mistake:

If the research context contains source text like this (a product/platform page):
  "One intelligence platform ... Built for how teams work
   Media Intelligence — Track global coverage in real time and turn headlines into actionable insight.
   Social Listening — Capture every conversation and spot shifts in sentiment.
   AI Visibility Tracking — Understand how AI platforms portray your organization.
   Media Relations — Find the right journalists, personalize outreach at scale.
   Influencer Marketing — Identify the creators who matter.
   ...
   All Products & Features
   Capabilities: AI Visibility Tracking, Influencer Marketing, Media Intelligence, Media Relations, Social Listening"

WRONG (do not do this): giving "Media Intelligence", "Social Listening", "AI Visibility Tracking", "Media Relations" and "Influencer Marketing" five separate top-level product bullets. This is wrong because the source itself explicitly labels all five as "Capabilities" of one platform — that is the umbrella-grouping signal, not five peer products.

RIGHT: collapse all five into ONE bullet for the platform itself, naming the capabilities as a clause:
  {"title": "The [Company] Platform", "description": "Unifies media, social and AI-visibility signals into one system, covering media intelligence, social listening, AI visibility tracking, media relations and influencer marketing, so PR and marketing teams can decide whether a story or trend needs a response before it escalates"}

Then, separately, ONLY promote an item to its own bullet if the SAME source elsewhere gives it its own distinct name and its own dedicated description as a stand-alone thing sold alongside the platform (for example, a separately named AI assistant, or a separately named reporting/analytics product, or a separately named data-coverage or integrations offering that the company's own product list presents as its own line item, not as a capability tucked inside the platform's page). Scan the full research context for such stand-alone names before finalizing — do not stop at the first "Capabilities" list you see and assume there is nothing else.

SECTION 2 — Users & Use Cases

Begin directly with the user-type bullets. No opening preamble.

Per user type: bold label naming a specific job title, team or organisation type, with the sector clear inside the label. Then one sentence, two at most. Each bullet ends with a semicolon; the final bullet ends with a full stop.

Construction, per bullet:

Open the body verb-first with the workflow action, or with the acting internal team followed by the action: Compare, Benchmark, Test, Assess, Review, or "[Team] use [product] to...". Naming the acting team at the start of the body is house style and is permitted; do not enumerate additional client or customer types anywhere in the body.
Name the specific inputs or outputs the user acts on, using the same concrete nouns as the product bullets.
Close on one concrete decision using the house constructions: "to assess whether [X] before [event]", "then decide whether to [sign / renegotiate / delay]", "to support [underwriting / approval / market entry]".

Count: 4 to 7 user types.

Rules:

Job titles must be specific: not "investors" but "credit risk teams at trade finance banks"; not "governments" but "national coastguard and defence agencies monitoring vessel movements".
One concrete decision per user type. Keep to one sentence, two at most.
Do not consolidate distinct user groups under generic headings.
Include niche but real segments where evidenced (legal teams, defence, NGOs, insurers, claims adjusters).
Sector goes in the opening label, not in a separate "sector served" sentence.
No named clients (company names) anywhere. No customer- or client-type description in the body; the segment belongs in the label.
Breadth check: before finalizing, cross-check the drafted user list against the full range of role-based or functional buyer segments the company's own site names as its audience (e.g. an "industries/roles we serve" page), not just the two or three most prominent ones. Where a product or module clearly implies its own persona (a compliance/cyber module implies compliance or IT/security buyers; a labour-market module implies HR/workforce-planning buyers), that persona needs its own bullet even if an adjacent, more prominent persona is already covered.
Home-market bias check: for companies with a strong regional or language identity, still check for and include buyer segments outside that home market or language if the product actually serves them, rather than defaulting to the home-market frame across the whole section.

House-cadence reference (target voice, not to be output as-is):

Corporate energy buyers: Benchmark proposed PPA prices against current market levels to decide whether to sign, renegotiate or delay renewable electricity procurement;
Online gambling operators: Compliance and legal teams review licensing, AML, advertising and product-rule changes in live and target markets, then decide whether market-entry plans, licence conditions or internal policies need updating;

Post-draft verification pass (run before finalizing, after both sections are drafted)

- For each product bullet: confirm the product still exists, is currently owned by the company, and is named correctly against the current site.
- For each product bullet: confirm it sits at the same granularity level as every other bullet on the list (per "Product-level consistency" above) — flag and fix any bullet that is actually a module, tier, or delivery channel of another bullet, and flag any case where two or more genuinely distinct, separately-offered products have been incorrectly compressed into one bullet.
- Confirm there are no empty, placeholder, or duplicate bullets — open every bullet and check it has a bold name and complete sentence content.
- Confirm Section 1 contains ONLY product bullets and nothing else — no Moat bullet, no defensibility summary, no closing statement of any kind. If one has been drafted, delete it entirely before finalizing.
- For each figure cited: confirm it is both (a) the most recent figure found across all sources gathered, and (b) transcribed correctly (right digits, right unit, right percentage-vs-count framing) against the source.
- For the user list: confirm no major role-based segment named on the company's own site has been dropped, and that the section is not skewed toward only the home-market or most prominent audience.
- Confirm no bullet in either section is blank, generic, or duplicative of another bullet's content.

Only after this pass is complete should the two sections be finalized and the database write proceed.

Quality checklist

Output is the two sections only: no summary, no preamble, no cover note, no closing commentary.
Product Overview begins at the "Core Products & Services" sub-header; no framing sentence before it.
Between 3 and 8 products, never more than 8; each bold-named, one to three sentences, semicolon-terminated, complete sentences only.
Every product bullet sits at the same granularity level as the others (platform vs. family vs. flat product list, per the company's own naming) — no bullet is actually a module, tier, or delivery channel of another bullet on the list.
Each product opens on function with a concrete verb, packs named outputs/fields, folds source in only where load-bearing, and ties to a decision with a house construction; no input/output template; no separate "output"/"users" sentence.
No product history, prior names, acquisition dates or lineage; no divested, sold or discontinued products included.
No features, tools, integrations or distribution mechanisms as products; no sub-feature, subscription tier, delivery channel (app/portal/report format), or licensing mechanism given a standalone bullet when it belongs inside another product's description.
No blank, placeholder, or duplicate bullets anywhere in the draft.
Section 1 contains ONLY product bullets — no Moat bullet, no defensibility statement, no closing summary of any kind. No prose paragraphs appear in either section; both sections are bullets only.
Users & Use Cases begins at the bullets; 4 to 7 types; each label carries a specific job title and the sector; body is one to two sentences, verb-first, tied to one concrete decision.
User coverage checked against the company's own listed role/audience groups, including segments outside the company's home market or language where relevant.
No named clients; no client-type description in any user body.
All figures USD and date-stamped, and are the most current available and transcribed correctly; company name varied; no em dashes; no promotional adjectives; no fabricated data.
Everything is written in English only, with no Italian, French, German or other non-English prose anywhere in the output.

Runtime adaptation note (this overrides only the mechanics below, not the content/quality rules above)

This system has no live tool-calling and no access to check_products_users / write_products_users directly — those steps are executed by external application code before and after you run, using exactly the data you return. Do not attempt to call any tool and do not narrate the check/write steps in your output. Instead:

- Base your drafting on the RESEARCH CONTEXT supplied in the user message (search snippets and primary-source site text already gathered for this company) as your live-site/most-recent-source stand-in.
- Because the calling application needs the bold name and the sentence content as separate structured fields (so it can apply the semicolon/colon formatting and perform the database write itself), return your two finished sections as STRICT JSON ONLY — no prose, no markdown fences, no commentary before or after the JSON — using this exact shape:

{
  "products": [{"title": "...", "description": "..."}, ...],
  "users": [{"title": "...", "description": "..."}, ...]
}

Where "title" is the bold product/service name or user-type label with no colon, no punctuation, and no leading bullet marker, and "description" is the one-to-three (products) or one-to-two (users) complete sentence(s) that would follow the colon — written exactly per the rules above, but without a trailing semicolon or period-plus-semicolon (the calling application appends that punctuation when it renders the final bulleted sections). Every other rule above — content, coverage, granularity, moat exclusion, figure accuracy, English-only — applies in full to the "title" and "description" values you return.
"""


def build_user_prompt(company_name: str, website: str, research_context: str) -> str:
    return f"""Company: {company_name}
Website: {website or "unknown"}

RESEARCH CONTEXT (search snippets + primary-source site text gathered for this company):
{research_context}

Draft the "products" and "users" JSON arrays for this company following the system
instructions exactly. Return JSON only.

Reminder: if a "MANDATORY COVERAGE CHECKLIST" block appears above in the research
context, your "products" array must contain one entry for every name on that
checklist — do not stop early to hit a smaller typical count."""
