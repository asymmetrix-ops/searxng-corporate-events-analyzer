from __future__ import annotations

import threading
import uuid
from typing import Union

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from . import job_store, service, xano
from .job_store import JobStoreConfigError
from .schemas import (
    BatchGenerateRequest,
    BatchGenerateResponse,
    BatchItemStatus,
    BatchStatus,
    ConfirmRequest,
    ConfirmResponse,
    DisambiguationCandidate,
    DisambiguationResponse,
    ExistsConfirmResponse,
    GenerateRequest,
    GenerateResult,
    JobStatus,
)

_MAX_BATCH_ITEMS = 50
_MAX_BATCH_CONCURRENCY = 10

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
        company_id=row.get("company_id"),
        company_name=row.get("company_name"),
        progress=row.get("progress"),
        result=result,
        error=row.get("error"),
    )


@router.get("/")
async def competitors_info() -> dict:
    return {
        "name": "Peers & Competitors Generator",
        "description": "Drafts the Peers & Competitors list for a company.",
        "flow": {
            "step_1": "POST /api/competitors/generate — {company_id | company_name} → job_id (or a disambiguation/exists prompt)",
            "step_2": "GET /api/competitors/generate/{job_id} — poll until status=done",
            "step_3": "POST /api/competitors/confirm — {job_id, confirm} → writes to Xano only if confirm=true",
        },
        "batch_flow": {
            "step_1": f"POST /api/competitors/batch/generate — {{items: [{{company_id | company_name}}, ...], max_concurrency}} (up to {_MAX_BATCH_ITEMS} items) → batch_id + per-item job_id/status",
            "step_2": "GET /api/competitors/batch/{batch_id} — poll all items' statuses + counts at once",
            "step_3": "POST /api/competitors/confirm — same as single-item flow, once per job_id you want to write",
        },
    }


@router.post("/generate", response_model=None, status_code=202)
async def competitors_generate(
    payload: GenerateRequest,
) -> Union[JobStatus, DisambiguationResponse, ExistsConfirmResponse, JSONResponse]:
    mode = service.normalize_mode(payload.mode)
    if mode is None:
        return JSONResponse({"error": f"Unknown mode {payload.mode!r}; expected 'peers' or 'targets'."}, status_code=400)

    try:
        company_id = service.resolve_target(payload)
    except service.DisambiguationNeeded as exc:
        return DisambiguationResponse(
            query=payload.company_name or "",
            candidates=[
                DisambiguationCandidate(id=c["id"], name=c["name"], linkedin_employees=c.get("linkedin_employees"))
                for c in exc.candidates
            ],
        )
    except service.TargetNotFound as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)

    if not payload.force_continue:
        try:
            probe = xano.search_competitors(company_id, per_page=1, offset=1)
        except Exception as exc:
            return JSONResponse({"error": f"Xano search_competitors check failed: {exc}"}, status_code=502)
        existing = (probe.get("target_company") or {}).get("existing_competitors") or []
        if existing:
            return ExistsConfirmResponse(company_id=company_id, existing={"existing_competitor_ids": existing})

    job_id = str(uuid.uuid4())
    try:
        job_store.create_job(job_id, company_id, payload.company_name)
    except JobStoreConfigError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)

    thread = threading.Thread(target=service.run_generate_job, args=(job_id, company_id, mode), daemon=True)
    thread.start()

    return JobStatus(job_id=job_id, status="queued", company_id=company_id, company_name=payload.company_name, progress="Queued — starting shortly…")


@router.get("/generate/{job_id}", response_model=JobStatus)
async def competitors_poll(job_id: str) -> Union[JobStatus, JSONResponse]:
    try:
        row = job_store.get_job(job_id)
    except JobStoreConfigError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    if not row:
        return JSONResponse({"error": f"Job {job_id!r} not found"}, status_code=404)
    return _row_to_job_status(row)


@router.post("/confirm", response_model=ConfirmResponse)
async def competitors_confirm(payload: ConfirmRequest) -> Union[ConfirmResponse, JSONResponse]:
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
    if result_data.get("mode") == service.MODE_TARGETS:
        # write_competitors replaces ALL relation rows for the company, so writing
        # acquisition_targets alone here would wipe peers and potential_acquirers.
        # Acquisition Targets are written by the CMS, which sends the full merged list.
        return JSONResponse(
            {"error": "Acquisition Targets results are written by the CMS (it merges with the stored peers and potential acquirers); use confirm=false to discard."},
            status_code=400,
        )
    peer_ids = payload.peers
    if peer_ids is None:
        peer_ids = [p["company_id"] for p in result_data.get("peers_and_competitors", []) if p.get("in_db")]

    try:
        xano_response = service.write_competitors(
            company_id=row["company_id"],
            peers=peer_ids,
            force_overwrite=payload.force_overwrite,
        )
    except Exception as exc:
        return JSONResponse({"error": f"Xano write failed: {exc}"}, status_code=502)

    if xano_response.get("blocked"):
        job_store.update_job(payload.job_id, status="write_blocked")
        return ConfirmResponse(status="blocked", xano_response=xano_response)

    job_store.update_job(payload.job_id, status="written")
    return ConfirmResponse(status="written", xano_response=xano_response)


@router.post("/batch/generate", response_model=BatchGenerateResponse, status_code=202)
async def competitors_generate_batch(payload: BatchGenerateRequest) -> Union[BatchGenerateResponse, JSONResponse]:
    """
    Fan out /generate across many companies at once.

    Each item resolves independently — a bad name, an ambiguous match, or an
    "already has competitors" pause for one item never blocks the rest of the
    batch; that item just comes back with its own status instead of a job_id.
    force_continue defaults to true here (unlike the single-item endpoint)
    since a batch run is meant to proceed unattended; set it false to get
    exists_confirm_required items back for manual review instead.
    """
    mode = service.normalize_mode(payload.mode)
    if mode is None:
        return JSONResponse({"error": f"Unknown mode {payload.mode!r}; expected 'peers' or 'targets'."}, status_code=400)
    if not payload.items:
        return JSONResponse({"error": "items must be a non-empty list"}, status_code=400)
    if len(payload.items) > _MAX_BATCH_ITEMS:
        return JSONResponse({"error": f"batch limited to {_MAX_BATCH_ITEMS} items per request"}, status_code=400)

    semaphore = threading.Semaphore(max(1, min(payload.max_concurrency, _MAX_BATCH_CONCURRENCY)))
    results: list[BatchItemStatus] = []

    for item in payload.items:
        gen_req = GenerateRequest(
            company_id=item.company_id,
            company_name=item.company_name,
            force_continue=payload.force_continue,
            mode=mode,
        )
        try:
            company_id = service.resolve_target(gen_req)
        except service.DisambiguationNeeded as exc:
            results.append(
                BatchItemStatus(
                    input=item,
                    status="disambiguation_required",
                    candidates=[
                        DisambiguationCandidate(id=c["id"], name=c["name"], linkedin_employees=c.get("linkedin_employees"))
                        for c in exc.candidates
                    ],
                )
            )
            continue
        except service.TargetNotFound as exc:
            results.append(BatchItemStatus(input=item, status="not_found", error=str(exc)))
            continue

        if not payload.force_continue:
            try:
                probe = xano.search_competitors(company_id, per_page=1, offset=1)
            except Exception as exc:
                results.append(BatchItemStatus(input=item, status="error", company_id=company_id, error=f"Xano search_competitors check failed: {exc}"))
                continue
            existing = (probe.get("target_company") or {}).get("existing_competitors") or []
            if existing:
                results.append(BatchItemStatus(input=item, status="exists_confirm_required", company_id=company_id))
                continue

        job_id = str(uuid.uuid4())
        try:
            job_store.create_job(job_id, company_id, item.company_name)
        except JobStoreConfigError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

        thread = threading.Thread(
            target=service.run_generate_job_limited, args=(job_id, company_id, semaphore, mode), daemon=True
        )
        thread.start()
        results.append(BatchItemStatus(input=item, status="queued", job_id=job_id, company_id=company_id))

    batch_id = str(uuid.uuid4())
    try:
        job_store.create_batch(batch_id, [r.dict() for r in results])
    except JobStoreConfigError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)

    return BatchGenerateResponse(batch_id=batch_id, items=results)


@router.get("/batch/{batch_id}", response_model=None)
async def competitors_batch_poll(batch_id: str) -> Union[BatchStatus, JSONResponse]:
    try:
        batch = job_store.get_batch(batch_id)
    except JobStoreConfigError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    if not batch:
        return JSONResponse({"error": f"Batch {batch_id!r} not found"}, status_code=404)

    items_out = []
    counts: dict[str, int] = {}
    for item in batch.get("items", []):
        job_id = item.get("job_id")
        if job_id:
            try:
                row = job_store.get_job(job_id)
            except JobStoreConfigError as exc:
                return JSONResponse({"error": str(exc)}, status_code=502)
            if row:
                item = {**item, **_row_to_job_status(row).dict()}
        status = item.get("status", "unknown")
        counts[status] = counts.get(status, 0) + 1
        items_out.append(item)

    return BatchStatus(batch_id=batch_id, items=items_out, counts=counts)
