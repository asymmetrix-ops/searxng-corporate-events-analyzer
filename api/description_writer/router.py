import json
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request

from .schemas import GenerateDescriptionRequest, GenerateDescriptionResponse
from .service import generate_description_from_fields

router = APIRouter()


async def _parse_request_payload(request: Request) -> dict:
    raw = await request.body()
    if not raw:
        raise HTTPException(status_code=422, detail="Empty request body")

    content_type = (request.headers.get("content-type") or "").lower()
    text = raw.decode("utf-8", errors="replace").strip()

    if "application/json" in content_type or text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=422, detail=f"Invalid JSON body: {exc}") from exc
    else:
        parsed = parse_qs(text, keep_blank_values=True)
        data = {key: values[0] if len(values) == 1 else values for key, values in parsed.items()}

    if not isinstance(data, dict):
        raise HTTPException(status_code=422, detail="Body must be a JSON object")

    return data


@router.post(
    "",
    response_model=GenerateDescriptionResponse,
    summary="Generate a company description (analyze-quality rich mode by default)",
    description=(
        "Default mode 'rich' runs the staged pipeline: parallel Wikipedia + website fetch, "
        "optional Serper CEO lookup when not provided by Xano, one DeepSeek LLM call. "
        "Descriptions exclude employee count, financials, ownership stakes, and M&A — "
        "those live in separate platform fields. "
        "Set mode=fast for structured-fields-only formatting. "
        "Accepts JSON or application/x-www-form-urlencoded."
    ),
)
async def generate_description(request: Request) -> GenerateDescriptionResponse:
    data = await _parse_request_payload(request)
    try:
        payload = GenerateDescriptionRequest.from_flexible(data)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return generate_description_from_fields(payload)
