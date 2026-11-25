from fastapi import APIRouter
from fastapi.responses import JSONResponse

from .schemas import DAClassifyRequest, DAClassifyResponse
from .service import classify_company

router = APIRouter()


@router.post(
    "/classify",
    response_model=DAClassifyResponse,
    summary="Classify a company as Data & Analytics (D&A) or not",
    description=(
        "Accepts a company name and optional description/website. "
        "Returns a verdict ('da' | 'not_da' | 'uncertain'), confidence level, "
        "plain-English reasoning, and the specific D&A signals found. "
        "Uses the Asymmetrix D&A inclusion framework as the reasoning ruleset."
    ),
)
async def classify_da(body: DAClassifyRequest) -> DAClassifyResponse:
    result = classify_company(
        company_name=body.company_name,
        description=body.description,
        website=body.website,
    )
    return DAClassifyResponse(
        company_name=body.company_name,
        **result,
    )
