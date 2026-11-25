from typing import List, Optional

from pydantic import BaseModel, Field


class MCPScanRequest(BaseModel):
    company_id: int = Field(..., description="Xano new_company id.")
    company_name: str = Field(..., min_length=1, description="Company display name.")
    website: Optional[str] = Field(None, description="Optional company website URL.")
    linkedin: Optional[str] = Field(
        None,
        description="Optional LinkedIn company URL (e.g. https://linkedin.com/company/acme/).",
    )
    cheap_mode: bool = Field(
        True,
        description=(
            "Cost-optimised pipeline: crawl website first, skip SerpAPI when direct hits "
            "are found, use fewer merged search queries, tiered page probing."
        ),
    )


class MCPScanResponse(BaseModel):
    company_id: int
    company_name: str
    website: str = ""
    mcp_status: str = Field(
        ...,
        description='"confirmed" | "unconfirmed" | "no"',
    )
    has_mcp: bool = False
    mcp_source_url: str = ""
    mcp_confirmed_date: str = ""
    confidence: float = 0.0
    reasoning: str = ""
    raw_snippets: List[str] = Field(default_factory=list)
    error: Optional[str] = None
