"""
MCP (Model Context Protocol) implementation detector — single-company scan.

Staged, cost-optimised pipeline:
  Stage 0: free screen (plain HTTP, homepage + /integrations) — most companies exit here as "no"
  Stage 1: follow discovered MCP-relevant links; fast-path confirm on strong on-domain evidence
  Stage 2: Serper.dev search (1 query) only if site was unreachable/blocked or signal is weak
  Stage 3: LLM judge only on ambiguous evidence
"""

from __future__ import annotations

import json
import os
import re
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup

from llm_profiles import MODEL_MCP_JUDGE, MODEL_MCP_JUDGE_FALLBACK
from searxng_analyzer import openrouter_chat

SCRAPFLY_KEY = os.getenv("SCRAPFLY_KEY", "").strip()

# TODO: rotate this key before any prod/shared-repo use — it lives in chat history
SERPER_KEY = os.getenv("SERPER_KEY", "").strip() or "29686a327453b57a13a66a0add453622b3cfd0f9"
SERPER_URL = "https://google.serper.dev/search"

_MCP_POSITIVE_PATTERNS = [
    r"model\s+context\s+protocol",
    r"\bMCP\s+server\b",
    r"mcp[\-_]?server",
    r"mcp[\-_]?tool",
    r"claude\s+mcp",
    r"anthropic\s+mcp",
    r"implement(?:s|ed|ing)?\s+mcp",
    r"launch(?:es|ed|ing)?\s+mcp",
    r"built?\s+(?:an?\s+)?mcp",
    r"mcp\s+integration",
    r"mcp\s+plugin",
    r"mcp\s+connector",
    r"remote\s+mcp",
    r"mcp[\-_]?compatible",
]
_MCP_COMPILED = [re.compile(p, re.IGNORECASE) for p in _MCP_POSITIVE_PATTERNS]

_STRONG_MCP_COMPILED = [
    re.compile(r"model\s+context\s+protocol", re.I),
    re.compile(r"\bMCP\s+server\b", re.I),
    re.compile(r"mcp\s+integration", re.I),
    re.compile(r"mcp\s+connector", re.I),
]

_LINK_MCP_KEYWORDS = ["mcp", "model-context", "model_context"]
_LINK_SECONDARY_KEYWORDS = ["integration", "connector", "plugin", "marketplace", "ecosystem"]

_UA_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


# ---------------------------------------------------------------------------
# Fetching: plain requests first, Scrapfly only as fallback
# ---------------------------------------------------------------------------

def _fetch_plain(url: str, timeout: int = 16) -> Tuple[str, bool]:
    """Return (html, reachable). reachable=False means network/block failure, not empty page."""
    try:
        resp = requests.get(url, timeout=timeout, headers=_UA_HEADERS)
        if resp.status_code == 200:
            return resp.text, True
        if resp.status_code in (403, 429, 503):
            return "", False  # bot-blocked — plain fetch can't conclude anything
        return "", True  # 404 etc. — page genuinely absent, that's a valid answer
    except Exception:
        return "", False


def _fetch_scrapfly(url: str) -> str:
    if not SCRAPFLY_KEY:
        return ""
    try:
        resp = requests.post(
            "https://api.scrapfly.io/scrape",
            params={"key": SCRAPFLY_KEY, "url": url, "render_js": "false"},
            timeout=40,
        )
        if resp.status_code == 200:
            return resp.json().get("result", {}).get("content", "")
        return ""
    except Exception:
        return ""


def _fetch_html(url: str) -> Tuple[str, bool]:
    """Plain first; Scrapfly fallback when blocked or page looks like a JS shell."""
    html, reachable = _fetch_plain(url)
    if not reachable or (html and len(html) < 800):
        sf = _fetch_scrapfly(url)
        if sf:
            return sf, True
        return html, reachable
    return html, reachable


def _html_to_text(html: str, max_chars: int = 3000) -> str:
    try:
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style"]):
            tag.decompose()
        return " ".join(soup.get_text(" ", strip=True).split())[:max_chars]
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Signal helpers
# ---------------------------------------------------------------------------

def _text_has_mcp_signal(text: str) -> bool:
    return any(p.search(text) for p in _MCP_COMPILED)


def _is_strong_domain_mcp_hit(url: str, text: str, domain: str) -> bool:
    if not domain or domain not in url.lower() or "linkedin.com" in url.lower():
        return False
    return any(p.search(text) for p in _STRONG_MCP_COMPILED)


def _extract_domain(website: str) -> str:
    domain = re.sub(r"https?://(?:www\.)?", "", website.strip()).rstrip("/").split("/")[0]
    return domain.lower() if domain else ""


def _normalize_site_base(website: str) -> str:
    domain = _extract_domain(website)
    if not domain:
        return ""
    w = website.strip()
    if w.startswith("http"):
        match = re.match(r"(https?://[^/]+)", w, re.I)
        return match.group(1) if match else f"https://{domain}"
    return f"https://{domain}"


def _extract_linkedin_slug(linkedin: str) -> str:
    match = re.search(r"linkedin\.com/(?:company|school)/([a-z0-9_-]+)", linkedin, re.I)
    return match.group(1).lower() if match else ""


def _extract_candidate_links(html: str, base: str, domain: str) -> Tuple[List[str], List[str]]:
    """Return (mcp_links, secondary_links) worth following from a page."""
    mcp_links: List[str] = []
    secondary_links: List[str] = []
    seen: set[str] = set()
    try:
        soup = BeautifulSoup(html, "html.parser")
        for a_tag in soup.find_all("a", href=True):
            href = a_tag.get("href", "").strip()
            if not href or href.startswith(("#", "mailto:", "javascript:")):
                continue
            if href.startswith("/"):
                url = base.rstrip("/") + href.split("?")[0].split("#")[0]
            elif href.startswith("http") and domain in href.lower():
                url = href.split("?")[0].split("#")[0]
            else:
                continue
            if url in seen:
                continue
            seen.add(url)
            ul = url.lower()
            if any(kw in ul for kw in _LINK_MCP_KEYWORDS):
                mcp_links.append(url)
            elif any(kw in ul for kw in _LINK_SECONDARY_KEYWORDS):
                secondary_links.append(url)
    except Exception:
        pass
    return mcp_links, secondary_links


# ---------------------------------------------------------------------------
# Stage 0: free screen
# ---------------------------------------------------------------------------

def _free_screen(website: str) -> Dict[str, Any]:
    """Fetch homepage + /integrations with plain requests only ($0)."""
    base = _normalize_site_base(website)
    domain = _extract_domain(website)
    out: Dict[str, Any] = {
        "reachable": False,
        "text_signal": False,
        "strong_pages": [],
        "mcp_links": [],
        "secondary_links": [],
    }
    if not base:
        return out

    screen_urls = [base, base.rstrip("/") + "/integrations"]

    def _do(url: str) -> Tuple[str, str, bool]:
        html, reachable = _fetch_plain(url)
        return url, html, reachable

    with ThreadPoolExecutor(max_workers=2) as executor:
        for url, html, reachable in executor.map(_do, screen_urls):
            if reachable:
                out["reachable"] = True
            if not html:
                continue
            text = _html_to_text(html)
            if text and _text_has_mcp_signal(text):
                out["text_signal"] = True
                if _is_strong_domain_mcp_hit(url, text, domain):
                    out["strong_pages"].append((url, text))
            mcp_links, sec_links = _extract_candidate_links(html, base, domain)
            out["mcp_links"].extend(mcp_links)
            out["secondary_links"].extend(sec_links)

    out["mcp_links"] = list(dict.fromkeys(out["mcp_links"]))
    out["secondary_links"] = list(dict.fromkeys(out["secondary_links"]))
    return out


# ---------------------------------------------------------------------------
# Stage 1: follow candidate links
# ---------------------------------------------------------------------------

def _follow_candidates(urls: List[str], max_hits: int = 3) -> List[Tuple[str, str]]:
    """Fetch candidate URLs (plain-first, Scrapfly fallback); return pages with MCP signal."""
    if not urls:
        return []

    def _do(url: str) -> Optional[Tuple[str, str]]:
        html, _ = _fetch_html(url)
        if not html:
            return None
        text = _html_to_text(html)
        return (url, text) if text and _text_has_mcp_signal(text) else None

    hits: List[Tuple[str, str]] = []
    with ThreadPoolExecutor(max_workers=min(len(urls), 4)) as executor:
        futures = {executor.submit(_do, u): u for u in urls}
        for future in as_completed(futures):
            hit = future.result()
            if hit:
                hits.append(hit)
                if len(hits) >= max_hits:
                    for pending in futures:
                        pending.cancel()
                    break
    return hits


# ---------------------------------------------------------------------------
# Stage 2: Serper.dev search (single query)
# ---------------------------------------------------------------------------

def serper_search(queries: List[str], num_results: int = 5) -> List[Dict[str, Any]]:
    """Serper.dev Google search — returns [{'snippet': ..., 'link': ...}]."""
    if not SERPER_KEY:
        return []

    def _one(query: str) -> List[Dict[str, Any]]:
        try:
            resp = requests.post(
                SERPER_URL,
                headers={"X-API-KEY": SERPER_KEY, "Content-Type": "application/json"},
                json={"q": query, "num": num_results},
                timeout=20,
            )
            if resp.status_code != 200:
                return []
            return [
                {"snippet": item.get("snippet", ""), "link": item.get("link", "")}
                for item in resp.json().get("organic", [])
            ]
        except Exception:
            return []

    if len(queries) == 1:
        return _one(queries[0])
    results: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=min(len(queries), 4)) as executor:
        for batch in executor.map(_one, queries):
            results.extend(batch)
    return results


def _search_fallback(company_name: str, website: str, linkedin: str) -> List[Dict[str, Any]]:
    domain = _extract_domain(website)
    if domain:
        query = (
            f'site:{domain} ("model context protocol" OR "MCP server" '
            f'OR "MCP integration" OR inurl:mcp)'
        )
    else:
        slug = _extract_linkedin_slug(linkedin)
        if slug:
            query = f'site:linkedin.com/company/{slug} "model context protocol" OR "MCP server"'
        elif linkedin.strip():
            query = f'site:linkedin.com/company "{company_name}" "model context protocol" OR "MCP server"'
        else:
            return []
    return serper_search([query], num_results=5)


def _collect_search_hits(search_results: List[Dict[str, Any]]) -> Tuple[List[str], List[str]]:
    snippets: List[str] = []
    urls: List[str] = []
    for hit in search_results:
        snippet = hit.get("snippet", "")
        link = hit.get("link", "")
        if snippet:
            snippets.append(snippet)
        if link:
            urls.append(link)
    return snippets, urls


# ---------------------------------------------------------------------------
# Stage 3: LLM judge
# ---------------------------------------------------------------------------

def _parse_llm_judgment(raw: str) -> Dict[str, Any]:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        parts = cleaned.split("```")
        cleaned = parts[1] if len(parts) > 1 else cleaned
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
    cleaned = cleaned.strip()
    try:
        parsed = json.loads(cleaned)
        return {
            "result": parsed.get("result", "unconfirmed"),
            "confidence": float(parsed.get("confidence", 0.0)),
            "reasoning": str(parsed.get("reasoning", "")),
            "source_url": str(parsed.get("source_url", "")),
        }
    except Exception:
        return {"result": "unconfirmed", "confidence": 0.0, "reasoning": raw[:200], "source_url": ""}


def _llm_judge(company_name: str, context: str) -> Dict[str, Any]:
    prompt = f"""You are an analyst determining whether a company has implemented an MCP (Model Context Protocol) server.

MCP (Model Context Protocol) is a standard by Anthropic that allows AI assistants like Claude to connect to external data sources and tools via a standardised server interface.

COUNTS as evidence of implementation (must be about {company_name} itself):
- A public GitHub repository containing an MCP server built by {company_name} for their own product/API
- An official announcement, blog post, or press release from {company_name} about launching their MCP server
- Documentation pages on {company_name}'s own domain describing how to use their MCP server
- Official product or solution landing pages on {company_name}'s site advertising their MCP server/integration
- Dedicated MCP subdomains (e.g. mcp.{company_name.lower().replace(' ','')}.com) or listings in MCP directories

Does NOT count as evidence — answer "no" or "unconfirmed" if evidence is only:
- A LinkedIn post or article written BY an employee of {company_name} that discusses MCP in general or praises another company's MCP server
- An employee profile showing someone at {company_name} also works at (or previously worked at) a different company that has an MCP server
- A snippet where {company_name} appears alongside MCP only because of a shared LinkedIn feed, mutual connection, or job listing
- A generic industry article about MCP trends that happens to mention {company_name} without describing their own implementation
- A third-party tool that uses MCP to connect to many companies' APIs (not specific to {company_name})

Company: {company_name}

Evidence to evaluate:
{context[:4000]}

Respond ONLY with minified JSON (no code fences):
{{"result":"yes|no|unconfirmed","confidence":0.0,"reasoning":"one sentence","source_url":"best URL or empty string"}}

- "yes" = clear evidence of {company_name}'s own MCP server/integration published by the company or a credible third party
- "no" = no direct evidence found, or evidence only shows indirect associations (other companies, employee opinions, general MCP discussion)
- "unconfirmed" = genuinely ambiguous — some signal but not enough to confirm or deny
"""
    raw = openrouter_chat(MODEL_MCP_JUDGE, prompt, f"mcp-judge-{company_name[:32]}")
    if not raw or len(raw.strip()) < 10:
        raw = openrouter_chat(
            MODEL_MCP_JUDGE_FALLBACK, prompt, f"mcp-judge-fallback-{company_name[:32]}"
        ) or ""
    if not raw:
        return {"result": "unconfirmed", "confidence": 0.0, "reasoning": "LLM unavailable", "source_url": ""}
    return _parse_llm_judgment(raw)


def _apply_judgment(result: Dict[str, Any], judgment: Dict[str, Any]) -> None:
    result["confidence"] = judgment["confidence"]
    result["reasoning"] = judgment["reasoning"]
    result["mcp_source_url"] = judgment["source_url"]
    if judgment["result"] == "yes" and judgment["confidence"] >= 0.75:
        result["mcp_status"] = "confirmed"
        result["has_mcp"] = True
        result["mcp_confirmed_date"] = date.today().isoformat()
    elif judgment["result"] == "yes" and judgment["confidence"] >= 0.45:
        result["mcp_status"] = "unconfirmed"
    elif judgment["result"] == "unconfirmed":
        result["mcp_status"] = "unconfirmed"
    else:
        result["mcp_status"] = "no"


def _apply_fast_path(result: Dict[str, Any], url: str, text: str) -> None:
    result["mcp_status"] = "confirmed"
    result["has_mcp"] = True
    result["mcp_source_url"] = url
    result["mcp_confirmed_date"] = date.today().isoformat()
    result["confidence"] = 0.85
    result["reasoning"] = f"Direct MCP evidence on company website ({url}); fast-path."
    result["raw_snippets"] = [text[:300]]


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def detect_mcp_for_company(
    company_id: int,
    company_name: str,
    website: str = "",
    linkedin: str = "",
    *,
    cheap_mode: bool = True,  # kept for signature compatibility; pipeline is always staged
) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "company_id": company_id,
        "company_name": company_name,
        "website": website,
        "mcp_status": "no",
        "has_mcp": False,
        "mcp_source_url": "",
        "mcp_confirmed_date": "",
        "confidence": 0.0,
        "reasoning": "",
        "raw_snippets": [],
        "stage_exited": "",
        "error": None,
    }

    domain = _extract_domain(website)
    if not domain and not linkedin.strip():
        result["reasoning"] = "Website or LinkedIn URL required"
        result["stage_exited"] = "input_invalid"
        return result

    try:
        # ---- Stage 0: free screen ($0) ----
        screen = _free_screen(website) if domain else {
            "reachable": False, "text_signal": False,
            "strong_pages": [], "mcp_links": [], "secondary_links": [],
        }

        if screen["strong_pages"]:
            url, text = screen["strong_pages"][0]
            _apply_fast_path(result, url, text)
            result["stage_exited"] = "screen_fast_path"
            return result

        if (
            domain
            and screen["reachable"]
            and not screen["text_signal"]
            and not screen["mcp_links"]
        ):
            result["reasoning"] = (
                "Homepage and /integrations reachable; no MCP text signals "
                "and no MCP-related links found — skipped deeper scan"
            )
            result["confidence"] = 0.7
            result["stage_exited"] = "screen_negative"
            return result

        # ---- Stage 1: follow candidate links ----
        candidates = screen["mcp_links"][:4] + screen["secondary_links"][:2]
        page_hits = _follow_candidates(candidates, max_hits=3)

        for url, text in page_hits:
            if _is_strong_domain_mcp_hit(url, text, domain):
                _apply_fast_path(result, url, text)
                result["stage_exited"] = "follow_fast_path"
                return result

        # ---- Stage 2: single Serper query, only when the site couldn't answer ----
        snippets: List[str] = []
        search_urls: List[str] = []
        need_search = (
            not screen["reachable"]
            or (not domain and linkedin.strip())
            or (screen["text_signal"] and not page_hits)
        )
        if need_search:
            search_results = _search_fallback(company_name, website, linkedin)
            snippets, search_urls = _collect_search_hits(search_results)

        snippet_signal = any(_text_has_mcp_signal(s) for s in snippets)
        url_signal = any(
            any(kw in u.lower() for kw in _LINK_MCP_KEYWORDS) for u in search_urls
        )
        if not page_hits and not snippet_signal and not url_signal:
            result["reasoning"] = (
                "No MCP signals after site screen"
                + (", link follow-up" if candidates else "")
                + (", and search fallback" if need_search else "")
            )
            result["stage_exited"] = "search_negative" if need_search else "follow_negative"
            return result

        # ---- Stage 3: LLM judge on ambiguous evidence ----
        result["raw_snippets"] = snippets[:10]
        context_parts = [f"Search snippet: {s}" for s in snippets[:6]]
        for url, text in page_hits:
            context_parts.append(f"\nSite page ({url}):\n{text}")
        if url_signal and search_urls:
            best = next(
                u for u in search_urls
                if any(kw in u.lower() for kw in _LINK_MCP_KEYWORDS)
            )
            page_html, _ = _fetch_html(best)
            page_text = _html_to_text(page_html)
            if page_text:
                context_parts.append(f"\nPage content from {best}:\n{page_text}")

        judgment = _llm_judge(company_name, "\n".join(context_parts))
        _apply_judgment(result, judgment)
        result["stage_exited"] = "llm"
        return result

    except Exception as exc:
        result["error"] = str(exc)
        result["stage_exited"] = "error"
        traceback.print_exc()
        return result