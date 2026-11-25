"""
matching.py — deterministic gating, tiering, sizing and de-duplication.

Every decision that carries a real-world factual claim (a candidate is at too
disparate a scale, two candidates are the same corporate family) is computed here from structured Xano fields,
never left to an LLM to eyeball from prose. The LLM (see prompts.py) only
phrases the Reason sentence for whatever survives this module — it never
decides inclusion, tier, or the size comparison itself.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple


def _sector_name(entry: Any) -> str:
    """Live get_company_details returns primary_sectors as plain strings;
    the originally-documented shape was [{"sector_name": ...}] — accept both."""
    if isinstance(entry, dict):
        return entry.get("sector_name", "") or ""
    return str(entry or "")


def _parse_sectors(raw: Any) -> Dict[str, Any]:
    """get_company_details returns `sectors` as a JSON-encoded string, not a
    nested object — parse it defensively (also accepts an already-parsed dict)."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, TypeError):
            return {}
    return {}


def format_sectors(details: Optional[Dict[str, Any]]) -> str:
    if not details:
        return ""
    sectors = _parse_sectors(details.get("sectors"))
    primary = [_sector_name(s) for s in (sectors.get("primary_sectors") or [])]
    primary = [p for p in primary if p]
    if primary:
        return " / ".join(primary[:3])
    return ""


def _safe_float(val: Any) -> Optional[float]:
    """Numeric fields (Revenue_m, EBITDA_m, ...) come back from Xano as
    strings (e.g. "18100") — coerce defensively rather than assuming a type."""
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Name-based guards: a company must never appear as its own peer, and neither
# page-title scrape artefacts nor carve-out units belong in a peer list.
# ─────────────────────────────────────────────────────────────────────────────

_CORP_SUFFIXES = {
    "inc", "incorporated", "ltd", "limited", "llc", "llp", "plc", "gmbh", "ag", "sa", "sas",
    "srl", "spa", "bv", "nv", "oy", "ab", "as", "aps", "kk", "co", "corp", "corporation",
    "company", "holdings", "holding", "the",
}
# Words that show up when a company name was scraped from a page/listing title
# ("Gemlease. Compare Empyrean", "Acme Pricing & Reviews") rather than being a name.
_SCRAPE_WORDS = {
    "compare", "comparison", "vs", "versus", "alternatives", "alternative", "competitors",
    "review", "reviews", "pricing", "profile", "wiki", "news", "overview", "login",
}
_CARVE_OUT_RE = re.compile(
    r"\b(business|division|business unit|segment|product line)\s*$", re.IGNORECASE
)


def _name_tokens(name: Any) -> List[str]:
    return re.findall(r"[a-z0-9]+", str(name or "").lower().replace("&", " and "))


def normalize_company_name(name: Any) -> Tuple[str, ...]:
    """Lower-cased tokens with legal-form suffixes removed ("Dynatech International As" ->
    ("dynatech", "international"))."""
    return tuple(t for t in _name_tokens(name) if t not in _CORP_SUFFIXES)


def is_self_reference(candidate_name: Any, target_name: Any) -> bool:
    """True when a candidate name is the target itself, allowing for legal-form suffixes
    and scrape noise ("Dynatech International As", "Empyrean Solutions Inc")."""
    cand = normalize_company_name(candidate_name)
    tgt = normalize_company_name(target_name)
    if not cand or not tgt:
        return False
    if cand == tgt:
        return True
    extras = set(cand) - set(tgt)
    return set(tgt) <= set(cand) and extras <= _SCRAPE_WORDS


def is_scrape_artifact(candidate_name: Any, target_name: Any) -> bool:
    """A web-sourced name that is a page title mentioning the target, not a company."""
    cand = set(_name_tokens(candidate_name))
    if not cand & _SCRAPE_WORDS:
        return False
    tgt = [t for t in normalize_company_name(target_name) if len(t) >= 4]
    return any(t in cand for t in tgt)


def is_carve_out_unit(name: Any) -> bool:
    """"...Global Platforms & Systems Business": a unit of a larger company, not a standalone peer."""
    return bool(_CARVE_OUT_RE.search(str(name or "").strip()))


def _symmetric_disparity_ratio(a: Optional[float], b: Optional[float]) -> Optional[float]:
    if a is None or b is None or a <= 0 or b <= 0:
        return None
    return max(a, b) / min(a, b)


def _primary_sector_count(details: Dict[str, Any]) -> int:
    sectors = _parse_sectors(details.get("sectors"))
    primary = sectors.get("primary_sectors") or []
    return len([p for p in primary if _sector_name(p)])


def _entity_scale_metric(details: Dict[str, Any]) -> Optional[float]:
    rev = _safe_float(details.get("Revenue_m"))
    if rev is not None and rev > 0:
        return rev
    head = _safe_float(details.get("linkedin_employee"))
    if head is not None and head > 0:
        return head
    return None


def _scope_disparity_excludes(
    target_details: Dict[str, Any], candidate_details: Dict[str, Any]
) -> Optional[str]:
    """Qualitative scope gate: diversified peer candidate vs specialist target."""
    t_n = _primary_sector_count(target_details)
    c_n = _primary_sector_count(candidate_details)
    if c_n < 3 or t_n > 2:
        return None
    t_scale = _entity_scale_metric(target_details)
    c_scale = _entity_scale_metric(candidate_details)
    if t_scale is None or c_scale is None or c_scale <= t_scale * 1.5:
        return None
    return (
        f"excluded: overlap is a minor segment of {candidate_details.get('name')}'s much broader, "
        f"diversified business — not a comparable market peer to {target_details.get('name')}'s specialist focus."
    )


def peer_scale_scope_gate(
    target_details: Dict[str, Any], candidate_details: Dict[str, Any]
) -> Tuple[bool, Optional[float], Optional[str], Optional[str]]:
    """
    Returns (include_in_peers, peer_size_ratio, peer_scale_flag, peer_scope_note).

    peer_scale_flag is "comparable", "flagged" (3x–10x band), or None when the
    numeric ratio could not be computed.
    """
    t_head_raw = _safe_float(target_details.get("linkedin_employee"))
    c_head_raw = _safe_float(candidate_details.get("linkedin_employee"))
    t_rev = _safe_float(target_details.get("Revenue_m"))
    c_rev = _safe_float(candidate_details.get("Revenue_m"))

    target_bad = headcount_discrepancy_note(
        target_details.get("name", ""), t_head_raw, target_details.get("description")
    )
    candidate_bad = headcount_discrepancy_note(
        candidate_details.get("name", ""), c_head_raw, candidate_details.get("description")
    )
    headcount_unreliable = bool(target_bad or candidate_bad)
    t_head = None if headcount_unreliable else t_head_raw
    c_head = None if headcount_unreliable else c_head_raw

    scope_exclude = _scope_disparity_excludes(target_details, candidate_details)
    if scope_exclude:
        return False, None, None, scope_exclude

    ratio_head = _symmetric_disparity_ratio(t_head, c_head)
    ratio_rev = _symmetric_disparity_ratio(t_rev, c_rev)
    ratios = [r for r in (ratio_head, ratio_rev) if r is not None]

    scope_notes: List[str] = []
    if headcount_unreliable:
        scope_notes.append(
            "scale comparison used revenue only — headcount field excluded as unreliable"
        )
    if ratio_head is not None and ratio_rev is not None:
        lo, hi = min(ratio_head, ratio_rev), max(ratio_head, ratio_rev)
        if lo > 0 and hi / lo >= 2:
            scope_notes.append(
                f"headcount implies ~{ratio_head:.1f}x scale gap vs revenue ~{ratio_rev:.1f}x"
            )
    peer_scope_note = "; ".join(scope_notes) if scope_notes else None

    if not ratios:
        unconfirmed = (
            "scale unconfirmed — no headcount/revenue data; included on activity/user signal only"
        )
        return True, None, None, unconfirmed

    worst = max(ratios)
    if worst > 10:
        extra = peer_scope_note or f"excluded: ~{worst:.1f}x scale ratio exceeds peer comparability threshold"
        return False, worst, None, extra

    if worst > 3:
        return True, worst, "flagged", peer_scope_note

    return True, worst, "comparable", peer_scope_note


# ─────────────────────────────────────────────────────────────────────────────
# Headcount sanity check — linkedin_employee vs. a figure mentioned in the
# company's own description (catches cases like Omnicom's linkedin_employee=1986
# vs. "~74,900 staff" in its own description text — a single-field size gate
# has no way to notice that on its own).
# ─────────────────────────────────────────────────────────────────────────────

_EMPLOYEE_MENTION_RE = re.compile(r"([\d,]{3,7})\s*(?:employees|staff|people|headcount)", re.IGNORECASE)


def _extract_described_headcount(description: str) -> Optional[int]:
    if not description:
        return None
    m = _EMPLOYEE_MENTION_RE.search(description)
    if not m:
        return None
    try:
        return int(m.group(1).replace(",", ""))
    except ValueError:
        return None


def headcount_discrepancy_note(name: str, linkedin_employee: Any, description: str) -> Optional[str]:
    """Returns a warning string if linkedin_employee diverges >=3x from a
    headcount figure mentioned in the company's own description text, else None.

    Called both standalone (to log a general data-quality note for any
    candidate) AND internally by peer_scale_scope_gate(), which excludes a
    flagged headcount from its ratio computation rather than trusting it."""
    described = _extract_described_headcount(description or "")
    li = _safe_float(linkedin_employee)
    if described is None or li is None or li <= 0:
        return None
    ratio = described / li
    if ratio >= 3 or ratio <= 1 / 3:
        return (
            f"{name}: linkedin_employee field ({int(li)}) diverges sharply from a headcount "
            f"mentioned in its own description (~{described}) — excluded from the peer "
            "scale gate's ratio computation; treat this entry's size comparison cautiously."
        )
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Cross-candidate parent/subsidiary de-duplication (within one output list)
# ─────────────────────────────────────────────────────────────────────────────

def dedupe_family(
    candidates: List[Dict[str, Any]], completed_acquisitions: List[Dict[str, Any]]
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """
    candidates: list of merged candidate dicts (must include "id", "name",
    and, for the diversified-holding-company exception, "own_match_score" —
    the score the parent earned independently of the subsidiary, if any).

    Collapses any pair in `candidates` where one has completed an Acquisition
    of the other into a single representative row, per the resolution rule:
    keep the acquirer/parent by default, unless it is a diversified holding
    company with no independently-scored overlap of its own (own_match_score
    is falsy/zero), in which case keep the subsidiary and note the parent.
    """
    by_id = {c["id"]: c for c in candidates}
    notes: List[str] = []
    dropped: set = set()

    for ev in completed_acquisitions:
        target_ids = {t.get("id") for t in (ev.get("targets") or [])}
        buyer_ids = {b.get("id") for b in (ev.get("buyers_investors") or [])}
        pair_targets = target_ids & by_id.keys()
        pair_buyers = buyer_ids & by_id.keys()
        if not pair_targets or not pair_buyers:
            continue
        for sub_id in pair_targets:
            for parent_id in pair_buyers:
                if sub_id == parent_id or sub_id in dropped or parent_id in dropped:
                    continue
                sub = by_id[sub_id]
                parent = by_id[parent_id]
                parent_has_own_signal = bool(parent.get("own_match_score"))
                if parent_has_own_signal:
                    keep, drop = parent, sub
                    keep_role, drop_role = "parent", "subsidiary"
                else:
                    keep, drop = sub, parent
                    keep_role, drop_role = "subsidiary (parent is a non-competing holding company)", "parent"
                dropped.add(drop["id"])
                keep["reason_suffix"] = (
                    f"; operates as part of {parent['name']}" if keep is sub else
                    f"; includes {sub['name']}, acquired into this group"
                )
                notes.append(
                    f"De-duplicated {sub['name']} / {parent['name']} — kept {keep_role} "
                    f"({keep['name']}), dropped {drop_role} ({drop['name']})"
                )

    return [c for c in candidates if c["id"] not in dropped], notes


# ─────────────────────────────────────────────────────────────────────────────
# Confidence tiering
# ─────────────────────────────────────────────────────────────────────────────

def tier_peer(candidate: Dict[str, Any]) -> str:
    """
    Peers & Competitors — looser gate. Products & Users content isn't
    actually retrievable via check_products_users (it only returns an
    existence boolean, not the signal content — see service.py note), so
    match_source/score from search_competitors stand in as the activity
    and sector overlap signal.
    """
    match_source = (candidate.get("match_source") or "").lower()
    score = candidate.get("score") or 0
    has_sector = bool(candidate.get("sector"))

    # Named-peer seed entries were proposed by real-world recognition, not tag
    # overlap, and already passed a Xano existence check — don't let a low
    # raw tag-score bury a verified, well-known peer the way it does in
    # search_competitors' own ranking.
    if match_source in {"named_peer_seed", "analyst_reverse"}:
        return "A" if has_sector else "B"

    if match_source in {"focus_match", "description_match"} and has_sector and score >= 10:
        tier = "A"
    elif has_sector and score >= 5:
        tier = "B"
    elif has_sector or score:
        tier = "C"
    else:
        tier = "D"

    if tier == "D":
        return tier

    note = (candidate.get("peer_scope_note") or "").lower()
    if candidate.get("peer_scale_flag") is None and "scale unconfirmed" in note:
        if tier in ("A", "B"):
            return "C"
    if candidate.get("peer_scale_flag") == "flagged" and tier == "A":
        return "B"
    return tier


def rank_and_cap(candidates: List[Dict[str, Any]], cap: int = 10) -> List[Dict[str, Any]]:
    """Reviewed relevance_fit first (product / workflow / end-user fit), then tier A->B->C;
    within that prefer already_competitor then higher raw score. Entries with no review
    (trusted human-curated ones) sort as before. D is never included
    (callers should filter first)."""
    order = {"A": 0, "B": 1, "C": 2}
    ranked = sorted(
        candidates,
        key=lambda c: (
            -(c.get("relevance_fit") if c.get("relevance_fit") is not None else 2),
            order.get(c.get("confidence_tier", "C"), 3),
            0 if c.get("already_competitor") else 1,
            -(c.get("score") or 0),
        ),
    )
    return ranked[:cap]


# ─────────────────────────────────────────────────────────────────────────────
# Acquisition Targets (restored from docs/ACQUISITION_TARGETS_EXTRACTED_LOGIC.md)
# ─────────────────────────────────────────────────────────────────────────────

# Active divestment signal on a candidate's own most recent event — see has_active_divestment_signal().
_DIVESTMENT_DEAL_TYPES = {"sale", "divestment", "dual track", "dual-track"}
_DIVESTMENT_STATUSES = {"strategic review", "deal prep", "in market"}


# Acquisition-target size gate
# ─────────────────────────────────────────────────────────────────────────────

def _ratio(candidate_val: Optional[float], target_val: Optional[float]) -> Optional[float]:
    if candidate_val is None or target_val is None or target_val <= 0:
        return None
    return candidate_val / target_val


def acquisition_size_gate(
    target_details: Dict[str, Any], candidate_details: Dict[str, Any]
) -> Tuple[bool, str, Optional[float], str, bool]:
    """
    Returns (passes_gate, size_band, best_ratio, note, headcount_unreliable).

    size_band ∈ {"at_or_below_50", "50_to_100", "unconfirmed"}.
    passes_gate is False only when the candidate is confirmed LARGER than the
    target on an available metric — that is a hard exclusion, not a downgrade.

    headcount_unreliable is True when either side's linkedin_employee field
    was flagged by headcount_discrepancy_note() as inconsistent with its own
    description text — in that case the headcount ratio is EXCLUDED from the
    comparison entirely (not merely disclosed alongside it), so a known-bad
    field can never drive size_band to a confident "at_or_below_50"/"50_to_100"
    on its own. Detection and decision used to be two disconnected code paths:
    headcount_discrepancy_note() only wrote to the run's notes[] log while this
    gate kept reading the raw field directly — meaning a flagged-bad headcount
    (e.g. Omnicom's linkedin_employee=1986 vs. "~74,900 staff" in its own
    description) could still silently produce a confident Tier A. Fixed by
    having the gate call the same check before using either headcount value.
    """
    t_head_raw = _safe_float(target_details.get("linkedin_employee"))
    c_head_raw = _safe_float(candidate_details.get("linkedin_employee"))
    t_rev = _safe_float(target_details.get("Revenue_m"))
    c_rev = _safe_float(candidate_details.get("Revenue_m"))

    target_bad = headcount_discrepancy_note(
        target_details.get("name", ""), t_head_raw, target_details.get("description")
    )
    candidate_bad = headcount_discrepancy_note(
        candidate_details.get("name", ""), c_head_raw, candidate_details.get("description")
    )
    headcount_unreliable = bool(target_bad or candidate_bad)

    # Exclude headcount from the ratio pool entirely when unreliable, rather
    # than silently trusting it or only disclosing a disagreement that
    # requires BOTH ratios present to even detect (revenue is often just
    # missing, not disagreeing — that's a distinct, undefended case).
    t_head = None if headcount_unreliable else t_head_raw
    c_head = None if headcount_unreliable else c_head_raw

    ratio_head = _ratio(c_head, t_head)
    ratio_rev = _ratio(c_rev, t_rev)

    ratios = [r for r in (ratio_head, ratio_rev) if r is not None]
    if not ratios:
        note = "size unconfirmed — no headcount/revenue data"
        if headcount_unreliable and c_head_raw is not None:
            note = (
                "size unconfirmed — headcount field is flagged unreliable (diverges from the "
                "company's own description) and excluded from this comparison; no usable revenue "
                "data available either"
            )
        return True, "unconfirmed", None, note, headcount_unreliable

    note = ""
    if ratio_head is not None and ratio_rev is not None and (ratio_head > 1.0) != (ratio_rev > 1.0):
        note = (
            f"headcount ratio {ratio_head:.2f}x vs revenue ratio {ratio_rev:.2f}x disagree in "
            "direction — both disclosed rather than picking the favorable one"
        )
    elif headcount_unreliable:
        note = "headcount field excluded from this comparison as unreliable — ratio computed from revenue only"

    if any(r > 1.0 for r in ratios):
        return (
            False, "excluded_larger", max(ratios),
            note or "larger than the target on an available size metric", headcount_unreliable,
        )

    best = max(ratios)
    if best <= 0.5:
        return True, "at_or_below_50", best, note, headcount_unreliable
    return (
        True, "50_to_100", best,
        note or "larger than the usual add-on size for this acquirer", headcount_unreliable,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Independent-acquirability (ownership) check
# ─────────────────────────────────────────────────────────────────────────────

def independent_acquirability(
    candidate_id: int,
    completed_acquisitions: List[Dict[str, Any]],
    target_company_id: Optional[int] = None,
) -> Tuple[bool, Optional[str], bool]:
    """
    completed_acquisitions: rows from get_corporate_events filtered to
    deal_type=Acquisition, deal_status=Completed, covering the candidate pool.

    Returns (independently_acquirable, owning_parent_name_or_None, self_owned).

    A candidate already owned by a third party is not independently acquirable
    UNLESS that same candidate has an active divestment signal on its most
    recent event (checked separately by the caller via has_active_divestment_signal).

    self_owned is a DISTINCT third case, not folded into the divestment-allows-
    inclusion path: it is True when the candidate's current owner IS the
    target company itself being analyzed (target_company_id). A company can
    never "acquire" a subsidiary it already owns, no matter what divestment
    signal appears on that subsidiary's own event history — that scenario
    means the TARGET is the seller, not a prospective buyer, which is a
    different card entirely (an asset the target may soon lose, not one it
    could acquire) and out of scope here regardless of divestment status. The
    caller must exclude self_owned candidates unconditionally, before any
    divestment-based re-inclusion logic runs.
    """
    for ev in completed_acquisitions:
        target_ids = {t.get("id") for t in (ev.get("targets") or [])}
        if candidate_id in target_ids:
            buyers = ev.get("buyers_investors") or []
            parent_id = buyers[0].get("id") if buyers else None
            parent_name = buyers[0].get("name") if buyers else None
            self_owned = target_company_id is not None and parent_id == target_company_id
            return False, parent_name, self_owned
    return True, None, False


def has_active_divestment_signal(details: Dict[str, Any]) -> bool:
    deal_type = (details.get("last_event_type") or "").strip().lower()
    status = (details.get("last_event_status") or "").strip().lower()
    return deal_type in _DIVESTMENT_DEAL_TYPES and status in _DIVESTMENT_STATUSES


# ─────────────────────────────────────────────────────────────────────────────
# Cross-candidate parent/subsidiary de-duplication (within one output list)

def tier_target(candidate: Dict[str, Any], size_band: str, gap_fill_signal: bool) -> str:
    if size_band == "excluded_larger":
        return "D"
    if not candidate.get("independently_acquirable", True) and not candidate.get("divestment_signal"):
        return "D"
    if not gap_fill_signal:
        return "D"
    if size_band == "at_or_below_50":
        return "A"
    if size_band == "50_to_100":
        return "B"
    return "C"  # unconfirmed size, gap-fill present
