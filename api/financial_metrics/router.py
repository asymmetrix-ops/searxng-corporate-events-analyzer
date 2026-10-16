from __future__ import annotations

import threading
import uuid
from typing import Union

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from . import job_store, service
from .schemas import GenerateRequest, JobResult, JobStatus

router = APIRouter()


@router.get("/")
async def info() -> dict:
    return {
        "name": "Financial Metrics Generator",
        "description": "Estimates financial metrics for a company. Read-only: nothing is written to Xano.",
        "flow": {
            "step_1": "POST /api/financial-metrics/generate — {company_id, financial_year?, overrides?} → job_id",
            "step_2": "GET /api/financial-metrics/jobs/{job_id} — poll until status is completed | blocked | failed",
            "step_3": "GET /api/financial-metrics/jobs/{job_id}/result — the generated JSON",
        },
    }


@router.post("/generate", response_model=JobStatus, status_code=202)
async def generate(payload: GenerateRequest) -> Union[JobStatus, JSONResponse]:
    year = payload.financial_year or service.current_year()
    job_id = str(uuid.uuid4())
    try:
        job_store.create_job(job_id, payload.company_id, year)
    except Exception as exc:
        return JSONResponse({"error": f"Job store unavailable: {exc}"}, status_code=502)
    overrides = payload.overrides.dict(exclude_none=True) if payload.overrides else {}
    threading.Thread(
        target=service.run_job,
        args=(job_id, payload.company_id, year, payload.financial_year is not None, overrides),
        daemon=True,
    ).start()
    return JobStatus(job_id=job_id, status="queued", company_id=payload.company_id,
                     financial_year=year, progress="Queued — starting shortly…")


@router.get("/jobs/{job_id}", response_model=JobStatus)
async def poll(job_id: str) -> Union[JobStatus, JSONResponse]:
    row = job_store.get_job(job_id)
    if not row:
        return JSONResponse({"error": f"Job {job_id!r} not found"}, status_code=404)
    return JobStatus(**{k: row.get(k) for k in ("job_id", "status", "company_id", "financial_year", "progress", "error")})


@router.get("/jobs/{job_id}/result", response_model=JobResult)
async def result(job_id: str) -> Union[JobResult, JSONResponse]:
    row = job_store.get_job(job_id)
    if not row:
        return JSONResponse({"error": f"Job {job_id!r} not found"}, status_code=404)
    if row["status"] in ("queued", "running"):
        return JSONResponse({"error": f"Job not finished (status={row['status']})", "progress": row.get("progress")}, status_code=409)
    return JobResult(job_id=job_id, status=row["status"], result=row.get("result"), error=row.get("error"))
