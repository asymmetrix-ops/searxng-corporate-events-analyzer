from __future__ import annotations

from fastapi import APIRouter

from . import full_enrich, service, xano
from .schemas import CheckRequest, FullEnrichRequest

router = APIRouter()


@router.post("/ce_check")
def ce_check(payload: CheckRequest) -> dict:
    """
    Corporate Events Checker for one company. Read-only: nothing is written to Xano, the caller
    (Python job) posts the returned findings to /corporate_events_checker/results.

    Synchronous on purpose (a run takes minutes; FastAPI runs plain `def` handlers in a threadpool).
    Search failures come back as HTTP 200 with status="failed" so the job can report them to Xano.
    """
    try:
        return service.run_check(payload)
    except Exception as exc:  # last-resort guard: the job needs a body, not a 500
        return {"company_id": payload.company_id, "status": "failed", "error": str(exc)[:2000], "findings": []}


@router.post("/ce_check/full_enrich")
def ce_check_full_enrich(req: FullEnrichRequest) -> dict:
    """
    The "Full enrich" button of a new-event finding. Runs the same smart enrich the CMS card button calls, merges it into the
    finding's payload (the checker's verified fields win; what the enrichment adds is listed as unverified) and returns the
    card plus the ready bodies of the existing cascade (create_corporate_event, create_counterparty, people, advisers).
    Writes nothing: the CMS saves with its existing functions after the reviewer has edited the card.
    """
    name, aliases = req.company_name, req.company_aliases or []
    if not name:
        try:
            info = xano.fetch_company(req.company_id).get("Company", {})
            name, aliases = info.get("name") or "", service._former_names(info)
        except Exception as exc:
            return {"error": f"could not read the company profile: {exc}"[:300]}
    try:
        return full_enrich.full_enrich(req.payload, {"id": req.company_id, "name": name, "aliases": aliases})
    except Exception as exc:
        return {"error": str(exc)[:300]}
