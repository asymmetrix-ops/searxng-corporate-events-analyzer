import threading
import uuid
from typing import Generator, Union

from fastapi import APIRouter, BackgroundTasks
from fastapi.responses import JSONResponse, StreamingResponse

from . import job_store
from .schemas import (
    FullAnalysisRequest,
    FullAnalysisResponse,
    IAWriterRequest,
    IAWriterResponse,
    JobStatus,
    QueryGenerationRequest,
    QueryGenerationResponse,
    RegenerateRequest,
    RegenerateResponse,
    ResearchFetchRequest,
    ResearchFetchResponse,
    RunResearchRequest,
    RunResearchResponse,
    VALID_SECTIONS,
)
from .service import (
    run_fetch_research,
    run_full_analysis,
    run_generate_queries,
    run_ia_writer,
    run_regenerate_section,
    run_regenerate_section_stream,
    run_research_pipeline,
)

router = APIRouter()


def _row_to_job_status(row: dict) -> JobStatus:
    """Convert a Supabase row dict to a JobStatus Pydantic model."""
    result_data = row.get("result")
    result = None
    if result_data and isinstance(result_data, dict):
        try:
            result = FullAnalysisResponse(**result_data)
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


# Significant milestones worth persisting — skip noisy per-section lines
_PERSIST_PREFIXES = ("Step ", "Done —", "Failed", "Exa research", "Context fetched")


def _run_analysis_job(job_id: str, payload: FullAnalysisRequest) -> None:
    """Executed in a background thread. Writes progress to Supabase."""
    try:
        job_store.update_job(job_id, status="running", progress="Step 1/4 — Fetching Xano context…")

        def _on_progress(msg: str) -> None:
            # Only persist milestone messages to keep DB writes low
            if any(msg.startswith(p) for p in _PERSIST_PREFIXES):
                try:
                    job_store.update_job(job_id, progress=msg)
                except Exception:
                    pass

        result = run_full_analysis(payload, _progress_cb=_on_progress)

        job_store.update_job(
            job_id,
            status="done",
            company_name=result.company_name,
            progress=f"Done — {result.sections_written}/12 sections written",
            result=result,
        )
    except Exception as exc:
        try:
            job_store.update_job(job_id, status="error", error=str(exc), progress=f"Failed: {exc}")
        except Exception:
            pass


@router.get("/")
async def ia_writer_info() -> dict:
    return {
        "name": "iA Writer",
        "description": "Company profile writer and full I&A analysis pipeline.",
        "full_pipeline": "POST /api/ia-writer/run-analysis — company_id → complete 12-section report",
        "pipeline_steps": {
            "combined": "POST /api/ia-writer/run-research      — company_id → queries + Exa (Steps 1+2)",
            "step_1":   "POST /api/ia-writer/generate-queries  — Xano context → Claude → search queries",
            "step_2":   "POST /api/ia-writer/fetch-research    — queries → Exa → structured results",
        },
        "other": {
            "write": "POST /api/ia-writer/write",
        },
    }


@router.post("/write", response_model=IAWriterResponse)
async def ia_writer_write(
    payload: IAWriterRequest,
) -> Union[IAWriterResponse, JSONResponse]:
    query = (payload.query or "").strip()
    if not query:
        return JSONResponse({"error": "Missing 'query' field"}, status_code=400)
    return run_ia_writer(payload)


@router.post("/generate-queries", response_model=QueryGenerationResponse)
async def ia_writer_generate_queries(
    payload: QueryGenerationRequest,
) -> Union[QueryGenerationResponse, JSONResponse]:
    """
    Step 1 — Xano context → Claude → Exa search queries (10 analysis sections).
    """
    if not payload.company_id:
        return JSONResponse({"error": "Missing 'company_id' field"}, status_code=400)
    return run_generate_queries(payload)


@router.post("/fetch-research", response_model=ResearchFetchResponse)
async def ia_writer_fetch_research(
    payload: ResearchFetchRequest,
) -> Union[ResearchFetchResponse, JSONResponse]:
    """
    Step 2 — queries → Exa (with per-section outputSchema) → structured results.

    Accepts the `sections` dict directly from the Step 1 response.
    """
    if not payload.sections:
        return JSONResponse({"error": "Missing 'sections' field"}, status_code=400)
    return run_fetch_research(payload)


@router.post("/run-research", response_model=RunResearchResponse)
async def ia_writer_run_research(
    payload: RunResearchRequest,
) -> Union[RunResearchResponse, JSONResponse]:
    """
    Steps 1+2 combined — Xano context → Claude queries → Exa research.

    Returns all queries and raw Exa results per section, ready to feed into
    `/run-analysis` or used standalone for quality inspection.
    """
    if not payload.company_id:
        return JSONResponse({"error": "Missing 'company_id' field"}, status_code=400)
    return run_research_pipeline(payload)


@router.post("/run-analysis", response_model=JobStatus, status_code=202)
async def ia_writer_run_analysis(
    payload: FullAnalysisRequest,
    background_tasks: BackgroundTasks,
) -> Union[JobStatus, JSONResponse]:
    """
    Starts the complete 4-step I&A pipeline in the background and returns immediately.

      1. Fetch company context from Xano
      2. Generate search queries (Claude) — 6 sections × 2 queries
      3. Fetch Exa research — 6 sections (type: auto)
      4. Write all 12 sections (Claude) — 6 with Exa, 6 from DB context only

    Returns a job_id. Poll GET /run-analysis/{job_id} for status and result.
    Typical completion time: 5–10 minutes.
    """
    if not payload.company_id:
        return JSONResponse({"error": "Missing 'company_id' field"}, status_code=400)

    job_id = str(uuid.uuid4())
    job_store.create_job(job_id, payload.company_id)

    thread = threading.Thread(target=_run_analysis_job, args=(job_id, payload), daemon=True)
    thread.start()

    return JobStatus(
        job_id=job_id,
        status="queued",
        company_id=payload.company_id,
        progress="Queued — starting shortly…",
    )


@router.get("/run-analysis/{job_id}", response_model=JobStatus)
async def ia_writer_poll_analysis(job_id: str) -> Union[JobStatus, JSONResponse]:
    """
    Poll for the status of a background analysis job.

    status values:
      queued   — not yet started
      running  — pipeline in progress (check `progress` for current step)
      done     — complete (full result in `result` field)
      error    — failed (`error` field contains the message)
    """
    row = job_store.get_job(job_id)
    if not row:
        return JSONResponse({"error": f"Job {job_id!r} not found"}, status_code=404)
    return _row_to_job_status(row)


@router.post("/regenerate-section/stream", response_model=None)
async def ia_writer_regenerate_section_stream(
    payload: RegenerateRequest,
):
    """
    Streaming version of regenerate-section — returns Server-Sent Events.

    Event types:
      {"type": "meta",     "company_name": "...", "section": "..."}
      {"type": "progress", "text": "Fetching web research…"}
      {"type": "token",    "text": "..."}        ← one per Claude token
      {"type": "done",     "section": "...", "company_name": "...", "company_id": 123}

    FE usage:
      const es = new EventSource(...)  // or fetch with ReadableStream
      // accumulate token.text values to build the full section text
    """
    if payload.section not in VALID_SECTIONS:
        return JSONResponse(
            {"error": f"Invalid section {payload.section!r}. Must be one of: {sorted(VALID_SECTIONS)}"},
            status_code=400,
        )
    if payload.section in ("summary", "conclusion") and not payload.compiled_sections:
        return JSONResponse(
            {"error": f"Regenerating '{payload.section}' requires compiled_sections."},
            status_code=400,
        )
    return StreamingResponse(
        run_regenerate_section_stream(payload),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/regenerate-section", response_model=RegenerateResponse)
async def ia_writer_regenerate_section(
    payload: RegenerateRequest,
) -> Union[RegenerateResponse, JSONResponse]:
    """
    Regenerate a single section with fresh context + optional analyst feedback.

    Synchronous — returns the rewritten section directly (~15-30s).
    Supports all 12 sections. For Exa-backed sections (overview, product,
    competitive_landscape, potential_acquirors, valuation, transaction_activity)
    fresh Exa queries are run automatically.

    feedback: what was wrong or missing in the previous draft — Claude addresses
              each point explicitly in the new version.
    insider_data: any new non-public intelligence to inject as ground truth.
    compiled_sections: required only when regenerating summary or conclusion —
                       pass the sections dict from the previous run-analysis result.
    """
    if payload.section not in VALID_SECTIONS:
        return JSONResponse(
            {"error": f"Invalid section {payload.section!r}. Must be one of: {sorted(VALID_SECTIONS)}"},
            status_code=400,
        )
    if payload.section in ("summary", "conclusion") and not payload.compiled_sections:
        return JSONResponse(
            {"error": f"Regenerating '{payload.section}' requires compiled_sections from a previous analysis run."},
            status_code=400,
        )
    return run_regenerate_section(payload)
