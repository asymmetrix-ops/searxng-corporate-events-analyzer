from __future__ import annotations

import threading
import uuid
from typing import Any, Dict

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from . import service, xano
from .schemas import ClassifyRequest, RunRequest

router = APIRouter()

# In-memory job state (single instance). Jobs are lost on restart; drafts already
# saved to Xano are not.
_jobs: Dict[str, Dict[str, Any]] = {}
_jobs_lock = threading.Lock()


@router.post(
    "/classify",
    summary="Classify one company into a data-type category",
    description=(
        "Takes one candidate (same shape as Xano /data_type/candidates items) and returns "
        "the category, AI defensibility ranking and 'How we classified this' summary. "
        "Saves a draft to profile_card_drafts only when save_draft=true."
    ),
)
async def classify(body: ClassifyRequest) -> JSONResponse:
    item = body.dict(exclude={"save_draft"})
    result = service.classify_item(item)
    if body.save_draft and result["status"] == "classified":
        try:
            result["saved"] = xano.save_draft(body.id, result["payload"])
        except Exception as exc:
            result["saved"] = "failed"
            result["reason"] = f"save: {exc}"
    return JSONResponse(result)


@router.post(
    "/run",
    status_code=202,
    summary="Fetch candidates from Xano, classify them, save drafts",
    description="Starts a background run and returns a job_id. Poll GET /run/{job_id}.",
)
async def run(body: RunRequest) -> JSONResponse:
    job_id = uuid.uuid4().hex
    with _jobs_lock:
        _jobs[job_id] = {
            "job_id": job_id,
            "status": "running",
            "dry_run": body.dry_run,
            "done": 0,
            "counts": {},
            "results": [],
            "error": None,
        }

    def progress(res: Dict[str, Any]) -> None:
        key = res.get("saved") if res.get("saved") in ("saved", "duplicate", "failed") else res["status"]
        with _jobs_lock:
            job = _jobs[job_id]
            job["done"] += 1
            job["counts"][key] = job["counts"].get(key, 0) + 1

    def work() -> None:
        try:
            results = service.run_batch(
                limit=body.limit,
                dry_run=body.dry_run,
                post_manual_review=body.post_manual_review,
                workers=body.workers,
                on_progress=progress,
            )
            with _jobs_lock:
                _jobs[job_id].update(status="done", results=results)
        except Exception as exc:
            with _jobs_lock:
                _jobs[job_id].update(status="error", error=str(exc))

    threading.Thread(target=work, daemon=True).start()
    return JSONResponse({"job_id": job_id, "status": "running"}, status_code=202)


@router.get("/run/{job_id}", summary="Poll a run")
async def run_status(job_id: str) -> JSONResponse:
    with _jobs_lock:
        job = _jobs.get(job_id)
        snapshot = dict(job) if job else None
    if snapshot is None:
        return JSONResponse({"error": "job not found"}, status_code=404)
    return JSONResponse(snapshot)
