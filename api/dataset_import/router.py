from __future__ import annotations

from typing import Optional

from fastapi import APIRouter
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from . import pipeline

router = APIRouter()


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
    res = pipeline.import_dataset(req.url.strip())
    if res["status"] != "ok" and req.notify:
        from api.notify.xano_notify import report_export_issue
        res["notified"] = {k: bool(v) for k, v in report_export_issue(
            res["url"], res["attempts"], requested_by=req.requested_by, requested_label=req.requested_label).items()}
    if req.format == "csv" and res["status"] == "ok":
        return PlainTextResponse(pipeline.to_csv(res["columns"], res["rows"]), media_type="text/csv")
    if req.preview:
        res["rows"] = res["rows"][: max(1, req.limit)]
    return res
