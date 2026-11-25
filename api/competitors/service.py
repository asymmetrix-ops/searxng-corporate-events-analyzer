from __future__ import annotations

import json
import os
import re
import threading
import traceback
from typing import Any, Dict, List, Optional, Tuple

import requests

from . import job_store, matching, research, xano
from .http_retry import post_with_retry
from .prompts import (
    PEERS_SYSTEM_PROMPT,
    RELEVANCE_SYSTEM_PROMPT,
    TARGETS_GAP_SYSTEM_PROMPT,
    TARGETS_SYSTEM_PROMPT,
    build_gap_review_prompt,
    build_relevance_prompt,
    build_peers_user_prompt,
    build_targets_user_prompt,
)
from .schemas import (
    DataCompleteness,
    GenerateRequest,
    GenerateResult,
    PeerEntry,
    TargetEntry,
)

MODE_PEERS = "peers"
MODE_TARGETS = "targets"


def normalize_mode(value: Any) -> Optional[str]:
    """Maps the request `mode` to MODE_PEERS / MODE_TARGETS (None when unknown)."""
    v = str(value or MODE_PEERS).strip().lower()
    if v in ("peers", "peers_competitors", "peers_and_competitors"):
        return MODE_PEERS
    if v in ("targets", "acquisition_targets", "acquisition-targets"):
        return MODE_TARGETS
    return None

_OPENROUTER_KEY = (os.getenv("OPENROUTER_API_KEY") or os.getenv("OPEN_ROUTER_KEY") or "").strip()
_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
MODEL_COMPETITORS = os.getenv("MODEL_COMPETITORS", "deepseek/deepseek-chat")
MODEL_COMPETITORS_FALLBACK = os.getenv("MODEL_COMPETITORS_FALLBACK", "deepseek/deepseek-chat-v3-0324")

# How many candidates from the raw search_competitors pool get individually
# detail-checked (get_company_details + size/ownership gating). The pool can
# run into the hundreds; past the top-scored slice it's long-tail keyword
# noise, so this bounds Xano call volume per run rather than churning all of it.
_MAX_CANDIDATES_DETAILED = 40

# Unverified (not-in-Asymmetrix) peer names are only used to avoid an empty list.
# Once this many database-backed, relevance-reviewed peers exist they are dropped
# rather than padding the card — a short correct list beats a full weak one.
_MIN_VERIFIED_PEERS = 3

# Peers the CMS already trusts (analyst-curated / previously saved) are not re-judged.
_TRUSTED_MATCH_SOURCES = {"analyst_reverse"}


class _SkipStep(Exception):
    pass


class DisambiguationNeeded(Exception):
    def __init__(self, candidates: List[Dict[str, Any]]):
        self.candidates = candidates


class TargetNotFound(Exception):
    pass


# ─────────────────────────────────────────────────────────────────────────────
# Target resolution
# ─────────────────────────────────────────────────────────────────────────────

def resolve_target(payload: GenerateRequest) -> int:
    if payload.company_id is not None:
        return payload.company_id
    name = (payload.company_name or "").strip()
    if not name:
        raise TargetNotFound("Provide company_id or company_name.")
    matches = xano.search_companies(name, per_page=10)
    if not matches:
        raise TargetNotFound(f"No company found matching {name!r}.")
    exact = [m for m in matches if m.get("name", "").strip().lower() == name.lower()]
    if len(exact) == 1:
        return exact[0]["id"]
    if len(matches) == 1:
        return matches[0]["id"]
    raise DisambiguationNeeded(matches)


# ─────────────────────────────────────────────────────────────────────────────
# LLM reason synthesis (phrasing only — see prompts.py)
# ─────────────────────────────────────────────────────────────────────────────

def _openrouter_chat_json(
    model: str, system_prompt: str, user_prompt: str, tag: str, web_search: bool = False
) -> str:
    """
    web_search=True attaches OpenRouter's web-search plugin — this performs
    real search server-side and injects results into context, regardless of
    whether the underlying model natively supports tool use. Without this,
    prompts.py's v6.3 "WEB SEARCH AVAILABILITY AND PROTOCOL" section is pure
    fiction to the model: it has no way to search anything, and an
    instruction to "run one targeted web search per candidate" with no
    actual search capability is a direct invitation to fabricate confident-
    sounding results instead — the model doesn't know it can't do it.
    """
    if not _OPENROUTER_KEY:
        return ""
    payload: Dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.2,
        "max_tokens": 3000,
    }
    if web_search:
        # max_results caps a PER-SEARCH-CALL result count, not total searches —
        # the model can still invoke the plugin multiple times (once per
        # candidate, per the prompt's protocol) within one completion call.
        payload["plugins"] = [{"id": "web", "max_results": 3}]
    try:
        resp = post_with_retry(
            _OPENROUTER_URL,
            label=f"openrouter:{model}",
            headers={
                "Authorization": f"Bearer {_OPENROUTER_KEY}",
                "Content-Type": "application/json",
                "X-Title": tag[:60] or "competitors",
            },
            json=payload,
            # Web search adds real latency (multiple round-trip searches
            # before the model even starts composing) — the non-search
            # timeout (60s) was tuned for a plain completion call.
            timeout=(3, 150) if web_search else (3, 60),
        )
        if resp.status_code != 200:
            print(f"[competitors/reason-synthesis] OpenRouter {model} returned {resp.status_code}: {resp.text[:500]}", flush=True)
            return ""
        return resp.json()["choices"][0]["message"]["content"] or ""
    except Exception as exc:
        print(f"[competitors/reason-synthesis] OpenRouter call to {model} failed: {exc!r}", flush=True)
        return ""


def _extract_json(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        parts = text.split("```")
        text = parts[1] if len(parts) > 1 else text
        if text.startswith("json"):
            text = text[4:]
    text = text.strip()
    if not text.startswith("{"):
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if m:
            text = m.group(0)
    return text


def _fallback_peer_reason(c: Dict[str, Any]) -> str:
    basis = c.get("match_source", "sector/description match").replace("_", " ")
    reason = f"appears to be a comparable peer based on {basis} in available profile data (score {c.get('score', 0)})"
    if c.get("peer_scale_flag") == "flagged" and c.get("peer_size_ratio") is not None:
        reason += (
            f", though roughly {c['peer_size_ratio']:.1f}x the target's scale on available "
            "headcount/revenue data — included on activity/user overlap rather than comparable market position"
        )
    if c.get("reason_suffix"):
        reason += c["reason_suffix"]
    return reason


def _synthesize_reasons(target_name: str, peers: List[Dict[str, Any]]) -> Dict[str, str]:
    """Returns {str(company_id) or name (web-sourced): reason} for the peers."""
    peer_reasons: Dict[str, str] = {}
    if not _OPENROUTER_KEY or not peers:
        return peer_reasons

    peer_payload = [
        {
            "company_id": p.get("id") or p.get("name"),
            "sector": p.get("sector"),
            "match_source": p.get("match_source"),
            "score": p.get("score"),
            "already_competitor": p.get("already_competitor"),
            "dedup_note": p.get("reason_suffix"),
            "peer_size_ratio": p.get("peer_size_ratio"),
            "peer_scale_flag": p.get("peer_scale_flag"),
            "peer_scope_note": p.get("peer_scope_note"),
            "relevance_basis": p.get("relevance_basis"),
        }
        for p in peers
    ]

    system_prompt = PEERS_SYSTEM_PROMPT
    user_prompt = build_peers_user_prompt(target_name, peer_payload)
    tag = f"Competitors:{target_name[:40]}"
    raw = _openrouter_chat_json(MODEL_COMPETITORS, system_prompt, user_prompt, tag, web_search=True)
    if not raw:
        raw = _openrouter_chat_json(MODEL_COMPETITORS_FALLBACK, system_prompt, user_prompt, tag, web_search=True)
    if not raw:
        return peer_reasons
    try:
        parsed = json.loads(_extract_json(raw))
    except Exception:
        return peer_reasons

    for p in parsed.get("peers", []) or []:
        peer_reasons[str(p.get("company_id"))] = p.get("reason", "")
    return peer_reasons


def _fallback_target_reason(c: Dict[str, Any]) -> str:
    band = c.get("size_band")
    ratio = c.get("size_ratio")
    size_note = c.get("size_note") or ""
    if band == "unconfirmed" or ratio is None:
        size_txt = size_note or "size unconfirmed — no headcount/revenue data"
    else:
        size_txt = f"roughly {ratio * 100:.0f}% of the target's size"
        if band == "50_to_100":
            size_txt += " — larger than the usual add-on size for this acquirer"
        if c.get("headcount_unreliable"):
            size_txt += f" ({size_note})" if size_note else " (headcount field excluded as unreliable)"
    gap = (c.get("gap_area") or "").strip()
    gap_txt = (
        f"fills a specific gap: {gap}" if gap
        else "specific functional gap could not be established from available profile data"
    )
    reason = f"plausible gap-fill acquisition; {gap_txt}; {size_txt}"

    owning_parent = c.get("owning_parent")
    divestment = c.get("divestment_signal")
    date = c.get("divestment_event_date")
    # Scope the claim to the transaction — never a company-level attribute.
    date_clause = f" (announced {date})" if date else " (announcement date not disclosed)"
    # divestment_signal and owning_parent are INDEPENDENT facts; never imply a parent when none is recorded.
    if not c.get("independently_acquirable", True):
        if owning_parent:
            reason += f"; currently owned by {owning_parent}"
        else:
            reason += "; currently owned by an unnamed third party per corporate event history"
        if divestment:
            reason += f", with a pending divestment process{date_clause} that remains open per corporate event history"
    elif divestment:
        reason += (
            f"; appears to be in an active sale/strategic-review process per its own corporate "
            f"event history{date_clause} — no acquiring parent identified in the platform data"
        )
    if c.get("reason_suffix"):
        reason += c["reason_suffix"]
    return reason


def _llm_reason_missing_required_fact(t: Dict[str, Any], reason: str) -> bool:
    """A divestment signal with a named owning_parent requires that parent in the Reason."""
    owning_parent = t.get("owning_parent")
    if t.get("divestment_signal") and owning_parent:
        return owning_parent.strip().lower() not in (reason or "").lower()
    return False


_OWNERSHIP_CLAIM_RE = re.compile(
    r"\bowned by\b|\bacquiring parent\b|\bparent company\b|\ba subsidiary of\b", re.IGNORECASE
)


def _llm_reason_hallucinates_parent(t: Dict[str, Any], reason: str) -> bool:
    """True when the Reason asserts an owning parent although owning_parent is empty."""
    if t.get("owning_parent"):
        return False
    return bool(_OWNERSHIP_CLAIM_RE.search(reason or ""))


def _synthesize_target_reasons(target_name: str, targets: List[Dict[str, Any]]) -> Dict[str, str]:
    """Returns {str(company_id) or name (web-sourced): reason} for the acquisition targets."""
    reasons: Dict[str, str] = {}
    if not _OPENROUTER_KEY or not targets:
        return reasons

    payload = [
        {
            "company_id": t.get("id") or t.get("name"),
            "sector": t.get("sector"),
            "gap_area": t.get("gap_area"),
            "size_band": t.get("size_band"),
            "size_ratio": t.get("size_ratio"),
            "headcount_unreliable": t.get("headcount_unreliable"),
            "size_note": t.get("size_note"),
            "independently_acquirable": t.get("independently_acquirable"),
            "owning_parent": t.get("owning_parent"),
            "divestment_signal": t.get("divestment_signal"),
            "divestment_event_date": t.get("divestment_event_date"),
            "dedup_note": t.get("reason_suffix"),
        }
        for t in targets
    ]
    user_prompt = build_targets_user_prompt(target_name, payload)
    tag = f"AcquisitionTargets:{target_name[:40]}"
    raw = _openrouter_chat_json(MODEL_COMPETITORS, TARGETS_SYSTEM_PROMPT, user_prompt, tag, web_search=True)
    if not raw:
        raw = _openrouter_chat_json(MODEL_COMPETITORS_FALLBACK, TARGETS_SYSTEM_PROMPT, user_prompt, tag, web_search=True)
    if not raw:
        return reasons
    try:
        parsed = json.loads(_extract_json(raw))
    except Exception:
        return reasons
    for t in parsed.get("acquisition_targets", []) or []:
        reasons[str(t.get("company_id"))] = t.get("reason", "")
    return reasons


def _review_gap_fill(
    acquirer: Dict[str, Any], candidates: List[Dict[str, Any]]
) -> Optional[Dict[str, Dict[str, Any]]]:
    """Veto-only gap-fill review. Returns {str(company_id): {keep, gap_area, note}} or None on failure."""
    if not _OPENROUTER_KEY or not candidates:
        return None
    user_prompt = build_gap_review_prompt(acquirer, candidates)
    tag = f"TargetsGap:{str(acquirer.get('name'))[:30]}"
    raw = _openrouter_chat_json(MODEL_COMPETITORS, TARGETS_GAP_SYSTEM_PROMPT, user_prompt, tag)
    if not raw:
        raw = _openrouter_chat_json(MODEL_COMPETITORS_FALLBACK, TARGETS_GAP_SYSTEM_PROMPT, user_prompt, tag)
    if not raw:
        return None
    try:
        parsed = json.loads(_extract_json(raw))
    except Exception:
        return None
    out: Dict[str, Dict[str, Any]] = {}
    for row in parsed.get("reviews", []) or []:
        gap = str(row.get("gap_area") or "").strip()
        out[str(row.get("company_id"))] = {
            "keep": bool(row.get("keep")) and bool(gap),
            "gap_area": gap,
            "note": str(row.get("note") or "").strip(),
        }
    return out or None


def _review_relevance(
    target: Dict[str, Any], candidates: List[Dict[str, Any]]
) -> Optional[Dict[str, Dict[str, Any]]]:
    """
    Veto-only relevance review: one batched call that judges each candidate on end user,
    product and subsector (not broad sector tags). It can only keep or reject candidates it
    is given — inclusion is never invented here. Returns {str(company_id): verdict}, or None
    when the model call failed / returned nothing usable (caller falls back to a stricter
    deterministic rule).
    """
    if not _OPENROUTER_KEY or not candidates:
        return None
    user_prompt = build_relevance_prompt(target, candidates)
    tag = f"CompetitorsRelevance:{str(target.get('name'))[:30]}"
    raw = _openrouter_chat_json(MODEL_COMPETITORS, RELEVANCE_SYSTEM_PROMPT, user_prompt, tag)
    if not raw:
        raw = _openrouter_chat_json(MODEL_COMPETITORS_FALLBACK, RELEVANCE_SYSTEM_PROMPT, user_prompt, tag)
    if not raw:
        return None
    try:
        parsed = json.loads(_extract_json(raw))
    except Exception:
        return None
    out: Dict[str, Dict[str, Any]] = {}
    for row in parsed.get("reviews", []) or []:
        try:
            fit = int(row.get("fit"))
        except (TypeError, ValueError):
            continue
        out[str(row.get("company_id"))] = {
            "fit": max(0, min(3, fit)),
            "keep": bool(row.get("keep")) and fit >= 2,
            "basis": str(row.get("basis") or ""),
            "note": str(row.get("note") or "").strip(),
        }
    return out or None


# ─────────────────────────────────────────────────────────────────────────────
# Core pipeline
# ─────────────────────────────────────────────────────────────────────────────

def run_generate(company_id: int, progress_cb=None, mode: str = MODE_PEERS) -> GenerateResult:
    """
    progress_cb, when given, is called with the curated notes only (job_store's
    single `progress` field, for a lightweight "what's it doing now" line).
    The verbose per-step reasoning log is printed to the server console via
    _log() for local debugging, but deliberately never returned in the API
    response — only `notes` (curated callouts) ships in GenerateResult.
    """
    notes: List[str] = []
    is_targets = mode == MODE_TARGETS

    def _log(msg: str) -> None:
        """Verbose, unfiltered step-by-step log — server console only, never
        part of the API response."""
        print(f"[competitors/run_generate:{company_id}] {msg}", flush=True)

    def _note(msg: str) -> None:
        """Curated callout — goes into notes[] (the only log surface exposed
        via the API) and also to the console log for local debugging."""
        notes.append(msg)
        _log(msg)
        if progress_cb:
            progress_cb(msg)

    # Step 2: mandatory baseline gather on the target
    _log(f"[baseline] Fetching get_company_details({company_id})…")
    target_details = xano.get_company_details(company_id) or {}
    target_name = target_details.get("name") or f"Company {company_id}"
    if not target_details:
        _log(f"[baseline] get_company_details({company_id}) returned no row — proceeding with an empty profile.")
    else:
        _log(
            f"[baseline] Target resolved: {target_name!r}, sectors={matching.format_sectors(target_details) or '(none)'}, "
            f"linkedin_employee={target_details.get('linkedin_employee')}, Revenue_m={target_details.get('Revenue_m')}"
        )

    _log(f"[baseline] Fetching get_financial_metrics({company_id})…")
    target_financials = xano.get_financial_metrics(company_id)
    _log(f"[baseline] get_financial_metrics returned {len(target_financials)} row(s).")

    _log(f"[baseline] Fetching get_corporate_events(filter_company_ids=[{company_id}])…")
    target_events = xano.get_all_corporate_events([company_id])
    _log(f"[baseline] get_corporate_events (target) returned {len(target_events)} item(s).")

    products_users_exists: Optional[bool] = None
    products_users_check_error: Optional[str] = None
    _log(f"[baseline] Calling check_products_users({company_id})…")
    try:
        from api.products_users.service import check_products_users
        pu = check_products_users(company_id)
        products_users_exists = bool(pu.get("exist"))
        _log(f"[baseline] check_products_users({company_id}) -> exist={products_users_exists}")
    except Exception as exc:
        products_users_check_error = str(exc)
        _log(f"[baseline] check_products_users({company_id}) FAILED: {exc!r}")

    if products_users_check_error:
        # Distinguish "couldn't check" from "checked, no record" — check_products_users
        # lives in a different Xano API group that needs XANO_EMAIL/XANO_PASSWORD auth,
        # separate from this pipeline's own (public, no-auth) group. Swallowing this
        # silently used to report "products_users: false" as if it were a confirmed
        # absence when it was really just an unavailable check.
        _note(
            f"Products & Users existence check failed to run ({products_users_check_error}) — "
            "the products_users completeness flag below reflects an UNAVAILABLE check, not a "
            "confirmed absence of a record."
        )
    _note(
        "check_products_users only returns an existence boolean, not the actual Products & "
        "Services / Users & Use Cases content — peer matching below uses sector/description "
        "overlap from search_competitors as a proxy signal, not verified product-content overlap."
    )

    completeness = DataCompleteness(
        profile=bool(target_details),
        financials=bool(target_details.get("Revenue_m") is not None or target_financials),
        headcount=target_details.get("linkedin_employee") is not None,
        events=bool(target_events),
        products_users=bool(products_users_exists),
    )
    _log(f"[baseline] Data completeness: {completeness.dict()}")
    if not products_users_check_error and not completeness.products_users:
        _note("Target has no Products & Users record — peer matching falls back to sector overlap only.")
    if not completeness.headcount and not completeness.financials:
        _note("No headcount or financial data for the target — peer scale/scope gate cannot run on size; scale is unconfirmed.")

    # Step 3: raw candidate pool
    _log(f"[candidate-pool] Calling search_competitors_all({company_id})…")
    pool = xano.search_competitors_all(company_id)
    raw_candidates = pool.get("in_db_peers", []) or []
    target_company_meta = pool.get("target_company", {}) or {}
    existing_competitors = target_company_meta.get("existing_competitors") or []
    _log(
        f"[candidate-pool] search_competitors returned {len(raw_candidates)} raw candidate(s) across "
        f"{pool.get('pages_fetched', '?')} page(s) (truncated={pool.get('truncated')})."
    )
    if existing_competitors:
        _note(f"Target already has {len(existing_competitors)} competitor(s) set in Xano.")

    shortlist = sorted(raw_candidates, key=lambda c: -(c.get("score") or 0))
    always_include_ids = {c["id"] for c in raw_candidates if c.get("already_competitor")}
    top_ids = [c["id"] for c in shortlist[:_MAX_CANDIDATES_DETAILED]]
    detail_ids = list(dict.fromkeys(list(always_include_ids) + top_ids))[:_MAX_CANDIDATES_DETAILED + len(always_include_ids)]
    _log(f"[candidate-pool] Score-ranked shortlist: top {len(top_ids)} by score + {len(always_include_ids)} already-flagged competitor(s) = {len(detail_ids)} to detail-check.")

    # Named-peer seed: search_competitors' scoring is plain sector-tag overlap
    # with no embeddings, which systematically buries true scale peers behind
    # long-tail companies with more manually-entered secondary-sector tags
    # (e.g. WPP/Omnicom never surfacing near the top of Publicis's candidate
    # pool). Ask the LLM for real, well-known peer names as a SEED only —
    # every name still has to resolve against Xano and clear the same
    # size/ownership/dedup gates as any other candidate below.
    _log("[named-peer-seed] Asking LLM for known scale-peer names…")
    raw_by_id = {c["id"]: c for c in raw_candidates}
    existing_names_lower = {(c.get("name") or "").strip().lower() for c in raw_candidates}
    seed_not_in_db: List[str] = []
    try:
        if is_targets:
            raise _SkipStep()  # the named-peer seed proposes peers, not acquisition targets
        sector_hint = matching.format_sectors(target_details)
        suggested_names = research.suggest_named_peers(
            target_name, sector_hint, description=target_details.get("description") or ""
        )
        _log(f"[named-peer-seed] LLM suggested {len(suggested_names)} name(s): {suggested_names}")
    except _SkipStep:
        suggested_names = []
    except Exception as exc:
        suggested_names = []
        _note(f"Named-peer seed step failed to run ({exc}) — relying on search_competitors' own ranking only for scale peers.")

    for name in suggested_names:
        key = name.strip().lower()
        if (
            not key
            or matching.is_self_reference(name, target_name)
            or matching.is_scrape_artifact(name, target_name)
            or key in existing_names_lower
        ):
            _log(f"[named-peer-seed] Skipping {name!r} — already the target itself or already in the raw pool.")
            continue
        matches = xano.search_companies(name, per_page=3)
        exact = next((m for m in matches if m.get("name", "").strip().lower() == key), None)
        if exact:
            cid = exact["id"]
            if cid not in detail_ids:
                detail_ids.append(cid)
                raw_by_id[cid] = {
                    "id": cid, "name": exact["name"], "score": 15,
                    "match_source": "named_peer_seed", "already_competitor": False,
                }
                _note(f"Named-peer seed: added {exact['name']} (verified in Xano, id={cid}) — not surfaced by search_competitors' own ranking.")
        else:
            seed_not_in_db.append(name)
            _note(f"Named-peer seed: '{name}' not found in Asymmetrix database (confirmed via search_companies).")

    # Reverse lookup: analyst-written Company Analysis pieces that list this
    # company as a competitor of some other company (and that list's other
    # members). Manual, trusted signal — seeded like the named peers, still
    # subject to every gate below.
    try:
        # Analyst Company Analysis competitor lists are peer evidence only.
        reverse_rows = [] if is_targets else [r for r in xano.competitors_of_company(company_id) if r.get("id") and r["id"] != company_id]
    except Exception as exc:
        reverse_rows = []
        _note(f"Company Analysis reverse lookup failed ({exc!r}) — continuing without it.")
    reverse_added = 0
    for r in reverse_rows:
        cid = r["id"]
        if cid in raw_by_id:
            raw_by_id[cid] = {**raw_by_id[cid], "match_source": "analyst_reverse", "score": max(raw_by_id[cid].get("score") or 0, 15)}
        else:
            raw_by_id[cid] = {"id": cid, "name": r.get("name"), "score": 15, "match_source": "analyst_reverse", "already_competitor": False}
        if cid not in detail_ids:
            detail_ids.append(cid)
        reverse_added += 1
    if reverse_added:
        _note(f"Company Analysis: {reverse_added} competitor(s) seeded from analyst-written pieces that reference this company.")

    _note(f"Individually detail-checked {len(detail_ids)} of {len(raw_candidates)} raw candidates (score-ranked + already-flagged competitors + named-peer seed).")

    # Step 4: per-candidate detail
    _log(f"[detail-fetch] Fetching get_company_details for {len(detail_ids)} candidate(s)…")
    detailed: Dict[int, Dict[str, Any]] = {}
    for cid in detail_ids:
        d = xano.get_company_details(cid)
        if not d:
            _log(f"[detail-fetch] get_company_details({cid}) returned no row — dropping this candidate.")
            continue
        raw = raw_by_id.get(cid, {})
        detailed[cid] = {
            **d,
            "id": cid,
            "name": d.get("name") or raw.get("name"),
            "sector": matching.format_sectors(d),
            "description": raw.get("description") or d.get("description"),
            "full_description": d.get("description"),
            "score": raw.get("score", 0),
            "match_source": raw.get("match_source"),
            "already_competitor": raw.get("already_competitor", False),
            "own_match_score": raw.get("score", 0),
        }
        _log(
            f"[detail-fetch] {detailed[cid]['name']!r} (id={cid}): sector={detailed[cid]['sector'] or '(none)'}, "
            f"score={detailed[cid]['score']}, match_source={detailed[cid]['match_source']}, "
            f"already_competitor={detailed[cid]['already_competitor']}"
        )
    _log(f"[detail-fetch] {len(detailed)}/{len(detail_ids)} candidates had a usable get_company_details row.")

    # Step 4a: a company is never its own peer, and carve-out units ("…Business",
    # "…Division") are not standalone peers.
    for cid in list(detailed.keys()):
        c = detailed[cid]
        if cid == company_id or matching.is_self_reference(c.get("name"), target_name):
            _note(f"Excluded {c.get('name')!r} — it is the target company itself.")
            del detailed[cid]
        elif matching.is_carve_out_unit(c.get("name")):
            _note(f"Excluded {c.get('name')!r} from peers — a business unit of a larger company, not a standalone peer.")
            c["carve_out"] = True

    # Step 4b: D&A ring-fence — the DB should only ever surface a D&A peer
    # (or a company with D&A + another business focus).
    # ~95% of the time a non-D&A company (e.g. a pure financial investor) has
    # no place here at all, so every candidate is run through the D&A
    # classifier and dropped outright on a confident "not D&A" verdict. An
    # "uncertain" verdict is NOT grounds for exclusion — it is surfaced with a
    # da_flag so a reviewer can judge it, rather than silently guessed at.
    da_cache: Dict[str, Tuple[str, str]] = {}

    def _da_classify(name: str, description: Optional[str]) -> Tuple[str, str]:
        key = (name or "").strip().lower()
        if not key:
            return "uncertain", "low"
        if key in da_cache:
            return da_cache[key]
        try:
            from api.da_classifier.service import classify_company
            result = classify_company(name, description=description)
            verdict = result.get("verdict", "uncertain")
            confidence = result.get("confidence", "low")
            if verdict not in ("da", "not_da", "uncertain"):
                verdict = "uncertain"
            if confidence not in ("high", "medium", "low"):
                confidence = "low"
        except Exception as exc:
            _log(f"[da-gate] classify_company({name!r}) FAILED: {exc!r} — treating as uncertain.")
            verdict, confidence = "uncertain", "low"
        da_cache[key] = (verdict, confidence)
        return verdict, confidence

    _log(f"[da-gate] Running D&A classifier on {len(detailed)} detailed candidate(s)…")
    da_excluded_names: List[str] = []
    for cid in list(detailed.keys()):
        c = detailed[cid]
        verdict, confidence = _da_classify(c.get("name", ""), c.get("description"))
        if verdict == "not_da":
            _log(f"[da-gate] {c['name']!r} (id={cid}): verdict=not_da (confidence={confidence}) — excluded.")
            da_excluded_names.append(c["name"])
            del detailed[cid]
            continue
        c["da_verdict"] = verdict
        c["da_confidence"] = confidence
        c["da_flag"] = "D&A not confident" if verdict == "uncertain" else None
        _log(f"[da-gate] {c['name']!r} (id={cid}): verdict={verdict} (confidence={confidence})")
    if da_excluded_names:
        _note(
            f"D&A ring-fence: excluded {len(da_excluded_names)} candidate(s) classified as non-D&A "
            f"(e.g. financial investors, unrelated business focus) — {', '.join(da_excluded_names[:10])}"
            f"{'…' if len(da_excluded_names) > 10 else ''}. Only D&A companies, or companies with a "
            "D&A + other business focus, are retained."
        )

    # Step: batched corporate events for de-dup + ownership checks
    all_ids = [company_id] + list(detailed.keys())
    _log(f"[events] Fetching get_corporate_events(filter_company_ids=[{len(all_ids)} ids], Acquisition, Completed)…")
    completed_acquisitions = xano.get_all_corporate_events(
        all_ids, deal_types=["Acquisition"], deal_status=["Completed"]
    )
    _log(f"[events] {len(completed_acquisitions)} completed Acquisition event(s) found covering the target + candidate pool.")

    # Headcount sanity check (target once, each candidate) — peer_scale_scope_gate()
    # excludes a flagged headcount from its ratios, this also logs it to notes[].
    target_hc_note = matching.headcount_discrepancy_note(
        target_name, target_details.get("linkedin_employee"), target_details.get("description")
    )
    if target_hc_note:
        _note(target_hc_note)
    for c in detailed.values():
        hc_note = matching.headcount_discrepancy_note(c.get("name", ""), c.get("linkedin_employee"), c.get("description"))
        if hc_note:
            _note(hc_note)

    # ── Acquisition Targets (separate generator; never produces peers) ──────
    if is_targets:
        return _finish_targets(
            company_id=company_id,
            target_name=target_name,
            target_details=target_details,
            completeness=completeness,
            detailed=detailed,
            completed_acquisitions=completed_acquisitions,
            seed_not_in_db=seed_not_in_db,
            notes=notes,
            existing_competitors=existing_competitors,
            note=_note,
            log=_log,
            da_classify=_da_classify,
        )

    # ── Peers & Competitors ────────────────────────────────────────────────
    _log("[peers] Applying peer scale/scope gate, then tier_peer()…")
    peer_candidates = []
    for cid, c in detailed.items():
        entry = dict(c)
        include, peer_ratio, peer_flag, peer_scope = matching.peer_scale_scope_gate(
            target_details, c
        )
        if not include:
            _log(
                f"[peers] {c['name']!r} (id={cid}): excluded by peer scale/scope gate"
                f"{f' ({peer_scope})' if peer_scope else ''}"
            )
            if peer_scope and peer_scope.startswith("excluded:"):
                _note(f"Peer scale/scope gate: {c['name']} — {peer_scope}")
            continue
        entry["peer_size_ratio"] = peer_ratio
        entry["peer_scale_flag"] = peer_flag
        entry["peer_scope_note"] = peer_scope
        entry["confidence_tier"] = matching.tier_peer(entry)
        _log(
            f"[peers] {c['name']!r} (id={cid}): peer_scale_flag={peer_flag}, "
            f"peer_size_ratio={peer_ratio}, tier_peer -> {entry['confidence_tier']}"
        )
        if entry["confidence_tier"] != "D":
            peer_candidates.append(entry)
    _log(f"[peers] {len(peer_candidates)}/{len(detailed)} candidates cleared the peer confidence gate (Tier D excluded).")

    # Relevance review (veto-only): judge product / end-user / subsector fit, not broad sector.
    peer_candidates = [p for p in peer_candidates if not p.get("carve_out")]
    to_review = [
        p for p in peer_candidates
        if not p.get("already_competitor") and p.get("match_source") not in _TRUSTED_MATCH_SOURCES
    ]
    for p in peer_candidates:
        if p.get("already_competitor") or p.get("match_source") in _TRUSTED_MATCH_SOURCES:
            p["relevance_fit"] = 3
    if to_review:
        _log(f"[relevance] Reviewing {len(to_review)} peer candidate(s) on end user / product / subsector…")
        verdicts = _review_relevance(
            {
                "name": target_name,
                "sector": matching.format_sectors(target_details),
                "description": target_details.get("description"),
            },
            to_review,
        )
        reviewed: List[Dict[str, Any]] = []
        if verdicts is None:
            _note(
                "Relevance review unavailable — fell back to the stricter rule: broad sector-only "
                "(Tier C) peers were dropped."
            )
            for p in peer_candidates:
                if p in to_review and p.get("confidence_tier") == "C":
                    _log(f"[relevance] {p['name']!r}: dropped (Tier C, review unavailable).")
                    continue
                reviewed.append(p)
        else:
            for p in peer_candidates:
                if p not in to_review:
                    reviewed.append(p)
                    continue
                v = verdicts.get(str(p.get("id")))
                if v is None:
                    _log(f"[relevance] {p['name']!r}: no verdict returned — dropped (missing evidence is a reject).")
                    continue
                if not v["keep"]:
                    _note(f"Relevance review: excluded {p['name']} — {v['note'] or v['basis'] or 'weak fit'}")
                    continue
                p["relevance_fit"] = v["fit"]
                p["relevance_basis"] = v["note"]
                reviewed.append(p)
        _log(f"[relevance] {len(reviewed)}/{len(peer_candidates)} peer candidate(s) kept after relevance review.")
        peer_candidates = reviewed

    for name in seed_not_in_db:
        if len(peer_candidates) >= _MIN_VERIFIED_PEERS:
            _note(f"Dropped unverified named peer {name!r} — enough database-backed peers were found.")
            continue
        if matching.is_self_reference(name, target_name) or matching.is_scrape_artifact(name, target_name):
            continue
        verdict, confidence = _da_classify(name, None)
        if verdict == "not_da":
            _note(f"D&A ring-fence: excluded named-peer seed {name!r} — classified as non-D&A (confidence={confidence}).")
            continue
        peer_candidates.append({
            "id": None, "name": name, "sector": "", "in_db": False,
            "confidence_tier": "C", "match_source": "named_peer_seed_not_in_db", "score": 0,
            "already_competitor": False,
            "da_flag": "D&A not confident" if verdict == "uncertain" else None,
        })

    peer_candidates, dedup_notes = matching.dedupe_family(peer_candidates, completed_acquisitions)
    for n in dedup_notes:
        _note(n)
    peer_candidates = matching.rank_and_cap(peer_candidates, cap=10)
    _log(f"[peers] Ranked and capped to {len(peer_candidates)} (of {len(peer_candidates)} eligible, cap=10).")

    # Step 7: web search fallback for slots not filled from the DB pool
    seed_names_lower = {n.strip().lower() for n in seed_not_in_db}
    if len(peer_candidates) < _MIN_VERIFIED_PEERS:
        _log(f"[web-fallback] Only {len(peer_candidates)} verified peer(s) (< {_MIN_VERIFIED_PEERS}) — running web search for more…")
        web_peers = research.find_web_candidates(target_name, limit=_MIN_VERIFIED_PEERS - len(peer_candidates))
        _log(f"[web-fallback] Web search returned {len(web_peers)} candidate name(s) after DB-presence resolution.")
        for wp in web_peers:
            if matching.is_self_reference(wp["name"], target_name) or matching.is_scrape_artifact(wp["name"], target_name):
                _log(f"[web-fallback] Skipping {wp['name']!r} — the target itself or a scraped page title.")
                continue
            if wp["in_db"] or wp["name"].strip().lower() in seed_names_lower:
                _log(f"[web-fallback] Skipping {wp['name']!r} — already resolvable in DB or already added via named-peer seed.")
                continue
            verdict, confidence = _da_classify(wp["name"], None)
            if verdict == "not_da":
                _note(f"D&A ring-fence: excluded web-sourced peer {wp['name']!r} — classified as non-D&A (confidence={confidence}).")
                continue
            peer_candidates.append({
                "id": None, "name": wp["name"], "sector": "", "in_db": False,
                "confidence_tier": "C", "match_source": "web_search", "score": 0,
                "already_competitor": False,
                "da_flag": "D&A not confident" if verdict == "uncertain" else None,
            })
        if web_peers:
            _note(f"Web search supplemented {len([w for w in web_peers if not w['in_db']])} peer(s) not found in Asymmetrix database.")

    # Step 10-11: assemble entries
    peers_for_llm = [{**p, "id": p.get("id") or p.get("name")} for p in peer_candidates]
    _log(f"[reason-synthesis] Calling OpenRouter ({MODEL_COMPETITORS}) for {len(peers_for_llm)} peer(s)…")
    peer_reasons = _synthesize_reasons(target_name, peers_for_llm)
    _log(f"[reason-synthesis] Got {len(peer_reasons)} peer reason(s) back from the LLM.")

    peer_fallback_count = 0
    peer_entries: List[PeerEntry] = []
    for p in peer_candidates:
        key = str(p.get("id") or p.get("name"))
        llm_reason = peer_reasons.get(key)
        reason = llm_reason or _fallback_peer_reason(p)
        if not llm_reason:
            peer_fallback_count += 1
            _log(f"[reason-synthesis] {p['name']!r}: no LLM reason for key {key!r} — using deterministic fallback.")
        peer_entries.append(PeerEntry(
            company_id=p.get("id") or 0,
            name=p["name"],
            sector=p.get("sector", ""),
            reason=reason,
            already_competitor=p.get("already_competitor", False),
            in_db=p.get("id") is not None,
            confidence_tier=p.get("confidence_tier", "C"),
            da_flag=p.get("da_flag"),
        ))

    if not _OPENROUTER_KEY:
        _note("OPENROUTER_API_KEY not set — all Reason text below used the deterministic fallback template, not LLM-composed phrasing.")
    elif peer_fallback_count:
        _note(
            f"LLM reason synthesis returned no usable text for {peer_fallback_count} peer(s) — "
            "those entries used the deterministic fallback template instead of a synthesized reason."
        )

    if not peer_entries:
        _note("Peers & Competitors: None identified — no candidate cleared the confidence gate.")

    display_markdown = _render_markdown(peer_entries)
    _log(f"[done] Final: {len(peer_entries)} peer(s).")

    return GenerateResult(
        target_company_id=company_id,
        target_name=target_name,
        target_data_completeness=completeness,
        peers_and_competitors=peer_entries,
        display_markdown=display_markdown,
        notes=notes,
        existing_competitor_count=len(existing_competitors),
        fallback_reason_count=peer_fallback_count,
    )


def _finish_targets(
    *,
    company_id: int,
    target_name: str,
    target_details: Dict[str, Any],
    completeness: DataCompleteness,
    detailed: Dict[int, Dict[str, Any]],
    completed_acquisitions: List[Dict[str, Any]],
    seed_not_in_db: List[str],
    notes: List[str],
    existing_competitors: Any,
    note,
    log,
    da_classify,
) -> GenerateResult:
    """Acquisition Targets: size gate, independent-acquirability, gap-fill review, tiering, de-dup, Reasons."""
    log("[targets] Running size/ownership gates on each detailed candidate…")
    gated: List[Dict[str, Any]] = []
    for cid, c in detailed.items():
        if c.get("carve_out"):
            note(f"Excluded {c.get('name')!r} from Acquisition Targets — a business unit of a larger company, not a standalone target.")
            continue
        entry = dict(c)
        independent, owning_parent, self_owned = matching.independent_acquirability(
            cid, completed_acquisitions, target_company_id=company_id
        )
        if self_owned:
            note(
                f"Excluded {c.get('name')} from Acquisition Targets — already owned by the target "
                f"company itself ({target_name}); a company cannot acquire what it already owns."
            )
            continue
        passes, band, ratio, size_note, headcount_unreliable = matching.acquisition_size_gate(target_details, c)
        divestment = matching.has_active_divestment_signal(c)
        entry.update(
            size_band=band,
            size_ratio=ratio,
            size_note=size_note,
            headcount_unreliable=headcount_unreliable,
            independently_acquirable=independent or divestment,
            owning_parent=owning_parent,
            divestment_signal=divestment,
            divestment_event_date=c.get("last_event_date") if divestment else None,
        )
        if band == "excluded_larger":
            note(f"Excluded {entry['name']} from Acquisition Targets — larger than the target company ({ratio:.2f}x).")
            continue
        if not entry["independently_acquirable"]:
            note(f"Excluded {entry['name']} from Acquisition Targets — already owned by {owning_parent or 'a third party'}, no divestment signal.")
            continue
        gated.append(entry)
    log(f"[targets] {len(gated)}/{len(detailed)} candidates cleared the size/ownership gates.")

    # Gap-fill review (veto-only): the candidate must supply a specific gap the acquirer lacks.
    verdicts = _review_gap_fill(
        {
            "name": target_name,
            "sector": matching.format_sectors(target_details),
            "description": target_details.get("description"),
        },
        gated,
    ) if gated else None
    target_candidates: List[Dict[str, Any]] = []
    if gated and verdicts is None:
        note(
            "Gap-fill review unavailable — a specific gap could not be established for any "
            "database candidate, so none were proposed. Re-run to retry."
        )
    for e in gated if verdicts is not None else []:
        v = verdicts.get(str(e.get("id")))
        if v is None:
            log(f"[targets] {e['name']!r}: no gap-fill verdict returned — dropped (missing evidence is a reject).")
            continue
        if not v["keep"]:
            note(f"Gap-fill review: excluded {e['name']} — {v['note'] or 'no specific gap established'}")
            continue
        e["gap_area"] = v["gap_area"]
        e["confidence_tier"] = matching.tier_target(e, e["size_band"], True)
        if e["confidence_tier"] != "D":
            target_candidates.append(e)
    log(f"[targets] {len(target_candidates)} candidate(s) kept after gap-fill review.")

    target_candidates, dedup_notes = matching.dedupe_family(target_candidates, completed_acquisitions)
    for n in dedup_notes:
        note(n)
    target_candidates = matching.rank_and_cap(target_candidates, cap=10)

    # Web discovery: names that resolve to no Asymmetrix record are listed separately
    # ("not in Asymmetrix database"). Capped, Tier C, D&A ring-fenced.
    if len(target_candidates) < 10:
        try:
            web = research.find_web_candidates(target_name, limit=3, mode="acquisition_targets")
        except Exception as exc:
            web = []
            note(f"Web discovery failed ({exc!r}) — continuing without it.")
        known = {(t.get("name") or "").strip().lower() for t in target_candidates}
        added = 0
        for wp in web:
            key = wp["name"].strip().lower()
            if (
                wp.get("in_db") or key in known
                or matching.is_self_reference(wp["name"], target_name)
                or matching.is_scrape_artifact(wp["name"], target_name)
            ):
                continue
            verdict, confidence = da_classify(wp["name"], None)
            if verdict == "not_da":
                note(f"D&A ring-fence: excluded web-sourced target {wp['name']!r} — classified as non-D&A (confidence={confidence}).")
                continue
            target_candidates.append({
                "id": None, "name": wp["name"], "sector": "", "in_db": False,
                "confidence_tier": "C", "match_source": "web_search", "score": 0,
                "already_competitor": False, "size_band": "unconfirmed", "size_ratio": None,
                "size_note": "size unconfirmed — web-sourced, no platform headcount/revenue data",
                "independently_acquirable": True, "owning_parent": None,
                "divestment_signal": False, "divestment_event_date": None, "gap_area": "",
                "da_flag": "D&A not confident" if verdict == "uncertain" else None,
            })
            added += 1
        if added:
            note(f"Web discovery added {added} acquisition target(s) not found in Asymmetrix database (unverified, Tier C).")
    log(f"[targets] Ranked and capped to {len(target_candidates)} (cap=10).")

    targets_for_llm = [{**t, "id": t.get("id") or t.get("name")} for t in target_candidates]
    log(f"[reason-synthesis] Calling OpenRouter ({MODEL_COMPETITORS}) for {len(targets_for_llm)} target(s)…")
    target_reasons = _synthesize_target_reasons(target_name, targets_for_llm)

    fallback_count = 0
    fact_rejections = 0
    hallucination_rejections = 0
    entries: List[TargetEntry] = []
    for t in target_candidates:
        key = str(t.get("id") or t.get("name"))
        llm_reason = target_reasons.get(key)
        if llm_reason and _llm_reason_missing_required_fact(t, llm_reason):
            llm_reason = None
            fact_rejections += 1
        if llm_reason and _llm_reason_hallucinates_parent(t, llm_reason):
            llm_reason = None
            hallucination_rejections += 1
        reason = llm_reason or _fallback_target_reason(t)
        if not llm_reason:
            fallback_count += 1
        entries.append(TargetEntry(
            company_id=t.get("id") or 0,
            name=t["name"],
            sector=t.get("sector", ""),
            reason=reason,
            already_competitor=t.get("already_competitor", False),
            in_db=t.get("id") is not None,
            confidence_tier=t.get("confidence_tier", "C"),
            size_ratio_vs_target=t.get("size_ratio"),
            da_flag=t.get("da_flag"),
        ))

    if not _OPENROUTER_KEY:
        note("OPENROUTER_API_KEY not set — all Reason text used the deterministic fallback template, not LLM-composed phrasing.")
    elif fallback_count:
        note(f"LLM reason synthesis returned no usable text for {fallback_count} acquisition target(s) — those entries used the deterministic fallback.")
    if fact_rejections:
        note(f"LLM Reason rejected for {fact_rejections} target(s): it omitted the required owning-parent disclosure; fallback used.")
    if hallucination_rejections:
        note(f"LLM Reason rejected for {hallucination_rejections} target(s): it asserted an owning parent not present in the data; fallback used.")
    if not entries:
        note("Acquisition Targets: None identified — no candidate cleared the size/ownership/gap-fill gates.")

    log(f"[done] Final: {len(entries)} acquisition target(s).")
    return GenerateResult(
        mode=MODE_TARGETS,
        target_company_id=company_id,
        target_name=target_name,
        target_data_completeness=completeness,
        acquisition_targets=entries,
        display_markdown=_render_targets_markdown(entries),
        notes=notes,
        existing_competitor_count=len(existing_competitors),
        fallback_reason_count=fallback_count,
    )


def _render_targets_markdown(targets: List[TargetEntry]) -> str:
    lines = ["### ACQUISITION TARGETS (max 10)", ""]
    if not targets:
        lines.append("None identified.")
    for i, t in enumerate(targets, 1):
        suffix = " — not in Asymmetrix database" if not t.in_db else ""
        da_suffix = f" [{t.da_flag}]" if t.da_flag else ""
        lines.append(f"{i}. **{t.name}** — {t.sector} — {t.reason}{suffix}{da_suffix}; (ID: {t.company_id if t.in_db else 'n/a'})")
    return "\n".join(lines)


def _render_markdown(peers: List[PeerEntry]) -> str:
    lines = ["### PEERS & COMPETITORS (max 10)", ""]
    if not peers:
        lines.append("None identified.")
    for i, p in enumerate(peers, 1):
        suffix = " — not in Asymmetrix database" if not p.in_db else ""
        da_suffix = f" [{p.da_flag}]" if p.da_flag else ""
        lines.append(f"{i}. **{p.name}** — {p.sector} — {p.reason}{suffix}{da_suffix}; (ID: {p.company_id if p.in_db else 'n/a'})")
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# Write
# ─────────────────────────────────────────────────────────────────────────────

def write_competitors(company_id: int, peers: List[int], force_overwrite: bool = False) -> Dict[str, Any]:
    return xano.write_competitors(company_id=company_id, peers=peers, force_overwrite=force_overwrite)


# ─────────────────────────────────────────────────────────────────────────────
# Background job runner
# ─────────────────────────────────────────────────────────────────────────────

def run_generate_job_limited(job_id: str, company_id: int, semaphore: threading.Semaphore, mode: str = MODE_PEERS) -> None:
    """Same as run_generate_job, but blocks on `semaphore` first so a batch
    of jobs doesn't fire unbounded concurrent Serper/LLM calls at once."""
    with semaphore:
        run_generate_job(job_id, company_id, mode)


def run_generate_job(job_id: str, company_id: int, mode: str = MODE_PEERS) -> None:
    try:
        job_store.update_job(job_id, status="running", progress="Starting…")

        def _cb(msg: str) -> None:
            job_store.update_job(job_id, progress=msg)

        result = run_generate(company_id, progress_cb=_cb, mode=mode)
        drafted = (
            f"{len(result.acquisition_targets)} acquisition targets"
            if mode == MODE_TARGETS
            else f"{len(result.peers_and_competitors)} peers"
        )
        job_store.update_job(
            job_id,
            status="done",
            progress=f"Done — {drafted} drafted",
            result=result,
            company_name=result.target_name,
        )
    except Exception as exc:
        tb = traceback.format_exc()
        traceback.print_exc()
        try:
            # Full traceback (not just str(exc)) kept in `error` — this is
            # error reporting on an actual failure, not routine per-step
            # logging, so it stays even though the trace log itself doesn't.
            job_store.update_job(job_id, status="error", error=tb[-4000:], progress=f"Failed: {exc}")
        except Exception:
            pass
