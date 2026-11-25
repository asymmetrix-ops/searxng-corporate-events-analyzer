import asyncio

from fastapi import APIRouter

from .schemas import MCPScanRequest, MCPScanResponse
from .service import detect_mcp_for_company

router = APIRouter()


@router.post(
    "/scan",
    response_model=MCPScanResponse,
    summary="Detect MCP implementation for a single company",
    description=(
        "Detects MCP implementation via site crawl, SerpAPI (fewer queries in cheap_mode), "
        "regex pre-screening, and a DeepSeek LLM judge. "
        "Set cheap_mode=false for the original exhaustive search pipeline."
    ),
)
async def scan_single(body: MCPScanRequest) -> MCPScanResponse:
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(
        None,
        lambda: detect_mcp_for_company(
            body.company_id,
            body.company_name.strip(),
            (body.website or "").strip(),
            (body.linkedin or "").strip(),
            cheap_mode=body.cheap_mode,
        ),
    )
    return MCPScanResponse(**result)
