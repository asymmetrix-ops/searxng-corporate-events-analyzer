from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class Overrides(BaseModel):
    """Reviewer inputs — outrank DB and web research, labelled source="human"."""
    employees: Optional[float] = None
    clients: Optional[float] = None
    revenue_m: Optional[float] = Field(None, description="Revenue in millions, reporting currency")
    ev_m: Optional[float] = Field(None, description="Enterprise value in millions, reporting currency")
    churn_pct: Optional[float] = None
    ebitda_margin_pct: Optional[float] = None
    currency: Optional[str] = Field(None, description="ISO code for the reporting currency, e.g. EUR")


class GenerateRequest(BaseModel):
    company_id: int
    financial_year: Optional[int] = Field(None, description="Defaults to the current year")
    overrides: Optional[Overrides] = None
    context: Optional[str] = Field(None, description="Analyst chat before the run: facts/instructions to take into account")


class RefineRequest(BaseModel):
    company_id: int
    result: Dict[str, Any] = Field(..., description="The proposed-metrics result (one version) to refine")
    message: str
    history: List[Dict[str, Any]] = Field(default_factory=list, description="[{role, content}] chat so far")


class JobStatus(BaseModel):
    job_id: str
    status: str  # queued | running | completed | blocked | failed
    company_id: Optional[int] = None
    financial_year: Optional[int] = None
    progress: Optional[str] = None
    error: Optional[str] = None


class JobResult(BaseModel):
    job_id: str
    status: str
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
