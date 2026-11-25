# Search Engine v2 — AI Workflows & Token Budget

This document maps **every LLM call** involved when the UI runs with **⚡ v2** selected (`query_version: "v2"` on `POST /analyze`), plus the optional **D&A pre-check** gate that runs immediately before analyze in the UI.

**Scope**

| In scope | Out of scope |
|----------|--------------|
| v2 corporate-events pipeline (`query_builder_v2.py`) | Xano DB reads/writes |
| Shared `/analyze` lanes (overview, people, ownership) — same for v1 and v2 | SerpAPI / Scrapfly / Wikipedia / Yahoo (non-LLM) |
| D&A classifier pre-gate (`/api/da-classifier/classify`) | Manual event enrich (`/smart_enrich_event`) unless noted |
| Token estimates per workflow | Dollar cost (model pricing changes on OpenRouter) |

**What v2 changes**

Only the **events lane** is different. Overview, management, and ownership still use `searxng_analyzer.py` unchanged. v2 replaces `generate_corporate_events()` with `generate_corporate_events_v2()` — new Serp query packs (Proposals A–E) and the same post-extraction fixes (A–F), but routed through `query_builder_v2.py` + `config_v2.py`.

---

## End-to-end flow (v2 analyze)

```mermaid
flowchart TB
    subgraph pre [Optional pre-gate]
        DA["D&A Classifier<br/>Claude Sonnet 4.5"]
    end

    subgraph parallel [POST /analyze — parallel lanes]
        OV["Overview lane<br/>Sonar + Sonnet + gpt-4o-mini"]
        EV["Events lane v2<br/>Claude Sonnet 4.6 + gpt-4o-mini + Sonar"]
        MG["People lane<br/>Sonar + Sonnet fallback"]
    end

    subgraph post [Sequential after overview]
        OWN["Ownership detector<br/>gpt-4o-mini"]
    end

    UI[User clicks Analyze v2] --> DA
    DA --> parallel
    OV --> OWN
    EV --> OUT[JSON response]
    MG --> OUT
    OWN --> OUT
```

---

## Workflow reference

### 0. D&A classifier pre-check (UI only)

| Field | Value |
|-------|-------|
| **Trigger** | `runAnalyze()` in `templates/index.html` → `POST /api/da-classifier/classify` |
| **Code** | `api/da_classifier/service.py` → `classify_company()` |
| **Model** | `anthropic/claude-sonnet-4-5` (fallback: `openai/gpt-4o-mini`) |
| **Context built from** | Optional user description/website; else SerpAPI D&A query + Wikipedia |
| **max_tokens** | OpenRouter default (not set in code) |
| **Typical calls** | 1 per analyze click |

Blocks or warns on `not_da` / `uncertain`; does not block `da`.

---

### 1. Company overview lane

Runs in parallel with events + people when `options.include_overview` is true (default).

#### 1a. Company summary card

| Field | Value |
|-------|-------|
| **Code** | `searxng_analyzer.generate_summary()` |
| **Model** | `perplexity/sonar-pro` → fallback `openai/gpt-4o-mini` |
| **Input** | Wikipedia and/or Serp snippets (up to ~6k chars) + Yahoo block + long field-extraction rules |
| **Output** | Structured markdown bullet list (~600–1,200 tokens) |
| **Calls** | 1 (+ 0.1 fallback on Sonar failure) |

#### 1b. CEO extraction

| Field | Value |
|-------|-------|
| **Code** | `get_ceo_from_serpapi_ai()` inside `generate_summary()` |
| **Model** | `perplexity/sonar-pro` |
| **Input** | ~6k chars of CEO-focused Serp snippets |
| **Output** | CEO name only (~5–15 tokens) |
| **Calls** | 1 |

#### 1c. Company description (6-sentence profile)

| Field | Value |
|-------|-------|
| **Code** | `searxng_analyzer.generate_description()` |
| **Model** | `anthropic/claude-sonnet-4-5` → fallback `openai/gpt-4o-mini` |
| **Input** | Verified fields from summary + source text (~3k tokens) |
| **Output** | Single paragraph (~250–450 tokens) |
| **Calls** | 1 |

---

### 2. Corporate events lane (v2)

Entry: `query_builder_v2.generate_corporate_events_v2()` via `server.py` `task_events()` when `query_version == "v2"`.

**Non-LLM steps (for context)**

| Step | Code | Notes |
|------|------|-------|
| Company type detection | `detect_company_type()` | Heuristic on Serp snippets — **no LLM** |
| Query build | `build_queries_v2()` | Proposals A–E from `config_v2.py` |
| Serp search | `serpapi_parallel_search_grouped()` | 15 results/query; default **16 queries** (enterprise) or **12** (startup) |
| Date validation | `validate_and_fix_event_dates()` | Rule-based — **no LLM** |

#### 2a. CE extraction — sharded (default)

| Field | Value |
|-------|-------|
| **Code** | `openrouter_extract_ce_events_json()` in `searxng_ce_helpers.py` |
| **Prompt** | `_build_ce_prompt_v2()` in `query_builder_v2.py` |
| **Model** | `anthropic/claude-sonnet-4.6` |
| **Sharding** | `CORPORATE_EVENTS_SHARD_SIZE=3` (default) → `ceil(query_count / 3)` parallel calls |
| **max_tokens** | `min(16000, max(12000, 220 × hits_in_shard))` per shard |
| **Enterprise** | 16 queries → **6 shards** |
| **Startup** | 12 queries → **4 shards** |

Per-shard `max_tokens` floor: 6,000 (startup) / 12,000 (enterprise).

#### 2b. CE extraction — legacy single call

| Field | Value |
|-------|-------|
| **When** | `CORPORATE_EVENTS_SHARD_SIZE=0` or test mode (`max_events <= 1`) |
| **Model** | `anthropic/claude-sonnet-4.6` |
| **max_tokens** | 32,000 |
| **Calls** | 1 |

#### 2c. Roster pass (Fix D, conditional)

| Field | Value |
|-------|-------|
| **When** | Snippets match investor-roster regex patterns (`split_roster_snippets`) |
| **Model** | `anthropic/claude-sonnet-4.6` |
| **max_tokens** | 16,000 |
| **Calls** | 0–1 |

#### 2d. Bidirectional counterparty search (Fix A, conditional)

| Field | Value |
|-------|-------|
| **When** | `BIDIRECTIONAL_CP_SEARCH` enabled (default) + M&A events with named counterparties |
| **Serp** | Up to 10 counterparty-perspective queries |
| **Model** | `anthropic/claude-sonnet-4.6` |
| **max_tokens** | 8,000 |
| **Calls** | 0–1 |

#### 2e. Counterparty type refinement

| Field | Value |
|-------|-------|
| **Code** | `refine_counterparty_types_with_ai()` |
| **Model** | `openai/gpt-4o-mini` (override: `COUNTERPARTY_TYPE_AI_MODEL`) |
| **When** | `COUNTERPARTY_TYPE_AI` not disabled; events have counterparties |
| **Batching** | Up to 40 counterparties per call |
| **max_tokens** | 2,048 (`COUNTERPARTY_TYPE_AI_MAX_TOKENS`) |
| **Calls** | 1–3 typical for 20 events |

#### 2f. Investor / counterparty backfill (Fix E, conditional)

| Field | Value |
|-------|-------|
| **Code** | `backfill_funding_round_investors()` |
| **When** | Incomplete funding rounds (≤2 investors) or incomplete M&A (missing target/acquirer) |
| **Disable** | `FUNDING_INVESTOR_BACKFILL=0` |

| Sub-step | Model | max_tokens | Trigger |
|----------|-------|------------|---------|
| Direct source URL fetch | `openai/gpt-4o-mini` | 512 | Event has `source_url`; HTML fetch succeeds |
| Serp snippet fallback | `openai/gpt-4o-mini` | 512 | Direct fetch yields &lt; 3 names |

**Calls:** 0–4 per analyze (one pair per incomplete event).

#### 2g. Counterparty enrichment (individuals + PR URLs)

| Field | Value |
|-------|-------|
| **Code** | `enrich_counterparties_with_individuals()` |
| **Model** | `perplexity/sonar-pro` |
| **Batching** | `COUNTERPARTY_ENRICH_BATCH_SIZE=5` deals per call |
| **Parallelism** | `COUNTERPARTY_ENRICH_PARALLEL_BATCHES=3` |
| **max_tokens** | `min(16000, 800 + 2200 × deals_in_batch)` |
| **Calls** | `ceil(events_with_counterparties / 5)` — e.g. 20 events → **4 calls** |

Individual LinkedIn Serp during analyze is **off by default** (`ENRICH_INDIVIDUAL_LINKEDIN_IN_ANALYZE` unset).

---

### 3. People / management lane

| Field | Value |
|-------|-------|
| **Code** | `searxng_analyzer.get_top_management()` |
| **When** | `options.include_individuals` true (default) |

| Step | Model | Notes |
|------|-------|-------|
| C-suite extraction | `perplexity/sonar-pro` | JSON array; context up to 8k chars |
| Fallback if Sonar empty | `anthropic/claude-sonnet-4-5` | ~15% of runs |
| Per-executive LinkedIn | SerpAPI only | No LLM |

---

### 4. Ownership detection (post-overview)

| Field | Value |
|-------|-------|
| **Code** | `detect_ownership_from_description()` |
| **Model** | `openai/gpt-4o-mini` |
| **Input** | Generated company description |
| **Output** | JSON-ish ownership label + reasoning |
| **Calls** | 1 |

---

## Token budget table

Estimates measured from prompt templates + representative Serp hit volumes (June 2025). **Typical** = expected median run; **Max out** = `max_tokens` cap in code (actual output is usually lower).

| # | Workflow | Model | Calls (typical) | Input / call | Output / call (typical) | Max out / call |
|---|----------|-------|-----------------|--------------|-------------------------|----------------|
| 0 | D&A pre-check | `anthropic/claude-sonnet-4-5` | 1 | ~2,900 | ~250 | ~600 |
| 1a | Summary card | `perplexity/sonar-pro` | 1 | ~3,900 | ~900 | ~2,500 |
| 1b | CEO extraction | `perplexity/sonar-pro` | 1 | ~1,500 | ~10 | ~30 |
| 1c | Description | `anthropic/claude-sonnet-4-5` | 1 | ~2,900 | ~350 | ~800 |
| 2a | CE extraction (sharded) | `anthropic/claude-sonnet-4.6` | 6 (ent) / 4 (startup) | ~5,500 | ~4,500 | 16,000 |
| 2b | CE single-call (alt mode) | `anthropic/claude-sonnet-4.6` | 1 | ~12,700 | ~12,000 | 32,000 |
| 2c | Roster pass | `anthropic/claude-sonnet-4.6` | 0.5 | ~4,600 | ~2,500 | 16,000 |
| 2d | Bidirectional pass | `anthropic/claude-sonnet-4.6` | 0.7 | ~4,900 | ~1,500 | 8,000 |
| 2e | Counterparty types | `openai/gpt-4o-mini` | 2 | ~1,100 | ~400 | 2,048 |
| 2f | Backfill — URL | `openai/gpt-4o-mini` | 1.5 | ~2,500 | ~120 | 512 |
| 2f | Backfill — Serp | `openai/gpt-4o-mini` | 0.8 | ~450 | ~100 | 512 |
| 2g | CP enrichment | `perplexity/sonar-pro` | 4 | ~700 | ~1,800 | 16,000 |
| 3 | Top management | `perplexity/sonar-pro` | 1 | ~2,600 | ~1,200 | ~3,000 |
| 3b | Mgmt fallback | `anthropic/claude-sonnet-4-5` | 0.15 | ~1,400 | ~800 | ~2,000 |
| 4 | Ownership | `openai/gpt-4o-mini` | 1 | ~600 | ~80 | ~200 |

---

## Scenario totals

| Scenario | LLM calls (typ.) | Input tokens | Output tokens | **Total tokens** |
|----------|------------------|--------------|---------------|------------------|
| **v2 events lane only** — enterprise, sharded | ~15 | ~46,000 | ~38,000 | **~84,000** |
| **v2 events lane only** — startup, sharded | ~13 | ~32,000 | ~28,000 | **~60,000** |
| **Other `/analyze` lanes** (overview + mgmt + ownership) | ~5 | ~12,000 | ~2,500 | **~14,500** |
| **Full v2 analyze** (enterprise, all default options) | ~20 | ~58,000 | ~40,500 | **~98,500** |
| **Full v2 analyze + D&A gate** | ~21 | ~61,000 | ~40,750 | **~102,000** |
| **Legacy CE mode** (`SHARD_SIZE=0`) | ~9 | ~35,000 | ~35,000 | **~70,000** (events only) |

### By model (full v2 enterprise analyze, typical)

| Model | Approx. share of total tokens |
|-------|-------------------------------|
| `anthropic/claude-sonnet-4.6` | ~75% (CE extraction dominates) |
| `perplexity/sonar-pro` | ~15% (summary, mgmt, enrichment) |
| `openai/gpt-4o-mini` | ~7% (types, backfill, ownership) |
| `anthropic/claude-sonnet-4-5` | ~3% (description + optional D&A gate) |

---

## v2 query packs (non-LLM, affects CE input size)

Built by `build_queries_v2()` — capped at `MAX_QUERY_COUNT=26` (`config_v2.py`).

| Pack | Function | Queries | When |
|------|----------|---------|------|
| **C** Classification | `queries_classification()` | 3 | Always |
| **A-startup** | `queries_startup()` | 9 | `is_startup` / small company |
| **A-enterprise** | `queries_enterprise()` | 10 + 0–3 date windows | Default enterprise |
| **D** PE sponsors | `queries_pe_sponsors()` | +2 | PE signal in classification snippets |
| **E** Disambiguation | `queries_disambiguated()` | +3 | Short or listed ambiguous names |

Date windows (Proposal B): `2023–2026`, `2019–2023`, `2015–2019` (deep window skipped if founded ≥ 2017).

---

## Environment variables that change token spend

| Variable | Default | Effect |
|----------|---------|--------|
| `CORPORATE_EVENTS_SHARD_SIZE` | `3` | `0` → single 32k-token CE call instead of parallel shards |
| `CORPORATE_EVENTS_LLM_CONCURRENCY` | `4` | Parallelism only; does not change total tokens |
| `BIDIRECTIONAL_CP_SEARCH` | `1` | `0` skips bidirectional LLM pass |
| `FUNDING_INVESTOR_BACKFILL` | `1` | `0` skips backfill LLM calls |
| `COUNTERPARTY_TYPE_AI` | enabled | `0` skips type-refinement LLM |
| `COUNTERPARTY_TYPE_AI_MODEL` | `openai/gpt-4o-mini` | Model for type refinement |
| `COUNTERPARTY_ENRICH_BATCH_SIZE` | `5` | Larger batches → fewer Sonar calls, bigger prompts |
| `ENRICH_INDIVIDUAL_LINKEDIN_IN_ANALYZE` | off | `1` adds Serp only (no extra LLM) |

Profile scope flags on `/analyze` (`options.include_overview`, `include_events`, `include_individuals`, `include_counterparties`) skip entire lanes or strip counterparty enrichment.

---

## Related AI workflows (not part of v2 analyze, same codebase)

These use LLMs but are **separate user actions**, not triggered by v2 analyze:

| Endpoint | Primary model | Typical purpose |
|----------|---------------|-----------------|
| `POST /smart_enrich_event` | Claude (event extract in `server.py`) | Deep single-event enrich from URL |
| `POST /api/search_individual_location` | gpt-4o-mini × 2 | Location extract + normalize |
| `POST /api/ia-writer/run-analysis` | `anthropic/claude-sonnet-4-5` × 13 | IA section writer (Exa + Sonnet) |

---

## Methodology & caveats

1. **Input tokens** — counted from rendered prompt templates with realistic Serp journal sizes (~35 hits/shard, ~120 hits legacy).
2. **Output tokens** — observed ranges from JSON event payloads (20 events × ~200–400 tokens each for CE extraction).
3. **OpenRouter `openrouter_chat()`** helpers (summary, mgmt, description, CEO) do **not** set `max_tokens`; outputs are bounded by model defaults and prompt design.
4. **Actual usage varies** with company news volume, number of incomplete events (backfill), roster snippets, and whether optional passes fire.
5. Re-run estimates after prompt changes to `_build_ce_prompt_v2()` or `generate_summary()` — CE prompt alone is ~4,500 tokens before snippets; snippets dominate total input.

### Quick measurement script

From repo root (requires network keys only if calling APIs; prompt sizing works offline):

```bash
python3 -c "
from query_builder_v2 import _build_ce_prompt_v2, build_queries_v2
from searxng_ce_helpers import format_ce_journal_from_hits
def est(s): return len(s)//4
hit = lambda i: {'title': f'Event {i}', 'snippet': 'raises funding led by X', 'link': f'https://ex.com/{i}', 'published_date': '2024-01-01'}
qs = build_queries_v2('Acme Corp', {'company_type':'enterprise','founded_year':2000})
journal = format_ce_journal_from_hits([hit(i) for i in range(35)])
p = _build_ce_prompt_v2('Acme Corp', 35, 20, journal, False)
print(f'Queries: {len(qs)}, CE shard prompt ~{est(p):,} tokens')
"
```

---

## Source files

| File | Role |
|------|------|
| `query_builder_v2.py` | v2 query packs + `generate_corporate_events_v2()` |
| `config_v2.py` | PE sponsors, ambiguous names, date windows, query cap |
| `searxng_ce_helpers.py` | CE LLM extract, type AI, backfill, journal formatting |
| `searxng_analyzer.py` | Overview, management, ownership, shared Serp helpers |
| `server.py` | `/analyze` routing (`query_version`), parallel executor |
| `api/da_classifier/service.py` | D&A pre-check |
| `templates/index.html` | v1/v2 toggle, D&A gate, `debug_queries` mode |
