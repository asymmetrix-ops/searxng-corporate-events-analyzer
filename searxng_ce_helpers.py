# Helpers for sharded corporate-events extraction (Serp snippets → parallel LLM → merge/dedupe).

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Dict, List, Optional

from llm_profiles import MODEL_CE_EXTRACTION, MODEL_COUNTERPARTY_TYPE, MODEL_INVESTOR_BACKFILL
from serper_client import get_serpapi_key
from toon_encode import TOON_INPUT_NOTE, encode_for_llm

# Strict C-suite for individuals / management (must match extraction rules + LinkedIn filter).
C_SUITE_TITLE_ABBREV = frozenset({"CEO", "CFO", "COO", "CTO", "CRO", "CISO", "CPO", "CMO", "CLO"})

# Deal-type buckets mirror index.html isFundingLikeDealType / isDealTermsHeavyDealType helpers.
_FUNDING_DEAL_TYPES = frozenset({
    "investment", "grant", "debt financing", "accelerator", "award",
    "employee tender offer",
})

def _is_funding_deal_type(deal_type: str) -> bool:
    """True for investment/funding-style deals (source goes into investment_data)."""
    s = (deal_type or "").lower().strip()
    if any(s.startswith(t) or s == t for t in _FUNDING_DEAL_TYPES):
        return True
    return "series " in s or s.startswith("series")

def _is_deal_terms_deal_type(deal_type: str) -> bool:
    """True for M&A/exit-style deals (source goes into deal_terms_data)."""
    s = (deal_type or "").lower().strip()
    _DT = (
        "acquisition", "sale", "merger", "divestment", "mbo", "ipo",
        "closing", "reorganisation", "reorganization", "bankruptcy",
        "dual track", "strategic review", "rebrand", "partnership",
    )
    return any(s.startswith(k) or k in s for k in _DT)

# ---------------------------------------------------------------------------
# Live Xano counterparty-type catalog
# ---------------------------------------------------------------------------

_XANO_BASE_URL = "https://xdil-abvj-o7rq.e2.xano.io"
_XANO_CP_ROLES_ENDPOINT = f"{_XANO_BASE_URL}/api:8Bv5PK4I/counterparty_roles"

# These names (lowercased) are advisor/service-provider roles — they must NEVER
# appear in the counterparties[] array.  Any Xano type whose name matches one of
# these strings is routed to advisors[] instead.
_ADVISOR_TYPE_NAME_FRAGMENTS = frozenset({
    "advisor",
    "adviser",
    "advisory",
    "due diligence",
    "investment banker",
    "nomad",
    "pricing study",
    "exit review",
    "management team",
    "restructuring",
    "vendor",
    "lender",          # Lender sits in advisors for our purposes
    "debt provider",
})

# Module-level caches populated by _load_xano_cp_types()
_CANONICAL_CP_TYPES: Dict[int, str] = {}          # principal types only
_ADVISOR_CP_TYPE_IDS: Dict[int, str] = {}          # advisor/DD types
_CP_TYPES_LOADED: bool = False

# Static fallback used if Xano is unreachable.
# Keys here intentionally match the Xano IDs we saw in production — update if Xano changes.
_FALLBACK_CP_TYPES: Dict[int, str] = {
    17: "Target",
    18: "Acquirer",
    19: "Seller",
    20: "Joint Venture Partner",
    24: "Investor (majority)",
    25: "Investor (minority)",
    26: "Investor (unknown)",
}

# ---------------------------------------------------------------------------
# Semantic role-name → Xano ID mapping
# Populated by _load_xano_cp_types() so the rest of the pipeline never uses
# hardcoded integers.  Fallback values match _FALLBACK_CP_TYPES.
# ---------------------------------------------------------------------------
_TID_TARGET: int = 17
_TID_ACQUIRER: int = 18
_TID_SELLER: int = 19
_TID_JV_PARTNER: int = 20
_TID_INVESTOR_MAJORITY: int = 24
_TID_INVESTOR_MINORITY: int = 25
_TID_INVESTOR_UNKNOWN: int = 26

# Name fragments (lowercased) used to find each semantic role in the Xano catalog
_ROLE_NAME_MAP: list[tuple[str, str]] = [
    ("target",             "_TID_TARGET"),
    ("acquirer",           "_TID_ACQUIRER"),
    ("seller",             "_TID_SELLER"),
    ("divestor",           "_TID_SELLER"),          # Xano uses "Divestor" for seller role
    ("joint venture",      "_TID_JV_PARTNER"),
    ("jv partner",         "_TID_JV_PARTNER"),
    ("investor (majority", "_TID_INVESTOR_MAJORITY"),
    ("investor (minority", "_TID_INVESTOR_MINORITY"),
    ("investor (unknown",  "_TID_INVESTOR_UNKNOWN"),
    ("bidder",             "_TID_ACQUIRER"),         # Bidder treated as Acquirer in logic
]


def _resolve_semantic_ids(principals: Dict[int, str]) -> None:
    """Populate the _TID_* constants from the live Xano catalog."""
    global _TID_TARGET, _TID_ACQUIRER, _TID_SELLER, _TID_JV_PARTNER
    global _TID_INVESTOR_MAJORITY, _TID_INVESTOR_MINORITY, _TID_INVESTOR_UNKNOWN

    # Build a (name_fragment → constant_name) lookup
    frag_to_const: Dict[str, str] = {}
    for frag, const_name in _ROLE_NAME_MAP:
        frag_to_const[frag] = const_name

    # Map each Xano row to a constant, most-specific fragment first
    sorted_frags = sorted(frag_to_const.keys(), key=len, reverse=True)
    assigned: Dict[str, int] = {}
    for tid, label in principals.items():
        label_low = label.lower()
        for frag in sorted_frags:
            if frag in label_low:
                const_name = frag_to_const[frag]
                if const_name not in assigned:
                    assigned[const_name] = tid
                break

    _TID_TARGET           = assigned.get("_TID_TARGET",           _TID_TARGET)
    _TID_ACQUIRER         = assigned.get("_TID_ACQUIRER",         _TID_ACQUIRER)
    _TID_SELLER           = assigned.get("_TID_SELLER",           _TID_SELLER)
    _TID_JV_PARTNER       = assigned.get("_TID_JV_PARTNER",       _TID_JV_PARTNER)
    _TID_INVESTOR_MAJORITY = assigned.get("_TID_INVESTOR_MAJORITY", _TID_INVESTOR_MAJORITY)
    _TID_INVESTOR_MINORITY = assigned.get("_TID_INVESTOR_MINORITY", _TID_INVESTOR_MINORITY)
    _TID_INVESTOR_UNKNOWN  = assigned.get("_TID_INVESTOR_UNKNOWN",  _TID_INVESTOR_UNKNOWN)

    print(
        f"   ✅ Semantic IDs resolved: Target={_TID_TARGET} Acquirer={_TID_ACQUIRER} "
        f"Seller={_TID_SELLER} Inv(maj)={_TID_INVESTOR_MAJORITY} "
        f"Inv(min)={_TID_INVESTOR_MINORITY} Inv(unk)={_TID_INVESTOR_UNKNOWN}",
        flush=True,
    )


def _is_advisor_type_name(name: str) -> bool:
    low = name.lower()
    return any(frag in low for frag in _ADVISOR_TYPE_NAME_FRAGMENTS)


def _load_xano_cp_types(force: bool = False) -> None:
    """
    Fetch the counterparty_roles catalog from Xano and populate
    _CANONICAL_CP_TYPES (deal principals) and _ADVISOR_CP_TYPE_IDS (advisors/DD).

    Called lazily on first use; subsequent calls are no-ops unless force=True.
    Safe to call from multiple threads — worst case is two redundant fetches at
    startup before the flag is set.
    """
    global _CANONICAL_CP_TYPES, _ADVISOR_CP_TYPE_IDS, _CP_TYPES_LOADED
    if _CP_TYPES_LOADED and not force:
        return
    try:
        resp = requests.get(_XANO_CP_ROLES_ENDPOINT, timeout=8)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list) or not data:
            raise ValueError("Empty or non-list response")

        principals: Dict[int, str] = {}
        advisors: Dict[int, str] = {}
        for row in data:
            if not isinstance(row, dict):
                continue
            rid = row.get("id")
            name = (
                row.get("counterparty_status")
                or row.get("type")
                or row.get("name")
                or ""
            ).strip()
            if not rid or not name:
                continue
            rid = int(rid)
            if _is_advisor_type_name(name):
                advisors[rid] = name
            else:
                principals[rid] = name

        if principals:
            _CANONICAL_CP_TYPES = principals
            _ADVISOR_CP_TYPE_IDS = advisors
            _CP_TYPES_LOADED = True
            print(
                f"   ✅ Loaded {len(principals)} principal + {len(advisors)} advisor "
                f"counterparty types from Xano",
                flush=True,
            )
            _resolve_semantic_ids(principals)
        else:
            raise ValueError("No principal types found after filtering")

    except Exception as exc:
        print(
            f"   ⚠️  Could not load counterparty types from Xano ({exc}); "
            f"using hardcoded fallback",
            flush=True,
        )
        if not _CANONICAL_CP_TYPES:           # don't overwrite a prior successful load
            _CANONICAL_CP_TYPES = dict(_FALLBACK_CP_TYPES)
            _resolve_semantic_ids(_CANONICAL_CP_TYPES)
        _CP_TYPES_LOADED = True


def get_canonical_cp_types() -> Dict[int, str]:
    """Return the live principal counterparty type map, loading it if needed."""
    if not _CP_TYPES_LOADED:
        _load_xano_cp_types()
    return _CANONICAL_CP_TYPES


def get_advisor_cp_type_ids() -> Dict[int, str]:
    """Return the live advisor/DD counterparty type map, loading it if needed."""
    if not _CP_TYPES_LOADED:
        _load_xano_cp_types()
    return _ADVISOR_CP_TYPE_IDS

# Signals that unambiguously indicate an advisor/service-provider, not a deal principal.
# Values are (signal_substring, advisor_type_label) pairs used both for detection and for
# building the resulting advisor row when a mis-classified counterparty is demoted.
_ADVISOR_SIGNALS: list[tuple[str, str]] = [
    # Due-diligence variants
    ("commercial due diligence", "Commercial Due Diligence"),
    ("technical due diligence", "Technical Due Diligence"),
    ("operational due diligence", "Operational Due Diligence"),
    ("financial due diligence", "Financial Due Diligence"),
    ("environmental due diligence", "Environmental Due Diligence"),
    (" cdd", "Commercial Due Diligence"),
    (" tdd", "Technical Due Diligence"),
    ("due diligence", "Due Diligence"),
    # Financial advisory
    ("financial advisor", "Financial Advisor"),
    ("financial adviser", "Financial Advisor"),
    ("investment bank", "Financial Advisor"),
    ("placement agent", "Financial Advisor"),
    ("fairness opinion", "Financial Advisor"),
    # Legal / accounting
    ("legal advisor", "Legal Advisor"),
    ("legal adviser", "Legal Advisor"),
    ("counsel", "Legal Advisor"),
    ("law firm", "Legal Advisor"),
    ("solicitor", "Legal Advisor"),
    ("tax advisor", "Tax Advisor"),
    ("tax adviser", "Tax Advisor"),
    ("accounting advisor", "Accounting Advisor"),
    ("accountant", "Accounting Advisor"),
    ("auditor", "Accounting Advisor"),
    # Generic advisory
    ("advised by", "Advisor"),
    ("advisory", "Advisor"),
    ("consulting firm", "Advisor"),
    ("consultant", "Advisor"),
    ("consulting", "Advisor"),
]

# Flat tuple used by the legacy _is_advisor_like_counterparty_type() helper.
_ADVISOR_LIKE_CP_LABELS = tuple(sig for sig, _ in _ADVISOR_SIGNALS)


def _classify_advisor_type(role_description: str, type_label: str) -> Optional[str]:
    """
    Return the advisor_type label (e.g. "Commercial Due Diligence") if the combined
    role/type text matches any advisory signal, else None.
    Checks the most specific signals first so "commercial due diligence" wins over
    the generic "due diligence".
    """
    combined = f"{role_description} {type_label}".lower()
    for sig, label in _ADVISOR_SIGNALS:
        if sig in combined:
            return label
    return None

_INVESTOR_NAME_SUFFIXES = (
    " ventures",
    " venture",
    " capital",
    " partners",
    " investments",
    " investment",
    " private equity",
    " pe",
    " fund",
    " funds",
    " equity",
    " growth",
    " vc",
    " asset management",
    " asset mgmt",
    " holdings",
)

_INVESTOR_ROLE_SIGNALS = (
    # Action verbs / participation language
    "investor",
    "invested",
    "investment",
    "co-invested",
    "co-led",
    "co-investor",
    "backed",
    "backing",
    "participated",
    "participation",
    "led the round",
    "led round",
    "led by",
    "joined the round",
    "joined as",
    "also backed",
    "contributed",
    # Fund / vehicle types
    "venture",
    "vc",
    "private equity",
    "venture capital",
    "growth equity",
    "growth capital",
    "strategic investor",
    "limited partner",
    # Round-stage signals
    "funding round",
    "seed round",
    "series a",
    "series b",
    "series c",
    "series d",
    "series e",
    "bridge round",
    "pre-seed",
)

# Investor-side titles treated as deal principals for VC/PE counterparties.
_INVESTOR_TITLES = frozenset(
    {
        "GP",
        "MD",
        "PARTNER",
        "GENERALPARTNER",
        "MANAGINGPARTNER",
        "MANAGINGDIRECTOR",
        "PRINCIPALPARTNER",
    }
)


def title_is_strict_csuite(title: str) -> bool:
    """True if title is Chief…, C-level token, or investor-equivalent senior title at funds/PE."""
    if not title or not str(title).strip():
        return False
    t = str(title).strip()
    if t.lower().startswith("chief"):
        return True
    upper = t.upper()
    parts = re.split(r"[\s,;/|\-\(\)\[\]&]+", upper)
    parts = {p.strip("., ") for p in parts if p.strip("., ")}
    if C_SUITE_TITLE_ABBREV & parts:
        return True
    normalized = upper.replace(" ", "").replace("-", "")
    return any(inv in normalized for inv in _INVESTOR_TITLES)

import requests

# Trigger a background load of the Xano counterparty type catalog at import time
# so the first pipeline call doesn't pay the HTTP latency penalty.
# Uses a daemon thread to avoid blocking module import.
import threading as _threading
_threading.Thread(target=_load_xano_cp_types, daemon=True).start()


def corporate_events_shard_size() -> int:
    """Queries per LLM shard. Set CORPORATE_EVENTS_SHARD_SIZE=0 to disable sharding (legacy single LLM call)."""
    raw = os.getenv("CORPORATE_EVENTS_SHARD_SIZE", "5").strip()
    try:
        n = int(raw)
        return n
    except ValueError:
        return 5


def format_ce_journal_from_hits(hits: List[dict]) -> str:
    """Numbered journal string from Serp hit dicts (title, snippet, link, published_date)."""
    lines = []
    for i, result in enumerate(hits, 1):
        pd = (result.get("published_date") or "").strip()
        pd_line = f"Search result date: {pd}\n" if pd else ""
        lines.append(
            f"[{i}] {result.get('title', '')}\n{result.get('snippet', '')}\n"
            f"{pd_line}"
            f"Source: {result.get('link', '')}\n\n"
        )
    return "".join(lines)


def _ce_keyword_set(text: str) -> set:
    stop = {
        "the", "a", "an", "and", "or", "to", "of", "in", "for",
        "with", "by", "from", "its", "as", "is", "are", "was",
        "has", "have", "that", "this", "its", "it",
    }
    words = set(re.split(r'\W+', (text or "").lower()))
    return {w for w in words if len(w) >= 2} - stop


# Counterparty role types that represent the acquirer/buyer side (the main company).
# These are excluded from the target-name guard to avoid the main company name
# polluting EVERY row's token set and making all events look "related".
_ACQUIRER_CP_TYPES = frozenset({
    "acquirer", "buyer", "acquiring", "acquiring company",
    "investor", "investing", "bidder", "parent",
})


def _cp_target_tokens(ev: Dict[str, Any]) -> set:
    """
    Return significant word tokens from TARGET/non-acquirer counterparty names only.

    Excludes acquirer-side counterparties so the main company name (e.g. "Equifax")
    doesn't appear in every row's token set, which would prevent the disjointness
    guard from ever firing.
    """
    _cp_stop = {"inc", "llc", "ltd", "corp", "co", "the", "and", "of", "group",
                "holdings", "limited", "international", "global", "services"}
    tokens: set = set()
    for cp in (ev.get("counterparties") or []):
        cp_type = (cp.get("type") or "").lower().strip()
        # Skip acquirer/buyer/investor side — they're often the main company
        if any(t in cp_type for t in _ACQUIRER_CP_TYPES):
            continue
        name = str(cp.get("company_name", "")).strip().lower()
        if not name:
            continue
        for w in re.split(r'\W+', name):
            if len(w) >= 3 and w not in _cp_stop:
                tokens.add(w)
    return tokens


def ce_rows_jaccard_similar(
    a: Dict[str, Any],
    b: Dict[str, Any],
    threshold: float = 0.42,
    strip_tokens: Optional[set] = None,
) -> bool:
    """
    Return True only when rows a and b describe the same real-world deal.

    Three-stage check:
    1. Build Jaccard blobs from (event short + date) only — Deal Type is intentionally
       excluded because it is identical for all rows of the same type (e.g. "Acquisition")
       and inflates similarity between unrelated deals.
    2. Optionally strip the main company name tokens (passed via strip_tokens) from both
       blobs before scoring, so "Equifax" doesn't contribute shared signal across every row.
    3. Counterparty-name guard (target side only): if BOTH rows have named target
       counterparties and those sets are FULLY DISJOINT, the rows describe different
       deals regardless of how the text blobs score.
       e.g. "Equifax acquires DataX" vs "Equifax acquires Kount" → disjoint → different.
    """
    blob_a = " ".join([
        str(a.get("Event (short)", a.get("event_short", ""))),
        str(a.get("Announcement Date", "")),
    ])
    blob_b = " ".join([
        str(b.get("Event (short)", b.get("event_short", ""))),
        str(b.get("Announcement Date", "")),
    ])
    ka = _ce_keyword_set(blob_a)
    kb = _ce_keyword_set(blob_b)

    # Strip main company name tokens so it doesn't inflate overlap for every row
    if strip_tokens:
        ka -= strip_tokens
        kb -= strip_tokens

    if not ka or not kb:
        return False
    overlap = len(ka & kb)
    mx = max(len(ka), len(kb))
    if not (overlap / mx >= threshold if mx else False):
        return False  # Jaccard too low — definitely different

    # Target-company guard: if both rows have named targets and those are disjoint,
    # they are provably different deals
    tgt_a = _cp_target_tokens(a)
    tgt_b = _cp_target_tokens(b)
    if tgt_a and tgt_b and not (tgt_a & tgt_b):
        return False  # "Equifax acquires DataX" ≠ "Equifax acquires Kount"

    return True


def ce_row_richness(ev: Dict[str, Any]) -> float:
    desc = len(ev.get("Description") or "")
    url = len(ev.get("Source URL") or "")
    val = str(ev.get("Event value (USD)", "") or "")
    amt_bonus = 55.0 if val and "undisclosed" not in val.lower() else 0.0
    cp_bonus = sum(len(str(cp.get("company_name", ""))) for cp in ev.get("counterparties") or []) * 0.05
    return float(desc + url + amt_bonus + cp_bonus)


def _normalize_company_token(name: str) -> str:
    s = re.sub(r"\s+", " ", (name or "").lower()).strip()
    s = re.sub(r"\b(inc|llc|ltd|corp|co|plc|gmbh|limited|corporation)\b\.?", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _company_names_match(a: str, b: str) -> bool:
    a_norm = _normalize_company_token(a)
    b_norm = _normalize_company_token(b)
    if not a_norm or not b_norm:
        return False
    return a_norm == b_norm or a_norm in b_norm or b_norm in a_norm


def _text_has_any(haystack: str, needles: tuple) -> bool:
    low = (haystack or "").lower()
    return any(n in low for n in needles)


def _is_advisor_like_counterparty_type(type_label: str, role_description: str) -> bool:
    combined = f"{type_label} {role_description}".lower()
    return _text_has_any(combined, _ADVISOR_LIKE_CP_LABELS)


def _looks_like_investor_entity(company_name: str, role_description: str, type_label: str) -> bool:
    """
    Return True when this counterparty is acting as an investor in the deal.

    Checks name suffixes and role/type signals separately so we don't accidentally
    promote non-investors because they share a word with an investor signal buried
    in the merged string.
    """
    # 1. Name-based: " Sequoia Capital " → suffix " capital " → investor
    name_low = f" {company_name.lower()} "
    if any(suffix in name_low for suffix in _INVESTOR_NAME_SUFFIXES):
        return True

    # 2. Role/type description — check role_description first (more reliable),
    #    then fall back to type_label
    role_low = (role_description or "").lower()
    if _text_has_any(role_low, _INVESTOR_ROLE_SIGNALS):
        return True

    type_low = (type_label or "").lower()
    if _text_has_any(type_low, _INVESTOR_ROLE_SIGNALS):
        return True

    return False


def _pick_investor_type_id(role_description: str, type_label: str) -> int:
    combined = f"{role_description} {type_label}".lower()
    if any(k in combined for k in ("majority", "controlling stake", "buyout", "acquires majority")):
        return _TID_INVESTOR_MAJORITY
    if any(
        k in combined
        for k in (
            "minority",
            "series a",
            "series b",
            "series c",
            "series d",
            "seed",
            "strategic investor",
            "participated",
            "led the round",
            "led by",
            "venture",
        )
    ):
        return _TID_INVESTOR_MINORITY
    return _TID_INVESTOR_UNKNOWN


def normalize_counterparty_type(
    cp: Dict[str, Any],
    *,
    deal_type: str,
    main_company: str,
) -> Optional[Dict[str, Any]]:
    """
    Fix LLM counterparty type mistakes — e.g. funding-round investors labeled
    'Commercial Due Diligence' instead of Investor (minority/unknown).

    Returns None when the entry is actually an advisor/service-provider (not a deal
    principal). The caller should route None returns into the event's advisors[] array
    instead of counterparties[].
    """
    out = dict(cp)
    type_id = int(out.get("type_id") or 0)
    type_label = str(out.get("type") or "").strip()
    role_description = str(out.get("role_description") or "").strip()
    company_name = str(out.get("company_name") or "").strip()

    # ── Advisor demotion (tightened Layer 2) ────────────────────────────────
    # Check both role_description AND type_label — the LLM sometimes encodes the
    # advisory role in the type label when it has no better bucket to put it in.
    advisor_type = _classify_advisor_type(role_description, type_label)
    if advisor_type:
        # Tag with the detected advisor_type so the caller can build a proper advisor row
        return None  # caller uses _classify_advisor_type() to get the label

    cp_types = get_canonical_cp_types()
    canonical = cp_types.get(type_id)
    type_valid = type_id in cp_types and (
        not type_label or type_label.lower() == canonical.lower()
        or type_label.lower().startswith(canonical.split("(")[0].strip().lower())
    )
    advisor_like = _is_advisor_like_counterparty_type(type_label, role_description)
    is_funding = _is_funding_deal_type(deal_type)
    is_main_co = _company_names_match(company_name, main_company)
    looks_investor = _looks_like_investor_entity(company_name, role_description, type_label)

    new_id = type_id
    if advisor_like or (type_id not in cp_types):
        new_id = 0

    if is_funding:
        if is_main_co:
            new_id = _TID_TARGET
        elif looks_investor or advisor_like or new_id not in cp_types:
            new_id = _pick_investor_type_id(role_description, type_label)
    elif not type_valid or advisor_like:
        deal_low = (deal_type or "").lower()
        if looks_investor or (
            advisor_like and not _company_names_match(company_name, main_company)
        ):
            new_id = _pick_investor_type_id(role_description, type_label)
        elif is_main_co:
            if any(k in deal_low for k in ("acquisition", "merger", "acquire")):
                new_id = _TID_ACQUIRER
            elif any(k in deal_low for k in ("divest", "sale", "sell")):
                new_id = _TID_SELLER
            else:
                new_id = _TID_TARGET
        elif any(k in deal_low for k in ("acquisition", "merger", "acquire", "buyout")):
            if new_id not in cp_types:
                new_id = _TID_TARGET if not looks_investor else _pick_investor_type_id(role_description, type_label)
        elif new_id not in cp_types:
            new_id = _TID_INVESTOR_UNKNOWN if looks_investor else _TID_TARGET

    if new_id in cp_types:
        out["type_id"] = new_id
        out["type"] = cp_types[new_id]
    elif type_id in cp_types:
        out["type_id"] = type_id
        out["type"] = cp_types[type_id]

    return out


def _counterparty_type_ai_enabled() -> bool:
    return os.getenv("COUNTERPARTY_TYPE_AI", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _counterparty_type_ai_model() -> str:
    return (
        os.getenv("COUNTERPARTY_TYPE_AI_MODEL", MODEL_COUNTERPARTY_TYPE).strip()
        or MODEL_COUNTERPARTY_TYPE
    )


def _parse_llm_json_array(raw: str) -> List[dict]:
    text = (raw or "").strip()
    start = text.find("[")
    end = text.rfind("]") + 1
    if start >= 0 and end > start:
        parsed = json.loads(text[start:end])
        return parsed if isinstance(parsed, list) else []
    obj_start = text.find("{")
    obj_end = text.rfind("}") + 1
    if obj_start >= 0 and obj_end > obj_start:
        obj = json.loads(text[obj_start:obj_end])
        if isinstance(obj, dict):
            for key in ("classifications", "results", "counterparties", "mappings"):
                val = obj.get(key)
                if isinstance(val, list):
                    return val
    return []


def _build_counterparty_type_ai_prompt(main_company: str, batch: List[dict]) -> str:
    cp_types = get_canonical_cp_types()
    type_lines = "\n".join(
        f"  {tid} = {label}" for tid, label in sorted(cp_types.items())
    )
    payload = {
        "main_company": main_company,
        "events": batch,
    }
    return f"""Classify each counterparty role for corporate events. Return ONLY a JSON array.

Allowed type_id values (use ONLY these — never Due Diligence / advisor / consulting labels):
{type_lines}

Rules:
- Funding rounds (Seed/Series A/B/C): company raising money = 17 Target; VCs/corporates/PE investing = 24/25/26.
- Acquisitions: buyer = 18 Acquirer, company bought = 17 Target.
- Divestitures: seller = 19 Seller, buyer = 18 Acquirer.
- The main_company is often Target (17) when receiving investment, or Acquirer (18) when buying.
- Names like "X Ventures", "X Capital", strategic corporates in a round = Investor (25 or 26).
- Do NOT use advisor/service-provider types for deal parties.

{TOON_INPUT_NOTE}

Input:
```toon
{encode_for_llm(payload)}
```

Return JSON array only, one object per counterparty:
[{{"event_index": 0, "cp_index": 0, "type_id": 25}}, ...]
JSON:"""


def _counterparty_type_model_chain() -> List[str]:
    """The configured model first, then cheap fallbacks: a 429 / provider error of one model used to leave every
    counterparty role unrefined (seen live: "Counterparty type AI batch failed: 429", updated 0)."""
    from llm_profiles import MODEL_FACT_JUDGE_FALLBACK, MODEL_FACT_JUDGE_FALLBACK2
    chain: List[str] = []
    for m in (_counterparty_type_ai_model(), MODEL_FACT_JUDGE_FALLBACK, MODEL_FACT_JUDGE_FALLBACK2):
        if m and m not in chain:
            chain.append(m)
    return chain


def _openrouter_classify_counterparty_types(
    prompt: str,
    openrouter_key: str,
) -> List[dict]:
    try:
        timeout = float(os.getenv("COUNTERPARTY_TYPE_AI_TIMEOUT", "25"))
    except ValueError:
        timeout = 25.0
    try:
        max_tokens = int(os.getenv("COUNTERPARTY_TYPE_AI_MAX_TOKENS", "2048"))
    except ValueError:
        max_tokens = 2048

    last_exc: Optional[Exception] = None
    for model in _counterparty_type_model_chain():
        try:
            response = requests.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {openrouter_key}",
                    "Content-Type": "application/json",
                    "X-Title": "Counterparty-Type-Classifier",
                },
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0,
                    "max_tokens": max_tokens,
                },
                timeout=(10.0, max(15.0, timeout)),
            )
            response.raise_for_status()
            raw = response.json()["choices"][0]["message"]["content"].strip()
            return _parse_llm_json_array(raw)
        except Exception as exc:  # 429, a provider error, a timeout: try the next model
            last_exc = exc
            print(f"   ⚠️ Counterparty type AI model {model} failed ({exc}); trying the next one", flush=True)
    raise last_exc if last_exc else RuntimeError("no counterparty type model")


def _apply_counterparty_type_ai_mappings(
    events: List[dict],
    mappings: List[dict],
    event_index_offset: int = 0,
) -> int:
    applied = 0
    for item in mappings:
        if not isinstance(item, dict):
            continue
        try:
            ei = int(item.get("event_index", -1)) + event_index_offset
            ci = int(item.get("cp_index", -1))
            tid = int(item.get("type_id", 0))
        except (TypeError, ValueError):
            continue
        cp_types = get_canonical_cp_types()
        if tid not in cp_types or ei < 0 or ci < 0 or ei >= len(events):
            continue
        cps = events[ei].get("counterparties") or []
        if ci >= len(cps):
            continue
        cps[ci]["type_id"] = tid
        cps[ci]["type"] = cp_types[tid]
        applied += 1
    return applied


def refine_counterparty_types_with_ai(
    events: List[dict],
    main_company: str,
    openrouter_key: Optional[str] = None,
) -> List[dict]:
    """
    One cheap batched OpenRouter call (default gpt-4o-mini) to assign counterparty
    type_id for all extracted events. Runs after rule-based normalize_counterparty_type.
    Set COUNTERPARTY_TYPE_AI=0 to disable.
    """
    if not events or not _counterparty_type_ai_enabled():
        return events

    key = (
        openrouter_key
        or os.getenv("OPENROUTER_API_KEY")
        or os.getenv("OPEN_ROUTER_KEY")
        or ""
    ).strip()
    if not key:
        return events

    # Flatten into batches of events (keep event_index stable within each API call)
    event_batches: List[tuple[int, List[dict]]] = []
    batch_payload: List[dict] = []
    batch_start = 0
    cp_count = 0
    max_cps = 40

    for ei, ev in enumerate(events):
        cps = ev.get("counterparties") or []
        named = [cp for cp in cps if (cp.get("company_name") or "").strip()]
        if not named:
            continue
        cp_entries = []
        for ci, cp in enumerate(cps):
            name = str(cp.get("company_name") or "").strip()
            if not name:
                continue
            cp_entries.append(
                {
                    "cp_index": ci,
                    "company_name": name,
                    "current_type_id": int(cp.get("type_id") or 0),
                    "current_type": str(cp.get("type") or "").strip(),
                    "role_description": str(cp.get("role_description") or "").strip(),
                }
            )
        if not cp_entries:
            continue

        if batch_payload and cp_count + len(cp_entries) > max_cps:
            event_batches.append((batch_start, batch_payload))
            batch_payload = []
            batch_start = ei
            cp_count = 0

        if not batch_payload:
            batch_start = ei

        batch_payload.append(
            {
                "event_index": ei - batch_start,
                "deal_type": str(ev.get("Deal Type") or ev.get("Event type") or "").strip(),
                "event_short": str(ev.get("Event (short)") or "").strip()[:200],
                "description": str(ev.get("Description") or "").strip()[:400],
                "counterparties": cp_entries,
            }
        )
        cp_count += len(cp_entries)

    if batch_payload:
        event_batches.append((batch_start, batch_payload))

    if not event_batches:
        return events

    total_cps = sum(
        len(cp.get("counterparties") or [])
        for _, batch in event_batches
        for ev in batch
    )
    model = _counterparty_type_ai_model()
    print(
        f"   🤖 Counterparty type AI: {total_cps} counterparties across "
        f"{len(event_batches)} batched call(s) ({model})…",
        flush=True,
    )

    applied_total = 0
    t0 = time.time()
    for batch_start, batch in event_batches:
        try:
            prompt = _build_counterparty_type_ai_prompt(main_company, batch)
            mappings = _openrouter_classify_counterparty_types(prompt, key)
            applied_total += _apply_counterparty_type_ai_mappings(
                events, mappings, event_index_offset=batch_start
            )
        except Exception as exc:
            print(f"   ⚠️ Counterparty type AI batch failed: {exc}", flush=True)

    print(
        f"   ✅ Counterparty type AI: updated {applied_total}/{total_cps} "
        f"in {time.time() - t0:.1f}s",
        flush=True,
    )
    return events


def merge_dedupe_ce_rows(
    rows: List[dict],
    max_events: int,
    threshold: float = 0.42,
    company_name: str = "",
) -> List[dict]:
    """
    Prefer richer rows when collapsing duplicates (same deal from multiple shards).

    company_name: when provided, its tokens are stripped from similarity blobs so the
    main company name (e.g. "Equifax") doesn't inflate Jaccard scores across all rows.
    """
    if not rows:
        return []

    # Build a set of tokens for the main company name to strip from all blobs
    strip_tokens = _ce_keyword_set(company_name) if company_name else None

    ordered = sorted(rows, key=ce_row_richness, reverse=True)
    kept: List[dict] = []
    for ev in ordered:
        if any(ce_rows_jaccard_similar(ev, k, threshold, strip_tokens) for k in kept):
            continue
        kept.append(ev)
        if len(kept) >= max(max_events * 4, 80):
            break
    return kept[:max_events]


def normalize_llm_ce_events_to_rows(
    events: Optional[List[dict]],
    company_name: str,
    max_take: int,
) -> List[dict]:
    """Map raw Claude JSON objects to UI / server event dicts (same shape as legacy loop)."""
    if not events or not isinstance(events, list):
        return []

    result: List[dict] = []
    legal_keywords = ["legal", "law", "counsel", "attorney", "solicitor", "llp", "lawyers"]
    known_law_firms = [
        "skadden",
        "sullivan & cromwell",
        "sullivan cromwell",
        "wachtell",
        "kirkland",
        "simpson thacher",
        "latham",
        "davis polk",
        "freshfields",
        "clifford chance",
        "allen & overy",
        "linklaters",
        "white & case",
        "cleary gottlieb",
        "cravath",
        "debevoise",
        "paul weiss",
        "weil gotshal",
        "milbank",
        "gibson dunn",
        "sidley",
        "jones day",
        "baker mckenzie",
        "hogan lovells",
        "norton rose",
        "dla piper",
        "herbert smith",
        "ashurst",
        "slaughter and may",
        "cooley",
    ]

    for e in events[:max_take]:
        if not isinstance(e, dict):
            continue

        deal_type = str(e.get("deal_type", e.get("event_type", "Unknown"))).strip()

        counterparties = []
        demoted_advisors: list[dict] = []  # advisor-like CPs moved out of counterparties[]
        raw_counterparties = e.get("counterparties", []) or []
        for cp in raw_counterparties:
            if not isinstance(cp, dict):
                continue
            individuals = []
            for ind in cp.get("individuals", []) or []:
                if isinstance(ind, dict):
                    nm = str(ind.get("name", "")).strip()
                    tl = str(ind.get("title", "")).strip()
                    if not nm or not tl or not title_is_strict_csuite(tl):
                        continue
                    individuals.append(
                        {
                            "name": nm,
                            "title": tl,
                            "linkedin_url": str(ind.get("linkedin_url", "")).strip(),
                        }
                    )
            cp_candidate = {
                "company_name": str(cp.get("company_name", "")).strip(),
                "type_id": int(cp.get("type_id", 0)),
                "type": str(cp.get("type", "Unknown")).strip(),
                "role_description": str(cp.get("role_description", "")).strip(),
                "company_linkedin_url": str(cp.get("company_linkedin_url", "")).strip(),
                "press_release_url": str(cp.get("press_release_url", "")).strip(),
                "individuals": individuals,
            }
            row = normalize_counterparty_type(
                cp_candidate,
                deal_type=deal_type,
                main_company=company_name,
            )
            if row is None:
                # Demoted to advisor — build a proper advisor row from the original cp data.
                # Re-derive the advisor_type label since normalize_counterparty_type returns None.
                adv_name = cp_candidate["company_name"]
                if adv_name:
                    advisor_type_label = (
                        _classify_advisor_type(
                            cp_candidate["role_description"],
                            cp_candidate["type"],
                        )
                        or "Financial Advisor"
                    )
                    demoted_advisors.append({
                        "advisor_name": adv_name,
                        "advisor_type": advisor_type_label,
                        "advised_party": "",
                        "announcement_url": cp_candidate.get("press_release_url") or "",
                    })
            else:
                counterparties.append(row)

        announcement_date = str(e.get("announcement_date", e.get("date", ""))).strip()
        closed_date = str(e.get("closed_date", "")).strip()
        display_date = announcement_date if announcement_date else closed_date
        if not display_date:
            display_date = "Unknown"
        deal_status = str(e.get("deal_status", "")).strip()
        if not deal_status and closed_date:
            deal_status = "Completed"
        elif not deal_status:
            deal_status = "Unknown"

        advisors = []
        for adv in e.get("advisors", []) or []:
            if not adv or not isinstance(adv, dict):
                continue
            adv_name = str(adv.get("advisor_name", "")).strip()
            adv_type = str(adv.get("advisor_type", "")).strip()
            adv_name_lower = adv_name.lower()
            adv_type_lower = adv_type.lower()
            if "legal" in adv_type_lower:
                continue
            if any(law_firm in adv_name_lower for law_firm in known_law_firms):
                continue
            has_legal_keyword = any(kw in adv_name_lower for kw in legal_keywords)
            if has_legal_keyword and "financial" not in adv_type_lower:
                continue
            advisors.append(
                {
                    "advisor_name": adv_name,
                    "advisor_type": adv_type,
                    "advised_party": str(adv.get("advised_party", "")).strip(),
                    "announcement_url": str(adv.get("announcement_url", "")).strip(),
                }
            )

        # Merge any counterparties demoted by normalize_counterparty_type() into advisors[].
        # Skip legal advisors — they are filtered out here just like the LLM-provided ones.
        for demoted in demoted_advisors:
            adv_name = demoted.get("advisor_name", "").strip()
            adv_type = demoted.get("advisor_type", "").strip()
            if not adv_name:
                continue
            adv_name_lower = adv_name.lower()
            adv_type_lower = adv_type.lower()
            if "legal" in adv_type_lower:
                continue
            if any(law_firm in adv_name_lower for law_firm in known_law_firms):
                continue
            if any(kw in adv_name_lower for kw in legal_keywords) and "financial" not in adv_type_lower:
                continue
            advisors.append(demoted)

        source_url = str(e.get("source_url", "")).strip()

        # ── New optional LLM fields ──────────────────────────────────────────
        raw_amount_m = e.get("investment_amount_m")
        try:
            inv_amount_m: Optional[float] = float(raw_amount_m) if raw_amount_m not in (None, "", "null") else None
        except (TypeError, ValueError):
            inv_amount_m = None

        inv_currency = str(e.get("investment_currency", "")).strip()
        funding_stage = str(e.get("funding_stage", "")).strip()
        deal_terms_text = str(e.get("deal_terms", "")).strip()

        # ── Route source URL to the correct sub-object ──────────────────────
        is_funding = _is_funding_deal_type(deal_type)
        is_deal = _is_deal_terms_deal_type(deal_type)

        investment_data: Dict[str, Any] = {
            "investment_amount_source": source_url if is_funding else "",
            "investment_amount_m": inv_amount_m,
            "currency_id": 0,          # ID lookup happens on the Xano side
            "Funding_stage": funding_stage,
            "investment_currency_code": inv_currency,  # ISO code extracted by LLM; UI maps to currency_id
        }
        deal_terms_data: Dict[str, Any] = {
            "deal_terms": deal_terms_text,
            "deal_terms_source": source_url if is_deal else "",
        }
        # Fallback: if type is neither funding nor deal-terms, put source in both so
        # the UI can show whichever field is relevant after the user sets the type.
        if not is_funding and not is_deal and source_url:
            investment_data["investment_amount_source"] = source_url
            deal_terms_data["deal_terms_source"] = source_url

        ev_data: Dict[str, Any] = {
            "ev_source": "",
            "EV_source_type": "",
            "enterprise_value_m": "",
            "currency_id": 0,
            "ev_band": "",
        }

        result.append(
            {
                "Announcement Date": announcement_date,
                "Closed Date": closed_date,
                "Date": display_date,
                "Event (short)": str(e.get("event_short", e.get("event", "Unknown event"))).strip(),
                "Description": str(e.get("description", "")).strip(),
                "Deal Type": deal_type,
                "Deal Status": deal_status,
                "Event type": deal_type,
                "Event value (USD)": str(e.get("value_usd", e.get("value", "Undisclosed"))).strip(),
                "Source URL": source_url,
                "investment_data": investment_data,
                "deal_terms_data": deal_terms_data,
                "ev_data": ev_data,
                "True_EV_and_Revs_or_EBITDA_disclosed": False,
                "counterparties": counterparties,
                "advisors": advisors,
            }
        )

    _ = company_name  # reserved for future logging
    return result


def _repair_truncated_json_array(raw: str) -> Optional[List[dict]]:
    """
    Recover complete objects from a JSON array that was cut off mid-stream
    (the model ran out of tokens while writing a string field).

    Strategy: walk backwards from the last `}` in the payload, appending `]`
    after each candidate closing brace until json.loads succeeds. This salvages
    every complete event before the truncation point and discards only the
    partially-written final object.

    Returns a list (possibly shorter than the full intended output) or None if
    nothing could be recovered.
    """
    start = raw.find("[")
    if start == -1:
        return None
    candidate = raw[start:]
    pos = len(candidate) - 1
    while pos > 0:
        pos = candidate.rfind("}", 0, pos + 1)
        if pos == -1:
            break
        try:
            parsed = json.loads(candidate[: pos + 1] + "]")
            if isinstance(parsed, list):
                return parsed
        except json.JSONDecodeError:
            pass
        pos -= 1
    return None


def openrouter_extract_ce_events_json(
    prompt: str,
    openrouter_key: str,
    *,
    system_prompt: Optional[str] = None,
    max_tokens: int = 32000,
    timeout: int = 180,
    max_retries: int = 2,
    connect_timeout: Optional[float] = None,
) -> List[dict]:
    """POST to OpenRouter; parse JSON array from reply; retry on failure.

    On JSON parse error the response is first passed through
    _repair_truncated_json_array so that events written before a mid-token
    truncation are not discarded.

    When system_prompt is provided it is sent as the system message with
    cache_control {"type": "ephemeral"} so that Anthropic caches the static
    rules block (~4 k tokens) across all shards of the same company run.
    """
    if not openrouter_key:
        return []
    if connect_timeout is None:
        try:
            connect_timeout = float(os.getenv("CORPORATE_EVENTS_OPENROUTER_CONNECT_TIMEOUT", "30"))
        except ValueError:
            connect_timeout = 30.0
    read_timeout = float(timeout)
    timeouts = (max(5.0, connect_timeout), max(30.0, read_timeout))
    last_err: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        try:
            if system_prompt:
                # Use OpenAI-compat messages format (role: system before user).
                # Content-block array on the system entry carries cache_control so
                # Anthropic caches the static rules block (~3 k tokens) across all
                # shards of the same company run.  This format works with OpenRouter's
                # /v1/chat/completions endpoint; the top-level "system" key does not.
                messages = [
                    {
                        "role": "system",
                        "content": [
                            {
                                "type": "text",
                                "text": system_prompt,
                                "cache_control": {"type": "ephemeral"},
                            }
                        ],
                    },
                    {"role": "user", "content": prompt},
                ]
            else:
                messages = [{"role": "user", "content": prompt}]
            payload: dict = {
                "model": MODEL_CE_EXTRACTION,
                "messages": messages,
                "temperature": 0.1,
                "max_tokens": max_tokens,
                # deepseek-v4.1-flash is a reasoning model: with reasoning on it can spend the whole
                # max_tokens budget thinking and return content=None (finish_reason=length).
                "reasoning": {"enabled": False},
            }
            response = requests.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {openrouter_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=timeouts,
            )
            response.raise_for_status()
            choice = response.json()["choices"][0]
            content = (choice.get("message") or {}).get("content")
            if content is None:
                raise ValueError(f"empty model content (finish_reason={choice.get('finish_reason')})")
            raw = content.strip()
            start = raw.find("[")
            end = raw.rfind("]") + 1
            if start == -1 or end == 0:
                raise ValueError("No JSON array in model response")
            try:
                parsed = json.loads(raw[start:end])
            except json.JSONDecodeError as json_err:
                # Output was truncated — try to recover complete objects
                recovered = _repair_truncated_json_array(raw[start:])
                if recovered:
                    print(
                        f"   ⚠️ Truncated JSON repaired: recovered {len(recovered)} event(s) "
                        f"(parse error was: {json_err})",
                        flush=True,
                    )
                    return recovered
                raise  # nothing salvageable; fall through to retry
            if isinstance(parsed, list) and len(parsed) == 0:
                print(
                    f"   ⚠️ OpenRouter CE returned empty events array "
                    f"(preview: {raw[:160].replace(chr(10), ' ')!r})",
                    flush=True,
                )
            return parsed
        except Exception as ex:
            last_err = ex
            if attempt < max_retries:
                time.sleep(1.2 * (attempt + 1))
            else:
                print(f"   ⚠️ OpenRouter CE extract failed after retries: {last_err}")
    return []


# ---------------------------------------------------------------------------
# Fix D — Snippet pre-processing: detect investor-roster language
# ---------------------------------------------------------------------------

_INVESTOR_ROSTER_PATTERNS = [
    re.compile(r'(led by|co-led by).{0,250}(with participation|alongside|joined by)', re.I | re.S),
    re.compile(r'investors?\s+(include[sd]?|are|were)\s*:', re.I),
    re.compile(r'(participated|also\s+(backed|invested)).{0,120}(and|,)', re.I | re.S),
    re.compile(r'a\s+consortium\s+of', re.I),
    re.compile(r'(with\s+participation\s+from|alongside|together\s+with).{0,200}(and|,)', re.I | re.S),
]


def has_full_roster_language(snippet: str) -> bool:
    """Return True if the snippet contains investor-roster enumeration language."""
    return any(p.search(snippet or "") for p in _INVESTOR_ROSTER_PATTERNS)


def split_roster_snippets(hits: List[dict]) -> tuple[List[dict], List[dict]]:
    """
    Fix D: Partition search hits into roster-rich snippets and regular snippets.
    Roster-rich snippets (those matching _INVESTOR_ROSTER_PATTERNS) get their own
    dedicated LLM extraction call so the model can't anchor on the lead investor
    and ignore co-investors batched with 15 unrelated snippets.

    Returns (roster_hits, regular_hits).
    """
    roster: List[dict] = []
    regular: List[dict] = []
    for hit in hits:
        text = f"{hit.get('title', '')} {hit.get('snippet', '')}"
        if has_full_roster_language(text):
            roster.append(hit)
        else:
            regular.append(hit)
    return roster, regular


# ---------------------------------------------------------------------------
# Fix F — Self-presence validation
# ---------------------------------------------------------------------------

_NAME_STOP = {"inc", "llc", "ltd", "corp", "co", "plc", "gmbh", "limited", "corporation", "the", ""}


def _strip_name(s: str) -> str:
    """Lowercase + remove all whitespace and punctuation for compact comparison."""
    return re.sub(r"[\s\.,\-\'\"&]", "", (s or "").lower())


def _fuzzy_name_match(a: str, b: str) -> float:
    """
    Token-overlap ratio between two company name strings.

    Also performs a compact (whitespace-stripped) prefix/substring check so that
    "Arraylabs" matches "Array Labs" even before token splitting.
    """
    # Compact match — catches run-together vs spaced variants (e.g. "Arraylabs" / "Array Labs")
    a_compact = _strip_name(a)
    b_compact = _strip_name(b)
    if a_compact and b_compact and (a_compact in b_compact or b_compact in a_compact):
        return 1.0

    a_tok = set(re.split(r'\W+', (a or "").lower())) - _NAME_STOP
    b_tok = set(re.split(r'\W+', (b or "").lower())) - _NAME_STOP
    if not a_tok or not b_tok:
        return 0.0
    return len(a_tok & b_tok) / max(len(a_tok), len(b_tok))


def validate_main_company_presence(
    events: List[dict],
    main_company: str,
) -> List[dict]:
    """
    Fix F: Tag every event with ``main_company_present`` — True when the main company
    is a counterparty (fuzzy name match) or is named in the event's own text.
    Does NOT drop events: callers split them into confirmed vs. related
    (see split_events_by_main_company).
    """
    main_compact = _strip_name(main_company)
    for ev in events:
        cps = ev.get("counterparties") or []
        present = any(
            _fuzzy_name_match(cp.get("company_name", ""), main_company) >= 0.7
            for cp in cps
        )
        if not present and main_compact:
            text = _strip_name(
                f"{ev.get('Event (short)') or ev.get('event_short') or ''} "
                f"{ev.get('description') or ev.get('Description') or ''}"
            )
            present = main_compact in text
        ev["main_company_present"] = present
        if not present:
            short = (ev.get("Event (short)") or ev.get("event_short") or "")[:80]
            print(
                f"   ⚠️ [validate] Main company '{main_company}' not part of event: {short!r}",
                flush=True,
            )
    return events


def split_events_by_main_company(events: List[dict]) -> tuple:
    """Return (confirmed, related): related = events that don't involve the main company."""
    confirmed = [e for e in events if e.get("main_company_present", True)]
    related = [e for e in events if not e.get("main_company_present", True)]
    return confirmed, related


# ---------------------------------------------------------------------------
# Fix E + investor backfill — targeted search + mini-LLM per incomplete event
# ---------------------------------------------------------------------------

_FUNDING_DEAL_TYPES_BACKFILL = frozenset({
    "investment", "grant", "debt financing", "accelerator",
    "seed", "series a", "series b", "series c", "series d", "series e",
    "series f", "growth round", "bridge round", "pre-seed",
})

_INVESTOR_BACKFILL_PHRASES = (
    "led by", "co-led by", "with participation from", "participated by",
    "also backed", "joined by", "alongside", "other investors",
    "investors include", "supported by", "backed by",
)


def _is_funding_event_for_backfill(ev: Dict[str, Any]) -> bool:
    dt = (ev.get("Deal Type") or ev.get("Event type") or ev.get("deal_type") or "").lower().strip()
    if any(dt.startswith(k) or k in dt for k in _FUNDING_DEAL_TYPES_BACKFILL):
        return True
    if "series " in dt:
        return True
    return False


def _current_investor_names(ev: Dict[str, Any]) -> set:
    out: set = set()
    for cp in ev.get("counterparties") or []:
        tid = int(cp.get("type_id") or 0)
        if tid in (24, 25, 26):
            n = (cp.get("company_name") or "").strip().lower()
            if n:
                out.add(n)
    return out


def _serpapi_investor_search(company_name: str, event_short: str, serpapi_key: str) -> List[dict]:
    """Run 2–3 targeted searches to find the full investor roster for one funding event."""
    queries = [
        f'"{company_name}" investors "funding round" site:crunchbase.com OR site:pitchbook.com OR site:techcrunch.com',
        f'"{company_name}" investors "led by" OR "participated" OR "alongside" OR "backed by" funding',
    ]
    if event_short:
        queries.append(
            f'"{company_name}" {" ".join(event_short.split()[:8])} investors'
        )
    try:
        from searxng_analyzer import serpapi_parallel_search  # lazy import to avoid circular
        results = serpapi_parallel_search(queries, serpapi_key, num_results=8)
        return results
    except Exception as exc:
        print(f"   ⚠️ Investor backfill search failed: {exc}", flush=True)
        return []


def _fetch_html_simple(url: str, timeout: int = 15) -> str:
    """Lightweight HTML fetch used inside the backfill — no Scrapfly dependency."""
    try:
        resp = requests.get(
            url,
            timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0 (compatible; SearXNG-CE-Backfill/1.0)"},
            allow_redirects=True,
        )
        resp.raise_for_status()
        return resp.text
    except Exception:
        return ""


def _fetch_source_url_investors(
    ev: Dict[str, Any],
    main_company: str,
    openrouter_key: str,
) -> List[str]:
    """
    Fix 2: Try to extract investors directly from the event's stored source URL
    before falling back to SerpAPI searches.

    Returns a list of investor name strings, or [] if the fetch fails or yields nothing.
    """
    source_url = (
        ev.get("source_url")
        or ev.get("Source URL")
        or ev.get("press_release_url")
        or ev.get("announcement_url")
        or ""
    ).strip()
    if not source_url:
        return []

    print(f"   📄 Backfill: direct fetch of source URL {source_url[:80]}…", flush=True)
    html = _fetch_html_simple(source_url)
    if not html:
        return []

    # Extract readable text
    try:
        from bs4 import BeautifulSoup as _BS
        text = _BS(html, "html.parser").get_text(" ", strip=True)
    except Exception:
        return []

    if not text:
        return []

    event_short = (ev.get("Event (short)") or ev.get("event_short") or "").strip()
    prompt = f"""You are extracting investor names from a press release page.

Company: {main_company}
Event: {event_short}

Page text (truncated):
\"\"\"{text[:10000]}\"\"\"

Task: List EVERY investor/VC/PE firm/corporate mentioned as investing in or participating in this round.
IMPORTANT:
- Include investors named in executive quotes ("we welcome X, Y, and Z").
- Include investors after "including", "alongside", "with participation from".
- If the text says "X, Y, Z and many others" — extract X, Y, Z (the named ones).
- Include both "new investors" and "existing/returning investors".
- Exclude: the company itself ("{main_company}"), advisors, law firms, banks acting as placement agents.

Return ONLY a JSON array of exact investor names as they appear in the text.
Example: ["Clean Energy Finance Corporation", "Commonwealth Bank of Australia", "Hartree Partners"]
JSON:"""

    try:
        response = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={"Authorization": f"Bearer {openrouter_key}", "Content-Type": "application/json"},
            json={
                "model": MODEL_INVESTOR_BACKFILL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0,
                "max_tokens": 512,
            },
            timeout=(8.0, 25.0),
        )
        response.raise_for_status()
        raw = response.json()["choices"][0]["message"]["content"].strip()
        start = raw.find("[")
        end = raw.rfind("]") + 1
        if start >= 0 and end > start:
            parsed = json.loads(raw[start:end])
            names = [str(n).strip() for n in parsed if isinstance(n, str) and n.strip()]
            if names:
                print(f"   ✅ Direct URL fetch found {len(names)} investor(s)", flush=True)
            return names
    except Exception as exc:
        print(f"   ⚠️ Direct source URL investor extraction failed: {exc}", flush=True)
    return []


def _extract_investors_from_snippets_llm(
    company_name: str,
    event_short: str,
    snippets: List[dict],
    openrouter_key: str,
) -> List[str]:
    """Ask a cheap LLM to pull every investor name from search snippets."""
    if not snippets or not openrouter_key:
        return []
    journal = "\n".join(
        f"[{i+1}] {r.get('title','')}: {r.get('snippet','')}"
        for i, r in enumerate(snippets[:15])
    )
    prompt = f"""You are extracting investor names from search snippets about a funding round.

Company: {company_name}
Event: {event_short}

Snippets:
{journal}

Task: List EVERY investor/VC/PE firm/corporate that invested in this specific round.
Include: lead investors, co-investors, all named participants.
Exclude: the company itself ("{company_name}"), advisors, law firms.

Return ONLY a JSON array of strings — exact investor names as they appear in the snippets.
Example: ["Sequoia Capital", "Andreessen Horowitz", "Index Ventures"]
JSON:"""
    try:
        response = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={"Authorization": f"Bearer {openrouter_key}", "Content-Type": "application/json"},
            json={
                "model": MODEL_INVESTOR_BACKFILL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0,
                "max_tokens": 512,
            },
            timeout=(8.0, 20.0),
        )
        response.raise_for_status()
        raw = response.json()["choices"][0]["message"]["content"].strip()
        start = raw.find("[")
        end = raw.rfind("]") + 1
        if start >= 0 and end > start:
            parsed = json.loads(raw[start:end])
            return [str(n).strip() for n in parsed if isinstance(n, str) and n.strip()]
    except Exception as exc:
        print(f"   ⚠️ Investor backfill LLM failed: {exc}", flush=True)
    return []


def _needs_backfill(ev: Dict[str, Any]) -> bool:
    """
    Fix E: Broadened backfill trigger.
    Fires for:
      - Funding events with ≤2 investor counterparties (was ≤1 — catches partial lists)
      - M&A events missing either Target or Acquirer (incomplete deal picture)
      - Any event with only 1 total counterparty (always wrong)
    """
    cps = ev.get("counterparties") or []
    cp_count = len(cps)
    type_ids = {int(cp.get("type_id") or 0) for cp in cps}

    # Any event with only 1 side captured
    if cp_count <= 1:
        return True

    is_funding = _is_funding_event_for_backfill(ev)
    if is_funding:
        investor_count = len(_current_investor_names(ev))
        return investor_count <= 2  # was ≤1; now catches partial lists

    deal_low = (ev.get("Deal Type") or ev.get("Event type") or "").lower()
    is_ma = any(k in deal_low for k in ("acquisition", "merger", "sale", "divestment", "mbo"))
    if is_ma:
        has_target = _TID_TARGET in type_ids
        has_acquirer = _TID_ACQUIRER in type_ids
        return not (has_target and has_acquirer)  # incomplete M&A

    return False


def backfill_funding_round_investors(
    events: List[dict],
    main_company: str,
    openrouter_key: Optional[str] = None,
    serpapi_key: Optional[str] = None,
) -> List[dict]:
    """
    For every event that fails the Fix E completeness check, run a targeted
    SerpAPI search + cheap LLM extraction to find missing counterparties,
    then merge any missing names as appropriate counterparty rows.

    Set FUNDING_INVESTOR_BACKFILL=0 to disable.
    """
    if os.getenv("FUNDING_INVESTOR_BACKFILL", "1").strip().lower() in ("0", "false", "no", "off"):
        return events

    key = (openrouter_key or os.getenv("OPENROUTER_API_KEY") or os.getenv("OPEN_ROUTER_KEY") or "").strip()
    skey = (serpapi_key or get_serpapi_key())
    if not key or not skey:
        return events

    to_backfill = [
        (i, ev) for i, ev in enumerate(events)
        if _needs_backfill(ev)
    ]
    if not to_backfill:
        return events

    print(
        f"   🔍 Counterparty backfill: {len(to_backfill)} incomplete event(s) — "
        f"running targeted searches…",
        flush=True,
    )

    def _find_names(ev: dict) -> List[str]:
        """The slow part (a page fetch and a model call, then a search and another call): network time, so run per event at the same time."""
        event_short = (ev.get("Event (short)") or ev.get("event_short") or "").strip()
        # Fix 2 — Step 1: try direct source URL fetch first (faster, more complete)
        found: List[str] = _fetch_source_url_investors(ev, main_company, key)

        # Fix 2 — Step 2: fall back to SerpAPI only if direct fetch yielded < 3 names
        if len(found) < 3:
            snippets = _serpapi_investor_search(main_company, event_short, skey)
            if snippets:
                serp_names = _extract_investors_from_snippets_llm(main_company, event_short, snippets, key)
                # Merge: add any SerpAPI names not already in direct-fetch results
                found_low = {n.strip().lower() for n in found}
                for name in serp_names:
                    if name.strip().lower() not in found_low:
                        found.append(name)
                        found_low.add(name.strip().lower())
        return found

    def _safe_find(ev: dict) -> List[str]:
        try:
            return _find_names(ev)
        except Exception as exc:  # one event failing must not stop the others
            print(f"   ⚠️ Counterparty backfill failed for one event: {exc}", flush=True)
            return []

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(6, len(to_backfill))) as pool:
        names_per_event = list(pool.map(lambda item: _safe_find(item[1]), to_backfill))

    for (i, ev), found_names in zip(to_backfill, names_per_event):
        event_short = (ev.get("Event (short)") or ev.get("event_short") or "").strip()
        already = _current_investor_names(ev)
        main_low = main_company.strip().lower()

        if not found_names:
            continue

        added = 0
        for name in found_names:
            name_low = name.strip().lower()
            if not name_low or name_low == main_low:
                continue
            if any(name_low in existing or existing in name_low for existing in already):
                continue  # already present (fuzzy match)
            already.add(name_low)
            cp_types = get_canonical_cp_types()
            inv_unk_label = cp_types.get(_TID_INVESTOR_UNKNOWN, "Investor (unknown)")
            events[i]["counterparties"].append({
                "company_name": name.strip(),
                "type_id": _TID_INVESTOR_UNKNOWN,
                "type": inv_unk_label,
                "role_description": "Investor in funding round",
                "company_linkedin_url": "",
                "press_release_url": "",
                "individuals": [],
            })
            added += 1

        if added:
            print(
                f"   ✅ Backfill added {added} investor(s) to: {event_short[:60]}",
                flush=True,
            )

    return events
