# jobscout_router.py
# Тестовый роутер для job-scout: HQ компании и discovery вакансий через Serper. 0 токенов LLM.
# Подключение в server.py (когда решим): app.include_router(jobscout_router, prefix="/api/jobscout")

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from serper_client import SERPER_URL, _serper_post, get_serper_api_key

router = APIRouter()

US_STATES = set(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split()
)
EUROPE = {
    "albania", "andorra", "austria", "belgium", "bosnia and herzegovina", "bulgaria", "croatia", "cyprus", "czech republic",
    "czechia", "denmark", "estonia", "finland", "france", "germany", "greece", "hungary", "iceland", "ireland", "italy",
    "latvia", "liechtenstein", "lithuania", "luxembourg", "malta", "moldova", "monaco", "montenegro", "netherlands",
    "north macedonia", "norway", "poland", "portugal", "romania", "serbia", "slovakia", "slovenia", "spain", "sweden",
    "switzerland", "ukraine",
}
UK = {"united kingdom", "uk", "england", "scotland", "wales", "northern ireland", "great britain"}
US = {"united states", "united states of america", "usa", "us", "u.s."}

US_STATE_NAMES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware", "florida", "georgia",
    "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine", "maryland",
    "massachusetts", "michigan", "minnesota", "mississippi", "missouri", "montana", "nebraska", "nevada", "new hampshire",
    "new jersey", "new mexico", "new york", "north carolina", "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania",
    "rhode island", "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont", "virginia", "washington",
    "west virginia", "wisconsin", "wyoming", "district of columbia",
}
_W = r"[A-Z][A-Za-z'-]+"
_PLACE = rf"{_W}(?:\s{_W}){{0,2}}(?:,\s*{_W}(?:\s{_W}){{0,2}}){{0,2}}"
HQ_SNIPPET_RES = [
    re.compile(rf"(?i:\b(?:headquartered|based)\s+in)\s+({_PLACE})"),
    re.compile(rf"(?i:\b(?:headquarters|HQ)\b\s*(?:is\s+)?(?:in|:)?)\s*({_PLACE})"),
]

ATS_DOMAINS = {
    "greenhouse": "boards.greenhouse.io",
    "lever": "jobs.lever.co",
    "ashby": "jobs.ashbyhq.com",
}


def classify_country(place: str) -> Dict[str, str]:
    """'San Francisco, CA, United States' -> {country, region}."""
    parts = [p.strip() for p in (place or "").split(",") if p.strip()]
    if not parts:
        return {"country": "", "region": "unknown"}
    last = parts[-1]
    # "GA Type" -> "GA": хвост сниппета мог прилипнуть к коду штата
    first_tok = last.split()[0] if last.split() else last
    if first_tok.upper() in US_STATES and len(first_tok) == 2 and first_tok.isupper() and len(parts) >= 2:
        return {"country": "United States", "region": "us"}
    if last.lower() in US_STATE_NAMES:
        return {"country": "United States", "region": "us"}
    key = re.sub(r"[^\w\s.]", " ", last).strip().lower()
    key = re.sub(r"\s+", " ", key)
    if key in US:
        return {"country": "United States", "region": "us"}
    if key in UK:
        return {"country": "United Kingdom", "region": "uk"}
    if key in EUROPE:
        return {"country": last, "region": "europe"}
    if len(parts) == 1:
        return {"country": "", "region": "unknown"}  # одно слово без страны (напр. "Atlanta") — не гадаем
    return {"country": last, "region": "other"}


def extract_hq(data: Dict[str, Any]) -> Dict[str, Any]:
    """HQ из ответа Serper: knowledgeGraph + все сниппеты, итог по большинству голосов (страна)."""
    cands: List[str] = []
    kg = data.get("knowledgeGraph") or {}
    for k, v in (kg.get("attributes") or {}).items():
        if "headquarter" in k.lower() and v:
            cands.append(str(v))
    for item in (data.get("organic") or [])[:6]:
        text = f"{item.get('title', '')}. {item.get('snippet', '')}"
        for rx in HQ_SNIPPET_RES:
            m = rx.search(text)
            if m:
                cands.append(m.group(1).strip())
                break
    votes: Dict[str, List[str]] = {}
    for c in cands:
        cls = classify_country(c)
        if cls["country"]:
            votes.setdefault(cls["country"], []).append(c)
    if not votes:
        return {"place": "", "votes": 0, "candidates": cands}
    country, places = max(votes.items(), key=lambda kv: len(kv[1]))
    return {"place": places[0], "votes": len(places), "candidates": cands}


class HQRequest(BaseModel):
    company: str


class DiscoverRequest(BaseModel):
    query: str
    ats: List[str] = ["greenhouse"]  # по 1 запросу Serper на каждый ATS
    days: int = 7
    num: int = 10


def _key() -> str:
    key = get_serper_api_key()
    if not key:
        raise HTTPException(status_code=503, detail="SERPER key not configured")
    return key


@router.post("/hq")
def company_hq(req: HQRequest):
    """HQ компании за 1 запрос Serper, без LLM."""
    data = _serper_post(SERPER_URL, _key(), {"q": f"{req.company} headquarters", "num": 6})
    if data.get("error"):
        raise HTTPException(status_code=502, detail=data["error"])
    hq = extract_hq(data)
    return {"company": req.company, **hq, **classify_country(hq["place"]), "serper_credits": 1, "llm_tokens": 0}


@router.post("/discover")
def discover(req: DiscoverRequest):
    """Свежие вакансии с карьерных страниц ATS по запросу, без LLM."""
    bad = [a for a in req.ats if a not in ATS_DOMAINS]
    if bad:
        raise HTTPException(status_code=400, detail=f"unknown ats: {bad}")
    tbs = "qdr:d" if req.days <= 1 else "qdr:w" if req.days <= 7 else "qdr:m"
    out: List[Dict[str, Optional[str]]] = []
    for ats in req.ats:
        q = f'site:{ATS_DOMAINS[ats]} "{req.query}" remote'
        data = _serper_post(SERPER_URL, _key(), {"q": q, "num": req.num, "tbs": tbs})
        if data.get("error"):
            raise HTTPException(status_code=502, detail=data["error"])
        for it in data.get("organic", []):
            link = it.get("link", "")
            m = re.search(rf"{re.escape(ATS_DOMAINS[ats])}/([^/?#]+)", link)
            out.append({"ats": ats, "slug": m.group(1) if m else None, "title": it.get("title", ""), "url": link,
                        "snippet": it.get("snippet", "")})
    return {"count": len(out), "jobs": out, "serper_credits": len(req.ats), "llm_tokens": 0}
