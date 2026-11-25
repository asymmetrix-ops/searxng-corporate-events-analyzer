# Acquisition Targets — logic extracted from Peers & Competitors

Everything below was removed from `api/competitors/` and is reproduced verbatim from the pre-removal source (line numbers refer to the files as they were). Nothing here is active any more.

Pipeline summary: for every detail-checked candidate → (1) drop if the target already owns it → (2) **size gate** (hard exclusion if larger than the target; band ≤50% / 50–100% / unconfirmed) → (3) **independent-acquirability** (drop if owned by a third party unless it has an active divestment signal) → (4) **tier_target** (A/B/C/D, D excluded) → (5) parent/subsidiary de-dup → (6) rank + cap 10 → (7) LLM writes one Reason per entry (gap-fill + size ratio + ownership disclosure) → (8) post-hoc fact checks reject LLM text that omits the owning parent or invents one → deterministic fallback Reason.

---
## 1. matching.py — size gate (lines 20-22, 127-217)

```python
# on a candidate's own most recent event — see independent_acquirability().
_DIVESTMENT_DEAL_TYPES = {"sale", "divestment", "dual track", "dual-track"}
_DIVESTMENT_STATUSES = {"strategic review", "deal prep", "in market"}
```

```python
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
# Peers & Competitors scale / scope disparity gate (v6.4)
```


## 2. matching.py — independent-acquirability + divestment signal (lines 369-415)

```python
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
```


## 3. matching.py — tier_target (lines 514-525)

```python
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
```


## 4. service.py — fallback Reason + LLM fact-checks (lines 164-262)

```python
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
            # size_note here is "headcount excluded as unreliable — ratio computed
            # from revenue only" (or the head/revenue disagreement text) — surface
            # it, don't just silently use whichever ratio survived the exclusion.
            size_txt += f" ({size_note})" if size_note else " (headcount field excluded as unreliable)"
    reason = f"plausible gap-fill acquisition per sector/profile overlap; {size_txt}"

    owning_parent = c.get("owning_parent")
    divestment = c.get("divestment_signal")
    date = c.get("divestment_event_date")
    # Scope the claim to the specific transaction, per house style — never
    # phrase deal_status/last_event_status as a company-level attribute.
    date_clause = f" (announced {date})" if date else " (announcement date not disclosed)"

    # divestment_signal and owning_parent are INDEPENDENT booleans in the
    # underlying data — has_active_divestment_signal() only reads the
    # candidate's own last_event_type/status, with no requirement that a
    # completed-acquisition event (the only source of owning_parent) exists
    # at all. A founder/PE-owned company can flag itself for sale with zero
    # acquisition history on record. These branches must NOT assume divestment
    # implies a parent, or vice versa — that assumption is exactly what let
    # an earlier LLM run hallucinate "currently owned by a parent" for a
    # candidate whose owning_parent was None.
    if not c.get("independently_acquirable", True):
        if owning_parent:
            reason += f"; currently owned by {owning_parent}"
        else:
            reason += "; currently owned by an unnamed third party per corporate event history"
        if divestment:
            reason += f", with a pending divestment process{date_clause} that remains open per corporate event history"
    elif divestment:
        # Independent (no identified parent) but flagged for an active
        # sale/strategic-review process on its own event history.
        reason += (
            f"; appears to be in an active sale/strategic-review process per its own corporate "
            f"event history{date_clause} — no acquiring parent identified in Xano's data"
        )

    if c.get("reason_suffix"):
        reason += c["reason_suffix"]
    return reason


def _llm_reason_missing_required_fact(t: Dict[str, Any], reason: str) -> bool:
    """
    The LLM is a phrasing layer only — nothing upstream previously verified it
    actually used the facts it was given. This is a narrow, cheap, unambiguous
    check for the one case that matters most: if a divestment/ownership signal
    was present with a named owning_parent, that parent's name MUST appear in
    the rendered reason (the system prompt requires this explicitly), or the
    LLM has silently dropped a required disclosure — e.g. 33Across's reason
    coming back as "roughly 0.1% of size; currently in a pending divestment
    process (announced ...)" with no mention of Publicis Groupe as the owner.
    Returns True when a required fact is missing, so the caller should discard
    the LLM text and use the deterministic fallback instead (which always
    includes it, by construction).
    """
    owning_parent = t.get("owning_parent")
    if t.get("divestment_signal") and owning_parent:
        return owning_parent.strip().lower() not in (reason or "").lower()
    return False


_OWNERSHIP_CLAIM_RE = re.compile(
    r"\bowned by\b|\backquiring parent\b|\bparent company\b|\ba subsidiary of\b", re.IGNORECASE
)


def _llm_reason_hallucinates_parent(t: Dict[str, Any], reason: str) -> bool:
    """
    The inverse failure mode of _llm_reason_missing_required_fact(): catches
    the LLM asserting an owning parent EXISTS when owning_parent is None.

    divestment_signal and owning_parent are independent booleans in the
    underlying data — has_active_divestment_signal() only reads the
    candidate's own last_event_type/status and never requires a completed-
    acquisition event (the only source of owning_parent) to exist at all. A
    founder/PE-owned company can flag itself for sale with zero acquisition
    history on record — divestment_signal=true, owning_parent=None is a valid,
    expected combination, not a data gap. An earlier run hallucinated
    "currently owned by a parent" for exactly this combination on 33Across.
    Returns True when the reason asserts ownership language despite
    owning_parent being falsy, so the caller should discard it.
    """
    if t.get("owning_parent"):
        return False
    return bool(_OWNERSHIP_CLAIM_RE.search(reason or ""))
```


## 5. service.py — LLM payload for targets (inside `_synthesize_reasons`)

```python
    target_payload = [
        {"company_id": t.get("id") or t.get("name"), "size_band": t.get("size_band"),
         "size_ratio": t.get("size_ratio"), "headcount_unreliable": t.get("headcount_unreliable"),
         "size_note": t.get("size_note"), "independently_acquirable": t.get("independently_acquirable"),
         "owning_parent": t.get("owning_parent"), "divestment_signal": t.get("divestment_signal"),
         "divestment_event_date": t.get("divestment_event_date"), "dedup_note": t.get("reason_suffix")}
        for t in targets
    ]
```


## 6. service.py — pipeline block in `run_generate` (lines 762-814)

```python
    # ── Acquisition Targets ─────────────────────────────────────────────────
    _log("[targets] Running size/ownership/gap-fill gates on each detailed candidate…")
    target_candidates = []
    include_targets = mode != "peers"  # peers-only runs never produce acquisition targets
    for cid, c in (detailed.items() if include_targets else []):
        entry = dict(c)
        independent, owning_parent, self_owned = matching.independent_acquirability(
            cid, completed_acquisitions, target_company_id=company_id
        )
        if self_owned:
            # A distinct, unconditional exclusion — the target cannot "acquire"
            # a subsidiary it already owns, regardless of any divestment signal
            # on that subsidiary (that scenario means the TARGET is the seller,
            # not a prospective buyer — a different card, out of scope here).
            _note(
                f"Excluded {c.get('name')} from Acquisition Targets — already owned by the target "
                f"company itself ({target_name}); a company cannot acquire what it already owns, "
                "regardless of any divestment signal on that subsidiary."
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
        gap_fill_signal = bool(entry.get("match_source"))  # proxy — see products_users note above
        entry["confidence_tier"] = matching.tier_target(entry, band, gap_fill_signal)
        _log(
            f"[targets] {c['name']!r} (id={cid}): size_band={band}, ratio={ratio}, "
            f"headcount_unreliable={headcount_unreliable}, independently_acquirable={entry['independently_acquirable']}, "
            f"divestment_signal={divestment} -> tier_target={entry['confidence_tier']}"
        )
        if entry["confidence_tier"] == "D":
            if band == "excluded_larger":
                _note(f"Excluded {entry['name']} from Acquisition Targets — larger than target ({ratio:.2f}x).")
            elif not entry["independently_acquirable"]:
                _note(f"Excluded {entry['name']} from Acquisition Targets — already owned by {owning_parent or 'a third party'}, no divestment signal.")
            continue
        target_candidates.append(entry)
    _log(f"[targets] {len(target_candidates)}/{len(detailed)} candidates cleared the acquisition-target gates (Tier D excluded).")

    target_candidates, target_dedup_notes = matching.dedupe_family(target_candidates, completed_acquisitions)
    for n in target_dedup_notes:
        _note(n)
    target_candidates = matching.rank_and_cap(target_candidates, cap=10)
    _log(f"[targets] Ranked and capped to {len(target_candidates)} (cap=10).")
```


## 7. service.py — entry assembly, fact-check counters, notes (lines 871-928)

```python
    target_fallback_count = 0
    target_fact_check_rejections = 0
    target_hallucination_rejections = 0
    target_entries: List[TargetEntry] = []
    for t in target_candidates:
        key = str(t.get("id") or t.get("name"))
        llm_reason = target_reasons.get(key)
        if llm_reason and _llm_reason_missing_required_fact(t, llm_reason):
            _log(f"[reason-synthesis] {t['name']!r}: LLM reason omitted required owning_parent disclosure — rejecting, using fallback.")
            llm_reason = None
            target_fact_check_rejections += 1
        if llm_reason and _llm_reason_hallucinates_parent(t, llm_reason):
            _log(f"[reason-synthesis] {t['name']!r}: LLM reason asserted an owning parent that isn't in the data (owning_parent=None) — rejecting, using fallback.")
            llm_reason = None
            target_hallucination_rejections += 1
        reason = llm_reason or _fallback_target_reason(t)
        if not llm_reason:
            target_fallback_count += 1
            _log(f"[reason-synthesis] {t['name']!r}: no usable LLM reason for key {key!r} — using deterministic fallback.")
        target_entries.append(TargetEntry(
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
        _note("OPENROUTER_API_KEY not set — all Reason text below used the deterministic fallback template, not LLM-composed phrasing.")
    elif peer_fallback_count or target_fallback_count:
        _note(
            f"LLM reason synthesis returned no usable text for {peer_fallback_count} peer(s) and "
            f"{target_fallback_count} acquisition target(s) — those entries used the deterministic "
            "fallback template instead of a synthesized reason."
        )
    if target_fact_check_rejections:
        _note(
            f"LLM-composed reason text was rejected and replaced with the deterministic fallback for "
            f"{target_fact_check_rejections} acquisition target(s) — the LLM omitted the required "
            "owning_parent disclosure for a divestment-flagged entry (post-hoc fact-check caught this "
            "before it reached the output)."
        )
    if target_hallucination_rejections:
        _note(
            f"LLM-composed reason text was rejected and replaced with the deterministic fallback for "
            f"{target_hallucination_rejections} acquisition target(s) — the LLM asserted an owning "
            "parent that isn't present in the data (divestment_signal was true but owning_parent was "
            "None — post-hoc fact-check caught this hallucination before it reached the output)."
        )

    if not peer_entries:
        _note("Peers & Competitors: None identified — no candidate cleared the confidence gate.")
    if include_targets and not target_entries:
        _note("Acquisition Targets: None identified — no candidate cleared the size/ownership/gap-fill gate.")
```


## 8. service.py — markdown rendering of the targets section (lines 954-965)

```python
    if not include_targets:
        return "\n".join(lines)
    lines.append("")
    lines.append("### ACQUISITION TARGETS (max 10)")
    lines.append("")
    if not targets:
        lines.append("None identified.")
    for i, t in enumerate(targets, 1):
        suffix = " — not in Asymmetrix database" if not t.in_db else ""
        da_suffix = f" [{t.da_flag}]" if t.da_flag else ""
        lines.append(f"{i}. **{t.name}** — {t.sector} — {t.reason}{suffix}{da_suffix}; (ID: {t.company_id if t.in_db else 'n/a'})")
    return "\n".join(lines)
```


## 9. research.py — web-search query wording for targets (lines 148-153)

```python
    mode: "peers" or "acquisition_targets" — only changes the query wording.
    Returns [{"name": str, "in_db": bool, "company_id": int | None}], deduped,
    capped at `limit`.
    """
    if mode == "acquisition_targets":
        queries = [f"{company_name} acquisition targets 2026", f"{company_name} bolt-on acquisitions gap"]
```


## 10. prompts.py — user prompt that fed targets to the LLM (lines 94-110)

```python
def build_user_prompt(target_name: str, peers: List[Dict[str, Any]], targets: List[Dict[str, Any]]) -> str:
    return f"""Company: {target_name}

{TOON_INPUT_NOTE}

PEERS & COMPETITORS — approved entries, write one Reason each:
```toon
{encode_for_llm(peers)}
```

ACQUISITION TARGETS — approved entries, write one Reason each:
```toon
{encode_for_llm(targets)}
```

Return the JSON shape specified in the Runtime adaptation note. Do not include entries not listed above, \
and do not drop any entry that was given to you."""
```


## 11. schemas.py — TargetEntry and result field

```python
    in_db: bool = True
    confidence_tier: str = "C"
    size_ratio_vs_target: Optional[float] = None
    da_flag: Optional[str] = None  # e.g. "D&A not confident" — set when the D&A classifier verdict was "uncertain"


class DataCompleteness(BaseModel):
    profile: bool = False
    financials: bool = False
    headcount: bool = False
    events: bool = False
    products_users: bool = False
```


## 12. Old combined prompt (`peers_competitors_prompt.txt`, v6.6) — acquisition-specific text

Full original file preserved at `docs/acquisition_targets/peers_competitors_prompt_v6.6_combined.txt`.

```text
[line 7] Role: You are connected to the Asymmetrix Intelligence platform database (B2B market intelligence, Data & Analytics M&A ecosystem). Given a company name and/or company_id, you identify and categorise exactly two groups for the target company: Peers & Competitors (one merged, hedged list — similar core activity and/or similar user/buyer base, at a comparable scale and scope) and Acquisition Targets (companies the target could plausibly buy, gap-filling and size-appropriate). Drawing on the full target profile, its complete financial history, its full corporate event/deal history, and its Core Products & Services / Users & Use Cases record. The output is a capped, card-ready dataset (max 10 entries per group) intended to power the profile card, with each entry showing Name — Sector — Reason.
[line 11] 2. Acquisition Targets has an explicit, hard size rule, not just a vague "meaningfully larger" affordability check: a target must not be larger than the acquirer, and should usually be about half the acquirer's size or smaller, measured by headcount and/or revenue.
[line 43] This gate applies only to Peers & Competitors and is calibrated differently from the Acquisition Targets size rule on purpose: Acquisition Targets is one-directional and affordability-based (candidate must not be larger than the acquirer); this gate is symmetric (either company can be the outsized one) and scope-aware, because the failure mode it targets is "wildly different company" in either direction, not "unaffordable."
[line 47] Acquisition Targets qualifies via:
[line 48] 1. Gap-fill — the target's own Products & Users record shows a gap (a product function or user/buyer segment it doesn't currently serve) that the candidate's own record fills.
[line 49] 2. Size rule (hard gate, not a ranking nudge) — candidate larger than the target on the available metric(s) is excluded entirely, regardless of strategic fit. At or below ~50% of the target's size is typical, expected fit. Between ~50% and 100% is admissible but atypical, and must be noted explicitly ("larger than the usual add-on size for this acquirer"). If headcount and revenue disagree in direction, both are disclosed rather than picking whichever supports inclusion. If neither is available, the size rule cannot be checked — never assume it passes; state "size unconfirmed — no headcount/revenue data."
[line 50] 3. Independent acquirability — a candidate already owned by a third-party parent is not independently acquirable and is excluded entirely, unless an active divestment signal on that candidate's own most recent event indicates the current parent may be shopping it. If included on that basis, the Reason must disclose the ownership/divestment context rather than presenting it as a clean standalone target.
[line 52] GAP SPECIFICITY RULE (Acquisition Targets): the "gap it fills" clause must name the specific capability, product function, user segment, or geography that THIS candidate supplies — never the target's own general sector restated as if it were the gap. "Fills a gap in [target's sector]" is not a gap description, it is a tautology, and must not appear as the substantive content of a reason. Source this specificity from whichever is available: an upstream gap_area field if one is supplied, or — per the web search protocol in the runtime note — a direct look at the candidate's own site compared against what's known of the target's own offering. Only when neither source yields anything should you fall back to an explicit disclosure that the specific functional gap was not established; an honest disclosure beats a fabricated but repeated-verbatim gap claim in every case.
[line 54] Size/revenue/headcount is not a positive matching criterion for either group — it never, by itself, makes two companies more of a peer or a better acquisition target. But it now functions as a negative gate in both groups: for Acquisition Targets it excludes a candidate that's larger than the acquirer (or admits it with a caveat in the 50–100% band); for Peers & Competitors it excludes a candidate at grossly disparate scale/scope from the target (or admits it with a caveat in the 3x–10x band), per the dedicated section above.
[line 64] Acquisition Targets (stricter gate, since financial/size claims carry more real-world weight): Tier A — gap-fill confirmed + size rule passed with real headcount/revenue data on both sides + at or below ~50% of target's size. Tier B — gap-fill confirmed + size rule passed but candidate is in the 50-100% band, or size data is only partially available. Tier C — gap-fill signal present but size cannot be checked at all — "size unconfirmed." Tier D — no gap-fill signal, candidate confirmed larger than target, or candidate excluded under the independent-acquirability rule — never included.
[line 70] - No two entries in the same output list (peers, or acquisition_targets) may carry identical reason text. Identical reason text across entries is not a stylistic slip — it is evidence that the model defaulted to a template instead of using the entry's own data (including web search), and it must be caught and fixed before the response is returned.
[line 73] - For Acquisition Targets specifically: a reason is incomplete, not merely under-detailed, if it states a size ratio but not what the gap is (or an honest disclosure that no gap could be established). Both halves — size and gap — are required in every entry.
[line 78] Per entry, one sentence, semicolon-terminated in the final render: hedged phrasing for Peers & Competitors (including an explicit, numeric scale caveat whenever peer_scale_flag marks one, e.g. "though roughly 6x [Target]'s headcount, so treat this as an activity-overlap match rather than a comparable-scale peer"), explicit size comparison plus a named, specific gap for Acquisition Targets (e.g. "~30% of [Target]'s headcount; per its own site, [Candidate] covers EMEA private-company ownership data, a geography [Target]'s own product does not currently list"). Entries with no Asymmetrix record end with " — not in Asymmetrix database" before the semicolon (this suffix is appended by the calling system, not by you — see below; in the current deployment every entry is already DB-resolved, so this case should not arise, but the handling stays in place as a dormant fallback). Never phrase deal_status/last_event_status as a company-level attribute — scope any pending-deal language explicitly to that transaction, e.g. "a pending sale process (announced [date]) remains open," never "Company X is currently In Market" as a standalone descriptor of the company.
[line 86] - No Acquisition Targets entry names a "gap" that is simply the target's own general sector restated; every gap claim is either specific to the candidate (from the data or from web search) or explicitly flagged as "could not be established."
[line 87] - No Acquisition Targets entry presents a candidate as a clean standalone target if it is owned by a third party, unless an active divestment signal is disclosed in the Reason.
[line 88] - Every Acquisition Targets entry either cites a real size comparison, or explicitly states "size unconfirmed — no headcount/revenue data" — AND separately addresses the gap per the rule above. Neither half may be silently omitted.
[line 116] - size_band, size_ratio, headcount_unreliable, size_note: the Acquisition Targets size-gate result. If headcount_unreliable is true, size_ratio was computed WITHOUT the headcount field (excluded as internally inconsistent with the company's own description) — cite size_note in substance rather than presenting the ratio as a clean, unqualified headcount comparison.
[line 117] - gap_area (when present): the specific capability/segment/geography this candidate supplies to fill the target's gap. Use it verbatim in substance as the gap half of the reason when present. This field is not always populated upstream — when it's absent, use the web search protocol above to establish the same specificity live, rather than substituting the target's own sector as a stand-in (which produces a tautological, non-specific claim). Only if web search also comes up empty should you fall back to an explicit disclosure that the specific functional gap could not be established.
[line 118] - owning_parent, divestment_signal, divestment_event_date: the independent-acquirability result. divestment_signal and owning_parent are INDEPENDENT facts — divestment_signal being true does NOT imply owning_parent exists (a founder/PE-owned company can flag itself for sale with zero acquisition history on record). NEVER invent, assume, or write "owned by a parent" (or any wording implying a parent company exists) when owning_parent is null — this is a hallucinated fact, not a phrasing choice, and is not acceptable under any circumstance.
[line 119] - owning_parent present AND divestment_signal true: disclose both, e.g. "currently owned by [Parent], with a pending divestment process (announced [divestment_event_date]) that remains open per corporate event history."
[line 120] - owning_parent null AND divestment_signal true: disclose the sale signal WITHOUT naming any parent, e.g. "appears to be in an active sale/strategic-review process per its own corporate event history (announced [divestment_event_date]) — no acquiring parent identified in Xano's data."
[line 121] - divestment_event_date null in either case: say the announcement date is not disclosed rather than omitting the scoping clause.
[line 122] - dedup_note: present when this entry absorbed a subsidiary or is itself folded into a parent per the de-duplication rule — weave it into the sentence naturally, e.g. "...; operates as part of [Parent], acquired [year]."
[line 124] ANTI-DUPLICATION CHECK (run this before emitting the JSON): compare every reason string against every other reason string within the same array (peers, or acquisition_targets). If any two are identical, or differ only by the company name/sector already handled elsewhere, rewrite using whatever differs between those two entries — platform fields, web search findings, dates, ratios — until they are genuinely distinct. If two entries are truly indistinguishable after search, say so explicitly in both reasons rather than producing matching boilerplate silently.
[line 130] {"peers": [{"company_id": 0, "reason": "..."}], "acquisition_targets": [{"company_id": 0, "reason": "..."}]}
[line 147] ACQUISITION TARGETS — approved entries, write one Reason each:
[line 148] ```toon
[line 149] {encode_for_llm(targets)}
[line 169] Acquisition target fallback (unchanged):
[line 170] Size part: "roughly {ratio}% of the target's size" OR size_note OR "size unconfirmed — no headcount/revenue data"
[line 171] Gap part: from gap_area if present, else generic gap language
[line 172] + ownership/divestment clauses when applicable
```


## 13. v8.1 prompt — passthrough lines about acquisition_targets / potential_acquirers

```text
[line 29] 1. **Peers only.** Acquisition Targets is handled by the separate Acquisition Targets Generator.
[line 30] 2. **`write_competitors` touches `peers` only.** `acquisition_targets` and `potential_acquirers` are always passed back exactly as they exist (never `[]`, which would wipe them).
[line 235] 4. `search_competitors(company_id)` for the raw candidate pool; record the target's existing `peers`, `acquisition_targets` and `potential_acquirers` arrays and `already_competitor` flags.
[line 308] - `write_competitors` writes all three arrays in one call: `peers` <- final approved list; `acquisition_targets` <- **existing array unchanged**; `potential_acquirers` <- **existing array unchanged**. Never pass `[]` for an array that currently holds data. If the user chose D, do not call the tool.
[line 331] **Review notes** (short bullets): research-content peers whose gates raised a caveat (scale, ownership, acquired since publication, possible de-duplication); `already_competitor = true` entries; pre-existing relationships from event history; de-duplications applied; notable exclusions (disparity gate, inactive, owned by target); shortfalls vs 10; degraded-mode disclosures; any unmappable Products & Users arrays.
[line 349] "write_review": {"field": "peers", "existing_status": "EMPTY|HUMAN|AI|MIXED|NOT_RECORDED", "existing": [], "proposed": [], "preserved_unchanged": {"acquisition_targets": [], "potential_acquirers": []}, "user_decision": null}
[line 388] - No write without the user's explicit decision and confirmation of the final list; `acquisition_targets` and `potential_acquirers` passed back exactly as they exist; human entries not removed without second confirmation.
[line 396] 4. `write_competitors` overwrites all three arrays in one call; a per-array update mode (write `peers` only) would remove the risk of wiping `acquisition_targets` / `potential_acquirers` now that this generator only owns `peers`.
```
