from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class GenerateRequest(BaseModel):
    company_id: Optional[int] = None
    company_name: Optional[str] = None
    force_continue: bool = False  # bypass the "competitors already set" pause
    mode: str = "peers"  # "peers" | "targets" (acquisition targets)
    user_query: str = ""
    session_id: str = ""


class DisambiguationCandidate(BaseModel):
    id: int
    name: str
    linkedin_employees: Optional[int] = None


class DisambiguationResponse(BaseModel):
    status: str = "disambiguation_required"
    query: str
    candidates: List[DisambiguationCandidate]


class ExistsConfirmResponse(BaseModel):
    status: str = "exists_confirm_required"
    company_id: int
    message: str = (
        "This company already has competitor data set. "
        "Resubmit with force_continue=true to CONTINUE and generate a fresh draft, "
        "or CANCEL and do not proceed."
    )
    existing: Optional[Dict[str, Any]] = None


class PeerEntry(BaseModel):
    company_id: int
    name: str
    sector: str = ""
    reason: str = ""
    already_competitor: bool = False
    in_db: bool = True
    confidence_tier: str = "C"  # A | B | C
    da_flag: Optional[str] = None  # e.g. "D&A not confident" — set when the D&A classifier verdict was "uncertain"


class TargetEntry(PeerEntry):
    """Acquisition-target entry: a PeerEntry plus the size comparison vs the acquirer."""
    size_ratio_vs_target: Optional[float] = None


class DataCompleteness(BaseModel):
    profile: bool = False
    financials: bool = False
    headcount: bool = False
    events: bool = False
    products_users: bool = False


class GenerateResult(BaseModel):
    target_company_id: int
    target_name: str = ""
    target_data_completeness: DataCompleteness = Field(default_factory=DataCompleteness)
    peers_and_competitors: List[PeerEntry] = Field(default_factory=list)
    acquisition_targets: List[TargetEntry] = Field(default_factory=list)
    mode: str = "peers"  # which generator produced this result
    display_markdown: str = ""
    notes: List[str] = Field(default_factory=list)  # curated: gate shortfalls, flags, dedup actions
    existing_competitor_count: int = 0  # competitors already set in Xano before this run
    fallback_reason_count: int = 0  # entries whose Reason used the deterministic fallback (LLM failed)


class JobStatus(BaseModel):
    job_id: str
    status: str  # queued | running | done | error | discarded
    company_id: Optional[int] = None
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
    # optional edits from the review UI before writing — falls back to the
    # job's drafted result when omitted
    peers: Optional[List[int]] = None
    acquisition_targets: Optional[List[int]] = None


class ConfirmResponse(BaseModel):
    status: str
    xano_response: Optional[Dict[str, Any]] = None


class BatchGenerateItem(BaseModel):
    company_id: Optional[int] = None
    company_name: Optional[str] = None


class BatchGenerateRequest(BaseModel):
    items: List[BatchGenerateItem]
    force_continue: bool = True  # batch runs skip the "already has competitors" pause by default
    max_concurrency: int = 4  # cap concurrent generate jobs (Serper/LLM rate limits)
    mode: str = "peers"  # "peers" | "targets"


class BatchItemStatus(BaseModel):
    input: BatchGenerateItem
    status: str  # queued | disambiguation_required | exists_confirm_required | not_found | error
    job_id: Optional[str] = None
    company_id: Optional[int] = None
    candidates: List[DisambiguationCandidate] = Field(default_factory=list)
    error: Optional[str] = None


class BatchGenerateResponse(BaseModel):
    batch_id: str
    items: List[BatchItemStatus]


class BatchStatus(BaseModel):
    batch_id: str
    items: List[Dict[str, Any]]
    counts: Dict[str, int] = Field(default_factory=dict)
