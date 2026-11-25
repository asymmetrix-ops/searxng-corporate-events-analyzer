from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class ProductItem(BaseModel):
    title: str
    description: str


class UserItem(BaseModel):
    title: str
    description: str


class GenerateRequest(BaseModel):
    company_id: int
    company_name: str
    website: Optional[str] = None
    force_continue: bool = False


class ExistsConfirmResponse(BaseModel):
    status: str = "exists_confirm_required"
    company_id: int
    message: str = (
        "This company already has a product & users record. "
        "Resubmit with force_continue=true to CONTINUE and generate a fresh draft, "
        "or CANCEL and do not proceed."
    )
    existing: Optional[Dict[str, Any]] = None


class GenerateResult(BaseModel):
    products: List[ProductItem] = Field(default_factory=list)
    users: List[UserItem] = Field(default_factory=list)
    display_markdown: str = ""


class JobStatus(BaseModel):
    job_id: str
    status: str  # queued | running | done | error | discarded
    company_id: int
    company_name: Optional[str] = None
    progress: Optional[str] = None
    result: Optional[GenerateResult] = None
    error: Optional[str] = None


class ConfirmRequest(BaseModel):
    job_id: str
    confirm: bool
    force_overwrite: bool = False
    user_query: str = ""
    session_id: str = ""


class ConfirmResponse(BaseModel):
    status: str
    xano_response: Optional[Dict[str, Any]] = None


class BatchItem(BaseModel):
    company_id: int
    website: str
    company_name: Optional[str] = None
    force_continue: bool = False


class BatchGenerateRequest(BaseModel):
    items: List[BatchItem] = Field(..., min_items=1, max_items=100)
    parallelism: int = Field(default=3, ge=1, le=10)


class BatchItemResult(BaseModel):
    company_id: int
    company_name: str
    website: str
    status: str  # done | error | exists_confirm_required | kept_existing
    result: Optional[GenerateResult] = None
    existing: Optional[Dict[str, Any]] = None
    message: Optional[str] = None
    error: Optional[str] = None


class BatchJobStatus(BaseModel):
    job_id: str
    status: str  # queued | running | done | awaiting_decisions | error
    total: int
    completed: int = 0
    failed: int = 0
    pending_decisions: int = 0
    progress: Optional[str] = None
    results: List[BatchItemResult] = Field(default_factory=list)
    error: Optional[str] = None


class BatchItemDecision(BaseModel):
    company_id: int
    action: Literal["keep", "replace"]


class BatchDecisionsRequest(BaseModel):
    decisions: List[BatchItemDecision] = Field(..., min_items=1)
