from __future__ import annotations

import threading
import uuid
from typing import Union

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from api.competitors import xano

from . import job_store, service
from .schemas import GenerateRequest, JobResult, JobStatus, RefineRequest
from . import refine

router = APIRouter()


@router.get("/")
async def info() -> dict:
    return {
        "name": "Financial Metrics Generator",
        "description": "Estimates financial metrics for a company. Read-only: nothing is written to Xano.",
        "flow": {
            "step_1": "POST /api/financial-metrics/generate — {company_id, financial_year?, overrides?, context?} → job_id (POST /refine {company_id, result, message, history} for post-run chat)",
            "step_2": "GET /api/financial-metrics/jobs/{job_id} — poll until status is completed | blocked | failed",
            "step_3": "GET /api/financial-metrics/jobs/{job_id}/result — the generated JSON",
        },
    }


@router.get("/companies/search", response_model=None)
async def search_companies(q: str = "") -> Union[list, JSONResponse]:
    """Typeahead for the CMS tab: company name → [{id, name, country, url}]."""
    q = (q or "").strip()
    if len(q) < 2:
        return []
    try:
        rows = xano.search_companies(q, per_page=8)
    except Exception as exc:
        return JSONResponse({"error": f"Company search failed: {exc}"}, status_code=502)
    return [{"id": r.get("id"), "name": r.get("name"), "country": r.get("country") or r.get("hq_country"),
             "url": r.get("url") or r.get("website")} for r in rows if r.get("id") and r.get("name")]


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
        args=(job_id, payload.company_id, year, payload.financial_year is not None, overrides, payload.context or ""),
        daemon=True,
    ).start()
    return JobStatus(job_id=job_id, status="queued", company_id=payload.company_id,
                     financial_year=year, progress="Queued — starting shortly…")


@router.post("/refine", response_model=JobStatus, status_code=202)
async def refine_metrics(payload: RefineRequest) -> Union[JobStatus, JSONResponse]:
    """Post-run chat: change only the affected metrics of a proposed result and say what changed and why."""
    year = payload.result.get("financial_year") or service.current_year()
    job_id = str(uuid.uuid4())
    try:
        job_store.create_job(job_id, payload.company_id, year)
    except Exception as exc:
        return JSONResponse({"error": f"Job store unavailable: {exc}"}, status_code=502)
    threading.Thread(target=refine.run_refine_job, args=(job_id, payload.result, payload.message, payload.history), daemon=True).start()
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
