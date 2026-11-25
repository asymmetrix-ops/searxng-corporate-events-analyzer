from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


class CheckOptions(BaseModel):
    check_existing: bool = True
    find_missing: bool = True
    max_events: int = Field(20, ge=1, le=60)  # events the search may return; 20 = same as the main flow (a larger pool is mostly weak tail)
    max_findings: int = Field(20, ge=1, le=50)  # missing_event drafts kept per run, best confidence first
    query_version: str = "v2"  # "v2" (default, the live engine: description + long description per event) | "v1" (legacy)
    event_url: Optional[str] = None  # isolated test: draft this one event from its source page, no web search
    enrich: bool = True  # run source enrichment (evidence / extra sources) on missing events
    resolve: bool = True  # search a primary source for an empty/wrong date that has no proposed value (api/ce_check/resolve.py)
    max_resolve: int = Field(5, ge=0, le=20)  # findings resolved per run (each reads up to 4 pages)
    partnerships: bool = True  # a partnership needs a D&A company on both sides; else it is an integration, listed in meta (api/ce_check/partnerships.py)
    people: bool = True  # key_people findings: strict C-suite, named on the source page, LinkedIn lookup (api/ce_check/people.py)
    messages: bool = False  # the old Catalyst message blocks ("Priority one"); the accept / edit / discard flow replaced them
    verify: bool = True  # fact gate: source tier + rules + second-model judge on every evidence entry (api/ce_check/verify.py)


class CheckRequest(BaseModel):
    company_id: int
    company_name: Optional[str] = None
    company_url: Optional[str] = None
    options: CheckOptions = Field(default_factory=CheckOptions)


class FullEnrichRequest(BaseModel):
    payload: dict  # the payload of a missing_event finding, as stored in Xano
    company_id: int
    company_name: Optional[str] = None
    company_aliases: Optional[list] = None
