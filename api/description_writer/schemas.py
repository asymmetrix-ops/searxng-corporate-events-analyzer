import json
from typing import Any, List, Optional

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


def _coerce_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = str(value).strip()
    if not text or text.lower() in {"null", "none", "undefined"}:
        return None
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def _coerce_str(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in {"null", "none", "undefined"}:
        return ""
    return text


def _parse_sector_list(value: Any) -> List[str]:
    if value is None:
        return []

    if isinstance(value, list):
        return [s.strip() for s in (_coerce_str(v) for v in value) if s]

    text = _coerce_str(value)
    if not text or text in {"{}", "[]"}:
        return []

    if text.startswith("[") or text.startswith("{"):
        try:
            parsed = json.loads(text.replace("{", "[").replace("}", "]"))
            if isinstance(parsed, list):
                return [s.strip() for s in (_coerce_str(v) for v in parsed) if s]
        except json.JSONDecodeError:
            pass
        inner = text.strip("{}[]")
        if not inner:
            return []
        return [s.strip() for s in inner.split(",") if s.strip()]

    return [s.strip() for s in text.split(",") if s.strip()]


def _parse_string_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [s for s in (_coerce_str(v) for v in value) if s]
    text = _coerce_str(value)
    if not text or text in {"{}", "[]"}:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [s for s in (_coerce_str(v) for v in parsed) if s]
        except json.JSONDecodeError:
            pass
    return [s.strip() for s in text.split(",") if s.strip()]


def _parse_financial_metrics(data: dict) -> Optional[dict]:
    raw = data.get("financial_metrics")
    if not isinstance(raw, dict):
        return None
    result = {
        "financial_year": _coerce_int(raw.get("financial_year") or raw.get("year")),
        "revenue_m": _coerce_float(raw.get("revenue_m") or raw.get("revenue")),
        "revenue_currency": _coerce_str(raw.get("revenue_currency") or raw.get("currency")) or None,
        "ebitda_m": _coerce_float(raw.get("ebitda_m") or raw.get("ebitda")),
        "ev_m": _coerce_float(raw.get("ev_m") or raw.get("enterprise_value_m")),
        "arr_m": _coerce_float(raw.get("arr_m") or raw.get("arr")),
    }
    if all(v is None for v in result.values()):
        return None
    return result


def _coerce_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text or text.lower() in {"null", "none", "undefined"}:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _parse_json_blob(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
                return parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                return {}
    return {}


def _parse_counterparties(value: Any) -> tuple[List[str], List[str]]:
    all_names: List[str] = []
    acquirers: List[str] = []
    raw = value
    if isinstance(raw, str) and raw.strip().startswith("["):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = []
    if isinstance(raw, list):
        for cp in raw:
            if not isinstance(cp, dict):
                continue
            name = _coerce_str(cp.get("company_name") or cp.get("name"))
            if not name:
                continue
            all_names.append(name)
            role = _coerce_str(cp.get("type") or cp.get("role")).lower()
            if role in {"acquirer", "buyer", "investor"}:
                acquirers.append(name)
    else:
        all_names = _parse_string_list(value)
    return all_names, acquirers


def _parse_corporate_events(data: Any) -> List[dict]:
    if not isinstance(data, list):
        return []
    events = []
    for item in data:
        if not isinstance(item, dict):
            continue
        all_names, acquirers = _parse_counterparties(
            item.get("counterparties") or item.get("counterparty_names")
        )
        inv = _parse_json_blob(item.get("investment_data"))
        ev_blob = _parse_json_blob(item.get("ev_data"))
        deal_value_m = _coerce_float(
            item.get("deal_value_m")
            or item.get("purchase_price_m")
            or item.get("investment_amount_m")
            or inv.get("investment_amount_m")
            or inv.get("Amount")
        )
        deal_value_currency = (
            _coerce_str(item.get("deal_value_currency") or item.get("investment_currency"))
            or _coerce_str(inv.get("investment_currency") or inv.get("currency_code"))
            or None
        )
        enterprise_value_m = _coerce_float(
            item.get("enterprise_value_m")
            or ev_blob.get("enterprise_value_m")
            or ev_blob.get("ev_value")
        )
        events.append(
            {
                "deal_type": _coerce_str(item.get("deal_type") or item.get("type")) or None,
                "announcement_date": _coerce_str(item.get("announcement_date") or item.get("date")) or None,
                "description": _coerce_str(item.get("description")) or None,
                "counterparty_names": all_names or _parse_string_list(item.get("counterparty_names")),
                "acquirer_names": acquirers
                or _parse_string_list(item.get("acquirer_names") or item.get("acquirers")),
                "deal_value_m": deal_value_m,
                "deal_value_currency": deal_value_currency,
                "enterprise_value_m": enterprise_value_m,
            }
        )
    return events


def _build_hq(data: dict) -> str:
    explicit = _coerce_str(data.get("hq"))
    if explicit:
        return explicit

    parts = [
        _coerce_str(data.get("city")),
        _coerce_str(data.get("state")),
        _coerce_str(data.get("country")),
    ]
    return ", ".join(p for p in parts if p)


def normalize_description_payload(data: Any) -> dict:
    if not isinstance(data, dict):
        raise ValueError("Body must be a JSON object")

    company_id = _coerce_int(data.get("company_id"))
    if company_id is None:
        company_id = _coerce_int(data.get("id"))
    if company_id is None:
        raise ValueError("company_id (or id) is required")

    name = _coerce_str(data.get("name"))
    if not name:
        raise ValueError("name is required")

    year_founded = _coerce_int(data.get("year_founded"))
    if year_founded is not None and (year_founded < 1800 or year_founded > 2100):
        year_founded = None

    sectors = _parse_sector_list(data.get("sectors"))
    if not sectors:
        sectors = _parse_sector_list(data.get("primary_sectors"))

    ownership_type = _coerce_str(data.get("ownership_type")) or _coerce_str(data.get("ownership"))

    employee_count = _coerce_int(data.get("employee_count"))
    if employee_count is None:
        employee_count = _coerce_int(data.get("linkedin_employee"))
    if employee_count is not None and employee_count < 0:
        employee_count = None

    website = _coerce_str(data.get("website")) or _coerce_str(data.get("company_website"))

    mode = _coerce_str(data.get("mode")).lower() or "rich"
    if mode not in ("rich", "fast"):
        mode = "rich"

    ceo_name = _coerce_str(data.get("ceo_name") or data.get("ceo")) or None
    investors = _parse_string_list(data.get("investors"))
    financial_metrics = _parse_financial_metrics(data)
    corporate_events = _parse_corporate_events(data.get("corporate_events"))

    return {
        "company_id": company_id,
        "name": name,
        "website": website or None,
        "mode": mode,
        "hq": _build_hq(data) or None,
        "year_founded": year_founded,
        "sectors": sectors,
        "ownership_type": ownership_type or None,
        "employee_count": employee_count,
        "ceo_name": ceo_name,
        "investors": investors,
        "financial_metrics": financial_metrics,
        "corporate_events": corporate_events,
    }


class GenerateDescriptionRequest(BaseModel):
    company_id: int = Field(..., description="Xano company ID (for tracing).")
    name: str = Field(..., min_length=1, description="Company name.")
    website: Optional[str] = Field(None, description="Optional company website URL (improves search accuracy).")
    mode: str = Field(
        "rich",
        description="'rich' = staged pipeline with conditional Serper (default). 'fast' = structured fields only.",
    )
    hq: Optional[str] = Field(None, description="Headquarters city and country, e.g. 'New York, US'.")
    year_founded: Optional[int] = Field(None, ge=1800, le=2100, description="Year founded.")
    sectors: List[str] = Field(default_factory=list, description="Primary sector labels.")
    ownership_type: Optional[str] = Field(None, description="Ownership type, e.g. 'Private', 'Public'.")
    employee_count: Optional[int] = Field(None, ge=0, description="Approximate employee count.")
    ceo_name: Optional[str] = Field(None, description="CEO name from Xano — skips CEO Serper query.")
    investors: List[str] = Field(default_factory=list, description="Known investors from Xano.")
    financial_metrics: Optional[FinancialMetricsIn] = Field(None, description="Platform financials.")
    corporate_events: List[CorporateEventIn] = Field(default_factory=list, description="M&A events from Xano.")

    @classmethod
    def from_flexible(cls, data: Any) -> "GenerateDescriptionRequest":
        return cls(**normalize_description_payload(data))


class GenerateDescriptionResponse(BaseModel):
    company_id: int = Field(..., description="Echo of the request company ID.")
    description: str = Field(..., description="Single-paragraph company profile.")
    mode: str = Field(..., description="Pipeline used: rich or fast.")
    searches_used: int = Field(0, description="Serper queries executed (0 when Xano hydrated).")
    sources_used: List[str] = Field(default_factory=list, description="Context sources used.")
    error: Optional[str] = Field(None, description="Set when pipeline fell back after an error.")
