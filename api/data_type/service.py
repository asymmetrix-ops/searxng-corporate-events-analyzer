"""
service.py — Data Type card generator.

Classifies a candidate company into one of 7 data-type categories using the
Asymmetrix classification prompt (prompt.txt), then (optionally) saves the result
as a draft via Xano's profile_card_drafts. Nothing is published here.
"""

from __future__ import annotations

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

from llm_profiles import DEEPSEEK_FALLBACK, DEEPSEEK_PRIMARY
from searxng_analyzer import openrouter_chat

from . import xano

# DeepSeek for generation (deepseek/deepseek-chat), fallback deepseek v4.1 flash
MODEL = os.getenv("MODEL_DATA_TYPE", DEEPSEEK_PRIMARY)
MODEL_FALLBACK = os.getenv("MODEL_DATA_TYPE_FALLBACK", DEEPSEEK_FALLBACK)
LLM_TIMEOUT = int(os.getenv("DATA_TYPE_LLM_TIMEOUT", "120"))

_PROMPT = (Path(__file__).parent / "prompt.txt").read_text(encoding="utf-8")

# Ranking is deterministic from the category: never trust the model for it.
RANKING = {
    "Benchmark & reference standard": "High",
    "Proprietary capture": "High",
    "Software-led workflow": "Medium",
    "Regulatory & compliance": "Medium",
    "News, Data & Events": "Medium",
    "Data, research & models": "Medium",
    "Public-source entity databases": "Low",
}
MANUAL_REVIEW = "Manual review"

# ── Checks done in code, not by the model ────────────────────────────────────

_BANNED = [
    r"\bAI\b", r"\bvotes?\b", r"user groups?", r"must have", r"supporting fields?",
    r"data collection method", r"product type", r"\bconfidence\b", r"runner-up", r"\btie\b",
    r"out of scope", r"mixed model", r"asymmetrix", r"according to the",
    r"appears to", r"\bseems?\b", r"\blikely\b", r"\bleading\b", r"innovative", r"best-in-class",
]


def vote_check(category: str, votes: Any, deciding_factor: Any) -> Dict[str, Any]:
    """Count votes per category (ignoring 'No vote') and compare with the chosen
    category. Never changes the category: step 4 can legitimately move it to a
    lower-voted one, so a mismatch is only flagged for the reviewer."""
    counts: Dict[str, int] = {}
    for v in votes or []:
        c = v.get("category") if isinstance(v, dict) else None
        if c in RANKING:
            counts[c] = counts.get(c, 0) + 1
    top = max(counts.values()) if counts else 0
    winners = sorted(c for c, n in counts.items() if n == top) if counts else []
    via_fields = str(deciding_factor or "").strip().lower() == "supporting fields"
    mismatch = False
    reason = None
    if category != MANUAL_REVIEW and winners and not via_fields:
        if category not in winners:
            mismatch, reason = True, f"chosen category has {counts.get(category, 0)} vote(s); leader(s) {winners} have {top}"
        elif len(winners) > 1:
            mismatch, reason = True, f"tie between {winners} not resolved by supporting fields; should be Manual review"
    return {"vote_counts": counts, "vote_winners": winners, "vote_mismatch": mismatch, "vote_mismatch_reason": reason}


def summary_issues(summary: Optional[str]) -> List[str]:
    """Rules from <summary_rules> that code can check."""
    if not summary:
        return []
    issues = []
    words = len(summary.split())
    if not 50 <= words <= 90:
        issues.append(f"{words} words (need 50-90)")
    sentences = [x for x in re.split(r"(?<=[.!?])\s+(?=[A-Z])", summary.strip()) if x]
    if not 3 <= len(sentences) <= 4:
        issues.append(f"{len(sentences)} sentences (need 3-4)")
    if "\n" in summary:
        issues.append("contains line breaks")
    for pat in _BANNED:
        m = re.search(pat, summary, re.I if pat != r"\bAI\b" else 0)
        if m:
            issues.append(f"banned term: {m.group(0)!r}")
    return issues
_CONFIDENCE = {"high": "High", "medium": "Medium", "low": "Low"}


# ── Input formatting ─────────────────────────────────────────────────────────

def _entries(value: Any) -> List[Dict[str, str]]:
    """Normalise products/users to [{title, description}], dropping blank rows."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = []
    out = []
    for e in value if isinstance(value, list) else []:
        if not isinstance(e, dict):
            continue
        title = str(e.get("title") or "").strip()
        desc = str(e.get("description") or "").strip()
        if title or desc:
            out.append({"title": title, "description": desc})
    return out


def _fmt_entries(entries: List[Dict[str, str]]) -> str:
    return "\n".join(f"- {e['title']}: {e['description']}" for e in entries)


def _fmt_values(value: Any) -> str:
    """Product Type / Data Collection Method: plain value names only.
    Predominance labels and percentages are dropped (the prompt ignores them)."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = [value] if value.strip() else []
    names = []
    for v in value if isinstance(value, list) else []:
        if isinstance(v, dict):
            v = next(
                (
                    v[k]
                    for k in ("Product_Type", "Data_Collection_Method", "value", "name", "title")
                    if v.get(k)
                ),
                None,
            )
        if v and str(v).strip() and str(v).strip() not in names:
            names.append(str(v).strip())
    return ", ".join(names) if names else "(none)"


def eligibility(item: Dict[str, Any]) -> Optional[str]:
    """Reason the company cannot be classified, or None. Mirrors <eligibility>
    in the prompt, enforced here so no tokens are spent on ineligible companies."""
    no_p = not _entries(item.get("products"))
    no_u = not _entries(item.get("users"))
    if no_p and no_u:
        return "No Core Products & Services or Users & Use Cases record"
    if no_p:
        return "No Core Products & Services record"
    if no_u:
        return "No Users & Use Cases record"
    return None


def build_prompt(item: Dict[str, Any]) -> str:
    # str.replace, not .format: the prompt contains literal JSON braces.
    values = {
        "{company_id}": str(item.get("id")),
        "{company_name}": str(item.get("name") or ""),
        "{products}": _fmt_entries(_entries(item.get("products"))),
        "{users}": _fmt_entries(_entries(item.get("users"))),
        "{data_collection_method}": _fmt_values(item.get("data_collection_method")),
        "{product_type}": _fmt_values(item.get("product_type")),
    }
    head, sep, tail = _PROMPT.rpartition("<company>")
    # Eligibility is enforced in code (see eligibility()). Left to the model it
    # sometimes returned "Not run" because the optional supporting fields were
    # empty, so tell it the check has passed.
    head = re.sub(
        r"<eligibility>.*?</eligibility>",
        "<eligibility>\nChecked already: both Core Products & Services and Users & Use Cases "
        "contain entries. Always classify. Empty Data Collection Method / Product Type fields "
        "are normal and are not a reason to skip. Never return status \"Not run\".\n</eligibility>",
        head,
        flags=re.S,
    )
    for k, v in values.items():
        tail = tail.replace(k, v)
    return head + sep + tail


# ── LLM ──────────────────────────────────────────────────────────────────────

def _parse_json(raw: str) -> Dict[str, Any]:
    cleaned = re.sub(r"^```[a-z]*\s*|\s*```$", "", (raw or "").strip())
    try:
        data = json.loads(cleaned)
    except ValueError:
        m = re.search(r"\{.*\}", cleaned, re.S)
        if not m:
            return {}
        try:
            data = json.loads(m.group(0))
        except ValueError:
            return {}
    return data if isinstance(data, dict) else {}


def _call_llm(prompt: str, name: str) -> Dict[str, Any]:
    for model in (MODEL, MODEL_FALLBACK):
        raw = openrouter_chat(model, prompt, f"DataType:{name[:40]}", timeout=LLM_TIMEOUT)
        data = _parse_json(raw)
        if data:
            return data
    return {}


def _normalise(item: Dict[str, Any], data: Dict[str, Any]) -> Dict[str, Any]:
    """Validate the model output. Returns {status, payload|reason}."""
    status = str(data.get("status") or "")
    if status == "Not run":
        # code already checked eligibility, so a model "Not run" is a model error
        return {"status": "failed", "reason": f"model returned Not run: {data.get('reason')}"}

    category = str(data.get("category") or "").strip()
    if category != MANUAL_REVIEW and category not in RANKING:
        return {"status": "invalid", "reason": f"unknown category {category!r}"}

    is_manual = category == MANUAL_REVIEW
    summary = None if is_manual else (str(data.get("classification_summary") or "").strip() or None)
    if not is_manual and not summary:
        return {"status": "invalid", "reason": "classified but no classification_summary"}

    votes = data.get("user_group_votes") or []
    vc = vote_check(category, votes, data.get("deciding_factor"))
    sum_issues = summary_issues(summary)
    payload = {
        "category": category,
        "ai_defensibility_ranking": None if is_manual else RANKING[category],
        "classification_summary": summary,  # public: "How we classified this"
        "confidence": _CONFIDENCE.get(str(data.get("confidence") or "").lower(), "Low"),
        # derived from the votes, not trusted from the model
        "mixed_model": len(
            {
                v.get("category")
                for v in data.get("user_group_votes") or []
                if isinstance(v, dict) and v.get("category") in RANKING
            }
        )
        > 1,
        "deciding_factor": data.get("deciding_factor"),
        "runner_up_category": data.get("runner_up_category"),
        "candidate_categories": data.get("candidate_categories") or [],
        "product_mapping": data.get("product_mapping") or [],
        "user_group_votes": data.get("user_group_votes") or [],
        "supporting_fields_used": data.get("supporting_fields_used"),
        # code-side checks, shown to the reviewer in the CMS
        **vc,
        "summary_issues": sum_issues,
        # internal, for the reviewer only
        "justification": data.get("justification"),
        "review_reason": data.get("review_reason"),
    }
    return {"status": "manual_review" if is_manual else "classified", "payload": payload}


def classify_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """Classify one candidate (shape of /data_type/candidates items). Never raises."""
    base = {"company_id": item.get("id"), "company_name": item.get("name")}
    reason = eligibility(item)
    if reason:
        return {**base, "status": "not_run", "reason": reason}
    try:
        data = _call_llm(build_prompt(item), str(item.get("name") or ""))
    except Exception as exc:
        return {**base, "status": "failed", "reason": f"llm: {exc}"}
    if not data:
        return {**base, "status": "failed", "reason": "model returned no parsable JSON"}
    return {**base, **_normalise(item, data)}


# ── Batch: candidates → classify → draft ─────────────────────────────────────

def run_batch(
    limit: int = 20,
    dry_run: bool = False,
    post_manual_review: bool = False,
    workers: int = 3,
    on_progress=None,
) -> List[Dict[str, Any]]:
    items = xano.get_candidates(limit)

    def one(item: Dict[str, Any]) -> Dict[str, Any]:
        res = classify_item(item)
        cid = res["company_id"]
        st = res["status"]
        if not dry_run and cid is not None:
            try:
                if st == "classified" or (st == "manual_review" and post_manual_review):
                    res["saved"] = xano.save_draft(cid, res["payload"])
            except Exception as exc:
                res["saved"] = "failed"
                res["reason"] = f"save: {exc}"
        if on_progress:
            on_progress(res)
        return res

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        return list(pool.map(one, items))
