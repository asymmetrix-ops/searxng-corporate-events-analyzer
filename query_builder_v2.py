"""
query_builder_v2.py — ASYMMETRIX Query V2 implementation (Proposals A–E).

Design rules
============
• searxng_analyzer.py is NEVER imported for mutation — only for read-only
  helper functions (search execution, LLM extraction, date validation).
• Each proposal is a standalone function; toggle independently.
• All hardcoded values live in config_v2.py — never inline here.
• Entry points:
    build_queries_v2(name, classification, options) → list[str]
    generate_corporate_events_v2(company_name, max_events) → list[dict]
"""

from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from typing import Any

# ---------------------------------------------------------------------------
# Lazy imports from the existing engine (read-only helpers only)
# ---------------------------------------------------------------------------
from searxng_analyzer import (
    _ce_llm_concurrency_semaphore,
    detect_company_type,
    enrich_counterparties_with_individuals,
    resolve_company_search_label,
    serpapi_parallel_search,
    serpapi_parallel_search_grouped,
    validate_and_fix_event_dates,
)
from searxng_ce_helpers import (
    _TID_TARGET,
    _TID_ACQUIRER,
    _TID_SELLER,
    _TID_JV_PARTNER,
    backfill_funding_round_investors,
    corporate_events_shard_size,
    format_ce_journal_from_hits,
    get_canonical_cp_types,
    merge_dedupe_ce_rows,
    normalize_llm_ce_events_to_rows,
    openrouter_extract_ce_events_json,
    refine_counterparty_types_with_ai,
    split_roster_snippets,
    validate_main_company_presence,
)

from config_v2 import (
    AMBIGUOUS_NAME_LIST,
    AMBIGUOUS_NAME_MAX_LEN,
    DATE_WINDOWS,
    DEEP_WINDOW_FOUNDED_CUTOFF,
    DISAMBIGUATION_SECTOR_TERMS,
    MAX_QUERY_COUNT,
    PE_SIGNAL_TOKENS,
    PE_SPONSOR_SITES,
)

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _pe_signal(classification: dict) -> bool:
    """Return True if classification snippets contain PE/growth-equity language."""
    raw = " ".join([
        str(classification.get("raw_snippets", "")),
        str(classification.get("company_type", "")),
        str(classification.get("estimated_size", "")),
    ]).lower()
    return any(tok in raw for tok in PE_SIGNAL_TOKENS)


def _is_ambiguous(name: str) -> bool:
    """Return True for short or explicitly listed ambiguous company names."""
    clean = name.strip()
    return len(clean) <= AMBIGUOUS_NAME_MAX_LEN or clean in AMBIGUOUS_NAME_LIST


def _disambiguate(query: str, name: str) -> str:
    """Append sector terms to a query string for ambiguous names."""
    sector = " OR ".join(f'"{t}"' for t in DISAMBIGUATION_SECTOR_TERMS)
    return f'{query} ({sector})'


def _join_sites(domains: list[str]) -> str:
    """Build a site: OR cluster from a list of domains."""
    return " OR ".join(f"site:{d}" for d in domains)


def _today_str() -> str:
    return date.today().strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# Proposal C — Classification queries (implement first)
# ---------------------------------------------------------------------------
# Better classification signals improve all downstream query packs.
# Zero net query count change vs legacy classification probes.

def queries_classification(name: str) -> list[str]:
    """
    Proposal C: Improved classification queries with richer startup, funding
    and platform signals.  Return 3 queries (same count as legacy).
    """
    return [
        # Startup/early-stage signal — adds accelerator, YC, angel-round language
        (
            f'"{name}" founded startup OR "seed round" OR "pre-seed" '
            f'OR accelerator OR "Y Combinator" OR "angel round" OR "angel investment"'
        ),
        # Funding / PE signal — adds PE language absent from the legacy probe
        (
            f'"{name}" "series" funding OR "private equity" OR "PE-backed" '
            f'OR "growth equity" OR "venture capital" OR "venture-backed"'
        ),
        # Platform / public signal — adds PitchBook + exchange tickers
        (
            f'"{name}" site:crunchbase.com OR site:linkedin.com/company '
            f'OR site:pitchbook.com OR "NYSE:" OR "NASDAQ:" OR "LSE:"'
        ),
    ]


# ---------------------------------------------------------------------------
# Proposal A — Split OR clusters (startup pack)
# ---------------------------------------------------------------------------

def queries_startup(name: str) -> list[str]:
    """
    Startup pack: funding rounds, acquisitions, divestments, IPO only.
    Partnership query removed — partnerships are not corporate events and
    flood results with noise (integrations, client announcements, etc.).
    """
    return [
        # Funding rounds — named labels in quotes
        (
            f'"{name}" "seed round" OR "pre-seed" OR "Series A" '
            f'OR "Series B" OR "Series C" OR "Series D" OR "bridge round"'
        ),
        # VC backing / investment language (target perspective)
        (
            f'"{name}" raises OR secures OR closes funding '
            f'OR "backed by" OR "led by" OR "venture capital"'
        ),
        # Investor names — explicit co-investor / participant enumeration
        (
            f'"{name}" investors OR "co-investors" OR "participated" OR "also invested" '
            f'OR "other investors" OR "alongside" OR "joined by"'
        ),
        # Fix B — structured data pages unconditionally in primary pass
        # Crunchbase/PitchBook/Tracxn are purpose-built investor rosters
        f'"{name}" site:crunchbase.com investors funding',
        f'"{name}" site:pitchbook.com OR site:tracxn.com',
        # Round participants on press wires (best for full investor lists)
        f'"{name}" "funding round" investors site:prnewswire.com OR site:businesswire.com OR site:globenewswire.com',
        # Acquisition — startup as target or acquirer
        f'"{name}" acquires OR acquired OR "acquisition of" OR exit',
        # Press wires (general)
        f'"{name}" site:prnewswire.com OR site:businesswire.com',
        # Grants — relevant for early-stage
        f'"{name}" "awarded funding" OR grant OR prize',
    ]


# ---------------------------------------------------------------------------
# Proposal A — Split OR clusters (enterprise pack)
# ---------------------------------------------------------------------------

def queries_enterprise(name: str, founded_year: int | None = None) -> list[str]:
    """
    Verb-first query design: we know the acquirer/investor name; SerpAPI finds
    the unknown target/counterparty by matching the known name next to deal verbs.
    No target-name prediction needed — ~10 queries covering all 4 deal types.
    """
    queries = [
        # ── Acquisitions: company as buyer ────────────────────────────────
        f'"{name}" acquires OR acquired OR "to acquire" OR "merger with"',

        # ── Acquisitions: press wires (highest-signal source) ─────────────
        (
            f'"{name}" acquires OR acquired '
            f'site:prnewswire.com OR site:businesswire.com OR site:globenewswire.com'
        ),

        # ── Investment: PE/growth buyout of company ───────────────────────
        (
            f'"{name}" "majority investment" OR "minority investment" '
            f'OR "growth investment" OR "strategic investment" OR buyout'
        ),

        # ── Investment: company raises a named funding round ──────────────
        (
            f'"{name}" raises OR secures OR closes '
            f'"Seed" OR "Series A" OR "Series B" OR "Series C" OR "Series D"'
        ),

        # ── Investment: full investor roster for any funding round ─────────
        (
            f'"{name}" "funding round" investors OR "co-investors" OR "participated" '
            f'OR "also backed" OR "alongside" OR "joined by"'
        ),

        # Fix B — structured data pages unconditionally in primary pass
        f'"{name}" site:crunchbase.com investors funding',
        f'"{name}" site:pitchbook.com OR site:tracxn.com',

        # ── Investment: PE acquires company (PE firm name unknown) ─────────
        (
            f'"{name}" "acquires" OR "acquired by" OR "takes stake" '
            f'site:pitchbook.com OR site:crunchbase.com'
        ),

        # ── Divestment: company sells something ───────────────────────────
        f'"{name}" divests OR "sells" OR "sale of" OR "carved out" OR "spin-off"',

        # ── IPO / listing ─────────────────────────────────────────────────
        f'"{name}" IPO OR "initial public offering" OR "goes public" OR SPAC',
    ]

    # Proposal B — date windows (~3 queries replacing year slices)
    for after, before, label in DATE_WINDOWS:
        if label == "deep" and founded_year and founded_year >= DEEP_WINDOW_FOUNDED_CUTOFF:
            continue
        queries.append(
            f'"{name}" acquisition OR investment OR divestment OR IPO '
            f'after:{after} before:{before}'
        )

    return queries  # ~10 queries total


# ---------------------------------------------------------------------------
# Proposal D — PE sponsor queries
# ---------------------------------------------------------------------------

def queries_pe_sponsors(name: str) -> list[str]:
    """
    Proposal D: Fires only when _pe_signal() returns True.
    Adds 2 queries:  sponsor site: filter + sponsor language cluster.
    Sponsor list lives in config_v2.PE_SPONSOR_SITES.
    """
    site_cluster = _join_sites(PE_SPONSOR_SITES)
    return [
        f'"{name}" {site_cluster}',
        (
            f'"{name}" "portfolio company" OR "add-on acquisition" '
            f'OR "platform acquisition" OR "backed by" OR "sponsor-backed"'
        ),
    ]


# ---------------------------------------------------------------------------
# Proposal E — Ambiguous-name disambiguation
# ---------------------------------------------------------------------------

def queries_disambiguated(name: str) -> list[str]:
    """
    Proposal E: Fires only when _is_ambiguous() returns True.
    Appends sector disambiguator to M&A, funding, and news queries.
    Validate against known ambiguous names before enabling in production.
    """
    sector = " OR ".join(f'"{t}"' for t in DISAMBIGUATION_SECTOR_TERMS)
    return [
        f'"{name}" ({sector}) acquisition OR merger OR deal',
        f'"{name}" ({sector}) "Series A" OR "Series B" OR funding OR investment',
        f'"{name}" ({sector}) site:techcrunch.com OR site:crunchbase.com OR site:bloomberg.com',
    ]


# ---------------------------------------------------------------------------
# Master entry point — build_queries_v2
# ---------------------------------------------------------------------------

def build_queries_v2(
    name: str,
    classification: dict,
    options: dict | None = None,
) -> list[str]:
    """
    Master entry point (Phase 1/2 public API).

    Args:
        name:           Company name (already cleaned/resolved)
        classification: Output of detect_company_type() — keys: company_type,
                        is_startup, is_small_company, founded_year, raw_snippets
        options:        Optional flag overrides (reserved for future use)

    Returns:
        Deduplicated list of search query strings, capped at MAX_QUERY_COUNT.
    """
    options = options or {}
    is_startup = (
        classification.get("is_startup")
        or classification.get("is_small_company")
        or classification.get("company_type") in ("startup", "small_company")
    )
    founded_year: int | None = classification.get("founded_year")

    queries: list[str] = []

    # C always runs — improves classification signal for downstream
    queries += queries_classification(name)

    # A — pack depends on company type
    if is_startup:
        queries += queries_startup(name)
    else:
        queries += queries_enterprise(name, founded_year=founded_year)

    # D — PE sponsor queries (only when PE signal detected)
    if _pe_signal(classification):
        queries += queries_pe_sponsors(name)

    # E — disambiguation (only for ambiguous names; validate before enabling)
    if _is_ambiguous(name):
        queries += queries_disambiguated(name)

    # Deduplicate while preserving order
    seen: set[str] = set()
    deduped: list[str] = []
    for q in queries:
        if q not in seen:
            seen.add(q)
            deduped.append(q)

    if len(deduped) > MAX_QUERY_COUNT:
        print(
            f"   ⚠️ v2 query count {len(deduped)} exceeds MAX_QUERY_COUNT={MAX_QUERY_COUNT}; "
            "truncating — consider raising config_v2.MAX_QUERY_COUNT",
            flush=True,
        )
        deduped = deduped[:MAX_QUERY_COUNT]

    return deduped


# ---------------------------------------------------------------------------
# Fix A — Bidirectional counterparty queries
# ---------------------------------------------------------------------------

def _ma_type_ids() -> frozenset:
    """Live M&A principal type IDs (uses semantic constants populated from Xano)."""
    return frozenset({_TID_TARGET, _TID_ACQUIRER, _TID_SELLER, _TID_JV_PARTNER})


def build_bidirectional_queries(
    main_company: str,
    events: list[dict],
    max_queries: int = 10,
) -> list[str]:
    """
    Fix A: After initial extraction, build search queries from the counterparty's
    perspective. The target company's own press release often names more parties
    than the acquirer's release.

    Only fires for M&A events (type_ids 17/18/19/20). Returns up to max_queries
    deduplicated query strings for a follow-up SerpAPI pass.
    """
    queries: list[str] = []
    seen: set[str] = set()

    for ev in events:
        deal_type = (ev.get("Deal Type") or ev.get("Event type") or "").lower()
        if not any(k in deal_type for k in ("acquisition", "merger", "sale", "divestment", "mbo")):
            continue
        for cp in ev.get("counterparties") or []:
            tid = int(cp.get("type_id") or 0)
            if tid not in _ma_type_ids():
                continue
            cp_name = (cp.get("company_name") or "").strip()
            if not cp_name or cp_name.lower() == main_company.lower():
                continue
            # Query from the counterparty side
            q1 = f'"{cp_name}" "{main_company}" acquisition OR acquired OR merger'
            q2 = f'"{cp_name}" acquired OR sold OR merger site:prnewswire.com OR site:businesswire.com'
            for q in (q1, q2):
                if q not in seen:
                    seen.add(q)
                    queries.append(q)
            if len(queries) >= max_queries:
                break
        if len(queries) >= max_queries:
            break

    return queries[:max_queries]


# ---------------------------------------------------------------------------
# LLM extraction prompt builder (mirrors generate_corporate_events internals)
# ---------------------------------------------------------------------------

def _build_ce_prompt_v2(
    company_name: str,
    results_to_analyze: int,
    max_events_return: int,
    journal_context: str,
    is_startup: bool,
    shard_note: str = "",
) -> tuple[str, str]:
    """
    Full-fidelity corporate-event extraction prompt for v2.

    Returns (system_text, user_text):
      system_text — static rules + examples block (~4 k tokens), identical for
                    every shard of the same company; sent with Anthropic prompt
                    caching (cache_control ephemeral) so shards 2-N pay ~10 %
                    of normal input price on that block.
      user_text   — dynamic part: header, checklist, shard note, journal.
    """
    if is_startup:
        checklist = f'''EXTRACT ONLY these events for "{company_name}":

□ FUNDING ROUNDS — company raises money from investors
  Signals: raises $Xm in Seed/Series A/B/C, secures funding, closes round,
           backed by [investor], led by [investor], convertible note, SAFE
  Extract: round size, round label, lead investor name

□ ACQUISITIONS — company buys another company, OR is acquired/merged
  Signals: acquires, acquired by, merger, exit, acqui-hire
  Extract: the OTHER company name (target or acquirer)

□ DIVESTMENTS — company sells a division or subsidiary
  Signals: divests, sells [X] to, spin-off, sale of
  Extract: what was sold and who bought it

□ IPO — company goes public
  Signals: IPO, SPAC, initial public offering, listing

IGNORE everything else — these are NOT corporate events:
✗ Partnerships, integrations, API connections (e.g. "{company_name} partners with X")
✗ Product launches, new features, platform updates
✗ Client wins, customer announcements, pilot programmes
✗ Awards, certifications, regulatory approvals
✗ Accelerator participation (unless cash was received as investment)
✗ Press releases that announce a service/product but no transaction

⚠️  KEY TEST: did money change hands OR did ownership change?
If NO → skip it. If YES → extract it.
Always extract the counterparty (investor name or target/acquirer name).'''
    else:
        checklist = f'''You are extracting corporate events where "{company_name}" is one of the parties.

For each snippet, identify:
1. What happened (deal type)
2. Who the OTHER party is — the unknown company (target, investor, acquirer, or buyer)
3. When it happened
4. How much (if disclosed)

DEAL TYPES TO EXTRACT:

ACQUISITION — "{company_name}" buys another company, OR another company buys "{company_name}"
  Extract: the OTHER company name as Target or Acquirer
  Signals: acquires, acquired, buys, "merger with", "merges with", "bolt-on"

INVESTMENT — "{company_name}" raises funding, OR PE/VC buys into "{company_name}"
  Extract: the investor name, OR the company being invested in
  Two sub-types:
    Funding round: "{company_name}" raises $Xm in [Seed/Series X] — extract lead investor
    PE buyout: [PE firm] acquires or invests in "{company_name}" — extract PE firm name
  Signals: raises, secures, closes, "receives investment", "majority stake", "backed by", buyout

DIVESTMENT — "{company_name}" sells a division or subsidiary to another company
  Extract: what was sold AND who bought it (both are required)
  Signals: divests, "sells [X] to", "sale of", "carved out", "spin-off"

IPO — "{company_name}" goes public
  Signals: IPO, "initial public offering", "SPAC merger", "goes public", listing

IGNORE: partnerships, rebrands, product launches, regulatory actions,
        data licensing, executive changes, earnings, grants, conferences

⚠️  CRITICAL: ALWAYS extract the counterparty (the OTHER company), not just "{company_name}".
The counterparty is the most important field — an event with only "{company_name}" listed
and no target/investor/buyer is incomplete and nearly useless. If you cannot identify
the other party from the snippet, skip the event.'''

    note_prefix = (shard_note.strip() + "\n\n") if shard_note.strip() else ""
    # Build the live type_id taxonomy from Xano (principal types only — advisors excluded)
    _cp_type_lines = "\n".join(
        f"     {tid} = {label}" for tid, label in sorted(get_canonical_cp_types().items())
    )

    # ── Static system block — identical across every shard of the same company ──
    # Sent with cache_control {"type": "ephemeral"} so Anthropic caches it;
    # shards 2-N pay ~10 % of normal input price on these ~4 k tokens.
    system_text = f"""EXTRACTION RULES:
1. Each unique target company = separate event (even if small deal)
2. Investments INTO the company = also events (VC/PE firm invests in company)
3. Funding rounds ARE corporate events (Series A, Seed round, etc.)
4. Partnerships and JVs ARE corporate events
5. If date is unclear, use the article date or "Jan 1, [year]"
6. Extract ALL deals — do not filter by size or importance

DATE ACCURACY RULES (CRITICAL):
- ONLY use dates tied to THIS transaction — not founding dates or unrelated history.
- NEVER use "founded in YYYY", "established in", "since YYYY" as announcement_date or closed_date.
- Look for "announced on", "press release dated", "completed on", "closed", "signed on".
- "Search result date" → use as announcement_date ONLY if source is a direct press release domain AND body has no more specific phrase.
- Leave dates empty rather than guessing an unrelated date.
- Cross-reference dates across multiple sources when possible.
- Prefer announcement_date if only one date is available.

FIELD RULES:

1. **event_short** (REQUIRED): 10-20 word factual deal description.
   Format: "[Company] acquired/invested in/divested [Target] [optional context]"
   Examples:
   - "{company_name} acquired DataX Ltd to expand alternative credit data"
   - "KKR invested in {company_name} workforce division"
   - "{company_name} divested Teletrack unit to KOUNT"
   - "{company_name} raised Series B funding led by Sequoia Capital"
   NEVER use "Unknown event" — always describe the actual deal.

2. **announcement_date**: When the deal was ANNOUNCED — format "MMM DD, YYYY" (e.g. "Nov 30, 2020")
3. **closed_date**: When the deal COMPLETED/CLOSED — format "MMM DD, YYYY". Empty if not yet closed.
4. **description**: 2-4 sentence factual deal description. No bullet points. No date-led opening.
   Follow this formula: [Party A — name + one-clause descriptor] + [event verb] + [Party B — name + one-clause descriptor] + [deal value if known] + [what it adds or who funded it, only if explicitly stated].
   NEVER open with a date. NEVER use "leading", "innovative", "major", or similar adjectives.
   Deal value: include if disclosed; state "terms undisclosed" if not.
   Funding rounds: name each investor with a brief descriptor; include round label (Series A, etc.).
   Example (acquisition): "S&P Global, the financial data and ratings group listed on NYSE, acquired Visible Alpha, a provider of consensus estimate data sourced from over 170 investment research firms, for undisclosed terms, to augment its Market Intelligence division with company-level research analytics."
   Example (investment): "BP Ventures, the corporate venture arm of BP, and S&P Global, a financial data and analytics company, co-invested $10 million in Xpansiv, a digital platform for trading environmental commodities, as part of Xpansiv's Series A round."
5. **long_description**: Expanded version of description (4-6 sentences). Same formula and rules as description — no date-led opening. Add: deal structure/financing terms if known, regulatory or closing conditions, and any named strategic rationale quoted from sources.
6. **deal_type**: One of: Acquisition, Sale, IPO, MBO, Investment, Strategic Review, Divestment,
   Restructuring, Dual track, Closing, Grant, Debt financing, Bankruptcy, Reorganisation,
   Employee tender offer, Rebrand, Partnership
7. **deal_status**: Announced / In Exclusivity / Completed / Terminated / Rumoured
8. **value_usd**: Format EXACTLY as:
   - "$44,000,000,000 (enterprise value)"
   - "$550,000,000 (mix of cash & stock)"
   - "Undisclosed"
   Always use commas. Convert: "$2.2B" → "$2,200,000,000", "$550M" → "$550,000,000"
9. **source_url**: Best URL for this event (prefer official press releases). Use "" if none.
10. **investment_amount_m**: (funding events only) Amount in millions as a number (e.g. 25.5). null otherwise.
11. **investment_currency**: (funding events only) ISO code e.g. "USD", "EUR". "" otherwise.
12. **funding_stage**: (funding events only) "Seed", "Series A", "Series B", "Growth", etc. "" otherwise.
13. **deal_terms**: (M&A events only) e.g. "all-cash acquisition", "all-stock merger". "" otherwise.

14. **counterparties**: Array of ALL companies involved. REQUIRED fields per entry:
   - company_name: Exact name (REQUIRED)
   - type_id + type (REQUIRED — use ONLY these IDs, never advisor/consulting labels):
{_cp_type_lines}
   - role_description: Brief role description
   - company_linkedin_url: "" if unknown
   - press_release_url: Company's own PR URL for this deal, "" if none
   - individuals: Array of strict C-suite only (CEO/CFO/COO/CTO/CRO or "Chief X"). Each needs name + title.

   RULES: Every deal has ≥2 counterparties. "{company_name}" must itself be a party (target, acquirer, seller or investor) in each event — NEVER return deals between other companies. If search results contain no deal involving "{company_name}", return an empty array [].
   Acquisitions: Acquirer (18) + Target (17). Divestitures: Seller (19) + Acquirer (18).
   Funding rounds (Seed/Series A/B/C): company raising money = Target (17); VCs/corporates/PE
   investing = Investor (25 or 26). NEVER label investors as Due Diligence, Commercial Due
   Diligence, Financial Advisor, or any consulting/advisor type — those belong in advisors[] only.

   COUNTERPARTY COMPLETENESS — CRITICAL (Fix C):
   Extract EVERY company mentioned in ANY investor, buyer, seller, or partner capacity —
   even if mentioned only once, in a subordinate clause, or as a minor participant.
   Phrases that signal additional parties (do NOT skip these):
     "alongside", "participated", "also invested", "joined by", "co-led by",
     "with participation from", "including", "a consortium of", "other investors include",
     "as well as", "together with", "in addition to", "and [Company]".
   Do NOT omit any named party. Never pad the list: return fewer events (or none) rather than events that do not involve "{company_name}".

   FUNDING ROUND INVESTOR COMPLETENESS:
   For ANY funding round, list EVERY named investor as a SEPARATE counterparty row.
   Lead investor → type_id 25 (minority) unless majority stake is stated → then 24.
   All other named co-investors → type_id 26 (unknown stake).
   Do NOT merge multiple investors into one entry. One investor = one counterparty row.
   Example: "led by Sequoia with participation from Andreessen and Index" → 3 investor rows.

15. **advisors**: Financial advisors ONLY (Goldman Sachs, Morgan Stanley, Lazard, etc.).
   EXCLUDE all law firms / legal advisors. Empty array [] if none mentioned.
   Each: advisor_name, advisor_type ("Financial Advisor"), advised_party, announcement_url.

RESPONSE FORMAT — return ONLY a valid JSON array, no markdown, no explanation:
[
  {{
    "announcement_date": "Jan 16, 2019",
    "closed_date": "",
    "event_short": "Xpansiv completed $10M Series A led by BP Ventures, Avista, S&P Global, and Energy Innovation Capital",
    "description": "BP Ventures, the corporate venture arm of BP, S&P Global, a financial data and analytics company listed on NYSE, Avista Development, a subsidiary of utility company Avista Corp, and Energy Innovation Capital, a clean-energy venture fund, co-invested $10 million in Xpansiv, a digital platform for trading environmental and agricultural commodities, as part of Xpansiv's Series A round.",
    "long_description": "BP Ventures, the corporate venture arm of BP, S&P Global, a financial data and analytics company listed on NYSE, Avista Development, a subsidiary of utility company Avista Corp, and Energy Innovation Capital, a clean-energy venture fund, co-invested $10 million in Xpansiv, a digital platform for trading environmental and agricultural commodities, as part of Xpansiv's Series A round. The investment was structured to accelerate Xpansiv's Digital Feedstock platform, which converts primary production data into a tradable digital format for commodity markets. BP is also working with Xpansiv to convert natural gas production data into Digital Feedstock.",
    "deal_type": "Investment",
    "deal_status": "Completed",
    "value_usd": "$10,000,000",
    "source_url": "https://www.prnewswire.com/news-releases/xpansiv-completes-strategic-10m-series-a-funding-round-300779046.html",
    "investment_amount_m": 10.0,
    "investment_currency": "USD",
    "funding_stage": "Series A",
    "deal_terms": "",
    "counterparties": [
      {{"company_name": "Xpansiv", "type_id": 17, "type": "Target", "role_description": "Company raising Series A funding", "company_linkedin_url": "", "press_release_url": "", "individuals": [{{"name": "Joe Madden", "title": "CEO", "linkedin_url": ""}}]}},
      {{"company_name": "BP Ventures", "type_id": 25, "type": "Investor (minority)", "role_description": "Series A investor", "company_linkedin_url": "", "press_release_url": "", "individuals": []}},
      {{"company_name": "S&P Global", "type_id": 25, "type": "Investor (minority)", "role_description": "Series A investor", "company_linkedin_url": "", "press_release_url": "", "individuals": []}}
    ],
    "advisors": []
  }},
  {{
    "announcement_date": "Nov 30, 2020",
    "closed_date": "",
    "event_short": "{company_name} and IHS Markit announced definitive all-stock merger",
    "description": "{company_name}, the financial data and ratings group listed on NYSE, announced a definitive agreement to acquire IHS Markit, a provider of financial benchmarks, commodity pricing data, and financial information services, in an all-stock transaction valued at approximately $44 billion.",
    "long_description": "{company_name}, the financial data and ratings group listed on NYSE, announced a definitive agreement to acquire IHS Markit, a provider of financial benchmarks, commodity pricing data, and financial information services, in an all-stock transaction valued at approximately $44 billion. The deal was structured as an all-stock merger with IHS Markit shareholders receiving a fixed exchange ratio. The transaction was subject to regulatory approvals across multiple jurisdictions and was expected to generate approximately $480 million in annual cost synergies.",
    "deal_type": "Acquisition",
    "deal_status": "In Exclusivity",
    "value_usd": "$44,000,000,000 (enterprise value)",
    "source_url": "https://press.example.com/2020-11-30-merger-announcement",
    "investment_amount_m": null,
    "investment_currency": "",
    "funding_stage": "",
    "deal_terms": "all-stock merger",
    "counterparties": [
      {{"company_name": "{company_name}", "type_id": 18, "type": "Acquirer", "role_description": "Acquiring company", "company_linkedin_url": "", "press_release_url": "", "individuals": [{{"name": "Jane Smith", "title": "CEO", "linkedin_url": ""}}]}},
      {{"company_name": "IHS Markit", "type_id": 17, "type": "Target", "role_description": "Target company", "company_linkedin_url": "", "press_release_url": "", "individuals": []}}
    ],
    "advisors": [
      {{"advisor_name": "Goldman Sachs", "advisor_type": "Financial Advisor", "advised_party": "{company_name}", "announcement_url": ""}}
    ]
  }},
  {{
    "announcement_date": "Mar 15, 2019",
    "closed_date": "Jun 1, 2019",
    "event_short": "{company_name} acquired DataX to expand alternative credit data capabilities",
    "description": "{company_name}, a US consumer credit bureau, acquired DataX, a provider of alternative credit data focused on thin-file and credit-invisible consumers, for undisclosed terms, to expand its coverage of non-traditional borrower segments.",
    "long_description": "{company_name}, a US consumer credit bureau, acquired DataX, a provider of alternative credit data focused on thin-file and credit-invisible consumers, for undisclosed terms, to expand its coverage of non-traditional borrower segments. The acquisition adds DataX's database of subprime consumer credit records from rent-to-own and payday lending sources to {company_name}'s existing bureau data.",
    "deal_type": "Acquisition",
    "deal_status": "Completed",
    "value_usd": "Undisclosed",
    "source_url": "",
    "investment_amount_m": null,
    "investment_currency": "",
    "funding_stage": "",
    "deal_terms": "all-cash acquisition",
    "counterparties": [
      {{"company_name": "{company_name}", "type_id": 18, "type": "Acquirer", "role_description": "Acquiring company", "company_linkedin_url": "", "press_release_url": "", "individuals": []}},
      {{"company_name": "DataX", "type_id": 17, "type": "Target", "role_description": "Target company", "company_linkedin_url": "", "press_release_url": "", "individuals": []}}
    ],
    "advisors": []
  }}
]"""

    # ── Dynamic user message — only the journal + per-shard context changes ──
    user_text = f'''Extract ALL corporate events for "{company_name}" from the {results_to_analyze} search results below.

YOUR GOAL: Find and return up to {max_events_return} UNIQUE corporate events including M&A, funding, grants, accelerators, and partnerships.

{note_prefix}{checklist}

Search results to analyze:
{journal_context}

Return ONLY valid JSON array (no markdown, no explanation):
JSON:'''

    return system_text, user_text


# ---------------------------------------------------------------------------
# Drop-in replacement for generate_corporate_events using v2 queries
# ---------------------------------------------------------------------------

def generate_corporate_events_v2(
    company_name: str,
    max_events: int = 20,
) -> list[dict]:
    """
    Drop-in replacement for searxng_analyzer.generate_corporate_events.

    Uses v2 query packs (Proposals A–E) then runs the identical
    SerpAPI search + sharded LLM extraction pipeline.

    searxng_analyzer.py is NOT modified.
    """
    from serper_client import get_serpapi_key, SERPAPI_MAX_RESULTS
    OPENROUTER_KEY = os.getenv("OPENROUTER_API_KEY") or os.getenv("OPEN_ROUTER_KEY")
    SERPAPI_KEY = get_serpapi_key()
    if not OPENROUTER_KEY or not SERPAPI_KEY:
        print("   ❌ [v2] Missing OPENROUTER_API_KEY or SERPER_API_KEY")
        return []

    _ce_raw_input = (company_name or "").strip()
    company_name = resolve_company_search_label(_ce_raw_input)
    if company_name != _ce_raw_input:
        print(
            f"   → [v2] Resolved label {company_name!r} from {_ce_raw_input[:48]!r}…",
            flush=True,
        )

    print(f"⚡ [v2] Fetching corporate events for: {company_name} (max_events={max_events})")

    # ── Step 1: Classify company type ──────────────────────────────────────
    classification = detect_company_type(company_name, SERPAPI_KEY)
    is_startup = (
        classification.get("is_startup")
        or classification.get("is_small_company")
        or classification.get("company_type") in ("startup", "small_company")
    )
    founded_year: int | None = classification.get("founded_year")

    # ── Step 2: Build v2 queries ────────────────────────────────────────────
    if max_events <= 1:
        # Testing mode — single query to save credits
        queries = [f'"{company_name}" acquisition OR merger OR investment OR funding']
        print("⚡ [v2] TESTING MODE: single query")
    else:
        queries = build_queries_v2(company_name, classification)
        pack = "startup" if is_startup else "enterprise"
        pe_note = " + PE sponsor" if _pe_signal(classification) else ""
        amb_note = " + disambiguation" if _is_ambiguous(company_name) else ""
        print(
            f"🔍 [v2] {pack}{pe_note}{amb_note} pack → {len(queries)} queries "
            f"(founded={founded_year})",
            flush=True,
        )

    # ── Step 3: SerpAPI search ──────────────────────────────────────────────
    shard_sz = corporate_events_shard_size()
    use_legacy_llm = shard_sz <= 0 or len(queries) <= 1

    start_time = time.time()
    print(f"   → [v2] Running {len(queries)} queries in PARALLEL…", flush=True)

    if use_legacy_llm:
        search_results = serpapi_parallel_search(queries, SERPAPI_KEY, num_results=SERPAPI_MAX_RESULTS)
        elapsed = time.time() - start_time
        print(
            f"   ✅ [v2] Search done in {elapsed:.1f}s "
            f"({len(search_results)} unique results)",
            flush=True,
        )
        if not search_results:
            print("   ❌ [v2] No search results found")
            return []

        # Fix D: Split roster-rich snippets so they get their own focused extraction
        roster_hits, regular_hits = split_roster_snippets(search_results)
        if roster_hits:
            print(
                f"   📋 [v2] Fix D: {len(roster_hits)} roster-rich snippet(s) will get "
                f"dedicated extraction pass.",
                flush=True,
            )
        # The main pass uses only the non-roster hits to avoid anchor bias
        effective_hits = regular_hits if roster_hits else search_results
        results_to_analyze = len(effective_hits)
        context = format_ce_journal_from_hits(effective_hits)
        grouped_for_shards = None
    else:
        grouped_for_shards = serpapi_parallel_search_grouped(
            queries, SERPAPI_KEY, num_results=SERPAPI_MAX_RESULTS
        )
        elapsed = time.time() - start_time
        total_hits = sum(len(h[1]) for h in grouped_for_shards)
        print(
            f"   ✅ [v2] Grouped search done in {elapsed:.1f}s "
            f"({total_hits} hits across {len(queries)} queries)",
            flush=True,
        )
        if total_hits == 0:
            print("   ❌ [v2] No search results found")
            return []
        results_to_analyze = total_hits
        context = ""

    # ── Step 4: LLM extraction ──────────────────────────────────────────────
    mode_msg = (
        "legacy single LLM" if use_legacy_llm else f"sharded ({shard_sz} queries/shard)"
    )
    print(
        f"   → [v2] Preparing {results_to_analyze} snippets for AI extraction ({mode_msg})…",
        flush=True,
    )

    try:
        if use_legacy_llm:
            sys_prompt, user_prompt = _build_ce_prompt_v2(
                company_name, results_to_analyze, max_events, context, is_startup
            )
            print(
                "   🤖 [v2] CE single-call LLM: OpenRouter…",
                flush=True,
            )
            events = openrouter_extract_ce_events_json(
                user_prompt, OPENROUTER_KEY, system_prompt=sys_prompt,
                max_tokens=32000, timeout=180, max_retries=2
            )
            result = normalize_llm_ce_events_to_rows(events, company_name, max_events)

            # Fix D: dedicated extraction for roster-rich snippets
            if roster_hits:
                roster_journal = format_ce_journal_from_hits(roster_hits)
                roster_sys, roster_user = _build_ce_prompt_v2(
                    company_name, len(roster_hits), max_events, roster_journal, is_startup,
                    shard_note="ROSTER PASS: These snippets contain explicit investor/counterparty lists. "
                               "Extract EVERY named investor or counterparty — do NOT miss any.",
                )
                roster_events_raw = openrouter_extract_ce_events_json(
                    roster_user, OPENROUTER_KEY, system_prompt=roster_sys,
                    max_tokens=16000, timeout=120, max_retries=1
                )
                roster_rows = normalize_llm_ce_events_to_rows(roster_events_raw, company_name, max_events)
                if roster_rows:
                    result = merge_dedupe_ce_rows(result + roster_rows, max_events, company_name=company_name)
                    print(
                        f"   ✅ [v2] Roster pass merged; total events: {len(result)}",
                        flush=True,
                    )

        else:
            # Shard results into chunks
            shards: list[list[dict]] = []
            for grp_i in range(0, len(grouped_for_shards), shard_sz):
                chunk = grouped_for_shards[grp_i : grp_i + shard_sz]
                hits: list[dict] = []
                seen_urls: set[str] = set()
                for _q, reslist in chunk:
                    for r in reslist:
                        url = (r.get("link") or "").strip()
                        if url:
                            if url in seen_urls:
                                continue
                            seen_urls.add(url)
                        hits.append(r)
                shards.append(hits)

            total_shards = len(shards)
            num_shards_approx = (len(queries) + shard_sz - 1) // max(1, shard_sz)
            per_shard_cap = max(
                max_events, min(120, max_events * max(5, num_shards_approx))
            )

            try:
                _ce_conc = int(os.getenv("CORPORATE_EVENTS_LLM_CONCURRENCY", "4"))
            except ValueError:
                _ce_conc = 4
            _ce_conc = max(1, min(_ce_conc, 12))

            print(
                f"   🤖 [v2] CE parallel LLM: {total_shards} shard(s), "
                f"up to {_ce_conc} concurrent calls",
                flush=True,
            )

            llm_t0 = time.time()
            all_rows: list[dict] = []

            def run_shard(shard_idx: int, shard_hits: list) -> list[dict]:
                if not shard_hits:
                    return []
                t_shard = time.time()
                journal = format_ce_journal_from_hits(shard_hits)
                note = (
                    "SHARD CONTEXT: Processing shard %s of %s (subset of parallel searches). "
                    "Extract every distinct corporate event in these snippets only. "
                    "Overlapping outputs across shards are merged downstream."
                ) % (shard_idx, total_shards)
                shard_sys, shard_user = _build_ce_prompt_v2(
                    company_name,
                    len(shard_hits),
                    per_shard_cap,
                    journal,
                    is_startup,
                    shard_note=note,
                )
                tok_floor = 6000 if is_startup else 12000
                mtok = min(16000, max(tok_floor, 220 * len(shard_hits)))
                print(
                    f"   … [v2] shard {shard_idx}/{total_shards}: "
                    f"{len(shard_hits)} snippets, max_tokens={mtok}",
                    flush=True,
                )
                with _ce_llm_concurrency_semaphore():
                    raw_ev = openrouter_extract_ce_events_json(
                        shard_user, OPENROUTER_KEY, system_prompt=shard_sys,
                        max_tokens=mtok, timeout=180, max_retries=2
                    )
                rows = normalize_llm_ce_events_to_rows(raw_ev, company_name, per_shard_cap)
                print(
                    f"   ✅ [v2] shard {shard_idx}/{total_shards}: "
                    f"done in {time.time() - t_shard:.1f}s ({len(rows)} rows)",
                    flush=True,
                )
                return rows

            max_workers = min(12, max(1, total_shards))
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futs = {
                    executor.submit(run_shard, si + 1, sh): si
                    for si, sh in enumerate(shards)
                }
                for fut in as_completed(futs):
                    try:
                        all_rows.extend(fut.result())
                    except Exception as exc:
                        print(f"   ⚠️ [v2] shard failed: {exc}", flush=True)

            print(
                f"   ✅ [v2] Parallel LLM done in {time.time() - llm_t0:.1f}s "
                f"({total_shards} shards, {len(all_rows)} candidate rows pre-merge)",
                flush=True,
            )
            result = merge_dedupe_ce_rows(all_rows, max_events, company_name=company_name)

    except Exception as exc:
        print(f"   ❌ [v2] LLM extraction failed: {exc}", flush=True)
        return []

    print(f"   ✅ [v2] {len(result)} corporate events extracted for {company_name}")

    # ── Fix A: Bidirectional counterparty search ────────────────────────────
    # For M&A events, search from the counterparty's own perspective.
    if result and os.getenv("BIDIRECTIONAL_CP_SEARCH", "1").strip().lower() not in ("0", "false", "no"):
        bi_queries = build_bidirectional_queries(company_name, result, max_queries=10)
        if bi_queries:
            print(
                f"   🔄 [v2] Bidirectional search: {len(bi_queries)} counterparty-perspective quer(ies)…",
                flush=True,
            )
            bi_hits = serpapi_parallel_search(bi_queries, SERPAPI_KEY, num_results=10)
            if bi_hits:
                # Run a supplemental extraction pass on the new hits only
                bi_journal = format_ce_journal_from_hits(bi_hits)
                bi_sys, bi_user = _build_ce_prompt_v2(
                    company_name, len(bi_hits), max_events, bi_journal, is_startup,
                    shard_note="SUPPLEMENTAL: These results are from counterparty-perspective searches. "
                               "Focus on finding additional counterparty names for already-known events.",
                )
                bi_events_raw = openrouter_extract_ce_events_json(
                    bi_user, OPENROUTER_KEY, system_prompt=bi_sys,
                    max_tokens=8000, timeout=60, max_retries=1
                )
                bi_rows = normalize_llm_ce_events_to_rows(bi_events_raw, company_name, max_events)
                if bi_rows:
                    combined = result + bi_rows
                    result = merge_dedupe_ce_rows(combined, max_events, company_name=company_name)
                    print(
                        f"   ✅ [v2] Bidirectional pass added context; total events after merge: {len(result)}",
                        flush=True,
                    )

    result = refine_counterparty_types_with_ai(result, company_name, OPENROUTER_KEY)

    result = backfill_funding_round_investors(result, company_name, OPENROUTER_KEY, SERPAPI_KEY)

    # Fix F: Self-presence validation — warn if main company absent from its own event
    result = validate_main_company_presence(result, company_name)

    # ── Step 5: Enrich + validate (identical to v1 pipeline) ───────────────
    print("   → [v2] Enriching counterparties with individuals…", flush=True)
    result = enrich_counterparties_with_individuals(result, company_name)

    print("   → [v2] Validating event dates…", flush=True)
    result = validate_and_fix_event_dates(result)

    total_cps = sum(len(e.get("counterparties", [])) for e in result)
    total_inds = sum(
        len(cp.get("individuals", []))
        for e in result
        for cp in e.get("counterparties", [])
    )
    print(
        f"   → [v2] {total_cps} counterparties, {total_inds} individuals "
        f"across {len(result)} events",
        flush=True,
    )

    return result
