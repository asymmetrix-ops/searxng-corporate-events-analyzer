from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


# ─── Original description-writer models ──────────────────────────────────────

class IAWriterOptions(BaseModel):
    include_summary: bool = Field(
        True,
        description="Run generate_summary (structured markdown company details).",
    )
    include_description: bool = Field(
        True,
        description="Run Company Profile Writer (6-line analyst description).",
    )
    include_ownership: bool = Field(
        True,
        description="Detect ownership type from the written description.",
    )
    include_yahoo_finance: bool = Field(
        True,
        description="Fetch Yahoo Finance metrics when a ticker is found.",
    )


class IAWriterRequest(BaseModel):
    query: str = Field(..., min_length=1, description="Company URL or name.")
    options: IAWriterOptions = Field(default_factory=IAWriterOptions)


class IAWriterResponse(BaseModel):
    query: str
    company_name: str
    website: str
    summary_markdown: Optional[str] = None
    description: Optional[str] = None
    parsed_fields: Dict[str, Any] = Field(default_factory=dict)
    ownership: Optional[Dict[str, Any]] = None
    yahoo_finance: Optional[Dict[str, Any]] = None


# ─── Query-generation models (Step 1 of analysis pipeline) ───────────────────

class QueryGenerationRequest(BaseModel):
    company_id: int = Field(..., description="Xano company ID to fetch context for.")


class QueryGenerationSections(BaseModel):
    overview: List[str] = Field(default_factory=list)
    product: List[str] = Field(default_factory=list)
    users_and_use_cases: List[str] = Field(default_factory=list)
    market_dynamics: List[str] = Field(default_factory=list)
    ai_risks: List[str] = Field(default_factory=list)
    competitive_landscape: List[str] = Field(default_factory=list)
    growth_strategy: List[str] = Field(default_factory=list)
    potential_acquirors: List[str] = Field(default_factory=list)
    valuation: List[str] = Field(default_factory=list)
    transaction_activity: List[str] = Field(default_factory=list)


class QueryGenerationResponse(BaseModel):
    company_id: int
    company_name: str
    sections: QueryGenerationSections
    company_context: Optional[str] = Field(
        None, description="Flattened context string that was fed to Claude."
    )


# ─── Exa research models (Step 2 of analysis pipeline) ───────────────────────

class ExaSource(BaseModel):
    title: str
    url: str
    highlights: List[str] = Field(default_factory=list)


class ExaQueryResult(BaseModel):
    query: str
    sources: List[ExaSource] = Field(default_factory=list)
    structured: Optional[Dict[str, Any]] = Field(
        None,
        description="Structured output from Exa outputSchema extraction (content + grounding).",
    )


class ExaSectionResult(BaseModel):
    section: str
    results: List[ExaQueryResult] = Field(default_factory=list)


class ResearchFetchRequest(BaseModel):
    sections: Dict[str, List[str]] = Field(
        ...,
        description=(
            "Mapping of section name → list of queries. "
            "Accepts the 'sections' dict from QueryGenerationResponse directly."
        ),
    )


class ResearchFetchResponse(BaseModel):
    sections_fetched: int
    queries_run: int
    results: Dict[str, ExaSectionResult] = Field(default_factory=dict)


# ─── Combined pipeline model (Steps 1 + 2 in one call) ───────────────────────

class RunResearchRequest(BaseModel):
    company_id: int = Field(..., description="Xano company ID — runs Step 1 then Step 2 automatically.")


class RunResearchResponse(BaseModel):
    company_id: int
    company_name: str
    company_context: Optional[str] = None
    queries: QueryGenerationSections
    research: ResearchFetchResponse


# ─── Full analysis pipeline (Steps 1–4 in one call) ──────────────────────────

class FullAnalysisRequest(BaseModel):
    company_id: int = Field(
        ...,
        description=(
            "Xano company ID. Starts the complete 4-step pipeline in the background: "
            "Xano context → Claude queries (6 sections) → Exa research → "
            "Claude section writing (12 sections). Returns a job_id to poll."
        ),
    )
    insider_data: Optional[str] = Field(
        None,
        description=(
            "Optional free-text proprietary intelligence — anything non-public that should "
            "inform the analysis. Write it as plain text; it will be injected into every "
            "section as ground truth. Claude will apply it wherever relevant."
        ),
        examples=[
            "Company is in exclusive sale process, expected close Q3 2026. "
            "Closing production line in Turkmenistan — not yet public. "
            "Acxiom and Experian both ran internal diligence in Feb 2026."
        ],
    )


class FullAnalysisResponse(BaseModel):
    company_id: int
    company_name: str
    sections_written: int = Field(..., description="Number of sections successfully written (max 12).")
    total_chars: int = Field(..., description="Total character count across all written sections.")
    sections: Dict[str, str] = Field(
        default_factory=dict,
        description="Section name → written text for all 12 sections.",
    )
    markdown: str = Field(
        "",
        description="Full analysis rendered as a single markdown document.",
    )


# ─── Single-section regeneration ─────────────────────────────────────────────

VALID_SECTIONS = {
    "overview", "product", "users_and_use_cases", "market_dynamics", "ai_risks",
    "competitive_landscape", "growth_strategy", "potential_acquirors",
    "valuation", "transaction_activity", "summary", "conclusion",
}


class RegenerateRequest(BaseModel):
    company_id: int = Field(..., description="Xano company ID — used to re-fetch company context.")
    section: str = Field(
        ...,
        description=(
            "Section to regenerate. One of: overview, product, users_and_use_cases, "
            "market_dynamics, ai_risks, competitive_landscape, growth_strategy, "
            "potential_acquirors, valuation, transaction_activity, summary, conclusion."
        ),
    )
    feedback: Optional[str] = Field(
        None,
        description=(
            "Analyst feedback on the previous draft — what was wrong, missing, or needs "
            "to change. Claude will address each point explicitly in the new version."
        ),
        examples=["The overview missed the London founding location. Emphasise the data moat more."],
    )
    insider_data: Optional[str] = Field(
        None,
        description="Optional non-public intelligence to inject as ground truth.",
    )
    compiled_sections: Optional[Dict[str, str]] = Field(
        None,
        description=(
            "For summary or conclusion only — the other completed sections to use as input. "
            "Pass the 'sections' dict from a previous run-analysis result."
        ),
    )


class RegenerateResponse(BaseModel):
    company_id: int
    company_name: str
    section: str
    text: str = Field(..., description="The regenerated section text.")


# ─── Background job status models ────────────────────────────────────────────

class JobStatus(BaseModel):
    job_id: str
    status: str = Field(..., description="queued | running | done | error")
    company_id: int
    company_name: Optional[str] = None
    progress: Optional[str] = Field(None, description="Latest progress message from the pipeline.")
    result: Optional[FullAnalysisResponse] = Field(None, description="Populated when status=done.")
    error: Optional[str] = Field(None, description="Populated when status=error.")
