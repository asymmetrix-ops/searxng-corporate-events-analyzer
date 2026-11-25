import json
import sys
import traceback
from pathlib import Path
from typing import List, Optional

from .schemas import GenerateDescriptionRequest, GenerateDescriptionResponse

_DS_ROOT = Path(__file__).resolve().parents[2] / "description-service"
if str(_DS_ROOT) not in sys.path:
    sys.path.insert(0, str(_DS_ROOT))

from schemas import CorporateEventIn, DescriptionRequest, FinancialMetricsIn  # noqa: E402
from prompts import normalize_hq  # noqa: E402
from service import generate as _staged_generate  # noqa: E402


def _to_staged_request(payload: GenerateDescriptionRequest) -> DescriptionRequest:
    hq = normalize_hq(payload.hq) if payload.hq else None
    return DescriptionRequest(
        company_id=payload.company_id,
        name=payload.name,
        website=payload.website,
        hq=hq or None,
        year_founded=payload.year_founded,
        sectors=payload.sectors,
        ownership_type=payload.ownership_type,
        employee_count=payload.employee_count,
        ceo_name=payload.ceo_name,
        investors=payload.investors,
        financial_metrics=(
            payload.financial_metrics.model_dump() if payload.financial_metrics else None
        ),
        corporate_events=[e.model_dump() for e in payload.corporate_events],
        mode=payload.mode,
    )


def generate_description_from_fields(payload: GenerateDescriptionRequest) -> GenerateDescriptionResponse:
    try:
        result = _staged_generate(_to_staged_request(payload))
        return GenerateDescriptionResponse(
            company_id=result.company_id,
            description=result.description or "",
            mode=result.mode,
            searches_used=result.searches_used,
            sources_used=result.sources_used,
            error=result.error,
        )
    except Exception as exc:
        print(
            f"[DescriptionWriter] Error for company_id={payload.company_id}: {exc}",
            flush=True,
        )
        traceback.print_exc()
        fallback = _staged_generate(
            DescriptionRequest(
                company_id=payload.company_id,
                name=payload.name,
                hq=payload.hq,
                year_founded=payload.year_founded,
                sectors=payload.sectors,
                ownership_type=payload.ownership_type,
                employee_count=payload.employee_count,
                mode="fast",
            )
        )
        return GenerateDescriptionResponse(
            company_id=payload.company_id,
            description=fallback.description or "",
            mode="fast",
            error=str(exc),
        )
