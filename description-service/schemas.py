from typing import List, Optional

from pydantic import BaseModel, Field


class FinancialMetricsIn(BaseModel):
    financial_year: Optional[int] = None
    revenue_m: Optional[float] = None
    revenue_currency: Optional[str] = None
    ebitda_m: Optional[float] = None
    ev_m: Optional[float] = None
    arr_m: Optional[float] = None


class CorporateEventIn(BaseModel):
    deal_type: Optional[str] = None
    announcement_date: Optional[str] = None
    description: Optional[str] = None
    counterparty_names: List[str] = Field(default_factory=list)
    acquirer_names: List[str] = Field(default_factory=list)
    deal_value_m: Optional[float] = None
    deal_value_currency: Optional[str] = None
    enterprise_value_m: Optional[float] = None


class DescriptionRequest(BaseModel):
    company_id: int
    name: str = Field(..., min_length=1)
    website: Optional[str] = None
    hq: Optional[str] = None
    year_founded: Optional[int] = None
    sectors: List[str] = Field(default_factory=list)
    ownership_type: Optional[str] = None
    employee_count: Optional[int] = None
    # Xano-hydrated — every populated field skips a search
    ceo_name: Optional[str] = None
    investors: List[str] = Field(default_factory=list)
    financial_metrics: Optional[FinancialMetricsIn] = None
    corporate_events: List[CorporateEventIn] = Field(default_factory=list)
    mode: str = Field("rich", description='"rich" | "fast"')


class DescriptionResponse(BaseModel):
    company_id: int
    description: str = ""
    mode: str = "rich"
    searches_used: int = 0
    sources_used: List[str] = Field(default_factory=list)
    error: Optional[str] = None
