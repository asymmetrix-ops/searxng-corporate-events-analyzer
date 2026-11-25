from typing import List, Optional
from pydantic import BaseModel, Field


class DAClassifyRequest(BaseModel):
    company_name: str = Field(..., min_length=1, description="Company name to classify.")
    description: Optional[str] = Field(
        None,
        description="Optional company description. If omitted, one SerpAPI query "
                    "(5 results) plus Wikipedia are used to gather context.",
    )
    website: Optional[str] = Field(
        None,
        description="Optional company website URL for additional context.",
    )


class DAClassifyResponse(BaseModel):
    company_name: str
    website: str = Field(
        "",
        description="Resolved company website (from request, or inferred from SerpAPI results).",
    )
    verdict: str = Field(
        ...,
        description="'da' | 'not_da' | 'uncertain'",
    )
    confidence: str = Field(
        ...,
        description="'high' | 'medium' | 'low'",
    )
    reasoning: str = Field(
        ...,
        description="Short plain-English explanation of the decision.",
    )
    signals: List[str] = Field(
        default_factory=list,
        description="Specific D&A signals found (or absence-of-signal notes).",
    )
    known_aliases: List[str] = Field(
        default_factory=list,
        description="Up to 3 well-known alternative names, abbreviations, or former names.",
    )
    context_used: str = Field(
        "",
        description="Sources used: provided, serper, wikipedia, or combinations (e.g. serper+wikipedia).",
    )
