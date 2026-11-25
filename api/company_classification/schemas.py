from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class ClassifyRequest(BaseModel):
    company_id: Optional[int] = Field(
        None, description="Xano company id. Takes priority over company_name."
    )
    company_name: Optional[str] = Field(
        None, description="Company name to resolve via search_companies if company_id is not given."
    )


class SearchCandidate(BaseModel):
    id: int
    name: str
    linkedin_employee: Optional[int] = None


class ProductTypeValue(BaseModel):
    value: str
    confidence: str
    rationale: str = ""
    source_url: str = ""


class RevenueModelValue(BaseModel):
    value: str
    is_main: bool = False
    confidence: str
    rationale: str = ""
    source_url: str = ""


class DataCollectionMethodValue(BaseModel):
    value: str
    confidence: str
    rationale: str = ""
    source_url: str = ""


class EvidenceRow(BaseModel):
    field: str
    url: str = ""
    figure: str = ""
    date: str = ""


class DiffRow(BaseModel):
    field: str
    change: str  # "+" added | "-" removed | "=" kept
    value: str


class ClassifyResponse(BaseModel):
    company_id: Optional[int] = None
    company_name: str = ""
    mode: str = "NEW"  # NEW | REVIEW | AMBIGUOUS

    candidates: List[SearchCandidate] = Field(default_factory=list)

    db_now: Dict[str, Any] = Field(default_factory=dict)

    product_type: List[ProductTypeValue] = Field(default_factory=list)
    revenue_model: List[RevenueModelValue] = Field(default_factory=list)
    data_collection_method: List[DataCollectionMethodValue] = Field(default_factory=list)

    diff: List[DiffRow] = Field(default_factory=list)
    flags: List[str] = Field(default_factory=list)
    validation: Dict[str, Any] = Field(default_factory=dict)
    evidence: List[EvidenceRow] = Field(default_factory=list)
    notes: str = ""

    workflow: str = "POST"  # POST | PATCH
    change_request_payload: Dict[str, Any] = Field(default_factory=dict)

    error: str = ""
