from __future__ import annotations

import threading
import uuid
from typing import Union

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from . import job_store, service
from .job_store import JobStoreConfigError
from .schemas import (
    BatchDecisionsRequest,
    BatchGenerateRequest,
    BatchItemResult,
    BatchJobStatus,
    ConfirmRequest,
    ConfirmResponse,
    ExistsConfirmResponse,
    GenerateRequest,
    GenerateResult,
    JobStatus,
    ProductItem,
    UserItem,
)

router = APIRouter()


def _row_to_job_status(row: dict) -> JobStatus:
    result_data = row.get("result")
    result = None
    if result_data and isinstance(result_data, dict):
        try:
            result = GenerateResult(**result_data)
        except Exception:
            pass
    return JobStatus(
        job_id=row["job_id"],
        status=row["status"],
        company_id=row["company_id"],
        company_name=row.get("company_name"),
        progress=row.get("progress"),
        result=result,
        error=row.get("error"),
    )


def _row_to_batch_job_status(row: dict) -> BatchJobStatus:
    raw_results = row.get("results") or []
    results: list[BatchItemResult] = []
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        result_data = item.get("result")
        result = None
        if result_data and isinstance(result_data, dict):
            try:
                result = GenerateResult(**result_data)
            except Exception:
                pass
        try:
            results.append(
                BatchItemResult(
                    company_id=item["company_id"],
                    company_name=item.get("company_name") or "",
                    website=item.get("website") or "",
                    status=item.get("status") or "error",
                    result=result,
                    existing=item.get("existing"),
                    message=item.get("message"),
                    error=item.get("error"),
                )
            )
        except Exception:
            pass
    return BatchJobStatus(
        job_id=row["job_id"],
        status=row["status"],
        total=row.get("total") or len(results),
        completed=row.get("completed") or 0,
        failed=row.get("failed") or 0,
        pending_decisions=row.get("pending_decisions") or 0,
        progress=row.get("progress"),
        results=results,
        error=row.get("error"),
    )


@router.get("/")
async def products_users_info() -> dict:
    return {
        "name": "Products & Users Writer",
        "description": "Drafts 'Core Products & Services' and 'Users & Use Cases' sections for a company.",
        "flow": {
            "step_1": "POST /api/products-users/generate — {company_id, company_name, website} → job_id",
            "step_2": "GET /api/products-users/generate/{job_id} — poll until status=done",
            "step_3": "POST /api/products-users/confirm — {job_id, confirm} → writes to Xano only if confirm=true",
        },
        "batch": {
            "step_1": "POST /api/products-users/batch — {items: [{company_id, website, company_name?}], parallelism?} → job_id",
            "step_2": "GET /api/products-users/batch/{job_id} — poll until status=done or awaiting_decisions",
            "step_3": "POST /api/products-users/batch/{job_id}/decisions — {decisions: [{company_id, action: keep|replace}]} when awaiting_decisions",
        },
    }


@router.post("/generate", response_model=None, status_code=202)
async def products_users_generate(
    payload: GenerateRequest,
) -> Union[JobStatus, ExistsConfirmResponse, JSONResponse]:
    """
    Checks Xano for an existing product/users record for this company_id.

    - If a record already exists and force_continue is not set, returns
      ExistsConfirmResponse so the caller can present a CONTINUE/CANCEL choice
      without starting any work.
    - Otherwise starts the research + drafting pipeline in the background and
      returns a queued JobStatus with a job_id to poll.
    """
    if not payload.company_name.strip():
        return JSONResponse({"error": "Missing 'company_name' field"}, status_code=400)

    if not payload.force_continue:
        try:
            existing = service.check_products_users(payload.company_id)
        except Exception as exc:
            return JSONResponse({"error": f"Xano check failed: {exc}"}, status_code=502)

        if existing.get("exist"):
            return ExistsConfirmResponse(company_id=payload.company_id, existing=existing)

    job_id = str(uuid.uuid4())
    try:
        job_store.create_job(job_id, payload.company_id, payload.company_name)
    except JobStoreConfigError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)

    thread = threading.Thread(
        target=service.run_generate_job, args=(job_id, payload), daemon=True
    )
    thread.start()

    return JobStatus(
        job_id=job_id,
        status="queued",
        company_id=payload.company_id,
        company_name=payload.company_name,
        progress="Queued — starting shortly…",
    )


@router.get("/generate/{job_id}", response_model=JobStatus)
async def products_users_poll(job_id: str) -> Union[JobStatus, JSONResponse]:
    try:
        row = job_store.get_job(job_id)
    except JobStoreConfigError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    if not row:
        return JSONResponse({"error": f"Job {job_id!r} not found"}, status_code=404)
    return _row_to_job_status(row)


@router.post("/batch", response_model=BatchJobStatus, status_code=202)
async def products_users_batch(
    payload: BatchGenerateRequest,
) -> Union[BatchJobStatus, JSONResponse]:
    """
    Submit a batch of companies for products/users research.

    Each item needs company_id and website; company_name is optional (derived
    from the website hostname when omitted). Items run with bounded parallelism
    (default 3, max 10). Poll GET /batch/{job_id} until status=done — the
    aggregated JSON output is in the `results` field.
    """
    for idx, item in enumerate(payload.items):
        if not (item.website or "").strip():
            return JSONResponse(
                {"error": f"items[{idx}] is missing 'website'"},
                status_code=400,
            )

    job_id = str(uuid.uuid4())
    try:
        job_store.create_batch_job(
            job_id,
            total=len(payload.items),
            items=[item.dict() for item in payload.items],
            parallelism=payload.parallelism,
        )
    except JobStoreConfigError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)

    thread = threading.Thread(
        target=service.run_batch_generate_job, args=(job_id, payload), daemon=True
    )
    thread.start()

    return BatchJobStatus(
        job_id=job_id,
        status="queued",
        total=len(payload.items),
        completed=0,
        failed=0,
        pending_decisions=0,
        progress="Queued — starting shortly…",
    )


@router.post("/batch/{job_id}/decisions", response_model=BatchJobStatus, status_code=202)
async def products_users_batch_decisions(
    job_id: str,
    payload: BatchDecisionsRequest,
) -> Union[BatchJobStatus, JSONResponse]:
    """
    Resolve companies that already had products/users records.

    action=keep    → leave the existing Xano record unchanged
    action=replace → run fresh research and return a new draft in results
    """
    try:
        row = job_store.get_batch_job(job_id)
    except JobStoreConfigError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    if not row:
        return JSONResponse({"error": f"Batch job {job_id!r} not found"}, status_code=404)

    if row.get("status") != "awaiting_decisions":
        return JSONResponse(
            {
                "error": (
                    f"Batch job {job_id!r} is not awaiting decisions "
                    f"(status={row.get('status')})"
                )
            },
            status_code=409,
        )

    pending_ids = {
        item["company_id"]
        for item in (row.get("results") or [])
        if item.get("status") == "exists_confirm_required"
    }
    submitted_ids = {decision.company_id for decision in payload.decisions}

    if not pending_ids:
        return JSONResponse({"error": "No companies are awaiting a decision."}, status_code=409)

    missing = sorted(pending_ids - submitted_ids)
    if missing:
        return JSONResponse(
            {"error": f"Missing decisions for company_id(s): {missing}"},
            status_code=400,
        )

    extra = sorted(submitted_ids - pending_ids)
    if extra:
        return JSONResponse(
            {"error": f"Unexpected company_id(s) not awaiting decision: {extra}"},
            status_code=400,
        )

    thread = threading.Thread(
        target=service.run_batch_resolve_decisions,
        args=(job_id, payload),
        daemon=True,
    )
    thread.start()

    return _row_to_batch_job_status(
        {
            **row,
            "status": "running",
            "progress": f"Applying decisions for {len(pending_ids)} companies…",
        }
    )


@router.get("/batch/{job_id}", response_model=BatchJobStatus)
async def products_users_batch_poll(job_id: str) -> Union[BatchJobStatus, JSONResponse]:
    try:
        row = job_store.get_batch_job(job_id)
    except JobStoreConfigError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    if not row:
        return JSONResponse({"error": f"Batch job {job_id!r} not found"}, status_code=404)
    return _row_to_batch_job_status(row)


@router.post("/confirm", response_model=ConfirmResponse)
async def products_users_confirm(
    payload: ConfirmRequest,
) -> Union[ConfirmResponse, JSONResponse]:
    """
    Writes the drafted products/users to Xano — only ever called after
    explicit client confirmation. confirm=false discards the draft without
    any database call.
    """
    try:
        row = job_store.get_job(payload.job_id)
    except JobStoreConfigError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    if not row:
        return JSONResponse({"error": f"Job {payload.job_id!r} not found"}, status_code=404)

    if not payload.confirm:
        job_store.update_job(payload.job_id, status="discarded")
        return ConfirmResponse(status="discarded", xano_response=None)

    if row.get("status") != "done" or not row.get("result"):
        return JSONResponse(
            {"error": f"Job {payload.job_id!r} is not done yet (status={row.get('status')})"},
            status_code=409,
        )

    result_data = row["result"]
    products = [ProductItem(**p) for p in result_data.get("products", [])]
    users = [UserItem(**u) for u in result_data.get("users", [])]

    try:
        xano_response = service.write_products_users(
            company_id=row["company_id"],
            products=products,
            users=users,
            force_overwrite=payload.force_overwrite,
            user_query=payload.user_query,
            session_id=payload.session_id,
        )
    except Exception as exc:
        return JSONResponse({"error": f"Xano write failed: {exc}"}, status_code=502)

    job_store.update_job(payload.job_id, status="written")
    return ConfirmResponse(status="written", xano_response=xano_response)
