from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class ClassifyRequest(BaseModel):
    """One candidate, in the shape returned by Xano /data_type/candidates."""
    id: int
    name: str
    url: Optional[str] = None
    products: List[Dict[str, Any]] = Field(default_factory=list)
    users: List[Dict[str, Any]] = Field(default_factory=list)
    product_type: List[Any] = Field(default_factory=list)
    data_collection_method: List[Any] = Field(default_factory=list)
    save_draft: bool = Field(False, description="Also POST the result to profile_card_drafts.")


class RunRequest(BaseModel):
    limit: int = Field(20, ge=0, description="Candidates to fetch from Xano. 0 = all (can be slow and costly).")
    dry_run: bool = Field(False, description="Classify but save nothing.")
    post_manual_review: bool = Field(False, description="Also save 'Manual review' results as drafts.")
    workers: int = Field(3, ge=1, le=8)
