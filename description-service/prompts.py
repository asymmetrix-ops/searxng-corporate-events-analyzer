from typing import List

from description_style import DESCRIPTION_PROMPT_TEMPLATE
from schemas import CorporateEventIn, DescriptionRequest

_COUNTRY_ALIASES = {
    "united states": "USA",
    "united states of america": "USA",
    "us": "USA",
    "u.s.": "USA",
    "u.s.a.": "USA",
    "united kingdom": "UK",
    "great britain": "UK",
    "england": "UK",
    "scotland": "UK",
    "wales": "UK",
    "united arab emirates": "UAE",
}


def normalize_hq(hq: str) -> str:
    """
    Collapse redundant HQ strings, e.g. 'New York, New York, United States' → 'New York, USA'.
    """
    text = (hq or "").strip()
    if not text:
        return ""

    parts = [p.strip() for p in text.split(",") if p.strip()]
    if not parts:
        return text

    if len(parts) >= 2:
        last_key = parts[-1].lower()
        if last_key in _COUNTRY_ALIASES:
            parts[-1] = _COUNTRY_ALIASES[last_key]

    deduped = [parts[0]]
    for part in parts[1:]:
        if part.lower() != deduped[-1].lower():
            deduped.append(part)

    if len(deduped) >= 3 and deduped[0].lower() == deduped[1].lower():
        deduped = [deduped[0], *deduped[2:]]
    elif len(deduped) == 2 and deduped[0].lower() == deduped[1].lower():
        return deduped[0]

    return ", ".join(deduped)


def _format_sectors(sectors: List[str]) -> str:
    cleaned = [s.strip() for s in sectors if s and s.strip()]
    if not cleaned:
        return ""
    if len(cleaned) == 1:
        return cleaned[0]
    if len(cleaned) == 2:
        return f"{cleaned[0]} and {cleaned[1]}"
    return ", ".join(cleaned[:-1]) + f", and {cleaned[-1]}"


def _format_deal_value(ev: CorporateEventIn) -> str:
    if ev.deal_value_m is not None:
        cur = (ev.deal_value_currency or "USD").strip()
        return f"{cur} {ev.deal_value_m:g}m"
    if ev.enterprise_value_m is not None:
        return f"EV {ev.enterprise_value_m:g}m"
    return ""


def _format_corporate_event_line(ev: CorporateEventIn) -> str:
    acquirers = [n for n in (ev.acquirer_names or []) if n.strip()]
    if not acquirers:
        acquirers = [n for n in (ev.counterparty_names or []) if n.strip()]
    bits = []
    if ev.deal_type:
        bits.append(ev.deal_type.strip())
    if acquirers:
        bits.append(f"acquirer: {', '.join(acquirers[:3])}")
    if ev.announcement_date:
        bits.append(f"date: {ev.announcement_date}")
    value = _format_deal_value(ev)
    if value:
        bits.append(f"purchase price: {value}")
    if ev.description and not acquirers:
        bits.append(ev.description[:120])
    return ", ".join(bits)


def format_acquisition_sentence(p: DescriptionRequest) -> str:
    """Build a fallback acquisition clause from verified corporate events."""
    for ev in p.corporate_events[:3]:
        acquirers = [n.strip() for n in (ev.acquirer_names or []) if n and n.strip()]
        if not acquirers:
            acquirers = [n.strip() for n in (ev.counterparty_names or []) if n and n.strip()]
        if not acquirers:
            continue
        acquirer = ", ".join(acquirers[:2])
        date = (ev.announcement_date or "").strip()
        value = _format_deal_value(ev)
        clause = f"The company was acquired by {acquirer}"
        if date:
            clause += f" on {date}"
        if value:
            clause += f" for {value}"
        return clause + "."
    return ""


def verified_block(p: DescriptionRequest) -> str:
    lines = ["**Company Details (verified database)**", f"- Company name: {p.name.strip()}"]
    if p.hq and p.hq.strip():
        lines.append(f"- Headquarters: {normalize_hq(p.hq.strip())}")
    if p.year_founded is not None:
        lines.append(f"- Year founded: {p.year_founded}")
    if p.sectors:
        lines.append(f"- Primary sectors: {_format_sectors(p.sectors)}")
    if p.ownership_type and p.ownership_type.strip():
        lines.append(f"- Ownership status: {p.ownership_type.strip()}")
    if p.ceo_name and p.ceo_name.strip():
        lines.append(f"- CEO: {p.ceo_name.strip()}")
    investors = [i.strip() for i in (p.investors or []) if i and i.strip()]
    if investors:
        lines.append(f"- Known investors: {', '.join(investors[:8])}")
    if p.corporate_events:
        for ev in p.corporate_events[:5]:
            line = _format_corporate_event_line(ev)
            if line:
                lines.append(f"- Verified corporate event: {line}")
    return "\n".join(lines)


RICH_PROMPT_TEMPLATE = DESCRIPTION_PROMPT_TEMPLATE


FAST_PROMPT_TEMPLATE = """You are a financial analyst writing company profiles for a professional M&A intelligence platform.

TASK: Convert the structured fields below into a company profile for "{company_name}". Use ONLY those fields. Do NOT invent, infer, or add any other facts.

STRICT RULES:
- Every sentence must map directly to one or more provided fields.
- Do NOT describe products, services, customers, datasets, markets, or business activities beyond naming the provided sector labels.
- Do NOT add operating financials, employee count, investors, or fundraising.
- Include verified acquisition (acquirer, date, purchase price) only when provided in structured corporate event fields.
- Objective, neutral tone. No marketing language or superlatives.
- If a field is missing from the structured data, omit that topic entirely.
- Do NOT mention websites or URLs.
- For headquarters: never repeat city/state/country (wrong: "New York, New York, United States"; correct: "New York, USA").

OUTPUT FORMAT:
- Single paragraph, 35–70 words.
- No section headers, labels, or bullet points.

STRUCTURED COMPANY DATA:
{structured}
"""
