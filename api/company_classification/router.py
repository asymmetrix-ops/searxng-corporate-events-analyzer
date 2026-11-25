from fastapi import APIRouter
from fastapi.responses import JSONResponse

from .schemas import ClassifyRequest
from .service import classify_company, resolve_company

router = APIRouter()


@router.post(
    "/classify",
    summary="Generate a draft Product Type / Revenue Model / Data Collection Method classification",
    description=(
        "Resolves the company (by company_id or company_name), pulls the existing "
        "Xano classification fields, researches public disclosure, and returns a "
        "draft classification with rationale, confidence, validation, a diff vs the "
        "DB, and a draft Change Request payload. Never writes to Xano — output is "
        "for human review only."
    ),
)
async def classify(body: ClassifyRequest) -> JSONResponse:
    if not body.company_id and not body.company_name:
        return JSONResponse({"error": "company_id or company_name is required"}, status_code=400)

    resolution = resolve_company(body.company_id, body.company_name)

    if resolution["status"] == "not_found":
        return JSONResponse({"error": "No matching company found."}, status_code=404)

    if resolution["status"] == "ambiguous":
        return JSONResponse(
            {
                "mode": "AMBIGUOUS",
                "candidates": resolution["candidates"],
                "notes": "Multiple companies matched — pass company_id to disambiguate.",
            }
        )

    result = classify_company(resolution["id"])
    if result.get("error"):
        return JSONResponse(result, status_code=404)
    return JSONResponse(result)
