from __future__ import annotations

import gc
import threading
from typing import Optional

from fastapi import APIRouter
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import pipeline

router = APIRouter()

# A big page takes ~200 MB while it is read (the Fly machine has 512 MB): one import at a time.
_gate = threading.Semaphore(1)
_GATE_WAIT_SEC = 90


class ImportRequest(BaseModel):
    url: str = Field(..., description="Link to a public dataset page or file")
    format: str = Field("json", description="json (rows in the answer) or csv (the table as text/csv)")
    preview: bool = Field(False, description="true: only the first `limit` rows are returned (the count is still the full one)")
    limit: int = 20
    requested_by: int = Field(0, description="Xano user id of the person who pasted the link, told when it fails")
    requested_label: str = ""
    notify: bool = Field(True, description="create CMS notifications when the import needs a developer")


@router.post("")
def import_dataset(req: ImportRequest):
    """
    Dataset link → table. Reads only public pages (robots.txt respected); writes nothing except, when no method
    works or the table is short, a CMS notification for the developer (and the requester): status "needs_help".
    """
    if not _gate.acquire(timeout=_GATE_WAIT_SEC):
        return JSONResponse({"error": "Another import is running. Try again in a minute."}, status_code=429)
    released = False

    def release() -> None:
        nonlocal released
        if not released:
            released = True
            gc.collect()
            _gate.release()

    try:
        res = pipeline.import_dataset(req.url.strip())
        if res["status"] != "ok" and req.notify:
            from api.notify.xano_notify import report_export_issue
            res["notified"] = {k: bool(v) for k, v in report_export_issue(
                res["url"], res["attempts"], requested_by=req.requested_by, requested_label=req.requested_label).items()}
        if req.format == "csv" and res["status"] == "ok":
            def stream():
                try:
                    yield from pipeline.iter_csv(res["columns"], res["rows"])
                finally:
                    release()  # the table stays in memory until the last chunk is sent

            return StreamingResponse(stream(), media_type="text/csv",
                                     headers={"X-Dataset-Tier": str(res["tier"]), "X-Dataset-Rows": str(res["row_count"])})
        if req.preview:
            res["rows"] = res["rows"][: max(1, req.limit)]
        return res
    finally:
        if not (req.format == "csv" and locals().get("res", {}).get("status") == "ok"):
            release()
