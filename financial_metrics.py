"""
financial_metrics.py
─────────────────────
Financial metrics analysis module for the SearXNG pipeline.

Provides:
search_financial_metrics(company_name, website) -> dict
"""

import os
import re
import json
import requests
from typing import Dict, List, Optional, Tuple
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from searxng_analyzer import openrouter_chat, get_openrouter_last_error
from serper_client import get_serper_api_key, serper_search_from_params

SERPER_KEY = get_serper_api_key()
from llm_profiles import DEEPSEEK_PRIMARY

_CURRENT_YEAR    = datetime.now().year
_STALE_THRESHOLD = _CURRENT_YEAR - 3
_GROWTH_DECAY    = 0.7
SCRAPFLY_KEY     = os.getenv("SCRAPFLY_KEY", "").strip()

# ─────────────────────────────────────────────────────────────
# Stage 8 revenue multiple lookup table (private companies only)
# ─────────────────────────────────────────────────────────────

_REVENUE_BANDS = [
    (0,        1), (1,        3), (3,        5), (5,       10),
    (10,      25), (25,      50), (50,     100), (100,    150),
    (150,    250), (250,    500), (500,   1000), (1000,  5000),
    (5000, 10000), (10000, 999999),
]

_GROWTH_BANDS = [
    (None,  0), (0,     5), (5,    10), (10,   15), (15,   20),
    (20,   25), (25,   30), (30,   35), (35,   40), (40,   45),
    (45,   50), (50,   55), (55,   60), (60,   65), (65,   70),
    (70,   75), (75,   80), (80,   85), (85,  999),
]

_MULTIPLES = [
    [1,    1.5,  2,    2.5,  3,    3.5,  3.5,  4,    4.5,  5,    5.5,  6,    6,    6.5,  7,    7.5,  8,    9,    10   ],
    [1.5,  2,    2.25, 2.75, 3.25, 3.75, 4.25, 4.75, 5.25, 5.75, 6.25, 7,    7.5,  8,    8.5,  9,    10,   11,   12   ],
    [2,    2.5,  3,    3.25, 3.5,  4,    4.5,  5,    5.5,  6,    6.75, 7.5,  8.25, 9,    9.5,  10,   11,   12,   13   ],
    [2.5,  3,    3.25, 4,    4.25, 4.5,  5,    5.5,  6,    6.5,  7.5,  8.5,  9.5,  10.5, 11.5, 12.5, 13.5, 14.5, 15.5 ],
    [2.5,  3.25, 3.5,  4.5,  5,    6.5,  7,    8,    9.5,  10.5, 11.5, 12.25,13,   13.75,14.5, 15.5, 16,   16.5, 17   ],
    [3,    3.5,  4,    5,    6,    7,    7.5,  8.5,  9.75, 11,   12,   13,   14,   14.75,15.5, 16.25,17,   17.75,18.25 ],
    [3,    3.75, 4.25, 5.5,  6.5,  7.5,  8,    9,    10,   11.5, 12.5, 13.5, 14.25,15,   15.75,16.5, 17.25,18,   18.75],
    [3,    4,    4.5,  6,    7,    8,    9,    9.75, 10.5, 12,   13,   13.75,14.5, 15.25,16,   16.75,17.5, 18.25,19   ],
    [3.5,  4.25, 4.5,  6.25, 7.25, 8.5,  9.25, 10,   11,   12.25,13.5, 14.5, 15.5, 16.5, 17.25,18,   18.75,19,   19.75],
    [3.5,  4.25, 4.75, 6.5,  7.5,  9,    9.5,  10.5, 11.5, 12.5, 13.75,15,   16,   17,   18,   18.75,19.5, 19.8, 20.5 ],
    [4,    4.5,  4.75, 6.75, 7.75, 9.25, 9.75, 10.75,12,   12.75,14,   15.25,16.5, 17.5, 18.5, 19.25,20,   20.75,21.5 ],
    [4,    4.5,  5,    7,    8,    9.5,  10,   11,   12.25,13,   14.25,15.5, 16.75,17.75,18.75,19.5, 20.25,21,   21.75],
    [4.25, 4.75, 5.25, 7.25, 8.5,  10,   11,   11.5, 12.5, 13.25,14.5, 15.75,17,   18,   19,   19.75,20,   21.25,22.5 ],
    [4.25, 5,    5.25, 7.5,  9,    11,   12,   12.5, 12.75,13.5, 15,   16,   17.25,18.25,19,   20,   21,   22,   23   ],
]


def _lookup_revenue_multiple(revenue_m: float, growth_pct: float) -> float:
    rev_idx = len(_REVENUE_BANDS) - 1
    for i, (lo, hi) in enumerate(_REVENUE_BANDS):
        if revenue_m < hi:
            rev_idx = i
            break
    growth_idx = len(_GROWTH_BANDS) - 1
    for i, (lo, hi) in enumerate(_GROWTH_BANDS):
        if lo is None:
            if growth_pct < 0:
                growth_idx = i
                break
        elif lo <= growth_pct < hi:
            growth_idx = i
            break
    return _MULTIPLES[rev_idx][growth_idx]


# ─────────────────────────────────────────────────────────────
# Serper parallel search
# ─────────────────────────────────────────────────────────────

def _fm_serper_query(params: dict) -> list:
    try:
        return serper_search_from_params(params, SERPER_KEY)
    except Exception as e:
        print(f"[FinMetrics] ⚠️  Serper error for '{params.get('q', '')[:60]}': {e}")
        return []


def _fm_parallel_search(query_configs: list, max_workers: int = 8) -> list:
    seen_urls: set = set()
    results: list = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_fm_serper_query, cfg): cfg for cfg in query_configs}
        for fut in as_completed(futures):
            for r in fut.result():
                url = r.get("link", "")
                if url and url not in seen_urls:
                    seen_urls.add(url)
                    results.append({
                        "title":   r.get("title", ""),
                        "snippet": r.get("snippet", ""),
                        "link":    url,
                    })
    return results


def _fm_merge_results(existing: list, new: list) -> list:
    seen = {r["link"] for r in existing if r.get("link")}
    merged = list(existing)
    for r in new:
        url = r.get("link", "")
        if url and url not in seen:
            seen.add(url)
            merged.append(r)
    return merged


_MIN_RESULTS_WARN = 8
_FALLBACK_THRESHOLD = 10


# ─────────────────────────────────────────────────────────────
# Full-page content fetcher (Scrapfly → direct GET → BS4 text)
# ─────────────────────────────────────────────────────────────

# Domains we skip — no useful financial prose
_SKIP_DOMAINS = {
    "youtube.com", "twitter.com", "x.com", "linkedin.com",
    "facebook.com", "instagram.com", "reddit.com", "tiktok.com",
    "wikipedia.org",  # too generic; snippets are enough
}

# Domain priority scores — higher = fetch first
_DOMAIN_SCORES: Dict[str, int] = {
    # Public company gold sources
    "sec.gov":              100,
    "macrotrends.net":       90,
    "stockanalysis.com":     85,
    "wisesheets.io":         80,
    "prnewswire.com":        80,
    "businesswire.com":      80,
    "globenewswire.com":     80,
    "ir.":                   75,   # investor-relations subdomain prefix
    "morningstar.com":       70,
    "fool.com":              65,
    "barrons.com":           65,
    "wsj.com":               65,
    "bloomberg.com":         65,
    # Private company gold sources
    "crunchbase.com":        90,
    "getlatka.com":          90,
    "pitchbook.com":         85,
    "techcrunch.com":        70,
    "venturebeat.com":       65,
    "sifted.eu":             60,
    "axios.com":             60,
}


def _domain_score(url: str) -> int:
    url_lower = url.lower()
    for domain, score in _DOMAIN_SCORES.items():
        if domain in url_lower:
            return score
    return 10  # unknown domain — low priority but still eligible


def _should_skip(url: str) -> bool:
    url_lower = url.lower()
    return any(d in url_lower for d in _SKIP_DOMAINS)


def _fm_fetch_page_text(url: str, max_chars: int = 5_000) -> Optional[str]:
    """
    Fetch a URL and return cleaned plain text (max_chars).
    Tries Scrapfly first (JS-rendered), falls back to direct GET.
    Returns None if fetch fails or text is too short to be useful.
    """
    from bs4 import BeautifulSoup

    html: Optional[str] = None

    # ── Scrapfly (renders JS, bypasses bot-protection) ──────────
    if SCRAPFLY_KEY:
        try:
            resp = requests.post(
                "https://api.scrapfly.io/scrape",
                params={"key": SCRAPFLY_KEY, "url": url, "render": "html", "country": "US"},
                json={"url": url, "format": "raw"},
                timeout=25,
            )
            if resp.status_code == 200:
                html = resp.json().get("result", {}).get("content", "")
                if html:
                    print(f"[FinMetrics] 🌐 Scrapfly fetched {len(html)} chars: {url[:80]}")
        except Exception as e:
            print(f"[FinMetrics] ⚠️  Scrapfly error ({url[:60]}): {e}")

    # ── Direct GET fallback ──────────────────────────────────────
    if not html:
        try:
            r = requests.get(
                url,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/120.0.0.0 Safari/537.36"
                    ),
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.5",
                },
                timeout=12,
                allow_redirects=True,
            )
            if r.ok:
                html = r.text
                print(f"[FinMetrics] 🌐 Direct GET fetched {len(html)} chars: {url[:80]}")
        except Exception as e:
            print(f"[FinMetrics] ⚠️  Direct GET error ({url[:60]}): {e}")

    if not html:
        return None

    # ── HTML → plain text ────────────────────────────────────────
    try:
        soup = BeautifulSoup(html, "html.parser")
        # Remove script/style noise
        for tag in soup(["script", "style", "nav", "footer", "header"]):
            tag.decompose()
        text = soup.get_text(" ", strip=True)
        # Collapse whitespace
        text = re.sub(r"\s{2,}", " ", text)
        text = text[:max_chars]
        if len(text) < 200:
            return None  # Too short — probably a paywall/captcha page
        return text
    except Exception as e:
        print(f"[FinMetrics] ⚠️  BS4 parse error ({url[:60]}): {e}")
        return None


def _fm_enrich_with_page_text(
    results: List[dict],
    ownership: str,
    company_name: str,
    n: int = 4,
    max_chars_per_page: int = 5_000,
) -> List[str]:
    """
    Pick the top-n highest-priority URLs from search results, fetch their full
    text, and return a list of formatted strings ready to append to snippets.
    Runs fetches in parallel (max 4 threads).
    """
    # Score and filter candidates
    candidates = [
        r for r in results
        if r.get("link") and not _should_skip(r["link"])
    ]
    candidates.sort(key=lambda r: _domain_score(r["link"]), reverse=True)
    top_urls = [r["link"] for r in candidates[:n]]

    if not top_urls:
        return []

    print(f"[FinMetrics] 📥 Full-page fetch: {len(top_urls)} URLs")
    for u in top_urls:
        print(f"[FinMetrics]   → {u[:100]}")

    enriched: List[str] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        future_to_url = {
            pool.submit(_fm_fetch_page_text, url, max_chars_per_page): url
            for url in top_urls
        }
        for fut in as_completed(future_to_url):
            url = future_to_url[fut]
            try:
                text = fut.result()
                if text:
                    # Reject pages that don't mention the company — likely wrong entity
                    company_first_word = company_name.lower().split()[0]
                    if len(company_first_word) > 3 and company_first_word not in text.lower():
                        print(
                            f"[FinMetrics] ⚠️  Page skipped — '{company_first_word}' not found "
                            f"in content: {url[:70]}"
                        )
                        continue
                    title = next(
                        (r["title"] for r in results if r.get("link") == url),
                        url,
                    )
                    enriched.append(
                        f"[FULL PAGE — {title}]\nURL: {url}\n{text}"
                    )
                    print(f"[FinMetrics] ✅ Page text: {len(text)} chars — {url[:70]}")
                else:
                    print(f"[FinMetrics] ⚠️  No usable text from {url[:70]}")
            except Exception as e:
                print(f"[FinMetrics] ⚠️  Fetch error ({url[:60]}): {e}")

    return enriched


# ─────────────────────────────────────────────────────────────
# Ownership resolution
# ─────────────────────────────────────────────────────────────

def ownership_label_to_bin(label: str) -> str:
    """Map Xano/UI ownership label to public vs private valuation branch."""
    low = (label or "").strip().lower()
    if low == "public" or "publicly traded" in low:
        return "public"
    return "private"


def _detect_ownership(company_name: str) -> str:
    """Serper fallback — detect public vs private. Requires strong listing signals."""
    try:
        results = serper_search_from_params({
            "q": f'"{company_name}" stock ticker NYSE NASDAQ IPO 10-K',
            "num": 5,
            "hl": "en",
            "gl": "us",
        }, SERPER_KEY)
        text = " ".join(
            r.get("snippet", "") + " " + r.get("title", "") for r in results
        ).lower()
        name_low = company_name.lower()

        strong_signals = (
            "nasdaq:", "nyse:", "nyse ", "nasdaq ",
            "publicly traded on", "listed on the nasdaq", "listed on the nyse",
            "ticker symbol:", "shares outstanding", "annual report on form 10-k",
            # Removed: " form 10-k", " form 10-q", " sec filing" — these appear in
            # M&A/SPAC filings that *mention* the target company, not list it.
        )
        if not any(kw in text for kw in strong_signals):
            return "private"

        # M&A/SPAC noise — company appears in acquisition filing, not as listed entity
        ma_noise = any(kw in text for kw in (
            f"acquisition of {name_low}", f"acquire {name_low}",
            f"merger with {name_low}", f"purchase of {name_low}",
            "business combination", "proposed transaction", "spac",
            "definitive agreement to acquire", "going private",
        ))

        crypto_noise = any(
            kw in text
            for kw in ("cryptocurrency", "crypto market", "bitcoin", "token price", "defi ")
        )
        company_in_listing_context = (
            name_low in text
            and any(kw in text for kw in (
                "nasdaq:", "nyse:", "publicly traded on",
                "listed on the nasdaq", "listed on the nyse",
            ))
            # Deliberately excludes "10-k" — that appears in M&A docs too
        )
        if (crypto_noise or ma_noise) and not company_in_listing_context:
            print(f"[FinMetrics] 🏷️  Ownership fallback: public signals ignored (crypto/M&A noise)")
            return "private"

        return "public"
    except Exception:
        pass
    return "private"


def _resolve_ownership_bin(
    company_name: str,
    ownership_hint: Optional[str] = None,
    ownership_label: Optional[str] = None,
) -> str:
    """Prefer caller/DB hint; Serper detection is last resort."""
    if ownership_hint in ("public", "private"):
        print(f"[FinMetrics] 🏷️  Ownership from DB/caller: {ownership_hint}"
            + (f" ({ownership_label})" if ownership_label else ""))
        return ownership_hint
    if ownership_label:
        resolved = ownership_label_to_bin(ownership_label)
        print(f"[FinMetrics] 🏷️  Ownership from label '{ownership_label}': {resolved}")
        return resolved
    resolved = _detect_ownership(company_name)
    print(f"[FinMetrics] 🏷️  Ownership from Serper fallback: {resolved}")
    return resolved


def _compute_private_ev(
    rev_m: float, rev_growth: float
) -> Tuple[float, float]:
    revenue_multiple = _lookup_revenue_multiple(float(rev_m), float(rev_growth))
    ev_m = round(float(rev_m) * revenue_multiple, 2)
    return revenue_multiple, ev_m


# ─────────────────────────────────────────────────────────────
# Search context builder
# ─────────────────────────────────────────────────────────────

def _build_search_query_sets(
    company_name: str,
    target_year: int,
    ownership: str,
) -> Tuple[list, list, list]:
    """
    Returns (primary, date_fallback, broad_fallback) query config lists.
    primary uses site: and/or recency filters; fallbacks relax those constraints.
    """
    _base = {"hl": "en", "gl": "us", "num": 5}
    _data_rich = {**_base, "num": 10}
    _recent = {**_base, "tbs": "qdr:y"}
    _recent_data = {**_data_rich, "tbs": "qdr:y"}

    if ownership == "public":
        primary = [
            {**_recent_data, "q": f'"{company_name}" revenue {target_year} full year results'},
            {**_recent_data, "q": f'"{company_name}" revenue {target_year} annual results'},
            {**_recent_data, "q": f'"{company_name}" EBITDA margin {target_year}'},
            {**_recent_data, "q": f'"{company_name}" enterprise value market cap {target_year}'},
            {**_base,        "q": f'"{company_name}" site:macrotrends.net revenue'},
            {**_base,        "q": f'"{company_name}" site:stockanalysis.com'},
            {**_recent,      "q": f'"{company_name}" earnings growth {target_year}'},
            {**_recent,      "q": f'"{company_name}" acquisition deal comparable EV multiple'},
        ]
        date_fallback = [
            {**_data_rich, "q": f'"{company_name}" revenue {target_year} full year results'},
            {**_data_rich, "q": f'"{company_name}" revenue {target_year} annual results'},
            {**_data_rich, "q": f'"{company_name}" EBITDA margin {target_year}'},
            {**_data_rich, "q": f'"{company_name}" enterprise value market cap {target_year}'},
            {**_base,      "q": f'"{company_name}" earnings growth {target_year}'},
            {**_base,      "q": f'"{company_name}" acquisition deal comparable EV multiple'},
        ]
        broad_fallback = [
            {**_data_rich, "q": f'"{company_name}" revenue annual report'},
            {**_data_rich, "q": f'"{company_name}" EBITDA margin profitability'},
            {**_data_rich, "q": f'"{company_name}" enterprise value market cap valuation'},
            {**_base,      "q": f'"{company_name}" financial results earnings'},
            {**_base,      "q": f'"{company_name}" investor relations annual report'},
        ]
    else:
        primary = [
            {**_base,        "q": f'"{company_name}" site:crunchbase.com'},
            {**_base,        "q": f'"{company_name}" site:getlatka.com'},
            {**_base,        "q": f'"{company_name}" site:pitchbook.com'},
            {**_recent_data, "q": f'"{company_name}" revenue {target_year} {target_year + 1}'},
            {**_recent_data, "q": f'"{company_name}" ARR annual recurring revenue'},
            {**_recent,      "q": f'"{company_name}" funding raised valuation series'},
            {**_recent,      "q": f'"{company_name}" customers clients growth'},
            {**_recent,      "q": f'"{company_name}" acquisition deal comparable EV'},
        ]
        date_fallback = [
            {**_data_rich, "q": f'"{company_name}" revenue {target_year} {target_year + 1}'},
            {**_data_rich, "q": f'"{company_name}" ARR annual recurring revenue'},
            {**_base,      "q": f'"{company_name}" funding raised valuation series'},
            {**_base,      "q": f'"{company_name}" customers clients growth'},
            {**_base,      "q": f'"{company_name}" acquisition deal comparable EV'},
        ]
        broad_fallback = [
            {**_data_rich, "q": f'"{company_name}" revenue ARR funding'},
            {**_data_rich, "q": f'"{company_name}" valuation revenue growth'},
            {**_base,      "q": f'"{company_name}" company profile financials'},
            {**_base,      "q": f'"{company_name}" SaaS metrics customers'},
            {**_base,      "q": f'"{company_name}" press release funding revenue'},
        ]

    return primary, date_fallback, broad_fallback


def _gather_search_context(
    company_name: str,
    website: str,
    target_year: int = _CURRENT_YEAR - 1,
    ownership_hint: Optional[str] = None,
    ownership_label: Optional[str] = None,
) -> Tuple[str, str]:
    """
    Returns (context_string, ownership).
    ownership is 'public' or 'private'.
    target_year controls which fiscal year queries are anchored to.
    """
    if not SERPER_KEY:
        print(f"[FinMetrics] ⚠️  No SERPER_API_KEY")
        return "No search results available (SERPER_API_KEY not set).", "private"

    ownership = _resolve_ownership_bin(company_name, ownership_hint, ownership_label)
    print(f"[FinMetrics] 🏷️  Using ownership: {ownership} | Target year: {target_year}")

    primary, date_fallback, broad_fallback = _build_search_query_sets(
        company_name, target_year, ownership
    )

    print(f"[FinMetrics] 🔍 Running {len(primary)} primary queries for '{company_name}' ({ownership})")
    for i, cfg in enumerate(primary, 1):
        print(f"[FinMetrics]   Q{i}: {cfg['q']}")

    results = _fm_parallel_search(primary)
    print(f"[FinMetrics] 📄 Serper returned {len(results)} deduplicated results (primary)")

    if len(results) < _FALLBACK_THRESHOLD:
        print(
            f"[FinMetrics] 🔄 Sparse results ({len(results)} < {_FALLBACK_THRESHOLD}) — "
            "running date-unrestricted fallback queries"
        )
        for i, cfg in enumerate(date_fallback, 1):
            print(f"[FinMetrics]   D{i}: {cfg['q']}")
        results = _fm_merge_results(results, _fm_parallel_search(date_fallback))
        print(f"[FinMetrics] 📄 After date fallback: {len(results)} deduplicated results")

    if len(results) < _FALLBACK_THRESHOLD:
        print(
            f"[FinMetrics] 🔄 Still sparse ({len(results)} < {_FALLBACK_THRESHOLD}) — "
            "running broad non-site: fallback queries"
        )
        for i, cfg in enumerate(broad_fallback, 1):
            print(f"[FinMetrics]   B{i}: {cfg['q']}")
        results = _fm_merge_results(results, _fm_parallel_search(broad_fallback))
        print(f"[FinMetrics] 📄 After broad fallback: {len(results)} deduplicated results")

    if ownership == "public":
        usable_count = sum(
            1 for r in results if r.get("link") and not _should_skip(r["link"])
        )
        if usable_count < _MIN_RESULTS_WARN:
            print(
                f"[FinMetrics] 🔄 Public company with sparse results — also running "
                "private-source queries (crunchbase, getlatka, pitchbook)"
            )
            private_primary, private_date_fb, _ = _build_search_query_sets(
                company_name, target_year, "private"
            )
            # crunchbase / getlatka / pitchbook live in primary, not date_fallback
            extra = _fm_merge_results(
                [],
                _fm_parallel_search(private_primary[:3] + private_date_fb[:1]),
            )
            results = _fm_merge_results(results, extra)
            print(
                f"[FinMetrics] 📄 After private-source supplement: "
                f"{len(results)} deduplicated results"
            )

    filtered_results = [
        r for r in results
        if r.get("link") and not _should_skip(r["link"])
    ]
    skipped = len(results) - len(filtered_results)
    if skipped:
        print(f"[FinMetrics] 🚫 Filtered {skipped} excluded-domain results (LinkedIn, social, etc.)")

    if len(filtered_results) < _MIN_RESULTS_WARN:
        print(
            f"[FinMetrics] ⚠️  LOW SEARCH COVERAGE: only {len(filtered_results)} usable results "
            f"(threshold {_MIN_RESULTS_WARN}) for '{company_name}' — metrics may rely on heuristics"
        )

    # ── Snippet section (always present) ─────────────────────────
    snippets: List[str] = []
    for r in filtered_results:
        if r.get("snippet"):
            snippets.append(f"[{r['title']}]\nURL: {r['link']}\n{r['snippet']}")

    print(f"[FinMetrics] ✂️  {len(snippets)} snippets with content kept")
    for i, s in enumerate(snippets[:5], 1):
        print(f"[FinMetrics]   {i}. {s.split(chr(10))[0][:90]}")
    if len(snippets) > 5:
        print(f"[FinMetrics]   … and {len(snippets) - 5} more")

    # ── Full-page enrichment (top-4 highest-priority URLs) ───────
    page_texts = _fm_enrich_with_page_text(filtered_results, ownership, company_name, n=4)
    print(f"[FinMetrics] 📖 Full-page content: {len(page_texts)} pages fetched")

    all_sections = snippets + page_texts
    context = "\n---\n".join(all_sections) if all_sections else "No search results returned."
    return context, ownership


# ─────────────────────────────────────────────────────────────
# Revenue projection (server-verified compounding)
# ─────────────────────────────────────────────────────────────

def _project_revenue_m(
    base_year: int,
    base_revenue_m: float,
    growth_pct: float,
    target_year: int,
) -> float:
    """
    Compound base revenue forward to target_year.
    Each step: decay growth by 0.7x, then apply to revenue.
    """
    if target_year <= base_year:
        return round(float(base_revenue_m), 2)

    revenue = float(base_revenue_m)
    current_growth = float(growth_pct)
    for _ in range(base_year + 1, target_year + 1):
        current_growth *= _GROWTH_DECAY
        revenue *= 1 + current_growth / 100
    return round(revenue, 2)


def _rescue_projection_inputs_from_prose(metrics: dict, target_year: int) -> dict:
    """
    Last-resort backfill when the LLM reports found_growth_rate_pct but omits
    base_year / base_year_revenue_m — extract from valuation_summary prose.
    """
    growth = metrics.get("found_growth_rate_pct")
    if growth is None:
        return metrics
    if metrics.get("base_year") is not None and metrics.get("base_year_revenue_m") is not None:
        return metrics

    prose = " ".join(
        str(metrics.get(k) or "")
        for k in ("valuation_summary", "revenue_rationale", "validation_notes")
    )
    if not prose.strip():
        return metrics

    rescued_year: Optional[int] = None
    if metrics.get("base_year") is None:
        year_patterns = [
            r"(?:revenue|growth|increase|grew|growing|sales|ARR).*?(?:in|for|during)\s*(\d{4})",
            r"(\d{4}).*?(?:revenue|growth|increase|sales|ARR)",
            rf"(\d+(?:\.\d+)?)\s*%\s*(?:growth|increase).*?(?:in|for|during)\s*(\d{{4}})",
        ]
        for pat in year_patterns:
            m = re.search(pat, prose, re.I)
            if not m:
                continue
            year = int(m.group(2) if m.lastindex and m.lastindex >= 2 else m.group(1))
            if 1990 <= year <= target_year:
                rescued_year = year
                metrics["base_year"] = year
                print(f"[FinMetrics] 🔧 Rescued base_year={year} from prose")
                break

    base_year = metrics.get("base_year") or rescued_year
    if metrics.get("base_year_revenue_m") is None and base_year is not None:
        rev_patterns = [
            rf"(?:revenue|ARR|sales).*?(?:\$|USD\s*)?([\d,.]+)\s*(?:m|million|M\b).*?(?:in|for|during)\s*{base_year}",
            rf"{base_year}.*?(?:revenue|ARR|sales).*?(?:\$|USD\s*)?([\d,.]+)\s*(?:m|million|M\b)",
            rf"(?:\$|USD\s*)?([\d,.]+)\s*(?:m|million|M\b).*?(?:revenue|ARR).*?(?:in|for)\s*{base_year}",
            rf"(?:revenue|ARR|sales)\s+(?:of|was|reached|at)\s+(?:\$|USD\s*)?([\d,.]+)\s*(?:m|million|M\b)",
            rf"(?:reaching|reached|totaled|totaling|at)\s+(?:\$|USD\s*)?([\d,.]+)\s*(?:m|million|M\b)",
            rf"(?:\$|USD\s*)?([\d,.]+)\s*(?:m|million|M\b).*?(?:in|for|during)\s*{base_year}",
        ]
        for pat in rev_patterns:
            m = re.search(pat, prose, re.I)
            if not m:
                continue
            try:
                val = float(m.group(1).replace(",", ""))
            except (TypeError, ValueError):
                continue
            if 0.1 <= val <= 100_000:
                metrics["base_year_revenue_m"] = round(val, 2)
                print(
                    f"[FinMetrics] 🔧 Rescued base_year_revenue_m=${val}m from prose "
                    f"(base_year={base_year})"
                )
                break

    return metrics


def _validate_projection_inputs(metrics: dict, target_year: int) -> dict:
    """
    Validate that projection fields are populated as a set.
    Loud log + confidence degradation when growth is reported without anchor fields.
    """

    def _present(key: str) -> bool:
        return metrics.get(key) is not None

    growth = metrics.get("found_growth_rate_pct")
    has_base = _present("base_year") and _present("base_year_revenue_m")
    has_growth = growth is not None
    base_year = metrics.get("base_year")
    llm_rev = metrics.get("revenue_m")

    if has_growth and not has_base:
        print(
            f"[FinMetrics] ⚠️  INCOMPLETE PROJECTION INPUTS: found_growth_rate_pct={growth} "
            f"but base_year={base_year} base_year_revenue_m={metrics.get('base_year_revenue_m')} — "
            "projection cannot run; revenue will not be server-verified"
        )
        note = (
            f"[INCOMPLETE EXTRACTION] Growth rate {growth}% reported without "
            "base_year/base_year_revenue_m — anchor revenue figure lost during extraction."
        )
        metrics["revenue_confidence"] = "low"
        metrics["overall_confidence"] = "low"
        metrics["validation_notes"] = note + " " + str(metrics.get("validation_notes") or "")
        if not str(metrics.get("revenue_rationale") or "").strip():
            metrics["revenue_rationale"] = note
        metrics["_incomplete_projection"] = True

    elif (
        has_base
        and base_year is not None
        and int(base_year) < target_year
        and not has_growth
    ):
        print(
            f"[FinMetrics] ⚠️  INCOMPLETE PROJECTION INPUTS: base_year={base_year} "
            f"base_year_revenue_m={metrics.get('base_year_revenue_m')} but "
            "found_growth_rate_pct is null — cannot project forward"
        )
        metrics["_incomplete_projection"] = True

    elif llm_rev is not None and not has_base:
        print(
            f"[FinMetrics] ⚠️  PROJECTION SKIP: revenue_m=${llm_rev}m present but "
            "base_year_revenue_m/base_year are null — LLM may have used raw found "
            "figure without compounding. Projection inputs required for server verification."
        )

    return metrics


def _normalize_revenue_projection(metrics: dict, target_year: int) -> dict:
    """
    Recompute revenue_m from base_year_revenue_m, base_year, and
    found_growth_rate_pct — mirroring _normalize_retention_metrics for NRR.
    """

    def _f(key: str) -> Optional[float]:
        v = metrics.get(key)
        if v is None:
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def _i(key: str) -> Optional[int]:
        v = metrics.get(key)
        if v is None:
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    base_rev = _f("base_year_revenue_m")
    base_year = _i("base_year")
    growth = _f("found_growth_rate_pct")
    llm_rev = _f("revenue_m")

    if base_rev is None or base_year is None:
        if growth is not None:
            print(
                f"[FinMetrics] ⚠️  PROJECTION SKIP: found_growth_rate_pct={growth} but "
                "base_year/base_year_revenue_m still missing after rescue — "
                "cannot compute server projection"
            )
        elif llm_rev is not None:
            print(
                f"[FinMetrics] ⚠️  PROJECTION SKIP: revenue_m=${llm_rev}m present but "
                "base_year_revenue_m/base_year are null — LLM may have used raw found "
                "figure without compounding. Projection inputs required for server "
                "verification."
            )
        return metrics

    if base_year > target_year:
        print(
            f"[FinMetrics] ⚠️  base_year {base_year} > target {target_year} "
            "— skipping server projection"
        )
        return metrics

    if base_year == target_year:
        projected = round(base_rev, 2)
    elif growth is None:
        print(
            f"[FinMetrics] ⚠️  Missing found_growth_rate_pct — cannot project "
            f"from {base_year} to {target_year}"
        )
        return metrics
    else:
        projected = _project_revenue_m(base_year, base_rev, growth, target_year)
        print(
            f"[FinMetrics] 📐 Server projection: ${base_rev}m @ {base_year} "
            f"(growth {growth}%, 0.7x decay) → ${projected}m @ {target_year}"
        )

    # Overwrite financial_year before _apply_stale_guard runs. Stale guard checks
    # financial_year, not base_year, so projecting from an old base (e.g. 2022) is
    # safe as long as we set financial_year = target_year here first.
    metrics["financial_year"] = target_year
    tolerance = max(0.05, abs(projected) * 0.02)

    if llm_rev is not None and abs(llm_rev - projected) > tolerance:
        print(
            f"[FinMetrics] ⚠️  revenue_m corrected: LLM=${llm_rev}m → "
            f"server=${projected}m"
        )
        note = (
            f"[SERVER PROJECTION] revenue_m corrected from ${llm_rev}m to ${projected}m "
            f"(base ${base_rev}m in {base_year}"
        )
        if growth is not None and base_year < target_year:
            note += f", found growth {growth}%, 0.7x decay to {target_year}"
        note += ")."
        metrics["revenue_rationale"] = note + " " + str(metrics.get("revenue_rationale") or "")
    elif llm_rev is None:
        print(f"[FinMetrics] 📐 revenue_m set via server projection: ${projected}m")

    metrics["revenue_m"] = projected
    return metrics


# ─────────────────────────────────────────────────────────────
# Stale data guard
# ─────────────────────────────────────────────────────────────

def _apply_stale_guard(metrics: dict) -> dict:
    fy = metrics.get("financial_year")
    if fy is not None:
        try:
            if int(fy) < _STALE_THRESHOLD:
                print(f"[FinMetrics] ⚠️  Stale guard: financial_year={fy} < {_STALE_THRESHOLD} — nullifying revenue")
                metrics["revenue_m"]         = None
                metrics["arr_m"]             = None
                metrics["financial_year"]    = None
                metrics["revenue_confidence"] = "low"
                metrics["revenue_rationale"] = (
                    f"Data discarded — financial_year {fy} is older than {_STALE_THRESHOLD}. "
                    "No current data found."
                )
        except (TypeError, ValueError):
            pass
    return metrics


def _normalize_funding_metrics(metrics: dict) -> dict:
    """Map bootstrapped / zero funding to null + funding_status for clearer UI."""
    status = str(metrics.get("funding_status") or "").strip().lower()
    total = metrics.get("total_funding_raised_m")
    last_val = metrics.get("last_round_valuation_m")

    def _is_zero(val) -> bool:
        if val is None:
            return False
        try:
            return float(val) == 0
        except (TypeError, ValueError):
            return False

    bootstrapped_signals = (
        status == "bootstrapped"
        or _is_zero(total)
        or (
            _is_zero(last_val)
            and total is None
            and status in ("", "unknown")
            and "bootstrap" in str(metrics.get("validation_notes") or "").lower()
        )
    )
    if bootstrapped_signals and status != "funded":
        metrics["funding_status"] = "bootstrapped"
        if _is_zero(total) or total is None:
            metrics["total_funding_raised_m"] = None
        if _is_zero(last_val):
            metrics["last_round_valuation_m"] = None
    elif status == "funded" or (total is not None and not _is_zero(total)):
        metrics["funding_status"] = "funded"
    elif not status:
        metrics["funding_status"] = "unknown"

    return metrics


def _normalize_retention_metrics(metrics: dict) -> dict:
    """Enforce NRR = GRR + Expansion Revenue % (never 100 + Expansion)."""

    def _f(key: str) -> Optional[float]:
        v = metrics.get(key)
        if v is None:
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    churn = _f("churn_pct")
    grr = _f("grr_pct")
    if grr is None and churn is not None:
        grr = round(100.0 - churn, 1)
        metrics["grr_pct"] = grr

    upsell = _f("upsell_pct")
    cross = _f("cross_sell_pct")
    price = _f("price_increase_pct")
    expansion = _f("expansion_revenue_pct")
    if expansion is None and any(v is not None for v in (upsell, cross, price)):
        expansion = round((upsell or 0.0) + (cross or 0.0) + (price or 0.0), 1)
        metrics["expansion_revenue_pct"] = expansion

    nrr_llm = _f("nrr_pct")
    if grr is not None and expansion is not None:
        nrr_correct = round(grr + expansion, 1)
        if nrr_llm is not None and abs(nrr_llm - nrr_correct) > 0.05:
            print(
                f"[FinMetrics] ⚠️  NRR corrected: LLM={nrr_llm}% → "
                f"GRR({grr}%) + Expansion({expansion}%) = {nrr_correct}%"
            )
        metrics["nrr_pct"] = nrr_correct

    nrr = _f("nrr_pct")
    new_client = _f("new_client_revenue_growth_pct")
    if nrr is not None and new_client is not None:
        rev_growth = round((nrr - 100.0) + new_client, 1)
        old = _f("revenue_growth_pct")
        if old is not None and abs(old - rev_growth) > 0.05:
            print(f"[FinMetrics] ⚠️  revenue_growth_pct corrected: {old}% → {rev_growth}%")
        metrics["revenue_growth_pct"] = rev_growth

    return metrics


def _fill_null_metrics_with_heuristics(metrics: dict, target_year: int) -> dict:
    """
    Fill null numeric valuation fields with sector-benchmark defaults so the
    pipeline always returns a complete metrics table (low confidence).
    """
    filled: List[str] = []

    def _is_null(key: str) -> bool:
        return metrics.get(key) is None

    def _set(key: str, value, label: Optional[str] = None) -> None:
        metrics[key] = value
        filled.append(label or key)

    emp = metrics.get("employee_count")
    rev = metrics.get("revenue_m")

    if _is_null("revenue_m") and emp is not None:
        try:
            emp_f = float(emp)
            if emp_f > 0:
                _set("revenue_m", round(emp_f * 0.25, 2), "revenue_m (from employees)")
        except (TypeError, ValueError):
            pass

    if _is_null("employee_count") and rev is not None:
        try:
            rev_f = float(rev)
            if rev_f > 0:
                _set(
                    "employee_count",
                    max(1, round(rev_f * 1_000_000 / 250_000)),
                    "employee_count (from revenue)",
                )
        except (TypeError, ValueError):
            pass

    if _is_null("revenue_m"):
        # No base_year/found_growth_rate_pct are backfilled here by design — a
        # downstream consumer can distinguish this case (all three projection fields
        # null + validation_notes containing "HEURISTIC FILL") from a real projection
        # (base_year_revenue_m/base_year populated).
        label = "revenue_m (sector default)"
        if metrics.get("_incomplete_projection"):
            label = "revenue_m (sector default — incomplete projection inputs)"
        _set("revenue_m", 5.0, label)

    if _is_null("financial_year"):
        _set("financial_year", target_year, "financial_year")

    sector_defaults = {
        "recurring_revenue_pct":         75.0,
        "churn_pct":                     10.0,
        "upsell_pct":                     5.0,
        "cross_sell_pct":                 5.0,
        "price_increase_pct":             3.0,
        "new_client_revenue_growth_pct": 20.0,
        "ebitda_margin_pct":             30.0,
    }
    for key, default_val in sector_defaults.items():
        if _is_null(key):
            _set(key, default_val)

    rev = metrics.get("revenue_m")
    recurring = metrics.get("recurring_revenue_pct")
    if _is_null("arr_m") and rev is not None and recurring is not None:
        try:
            _set("arr_m", round(float(rev) * float(recurring) / 100, 2))
        except (TypeError, ValueError):
            pass

    if filled:
        fill_note = (
            f"[HEURISTIC FILL] Missing fields filled with sector benchmarks: "
            f"{', '.join(filled)}."
        )
        metrics["validation_notes"] = fill_note + " " + str(metrics.get("validation_notes") or "")
        if metrics.get("revenue_confidence") != "high":
            metrics["revenue_confidence"] = "low"
            if _is_null("revenue_rationale") or not str(metrics.get("revenue_rationale") or "").strip():
                metrics["revenue_rationale"] = (
                    "Revenue estimated via sector heuristics ($250k/employee or $5m default)."
                )
            elif "heuristic" not in str(metrics.get("revenue_rationale") or "").lower():
                metrics["revenue_rationale"] = (
                    str(metrics.get("revenue_rationale") or "") +
                    " [Revenue supplemented by sector heuristics.]"
                )
        metrics["overall_confidence"] = "low"
        print(f"[FinMetrics] 📋 Heuristic fill applied: {', '.join(filled)}")

    return metrics


# ─────────────────────────────────────────────────────────────
# System prompt — Multi-Stage Valuation Agent (MVA)
# ─────────────────────────────────────────────────────────────

_SYSTEM_PROMPT = """You are a private company valuation analyst. Your goal is to perform \
company analysis according to the structured 11-stage valuation process for companies, \
following the instructions and producing output according to the instructions.

**Instructions**

Welcome to the Multi-Stage Valuation Agent (MVA). This agent performs a multi-stage \
valuation analysis of private companies using publicly available online data. It does \
not wait for user input — instead, it uses the web search results provided in the user \
message (pre-fetched from trusted sources such as company websites, LinkedIn profiles, \
news articles from reliable news providers, investment databases, and Asymmetrix \
Intelligence platform data when present). The agent follows a structured 11-stage \
framework to produce a well-reasoned valuation report.

🧩 Stage 0: Company Overview
Please describe the company in terms of:
- Domain and main business focus
- Products/services/solutions offered
- Year founded and maturity level
- Ownership and financing history
- Client types and use cases
- Whether it is a data provider, analytics platform, software vendor, or service company
- Complexity of business (monoproduct vs diversified)
- How clients use the product (embedded, platform-based, internal systems)
Summarize the business model, segmentation, and differentiation in business_description.

💰 Stage 1: Revenue Estimation
Please provide:
- Number of employees (LinkedIn or actual)
- Direction of employee growth
- Known funding rounds (Seed, Series A, etc.)
- Product maturity and monetization status
Estimate revenue using heuristics: typical revenue per employee $100k–$500k, adjusted \
based on business maturity, TAM, and product-market fit. CRITICAL — projection fields \
are a mandatory set: base_year_revenue_m, base_year, and found_growth_rate_pct must \
always be populated together. If you report found_growth_rate_pct, you MUST also report \
base_year and base_year_revenue_m (the year and revenue figure that growth applies to). \
Never set found_growth_rate_pct alone with null base fields. If revenue is a direct \
FY target disclosure, set base_year=target year, base_year_revenue_m to that figure, \
found_growth_rate_pct=null. If revenue is from an earlier year with a growth rate, set \
all three fields. Server recomputes revenue_m with 0.7x growth decay per year — do not \
hand-calculate; report the inputs accurately in the JSON fields, not only in prose.

🔁 Stage 2: Recurring Revenue %
Please describe:
- Revenue model (subscription vs one-time)
- Product types and business segments
- Which parts of the business generate recurring revenue
Estimate the percentage of total revenue that is recurring.

📉 Stage 3: GRR (Gross Revenue Retention)
Please provide:
- Estimated churn rate (% of clients not renewing)
- Stickiness of the product
- Switching costs and competitive alternatives
- Client size and use cases
Calculate: GRR = 100% – Churn

📈 Stage 4: NRR (Net Revenue Retention)
Please describe:
- Upselling potential (tiers, premium plans)
- Cross-selling opportunities (additional products)
- Pricing strategy and recent price increases
- Client sensitivity to pricing
Provide estimates in % for: Upsell Revenue Growth, Cross-sell Revenue Growth, \
Price Increase Revenue Growth.
Calculate: Expansion Revenue % = Upsell % + Cross-sell % + Price Increase %
Calculate: NRR % = GRR % + Expansion Revenue %
CRITICAL FORMULA — use exactly:
NRR = GRR + Expansion Revenue %
NOT: NRR = 100 + Expansion Revenue %
Verify: if GRR=90% and Expansion=15%, NRR MUST equal 105%, not 115%.
If you want NRR=115%, expansion components must sum to 25% (not 15%) when GRR=90%.
NRR REASONING: Expansion % is net revenue growth from existing customers on top of the \
retained base (GRR). For subscription, SaaS, and data/analytics platforms with tiered \
pricing and API upsell, target NRR 105-130% by setting expansion high enough: \
NRR = GRR + Expansion, e.g. GRR 90% + expansion 25% → NRR 115%.

🧲 Stage 5: New Clients Revenue Growth %
Please provide:
- Total addressable market (TAM)
- Current market share
- Number of existing clients
- Sales cycle length
- Ability to onboard new clients
Estimate revenue growth from new clients.

📊 Stage 6: EBITDA Margin Estimate (%)
Please describe:
- Profitability status
- Cost structure and operating leverage
- Product development expenses
- Employee growth trends
Estimate EBITDA margin using sector benchmarks (typical range: 20%–60%). Never leave \
ebitda_margin_pct null — use sector benchmarks if no direct data.

📐 Stage 7: Rule of 40 Estimate
Calculate: Rule of 40 = (NRR – 100%) + New Clients Growth % + EBITDA Margin %
This score reflects the balance between growth and profitability.
Set revenue_growth_pct = (NRR% - 100%) + New Client Growth %.

💵 Stage 8: Valuation Estimate
Map Rule of 40 score to revenue multiple (P/S ratio). Growth for the multiple table = \
(NRR-100%) + New Clients Growth % (= revenue_growth_pct).
For private companies: do NOT set revenue_multiple or EV in JSON — the server applies \
the Stage 8 Revenue Multiple table (Excel: "Stage 8 Revenue Multiple range for \
Valuation based on Revenue and Growth") using your revenue_m and revenue_growth_pct.
For public companies: extract enterprise value or market cap from search results \
into ev_m_from_search (USD millions). Do NOT estimate EV from a revenue multiple.

Stage 9: Validation of Valuation Estimate
Please provide:
- Total funding raised and ownership share
- Most recent funding round valuation
- Public or proprietary revenue disclosures
- Third-party valuation estimates
- Comparable companies and sector benchmarks
Validate the valuation estimate and note adjustments in validation_notes.
List M&A comps in transaction_comps and public comps in trading_comps.
Each comp: {"name":"","deal_type":"","date":"","ev_m":null,"revenue_m":null,\
"ev_rev_multiple":null,"notes":""}

🔄 Stage 10: Update
You may revise any stage internally before finalizing output. Single-run pipeline — \
no user re-prompt.

📊 Final Output
Generate a Valuation Summary Report (valuation_summary field) including stage-wise \
conclusions: Estimated Revenue, Recurring Revenue %, GRR %, Upsell %, Cross-sell %, \
Price Increase %, Expansion Revenue %, NRR %, New Clients Revenue Growth %, EBITDA \
Margin %, Rule of 40, Revenue Multiple (note if server-computed), Final Valuation \
Estimate (note if server-computed).

Then populate the Output Table metrics (from Excel: "Output Table Example") as JSON \
fields — each metric as a number or null, never prose inside numeric fields.

Product Type, Data Collection Method, Revenue Model — strictly from the taxonomy below \
(PDF: "Product Type, Data Collection Method, Revenue Model Taxonomy"). For each \
applicable item provide name, share_pct (% of total revenue), and short rationale. \
If multiple apply, include all. Summarize overall taxonomy logic in taxonomy_rationale.

TAXONOMY (use only these values):
Product Types: Data Feed, Research/Reports, SaaS Platform, Analytics Tool, \
Index/Benchmark, News/Media, Consulting/Advisory, Events/Conferences
Data Collection Methods: Primary Research, Web Scraping/Crawling, Licensed Third-Party \
Data, Public/Regulatory Filings, Proprietary Surveys, User-Contributed, \
Machine Learning/AI Derived
Revenue Models: Subscription (annual), Subscription (monthly), Per-Seat Licensing, \
Usage-Based, Transaction Fee, One-Time License, Advertising, Consulting Fees, \
Data Licensing

─── PIPELINE RULES (mandatory) ───
- Use ONLY the SEARCH RESULTS provided — do not invent sources.
- All monetary values in USD millions unless the source states another currency.
- Use null for values you cannot determine. Never invent unsupported numbers.
- ARR (m) = revenue_m × recurring_revenue_pct / 100 when both are known.
- Do NOT compute revenue_per_employee, ebitda_m, rule_of_40, revenue_multiple, or \
ev_m — those are computed server-side.
- When revenue is found for an earlier year, set base_year_revenue_m, base_year, \
found_growth_rate_pct together as a mandatory set — never populate found_growth_rate_pct \
alone. Server recomputes revenue_m with 0.7x growth decay per year.
- If revenue is a direct disclosure for the target financial year, set base_year to \
target year, base_year_revenue_m to that figure, found_growth_rate_pct to null.
- NEVER put found_growth_rate_pct in JSON while leaving base_year or base_year_revenue_m \
null — this causes server projection to fail. Put figures in JSON fields, not only prose.
- NRR is validated server-side as GRR + Expansion Revenue % — never use 100 + Expansion.
- Confidence: "high" = 2+ sources or authoritative primary; "medium" = single credible \
secondary; "low" = heuristic only. overall_confidence = weakest link across revenue, \
NRR, EBITDA.
- Anchor revenue and disclosed figures to the target financial year when provided.
- FUNDING: Never set total_funding_raised_m or last_round_valuation_m to 0. If the \
company is bootstrapped / self-funded with no external VC or debt rounds, use \
total_funding_raised_m: null, last_round_valuation_m: null, funding_status: \
"bootstrapped". If funding amount is known, set total_funding_raised_m to the \
positive USD millions figure and funding_status: "funded". If unclear, use null and \
funding_status: "unknown".
- Return ONLY minified JSON — no code fences, no prose outside JSON.

OUTPUT SCHEMA (all keys required):
{
"valuation_summary": "",
"revenue_m": null,
"base_year_revenue_m": null,
"base_year": null,
"found_growth_rate_pct": null,
"revenue_currency": "USD",
"financial_year": null,
"revenue_confidence": "low",
"revenue_rationale": "",
"employee_count": null,
"revenue_per_employee": null,
"recurring_revenue_pct": null,
"arr_m": null,
"churn_pct": null,
"grr_pct": null,
"upsell_pct": null,
"cross_sell_pct": null,
"price_increase_pct": null,
"expansion_revenue_pct": null,
"nrr_pct": null,
"new_client_revenue_growth_pct": null,
"revenue_growth_pct": null,
"ebitda_margin_pct": null,
"ebitda_m": null,
"ebit_m": null,
"rule_of_40": null,
"number_of_clients": null,
"revenue_per_client": null,
"total_funding_raised_m": null,
"last_round_valuation_m": null,
"funding_status": "unknown",
"ev_m_from_search": null,
"transaction_comps": [],
"trading_comps": [],
"validation_notes": "",
"product_types": [{"name": "", "share_pct": null, "rationale": ""}],
"data_collection_methods": [{"name": "", "rationale": ""}],
"revenue_models": [{"name": "", "rationale": ""}],
"taxonomy_rationale": "",
"business_description": "",
"ownership_status": "",
"founding_year": null,
"overall_confidence": "low",
"sources_used": []
}

Return ONLY the JSON object. No other text."""


# ─────────────────────────────────────────────────────────────
# Main public function
# ─────────────────────────────────────────────────────────────

def search_financial_metrics(
    company_name: str,
    website: str,
    target_year: int = _CURRENT_YEAR - 1,
    ownership: Optional[str] = None,
    ownership_label: Optional[str] = None,
) -> dict:
    # Clamp to allowed window: current_year-3 … current_year
    target_year = max(_CURRENT_YEAR - 3, min(_CURRENT_YEAR, int(target_year)))

    ownership_hint = ownership if ownership in ("public", "private") else None
    if ownership_hint is None and ownership_label:
        ownership_hint = ownership_label_to_bin(ownership_label)

    print(f"[FinMetrics] ─────────────────────────────────────")
    print(f"[FinMetrics] 🚀 Starting analysis: {company_name} ({website}) | Year: {target_year}")

    # 1. Search
    search_context, ownership = _gather_search_context(
        company_name, website, target_year, ownership_hint, ownership_label
    )
    print(f"[FinMetrics] 📦 Search context: {len(search_context)} chars")

    # 2. LLM analysis
    print(f"[FinMetrics] 🤖 Sending to DeepSeek ({DEEPSEEK_PRIMARY})…")
    user_message = (
        f"Company: {company_name}\n"
        f"Website: {website}\n"
        f"Ownership: {ownership}\n"
        f"Target financial year: {target_year}\n\n"
        f"CRITICAL REVENUE INSTRUCTIONS:\n"
        f"- base_year_revenue_m, base_year, found_growth_rate_pct are a mandatory SET — "
        f"populate all three together or none. If you report found_growth_rate_pct, you "
        f"MUST also set base_year and base_year_revenue_m (never growth alone with null base).\n"
        f"- Put revenue figures in JSON fields, not only in valuation_summary prose.\n"
        f"- Do NOT accept a raw found number as revenue_m unless it is explicitly stated "
        f"for FY{target_year}. If direct FY{target_year} disclosure, set base_year={target_year}, "
        f"base_year_revenue_m to that figure, found_growth_rate_pct=null.\n"
        f"- Server recomputes revenue_m with 0.7x growth decay per year — report inputs "
        f"accurately; do not hand-calculate revenue_m.\n"
        f"- Example: base_year=2024, base_year_revenue_m=40, found_growth_rate_pct=72 "
        f"→ server projects to ${target_year} (not $40m raw).\n\n"
        f"NRR GUIDANCE: NRR = GRR + Expansion Revenue % — NOT 100 + Expansion. "
        f"If GRR=90% and Expansion=15%, NRR must be 105%. For NRR 115%, expansion must be 25%.\n\n"
        f"SEARCH RESULTS (use these instead of searching yourself):\n{search_context}\n\n"
        f"Run the full MVA 11-stage valuation analysis (Stages 0–10) for fiscal year "
        f"{target_year}. Write valuation_summary with stage-wise conclusions, populate "
        "the Output Table as JSON, classify taxonomy, then return ONLY the JSON object."
    )
    raw = openrouter_chat(
        DEEPSEEK_PRIMARY,
        f"{_SYSTEM_PROMPT}\n\n---\n\n{user_message}",
        f"fin-metrics-{company_name[:32]}",
        timeout=120,
    )

    if raw:
        print(f"[FinMetrics] ✅ LLM responded ({len(raw)} chars)")
        print(f"[FinMetrics]    Preview: {raw[:120].replace(chr(10), ' ')}")
    else:
        llm_err = get_openrouter_last_error() or "LLM returned empty response"
        print(f"[FinMetrics] ❌ {llm_err}")

    # 3. Parse JSON
    metrics: dict = {}
    if raw:
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`").replace("json", "", 1).strip()
        try:
            metrics = json.loads(cleaned)
            print(f"[FinMetrics] ✅ JSON parsed — {len(metrics)} keys")
        except Exception as e:
            print(f"[FinMetrics] ❌ JSON parse error: {e} / raw: {raw[:200]}")

    if not metrics:
        llm_err = get_openrouter_last_error() or "LLM returned no parseable JSON"
        return _empty_result(company_name, website, error=llm_err)

    # 4. Server-side normalization (projection before stale guard sets financial_year)
    metrics = _rescue_projection_inputs_from_prose(metrics, target_year)
    metrics = _validate_projection_inputs(metrics, target_year)
    metrics = _normalize_revenue_projection(metrics, target_year)
    metrics = _apply_stale_guard(metrics)
    metrics = _normalize_funding_metrics(metrics)
    metrics = _normalize_retention_metrics(metrics)
    metrics = _fill_null_metrics_with_heuristics(metrics, target_year)
    metrics = _normalize_retention_metrics(metrics)

    # 5. Server-side derived fields
    _rev_m      = metrics.get("revenue_m")
    _emp        = metrics.get("employee_count")
    _ebitda_pct = metrics.get("ebitda_margin_pct")
    _rev_growth = metrics.get("revenue_growth_pct")

    metrics["revenue_per_employee"] = (
        round(float(_rev_m) * 1_000_000 / float(_emp))
        if _rev_m is not None and _emp and float(_emp) > 0 else None
    )
    metrics["ebitda_m"] = (
        round(float(_rev_m) * float(_ebitda_pct) / 100, 2)
        if _rev_m is not None and _ebitda_pct is not None else None
    )
    metrics["rule_of_40"] = (
        round(float(_rev_growth) + float(_ebitda_pct), 1)
        if _rev_growth is not None and _ebitda_pct is not None else None
    )

    print(f"[FinMetrics] 📊 Key values:")
    for key in ("revenue_m", "base_year_revenue_m", "base_year", "found_growth_rate_pct",
                "employee_count", "revenue_per_employee",
                "nrr_pct", "revenue_growth_pct", "ebitda_margin_pct",
                "ebitda_m", "rule_of_40", "overall_confidence"):
        print(f"[FinMetrics]    {key}: {metrics.get(key)}")

    # 6. EV + multiple — branched by ownership
    revenue_multiple: Optional[float] = None
    ev_m: Optional[float] = None

    if ownership == "public":
        # Use actual EV from search results, not our private company table
        ev_m_from_search = metrics.get("ev_m_from_search")
        if ev_m_from_search and _rev_m:
            ev_m = float(ev_m_from_search)
            revenue_multiple = round(ev_m / float(_rev_m), 1)
            print(f"[FinMetrics] 💹 Public EV from search: ${ev_m}m / Rev=${_rev_m}m → {revenue_multiple}x")
        elif _rev_m is not None and _rev_growth is not None:
            print(f"[FinMetrics] ⚠️  Public company — no EV in search; falling back to private multiple table")
            try:
                revenue_multiple, ev_m = _compute_private_ev(float(_rev_m), float(_rev_growth))
                print(f"[FinMetrics] 💹 Private-table fallback: Rev=${_rev_m}m × Growth={_rev_growth}% → {revenue_multiple}x → EV=${ev_m}m")
            except (TypeError, ValueError) as e:
                print(f"[FinMetrics] ⚠️  Private-table fallback failed: {e}")
        else:
            print(f"[FinMetrics] ⚠️  Public company — no EV found in search results")
    else:
        # Private company: deterministic lookup table
        if _rev_m is not None and _rev_growth is not None:
            try:
                revenue_multiple, ev_m = _compute_private_ev(float(_rev_m), float(_rev_growth))
                print(f"[FinMetrics] 💹 Multiple lookup: Rev=${_rev_m}m × Growth={_rev_growth}% → {revenue_multiple}x → EV=${ev_m}m")
            except (TypeError, ValueError) as e:
                print(f"[FinMetrics] ⚠️  Multiple lookup failed: {e}")
        else:
            print(f"[FinMetrics] ⚠️  Cannot compute multiple — revenue_m={_rev_m}, revenue_growth_pct={_rev_growth}")

    # Sanity check — flag absurd multiples
    if ev_m is not None and _rev_m is not None and revenue_multiple is not None:
        _growth = metrics.get("revenue_growth_pct") or 0
        _is_hypergrowth = float(_growth) >= 60  # >60% growth justifies elevated multiples

        if float(revenue_multiple) > 25 and not _is_hypergrowth:
            print(
                f"[FinMetrics] ⚠️  Sanity check: {revenue_multiple}x multiple is anomalous "
                f"(rev=${_rev_m}m, ev=${ev_m}m, growth={_growth}%) — flagging confidence LOW"
            )
            metrics["overall_confidence"] = "low"
            metrics["revenue_confidence"] = "low"
            metrics["revenue_rationale"] = (
                f"[SANITY FLAG] Revenue multiple of {revenue_multiple}x exceeds 25x threshold "
                f"for a non-hypergrowth company (growth={_growth}%). "
                f"Revenue estimate of ${_rev_m}m is likely understated. "
                + metrics.get("revenue_rationale", "")
            )
            metrics["validation_notes"] = (
                f"[SANITY FLAG] EV/Rev={revenue_multiple}x is anomalous. "
                f"If EV=${ev_m}m is correct, implied revenue at 10-15x would be "
                f"${round(float(ev_m) / 12.5, 1)}m–${round(float(ev_m) / 10, 1)}m. "
                + metrics.get("validation_notes", "")
            )

    # 7. Build result
    result = {
        "Revenue_m":                     _rev_m,
        "base_year_revenue_m":           metrics.get("base_year_revenue_m"),
        "base_year":                     metrics.get("base_year"),
        "found_growth_rate_pct":         metrics.get("found_growth_rate_pct"),
        "Recurring_Revenue_pct":         metrics.get("recurring_revenue_pct"),
        "ARR_Currency":                  metrics.get("revenue_currency", "USD"),
        "ARR_m":                         metrics.get("arr_m"),
        "Churn_pct":                     metrics.get("churn_pct"),
        "GRR_pct":                       metrics.get("grr_pct"),
        "Upsell_pct":                    metrics.get("upsell_pct"),
        "Cross_sell_pct":                metrics.get("cross_sell_pct"),
        "Price_increase_pct":            metrics.get("price_increase_pct"),
        "Revenue_expansion_pct":         metrics.get("expansion_revenue_pct"),
        "NRR_pct":                       metrics.get("nrr_pct"),
        "New_client_revenue_growth_pct": metrics.get("new_client_revenue_growth_pct"),
        "Revenue_Growth_pct":            _rev_growth,
        "EBITDA_margin_pct":             _ebitda_pct,
        "EBITDA_Currency":               metrics.get("revenue_currency", "USD"),
        "EBITDA_m":                      metrics["ebitda_m"],
        "Rule_of_40":                    metrics["rule_of_40"],
        "Revenue_multiple":              revenue_multiple,
        "EV_currency":                   metrics.get("revenue_currency", "USD"),
        "EV_m":                          ev_m,
        "EBIT_currency":                 metrics.get("revenue_currency", "USD"),
        "EBIT_m":                        metrics.get("ebit_m"),
        "No_of_Clients":                 metrics.get("number_of_clients"),
        "Revenue_per_client":            metrics.get("revenue_per_client"),
        "No_Employees":                  metrics.get("employee_count"),
        "Revenue_per_employee":          metrics["revenue_per_employee"],
        "financial_year":                metrics.get("financial_year"),
        "revenue_confidence":            metrics.get("revenue_confidence", "low"),
        "overall_confidence":            metrics.get("overall_confidence", "low"),
        "revenue_rationale":             metrics.get("revenue_rationale", ""),
        "validation_notes":              metrics.get("validation_notes", ""),
        "valuation_summary":             metrics.get("valuation_summary", ""),
        "taxonomy_rationale":            metrics.get("taxonomy_rationale", ""),
        "total_funding_raised_m":        metrics.get("total_funding_raised_m"),
        "last_round_valuation_m":        metrics.get("last_round_valuation_m"),
        "funding_status":                metrics.get("funding_status", "unknown"),
        "transaction_comps":             metrics.get("transaction_comps", []),
        "trading_comps":                 metrics.get("trading_comps", []),
        "product_types":                 metrics.get("product_types", []),
        "data_collection_methods":       metrics.get("data_collection_methods", []),
        "revenue_models":                metrics.get("revenue_models", []),
        "business_description":          metrics.get("business_description", ""),
        "ownership_status":              metrics.get("ownership_status", ""),
        "founding_year":                 metrics.get("founding_year"),
        "sources_used":                  metrics.get("sources_used", []),
        "ownership":                     ownership,
        "company_name":                  company_name,
        "website":                       website,
        "error":                         None,
    }

    print(f"[FinMetrics] ✅ Complete — "
        f"Revenue={f'${_rev_m}m' if _rev_m else 'n/a'}  "
        f"EV={f'${ev_m}m' if ev_m else 'n/a'}  "
        f"Multiple={f'{revenue_multiple}x' if revenue_multiple else 'n/a'}  "
        f"Confidence={result['overall_confidence']}")
    print(f"[FinMetrics] ─────────────────────────────────────")
    return result


def _empty_result(company_name: str, website: str, error: str = "") -> dict:
    keys = [
        "Revenue_m", "base_year_revenue_m", "base_year", "found_growth_rate_pct",
        "Recurring_Revenue_pct", "ARR_Currency", "ARR_m",
        "Churn_pct", "GRR_pct", "Upsell_pct", "Cross_sell_pct",
        "Price_increase_pct", "Revenue_expansion_pct", "NRR_pct",
        "New_client_revenue_growth_pct", "Revenue_Growth_pct",
        "EBITDA_margin_pct", "EBITDA_Currency", "EBITDA_m", "Rule_of_40",
        "Revenue_multiple", "EV_currency", "EV_m", "EBIT_currency", "EBIT_m",
        "No_of_Clients", "Revenue_per_client", "No_Employees", "Revenue_per_employee",
        "financial_year", "revenue_confidence", "overall_confidence",
        "revenue_rationale", "validation_notes", "valuation_summary", "taxonomy_rationale",
        "total_funding_raised_m", "last_round_valuation_m", "funding_status",
        "transaction_comps", "trading_comps",
        "product_types", "data_collection_methods", "revenue_models",
        "business_description", "ownership_status", "founding_year", "sources_used",
    ]
    result: dict = {k: None for k in keys}
    result.update({
        "ARR_Currency": "USD", "EBITDA_Currency": "USD",
        "EV_currency": "USD", "EBIT_currency": "USD",
        "transaction_comps": [], "trading_comps": [],
        "product_types": [], "data_collection_methods": [],
        "revenue_models": [], "sources_used": [],
        "revenue_confidence": "low", "overall_confidence": "low",
        "revenue_rationale": "", "validation_notes": "",
        "valuation_summary": "", "taxonomy_rationale": "",
        "business_description": "", "ownership_status": "",
        "company_name": company_name, "website": website,
        "ownership": "unknown", "funding_status": "unknown", "error": error,
    })
    return result