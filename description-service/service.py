import os
import re
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import List, Tuple

from clients import (
    MODEL_FALLBACK,
    MODEL_PRIMARY,
    fetch_website_context,
    openrouter_chat,
    serper_search,
    wikipedia_summary,
)
from prompts import (
    FAST_PROMPT_TEMPLATE,
    RICH_PROMPT_TEMPLATE,
    _format_corporate_event_line,
    format_acquisition_sentence,
    normalize_hq,
    verified_block,
    _format_sectors,
)
from schemas import DescriptionRequest, DescriptionResponse

_DEBUG_TIMING = os.getenv("DESC_DEBUG_TIMING", "").lower() in ("1", "true", "yes")


def _split_sentences(text: str) -> List[str]:
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+", text.strip()) if part.strip()]


def _is_scraped_noise_sentence(sentence: str) -> bool:
    s = sentence.strip()
    if not s:
        return True
    if re.search(
        r"\b(not publicly disclosed|not publicly available|does not disclose|do not disclose|"
        r"no further financial|financial details|ownership stakes|m&a history|"
        r"beyond the .+ acquisition|transaction date and value|fundraising history|"
        r"investor details|cap table|valuation details)\b",
        s,
        re.I,
    ):
        return True
    if re.search(r"\b(?:employs?|employing|employee count|headcount|workforce of|staff of)\b", s, re.I):
        return True
    if re.search(
        r"\b(revenue\b.*\b(?:reached|reported|was|of|totaled|amounted)|ebitda|enterprise value|"
        r"arr of|valuation of|fy20\d{2}|fiscal year)\b",
        s,
        re.I,
    ):
        return True
    if (
        re.search(r"\$[\d.,]+\s*(?:billion|million|bn|m)\b", s, re.I)
        and not re.search(
            r"\b(acquir|acquisition|purchased|bought|takeover|raised|funding|round|series|seed|invest|stake|"
            r"capital|backed|sponsor)",
            s,
            re.I,
        )
    ):
        return True
    return False


def _strip_undisclosed_padding(text: str) -> str:
    """Remove disclaimer sentences and scraped metrics."""
    kept = [s for s in _split_sentences(text) if not _is_scraped_noise_sentence(s)]
    cleaned = " ".join(kept)
    cleaned = re.sub(
        r";\s*[^.;]*\b(not publicly disclosed|not publicly available|beyond the .+ acquisition)\b[^.]*",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def _log_timing(label: str, started: float) -> None:
    if _DEBUG_TIMING:
        print(f"[desc] {label}: {time.perf_counter() - started:.2f}s", flush=True)


def _dedupe_locations_in_text(text: str) -> str:
    """Fix LLM output like 'headquartered in New York, New York, United States'."""

    def _replace_hq(match: re.Match) -> str:
        return match.group(1) + normalize_hq(match.group(2))

    return re.sub(
        r"(headquartered in )(.+?)(?=, founded|\.)",
        _replace_hq,
        text,
        flags=re.IGNORECASE,
    )


def _clean_description(raw: str) -> str:
    cleaned = (raw or "").strip()
    cleaned = re.sub(
        r"\s*(For more information|More information|Visit|Learn more)[^.]*\.?\s*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s*\(?https?://[^\s\)]+\)?\s*\.?\s*$", "", cleaned)
    cleaned = re.sub(r"\s*\n+\s*", " ", cleaned).strip()
    cleaned = _dedupe_locations_in_text(cleaned)
    cleaned = _strip_undisclosed_padding(cleaned)
    return cleaned


def _resolve_website(p: DescriptionRequest) -> str:
    w = (p.website or "").strip()
    if w and not w.startswith(("http://", "https://")):
        w = f"https://{w}"
    return w


def _is_well_hydrated(p: DescriptionRequest) -> bool:
    """Xano sent CEO — skip leadership Serper."""
    return bool(p.ceo_name and p.ceo_name.strip())


def _build_conditional_queries(p: DescriptionRequest) -> List[str]:
    """Search for gaps only: leadership, and funding/ownership when Xano sent no investors or events."""
    name = p.name.strip()
    queries: List[str] = []
    if not _is_well_hydrated(p):
        queries.append(f'"{name}" CEO OR "chief executive"')
    if not p.investors and not p.corporate_events:
        queries.append(f'"{name}" funding round OR acquired OR "private equity" OR investors')
    return queries


def _gather_context(p: DescriptionRequest) -> Tuple[List[str], int, List[str]]:
    """Returns (context_parts, searches_used, sources_used). All I/O in parallel."""
    t0 = time.perf_counter()
    context: List[str] = []
    sources: List[str] = []
    website = _resolve_website(p)
    queries = _build_conditional_queries(p)
    searches_used = len(queries)

    futures = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        if website:
            futures["website"] = ex.submit(fetch_website_context, website)
        futures["wiki"] = ex.submit(wikipedia_summary, p.name.strip())
        if queries:
            futures["serper"] = ex.submit(serper_search, queries, 5)

        for key, fut in futures.items():
            try:
                result = fut.result()
            except Exception:
                continue

            if key == "website":
                path_label, text = result
                if text:
                    context.append(f"Company website ({path_label}):\n{text}")
                    sources.append(f"website{path_label}")
            elif key == "wiki" and result:
                context.append(f"Wikipedia:\n{result[:2000]}")
                sources.append("wikipedia")
            elif key == "serper" and result:
                hits = result
                snippets = [f"- {h['snippet']} ({h['link']})" for h in hits if h.get("snippet")]
                if snippets:
                    context.append("Search results:\n" + "\n".join(snippets[:8]))
                    sources.append(f"serper({searches_used}q)")

    _log_timing("gather_context", t0)
    return context, searches_used, sources


def _template_fallback(p: DescriptionRequest) -> str:
    name = p.name.strip()
    ownership = (p.ownership_type or "private").strip().lower()
    sectors = _format_sectors(p.sectors)
    opening = f"{name} is a {ownership} {sectors.lower() if sectors else ''} company".replace("  ", " ")
    if p.hq and p.hq.strip():
        opening += f" headquartered in {normalize_hq(p.hq.strip())}"
    if p.year_founded is not None:
        opening += f", founded in {p.year_founded}"
    opening += "."
    acquisition = format_acquisition_sentence(p)
    if acquisition:
        opening += f" {acquisition}"
    if p.ceo_name and p.ceo_name.strip():
        opening += f" {p.ceo_name.strip()} serves as CEO."
    return opening


def _fast_description(p: DescriptionRequest) -> str:
    structured_lines = [f"Company name: {p.name.strip()}"]
    if p.hq and p.hq.strip():
        structured_lines.append(f"Headquarters: {normalize_hq(p.hq.strip())}")
    if p.year_founded is not None:
        structured_lines.append(f"Year founded: {p.year_founded}")
    if p.sectors:
        structured_lines.append(f"Sectors: {_format_sectors(p.sectors)}")
    if p.ownership_type and p.ownership_type.strip():
        structured_lines.append(f"Ownership type: {p.ownership_type.strip()}")
    if p.ceo_name and p.ceo_name.strip():
        structured_lines.append(f"CEO: {p.ceo_name.strip()}")
    for ev in p.corporate_events[:3]:
        line = _format_corporate_event_line(ev)
        if line:
            structured_lines.append(f"Verified corporate event: {line}")

    prompt = FAST_PROMPT_TEMPLATE.format(
        company_name=p.name.strip(),
        structured="\n".join(structured_lines),
    )
    result = openrouter_chat(MODEL_PRIMARY, prompt, f"desc-fast:{p.company_id}")
    if result and len(result.strip()) >= 30:
        return _clean_description(result)
    return _template_fallback(p)


def generate(p: DescriptionRequest) -> DescriptionResponse:
    mode = (p.mode or "rich").lower()
    t0 = time.perf_counter()
    try:
        if mode == "fast":
            desc = _fast_description(p)
            _log_timing(f"fast company_id={p.company_id}", t0)
            return DescriptionResponse(company_id=p.company_id, description=desc, mode="fast")

        context, searches_used, sources = _gather_context(p)

        if not context and _is_well_hydrated(p):
            context = [verified_block(p)]
            sources.append("xano_verified")

        if not context:
            desc = _fast_description(p)
            _log_timing(f"rich→fast fallback company_id={p.company_id}", t0)
            return DescriptionResponse(
                company_id=p.company_id,
                description=desc,
                mode="fast",
                searches_used=searches_used,
                sources_used=sources,
            )

        prompt = RICH_PROMPT_TEMPLATE.format(
            company_name=p.name.strip(),
            verified_block=verified_block(p),
            source_material="\n\n".join(context)[:7000],
        )
        t_llm = time.perf_counter()
        result = openrouter_chat(MODEL_PRIMARY, prompt, f"desc-rich:{p.company_id}")
        _log_timing("llm_primary", t_llm)

        if result and len(result.strip()) >= 60:
            _log_timing(f"rich company_id={p.company_id}", t0)
            return DescriptionResponse(
                company_id=p.company_id,
                description=_clean_description(result),
                mode="rich",
                searches_used=searches_used,
                sources_used=sources,
            )

        t_fb = time.perf_counter()
        result = openrouter_chat(MODEL_FALLBACK, prompt, f"desc-rich-fb:{p.company_id}") or ""
        _log_timing("llm_fallback", t_fb)

        if result and len(result.strip()) >= 60:
            _log_timing(f"rich(fb) company_id={p.company_id}", t0)
            return DescriptionResponse(
                company_id=p.company_id,
                description=_clean_description(result),
                mode="rich",
                searches_used=searches_used,
                sources_used=sources,
            )

        _log_timing(f"template fallback company_id={p.company_id}", t0)
        return DescriptionResponse(
            company_id=p.company_id,
            description=_template_fallback(p),
            mode="fast",
            searches_used=searches_used,
            sources_used=sources,
        )
    except Exception as exc:
        traceback.print_exc()
        return DescriptionResponse(
            company_id=p.company_id,
            description=_template_fallback(p),
            mode="fast",
            error=str(exc),
        )
