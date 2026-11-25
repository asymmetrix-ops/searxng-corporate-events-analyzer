from __future__ import annotations

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import requests

from api.auth import xano_client

from . import job_store, research
from .prompts import SYSTEM_PROMPT, build_user_prompt
from .schemas import (
    BatchItem,
    BatchItemDecision,
    BatchItemResult,
    BatchGenerateRequest,
    BatchDecisionsRequest,
    GenerateRequest,
    GenerateResult,
    ProductItem,
    UserItem,
)

# ─────────────────────────────────────────────────────────────────────────────
# Xano auth + check/write
# ─────────────────────────────────────────────────────────────────────────────

_XANO_BASE_URL = os.getenv("XANO_BASE_URL", "https://xdil-abvj-o7rq.e2.xano.io")
def _xano_call(method: str, path: str, payload: dict) -> Dict[str, Any]:
    url = f"{_XANO_BASE_URL}{path}"

    if method == "GET":
        resp = xano_client.request("GET", url, params=payload, timeout=20)
    else:
        resp = xano_client.request("POST", url, json=payload, timeout=20)
    resp.raise_for_status()
    return resp.json()


def check_products_users(company_id: int) -> Dict[str, Any]:
    """GET /api:lTtpiFwx/product_users/check — returns the raw Xano response."""
    return _xano_call("GET", "/api:lTtpiFwx/product_users/check", {"company_id": company_id})


def write_products_users(
    company_id: int,
    products: List[ProductItem],
    users: List[UserItem],
    force_overwrite: bool = False,
    user_query: str = "",
    session_id: str = "",
) -> Dict[str, Any]:
    """POST /api:lTtpiFwx/product_and_users/write."""
    payload = {
        "company_id": company_id,
        "products": [p.dict() if isinstance(p, ProductItem) else p for p in products],
        "users": [u.dict() if isinstance(u, UserItem) else u for u in users],
        "force_overwrite": force_overwrite,
        "user_query": user_query,
        "session_id": session_id,
    }
    return _xano_call("POST", "/api:lTtpiFwx/product_and_users/write", payload)


# ─────────────────────────────────────────────────────────────────────────────
# LLM drafting
# ─────────────────────────────────────────────────────────────────────────────

_OPENROUTER_KEY = (os.getenv("OPENROUTER_API_KEY") or os.getenv("OPEN_ROUTER_KEY") or "").strip()
_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

MODEL_PRODUCTS_USERS = os.getenv("MODEL_PRODUCTS_USERS", "deepseek/deepseek-chat")
MODEL_PRODUCTS_USERS_FALLBACK = os.getenv(
    "MODEL_PRODUCTS_USERS_FALLBACK", "deepseek/deepseek-chat-v3-0324"
)


def _openrouter_chat_json(model: str, system_prompt: str, user_prompt: str, tag: str) -> str:
    if not _OPENROUTER_KEY:
        return ""
    try:
        resp = requests.post(
            _OPENROUTER_URL,
            headers={
                "Authorization": f"Bearer {_OPENROUTER_KEY}",
                "Content-Type": "application/json",
                "X-Title": tag[:60] or "products-users",
            },
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.2,
                "max_tokens": 4000,
            },
            timeout=(3, 60),
        )
        if resp.status_code != 200:
            return ""
        return resp.json()["choices"][0]["message"]["content"] or ""
    except Exception:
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
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if match:
            text = match.group(0)
    return text


def _draft_products_users(company_name: str, website: str, research_context: str) -> Dict[str, Any]:
    user_prompt = build_user_prompt(company_name, website, research_context)
    tag = f"ProductsUsers:{company_name[:40]}"

    raw = _openrouter_chat_json(MODEL_PRODUCTS_USERS, SYSTEM_PROMPT, user_prompt, tag)
    if not raw:
        raw = _openrouter_chat_json(
            MODEL_PRODUCTS_USERS_FALLBACK, SYSTEM_PROMPT, user_prompt, tag
        )
    if not raw:
        raise RuntimeError("OpenRouter returned an empty response for products/users drafting.")

    parsed = json.loads(_extract_json(raw))
    return parsed


def _clean_sentence(text: str) -> str:
    """Strip trailing punctuation the model may add despite instructions,
    so the rendering layer can append exactly one semicolon/period."""
    return (text or "").strip().rstrip(";.").strip()


def _render_markdown(products: List[ProductItem], users: List[UserItem]) -> str:
    lines = ["**Core Products & Services**", ""]
    for p in products:
        lines.append(f"- **{p.title}**: {_clean_sentence(p.description)};")
    lines.append("")
    lines.append("**Users & Use Cases**")
    lines.append("")
    for u in users:
        lines.append(f"- **{u.title}**: {_clean_sentence(u.description)};")
    return "\n".join(lines)


_GROUPING_HEADING_RE = re.compile(r"(capabilit\w*|features?)\s*[:\-]?\s*(.+)", re.IGNORECASE)


def _find_capability_groups(research_context: str, titles: List[str]) -> List[List[str]]:
    """
    Deterministic safety net for the "Capabilities:"/"Features:" umbrella trap.

    Scans each line of the research context for one that (a) mentions
    "capabilities"/"features" and (b) contains 3+ of the drafted product
    titles as substrings — strong evidence the source explicitly grouped
    those titles as sub-items of one product, not separate peer products.
    Returns a list of title-groups (each group has 3+ titles) to consolidate.
    """
    if len(titles) < 3:
        return []

    groups: List[List[str]] = []
    for line in research_context.splitlines():
        if not _GROUPING_HEADING_RE.search(line):
            continue
        lowered = line.lower()
        matched = [t for t in titles if t and t.lower() in lowered]
        if len(matched) >= 3:
            groups.append(matched)
    return groups


def _consolidate_grouped_products(products: List[ProductItem], research_context: str) -> List[ProductItem]:
    """Merge product bullets that the source itself groups under a
    "Capabilities"/"Features" heading into one umbrella bullet."""
    titles = [p.title for p in products]
    groups = _find_capability_groups(research_context, titles)
    if not groups:
        return products

    # Use the largest group found; ignore the rest to keep this conservative.
    group = max(groups, key=len)
    group_lower = {t.lower() for t in group}

    grouped_items = [p for p in products if p.title.lower() in group_lower]
    remaining = [p for p in products if p.title.lower() not in group_lower]
    if len(grouped_items) < 3:
        return products

    # Prefer an existing bullet already named like a platform/umbrella; else keep the first.
    umbrella = next(
        (p for p in grouped_items if re.search(r"platform|suite|hub", p.title, re.IGNORECASE)),
        grouped_items[0],
    )
    other_names = [p.title for p in grouped_items if p.title != umbrella.title]
    merged_description = umbrella.description
    if other_names:
        merged_description = (
            f"{umbrella.description}, covering {', '.join(other_names[:-1])}"
            f"{' and ' if len(other_names) > 1 else ''}{other_names[-1] if other_names else ''}"
        ).replace(", covering and ", ", covering ")

    merged = ProductItem(title=umbrella.title, description=merged_description)
    return [merged] + remaining


_UMBRELLA_TITLE_RE = re.compile(
    r"(unified|end.?to.?end|one|single|integrated)\b.{0,40}\bplatform\b"
    r"|\bplatform\b.{0,10}\bfor\b"
    r"|lifecycle management platform",
    re.IGNORECASE,
)


def _drop_marketing_umbrella_bullet(products: List[ProductItem]) -> List[ProductItem]:
    """Drop a bullet that is really just a marketing/press-release descriptor
    of the combined business ("Unified Platform", "End-to-End ... Platform")
    when 3+ other bullets are already present — i.e. its own components are
    already being listed individually, so keeping the umbrella too would
    double-count the same offering."""
    if len(products) < 4:
        return products
    keep, dropped = [], []
    for p in products:
        if _UMBRELLA_TITLE_RE.search(p.title):
            dropped.append(p)
        else:
            keep.append(p)
    if dropped and len(keep) >= 3:
        return keep
    return products


PRODUCTS_MAX = int(os.getenv("PRODUCTS_MAX", "8"))
_SITE_MARKER = "[Primary source — company site"
_STOPWORDS = {"the", "and", "for", "with", "from", "your", "our", "solutions", "services", "platform"}


def _site_text(research_context: str) -> str:
    """The company's own site text (the last block of the research context)."""
    if _SITE_MARKER not in research_context:
        return ""
    block = research_context.split(_SITE_MARKER)[-1]
    return "" if "Not reachable or not provided" in block[:200] else block.lower()


def _ground_products(products: List[ProductItem], research_context: str) -> List[ProductItem]:
    """Drop products whose name is not found on the company's own site.

    Guards against the model adding offerings from general knowledge or third
    parties. Skipped when the site could not be read, and never empties the list.
    """
    site = _site_text(research_context)
    if len(site) < 500:
        return products
    kept: List[ProductItem] = []
    for p in products:
        words = [w for w in re.findall(r"[a-z0-9]+", p.title.lower()) if len(w) >= 3 and w not in _STOPWORDS]
        if not words or sum(1 for w in words if w in site) / len(words) >= 0.6:
            kept.append(p)
        else:
            print(f"[products_users] dropped ungrounded product {p.title!r}", flush=True)
    return kept or products


def _cap_products(products: List[ProductItem]) -> List[ProductItem]:
    if len(products) > PRODUCTS_MAX:
        print(f"[products_users] capping products {len(products)} -> {PRODUCTS_MAX}", flush=True)
    return products[:PRODUCTS_MAX]


def run_generate(payload: GenerateRequest) -> GenerateResult:
    """Scripted research → single structured-JSON drafting call → GenerateResult."""
    research_context = research.gather(payload.company_name, payload.website or "")
    parsed = _draft_products_users(payload.company_name, payload.website or "", research_context)

    raw_products = parsed.get("products", []) or []
    raw_users = parsed.get("users", []) or []

    products = [
        ProductItem(title=(p.get("title") or "").strip(), description=_clean_sentence(p.get("description") or ""))
        for p in raw_products
        if (p.get("title") or "").strip() and (p.get("description") or "").strip()
    ]
    users = [
        UserItem(title=(u.get("title") or "").strip(), description=_clean_sentence(u.get("description") or ""))
        for u in raw_users
        if (u.get("title") or "").strip() and (u.get("description") or "").strip()
    ]

    products = _consolidate_grouped_products(products, research_context)
    products = _drop_marketing_umbrella_bullet(products)
    products = _ground_products(products, research_context)
    products = _cap_products(products)

    display_markdown = _render_markdown(products, users)

    return GenerateResult(products=products, users=users, display_markdown=display_markdown)


# ─────────────────────────────────────────────────────────────────────────────
# Background job runner
# ─────────────────────────────────────────────────────────────────────────────

def run_generate_job(job_id: str, payload: GenerateRequest) -> None:
    """Executed in a background thread. Writes progress/result to job_store."""
    try:
        job_store.update_job(
            job_id,
            status="running",
            company_name=payload.company_name,
            progress="Researching company products and users…",
        )
        result = run_generate(payload)
        job_store.update_job(
            job_id,
            status="done",
            progress=f"Done — {len(result.products)} products, {len(result.users)} users drafted",
            result=result,
        )
    except Exception as exc:
        try:
            job_store.update_job(job_id, status="error", error=str(exc), progress=f"Failed: {exc}")
        except Exception:
            pass


def _resolve_company_name(item: BatchItem) -> str:
    name = (item.company_name or "").strip()
    if name:
        return name
    website = (item.website or "").strip()
    if not website:
        return f"Company {item.company_id}"
    host = urlparse(website if "://" in website else f"https://{website}").netloc or website
    host = host.lower().removeprefix("www.")
    label = host.split(".")[0] if host else ""
    return label.replace("-", " ").title() or f"Company {item.company_id}"


_EXISTS_MESSAGE = (
    "This company already has a product & users record. "
    "Choose keep to leave it unchanged, or replace to generate a fresh draft."
)


def _process_batch_item(item: BatchItem) -> BatchItemResult:
    company_name = _resolve_company_name(item)
    website = (item.website or "").strip()
    try:
        if not item.force_continue:
            try:
                existing = check_products_users(item.company_id)
            except Exception as exc:
                return BatchItemResult(
                    company_id=item.company_id,
                    company_name=company_name,
                    website=website,
                    status="error",
                    error=f"Xano check failed: {exc}",
                )
            if existing.get("exist"):
                return BatchItemResult(
                    company_id=item.company_id,
                    company_name=company_name,
                    website=website,
                    status="exists_confirm_required",
                    existing=existing,
                    message=_EXISTS_MESSAGE,
                )

        payload = GenerateRequest(
            company_id=item.company_id,
            company_name=company_name,
            website=website,
            force_continue=True,
        )
        result = run_generate(payload)
        return BatchItemResult(
            company_id=item.company_id,
            company_name=company_name,
            website=website,
            status="done",
            result=result,
        )
    except Exception as exc:
        return BatchItemResult(
            company_id=item.company_id,
            company_name=company_name,
            website=website,
            status="error",
            error=str(exc),
        )


def _finalize_batch_job(
    job_id: str,
    total: int,
    results: List[BatchItemResult],
) -> None:
    failed = sum(1 for r in results if r.status == "error")
    pending = sum(1 for r in results if r.status == "exists_confirm_required")
    succeeded = sum(1 for r in results if r.status == "done")

    if pending:
        status = "awaiting_decisions"
        progress = (
            f"Awaiting decisions — {pending} already have records, "
            f"{succeeded} drafted, {failed} failed"
        )
    else:
        status = "done"
        progress = f"Done — {succeeded}/{total} drafted, {failed} failed"

    job_store.update_batch_job(
        job_id,
        status=status,
        completed=total,
        failed=failed,
        pending_decisions=pending,
        progress=progress,
        results=results,
    )


def _batch_item_from_dict(raw: Dict[str, Any]) -> BatchItem:
    return BatchItem(
        company_id=raw["company_id"],
        website=raw.get("website") or "",
        company_name=raw.get("company_name"),
        force_continue=bool(raw.get("force_continue")),
    )


def _generate_batch_item_result(item: BatchItem) -> BatchItemResult:
    company_name = _resolve_company_name(item)
    website = (item.website or "").strip()
    try:
        payload = GenerateRequest(
            company_id=item.company_id,
            company_name=company_name,
            website=website,
            force_continue=True,
        )
        result = run_generate(payload)
        return BatchItemResult(
            company_id=item.company_id,
            company_name=company_name,
            website=website,
            status="done",
            result=result,
        )
    except Exception as exc:
        return BatchItemResult(
            company_id=item.company_id,
            company_name=company_name,
            website=website,
            status="error",
            error=str(exc),
        )


def run_batch_resolve_decisions(job_id: str, payload: BatchDecisionsRequest) -> None:
    """Apply keep/replace decisions for items that already had records."""
    try:
        row = job_store.get_batch_job(job_id)
        if not row:
            return

        parallelism = int(row.get("parallelism") or 3)
        items_by_id = {
            item["company_id"]: _batch_item_from_dict(item) for item in (row.get("items") or [])
        }
        results_by_id: Dict[int, BatchItemResult] = {}
        for raw in row.get("results") or []:
            result_data = raw.get("result")
            result = GenerateResult(**result_data) if result_data else None
            results_by_id[raw["company_id"]] = BatchItemResult(
                company_id=raw["company_id"],
                company_name=raw.get("company_name") or "",
                website=raw.get("website") or "",
                status=raw.get("status") or "error",
                result=result,
                existing=raw.get("existing"),
                message=raw.get("message"),
                error=raw.get("error"),
            )

        decision_map = {d.company_id: d.action for d in payload.decisions}
        pending_ids = [
            cid for cid, result in results_by_id.items() if result.status == "exists_confirm_required"
        ]

        job_store.update_batch_job(
            job_id,
            status="running",
            progress=f"Applying decisions for {len(pending_ids)} companies…",
        )

        to_replace: List[BatchItem] = []
        for company_id in pending_ids:
            action = decision_map[company_id]
            current = results_by_id[company_id]
            if action == "keep":
                results_by_id[company_id] = BatchItemResult(
                    company_id=current.company_id,
                    company_name=current.company_name,
                    website=current.website,
                    status="kept_existing",
                    existing=current.existing,
                    message="Existing record left unchanged.",
                )
            else:
                item = items_by_id.get(company_id)
                if item:
                    to_replace.append(item)

        if to_replace:
            with ThreadPoolExecutor(max_workers=parallelism) as executor:
                futures = {
                    executor.submit(_generate_batch_item_result, item): item.company_id
                    for item in to_replace
                }
                for future in as_completed(futures):
                    company_id = futures[future]
                    results_by_id[company_id] = future.result()

        ordered_results = [
            results_by_id[item["company_id"]]
            for item in (row.get("items") or [])
            if item["company_id"] in results_by_id
        ]
        _finalize_batch_job(job_id, row.get("total") or len(ordered_results), ordered_results)
    except Exception as exc:
        try:
            job_store.update_batch_job(
                job_id,
                status="error",
                error=str(exc),
                progress=f"Decision handling failed: {exc}",
            )
        except Exception:
            pass


def run_batch_generate_job(job_id: str, payload: BatchGenerateRequest) -> None:
    """Process a batch of companies with bounded parallelism."""
    items = payload.items
    total = len(items)
    parallelism = payload.parallelism
    results: List[Optional[BatchItemResult]] = [None] * total

    try:
        job_store.update_batch_job(
            job_id,
            status="running",
            progress=f"Processing 0/{total} (parallelism={parallelism})…",
        )

        completed = 0
        failed = 0

        with ThreadPoolExecutor(max_workers=parallelism) as executor:
            futures = {
                executor.submit(_process_batch_item, item): idx for idx, item in enumerate(items)
            }
            for future in as_completed(futures):
                idx = futures[future]
                item_result = future.result()
                results[idx] = item_result
                completed += 1
                if item_result.status == "error":
                    failed += 1

                ordered = [r for r in results if r is not None]
                job_store.update_batch_job(
                    job_id,
                    completed=completed,
                    failed=failed,
                    progress=f"Processed {completed}/{total}…",
                    results=ordered,
                )

        final_results = [r for r in results if r is not None]
        _finalize_batch_job(job_id, total, final_results)
    except Exception as exc:
        try:
            job_store.update_batch_job(
                job_id,
                status="error",
                error=str(exc),
                progress=f"Batch failed: {exc}",
            )
        except Exception:
            pass
