"""
Smart Enrich helpers — robust page fetching + exhaustive investor extraction.

Used by /smart_enrich_event in server.py.

fetch_page_text(url): tries direct GET -> Scrapfly (JS render + anti-bot) -> Jina reader
  (last resort; the public press-release URL is sent to r.jina.ai; disable with
  SMART_ENRICH_JINA=0). Detects bot-wall / empty JS shells and falls through.
ai_extract_investors(text, url): dedicated, chunked pass so long investor lists
  (10+ names) are not truncated by the single-shot event extraction.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

MAX_TEXT_CHARS = 40000
MIN_USEFUL_CHARS = 400

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
_HEADERS = {
    "User-Agent": _UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
_BLOCK_MARKERS = (
    "just a moment", "enable javascript", "access denied", "attention required",
    "verify you are human", "captcha", "are you a robot", "request blocked",
    "pardon our interruption", "unusual traffic",
)


def normalize_url(url: str) -> str:
    url = (url or "").strip().strip("<>\"' ")
    if not url:
        return ""
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        url = "https://" + url.lstrip("/")
    return url


def html_to_text(html: str) -> str:
    """Readable text from HTML: drop chrome, prefer <article>/<main>."""
    soup = BeautifulSoup(html or "", "html.parser")
    for tag in soup(["script", "style", "noscript", "nav", "footer", "header", "aside", "form", "svg", "iframe"]):
        tag.decompose()
    node = soup.find("article") or soup.find("main") or soup.body or soup
    text = node.get_text(" ", strip=True)
    # If the article node is tiny but the page has more, fall back to the whole body.
    if len(text) < MIN_USEFUL_CHARS and soup.body is not None:
        text = soup.body.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text)


def _looks_blocked(text: str) -> bool:
    low = (text or "")[:1500].lower()
    return len(text or "") < 1500 and any(m in low for m in _BLOCK_MARKERS)


def _direct(url: str) -> Optional[str]:
    try:
        r = requests.get(url, headers=_HEADERS, timeout=20, allow_redirects=True)
        if r.ok and r.text:
            ctype = (r.headers.get("content-type") or "").lower()
            if "pdf" in ctype:
                return None
            return html_to_text(r.text)
        print(f"[smart_enrich] direct GET {r.status_code} for {url[:100]}", flush=True)
    except Exception as e:
        print(f"[smart_enrich] direct GET error: {e}", flush=True)
    return None


def _scrapfly(url: str) -> Optional[str]:
    key = os.getenv("SCRAPFLY_KEY", "").strip()
    if not key:
        return None
    try:
        r = requests.get(
            "https://api.scrapfly.io/scrape",
            params={"key": key, "url": url, "render_js": "true", "asp": "true",
                    "country": "us", "rendering_wait": 2000},
            timeout=90,
        )
        if r.ok:
            html = (r.json().get("result") or {}).get("content") or ""
            if html:
                return html_to_text(html)
        print(f"[smart_enrich] Scrapfly {r.status_code}: {r.text[:150]}", flush=True)
    except Exception as e:
        print(f"[smart_enrich] Scrapfly error: {e}", flush=True)
    return None


def _jina(url: str) -> Optional[str]:
    if os.getenv("SMART_ENRICH_JINA", "1").strip() == "0":
        return None
    try:
        r = requests.get(f"https://r.jina.ai/{url}", headers={"Accept": "text/plain", "User-Agent": _UA}, timeout=45)
        if r.ok and r.text:
            return re.sub(r"\s+", " ", r.text)
        print(f"[smart_enrich] Jina reader {r.status_code}", flush=True)
    except Exception as e:
        print(f"[smart_enrich] Jina reader error: {e}", flush=True)
    return None


def fetch_page_text(url: str) -> Tuple[str, str]:
    """Return (text, method). text is '' when every method failed."""
    url = normalize_url(url)
    if not url or not urlparse(url).netloc:
        return "", "invalid_url"
    for name, fn in (("direct", _direct), ("scrapfly", _scrapfly), ("jina", _jina)):
        text = fn(url)
        if text and len(text) >= MIN_USEFUL_CHARS and not _looks_blocked(text):
            print(f"[smart_enrich] fetched via {name}: {len(text)} chars", flush=True)
            return text[:MAX_TEXT_CHARS], name
        if text:
            print(f"[smart_enrich] {name} gave unusable page ({len(text)} chars); trying next", flush=True)
    return "", "failed"


# --------------------------------------------------------------------------- LLM helpers

def parse_json_loose(raw: str) -> Any:
    """Parse JSON from an LLM reply, tolerating code fences and surrounding prose."""
    if not raw:
        return None
    s = raw.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I).strip()
    for candidate in (s,):
        try:
            return json.loads(candidate)
        except Exception:
            pass
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = s.find(opener), s.rfind(closer)
        if i != -1 and j > i:
            try:
                return json.loads(s[i:j + 1])
            except Exception:
                continue
    return None


def _chunks(text: str, size: int = 12000, overlap: int = 800) -> List[str]:
    if len(text) <= size:
        return [text]
    out, i = [], 0
    while i < len(text):
        out.append(text[i:i + size])
        i += size - overlap
    return out


_INVESTOR_PROMPT = """Extract EVERY investor / funder named in this press release text. Be exhaustive: lists of 10, 20 or more investors are common and ALL must be returned.
Include: lead investors, co-investors, new AND existing/returning investors, angels (named individuals investing), corporate venture arms, funds, family offices, banks/lenders in debt rounds.
Names appear in sentences like "led by A", "with participation from B, C and D", "including E", "alongside F", "joined by G", "existing investors H and I", quotes ("we welcome X, Y and Z"), boilerplate and captions. Names before "and others"/"among others" are still valid.
Do NOT include: the company raising the money, law firms, advisors, press contacts, journalists.
Return ONLY a minified JSON array, no prose: [{{"name":"","role":"lead|participant|existing|unspecified","is_person":false}}]
Return [] if no investors are named.

Text:
\"\"\"{chunk}\"\"\"
"""


def ai_extract_investors(text: str, url: str, chat) -> List[Dict[str, Any]]:
    """Dedicated chunked investor pass. `chat` = openrouter_chat(model, prompt, title, timeout)."""
    if not text:
        return []
    found: Dict[str, Dict[str, Any]] = {}
    for idx, chunk in enumerate(_chunks(text)):
        raw = ""
        for _ in range(2):  # one retry on empty/unparseable reply
            raw = chat("openai/gpt-4o-mini", _INVESTOR_PROMPT.format(chunk=chunk), f"smart-enrich-investors-{idx}", 60)
            data = parse_json_loose(raw)
            if isinstance(data, list):
                break
            data = None
        for item in data or []:
            if not isinstance(item, dict):
                continue
            name = re.sub(r"\s+", " ", str(item.get("name") or "")).strip(" .,;")
            if len(name) < 2 or name.lower() in {"others", "and others", "existing investors", "new investors"}:
                continue
            key = re.sub(r"[^a-z0-9]", "", name.lower())
            if key and key not in found:
                found[key] = {
                    "name": name,
                    "role": "Investor" + (f" ({item.get('role')})" if item.get("role") not in (None, "", "unspecified") else ""),
                    "website": "",
                    "linkedin": "",
                }
    return list(found.values())


def merge_counterparties(*lists: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Union by normalised name; first occurrence wins but fills empty fields from later ones."""
    merged: Dict[str, Dict[str, Any]] = {}
    for lst in lists:
        for cp in lst or []:
            if not isinstance(cp, dict):
                continue
            name = (cp.get("name") or cp.get("company_name") or "").strip()
            key = re.sub(r"[^a-z0-9]", "", name.lower())
            if not key:
                continue
            if key not in merged:
                merged[key] = dict(cp)
            else:
                for k, v in cp.items():
                    if v and not merged[key].get(k):
                        merged[key][k] = v
    return list(merged.values())
