"""
site_crawler.py — nav-aware primary-source crawler.

The generic fetch_website_context() helper only tries "/", "/about",
"/about-us" and strips <nav> tags when extracting text — so it misses
exactly the "Solutions"/"Products" dropdown menus that list a company's
actual product/business-line names. This module:

  1. Fetches the homepage WITHOUT stripping <nav>, and extracts every link
     whose href or link text looks product/solution-related.
  2. Also tries a set of common guessed paths (/products, /solutions, ...).
  3. Fetches the discovered pages (homepage + up to a few candidates) in
     parallel and returns their concatenated, cleaned text.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Set, Tuple
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

_UA_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
_SESSION = requests.Session()
_SESSION.headers.update(_UA_HEADERS)

_FETCH_TIMEOUT = 6.0
_MAX_PAGE_CHARS = 2500
_MAX_PAGES = 20
_MIN_BOILERPLATE_CHARS = 60

_NAV_KEYWORDS = (
    "product", "products", "solution", "solutions", "platform", "platforms",
    "service", "services", "feature", "features", "what-we-do", "capabilities",
    "offering", "offerings", "our-work",
)

_GUESSED_PATHS = (
    "", "/about", "/about-us",
    "/products", "/product", "/solutions", "/solution",
    "/platform", "/services", "/what-we-do",
)


def _fetch_raw(url: str, timeout: float = _FETCH_TIMEOUT) -> str:
    try:
        resp = _SESSION.get(url, timeout=(2, timeout))
        if resp.status_code == 200:
            return resp.text
    except Exception:
        pass
    return ""


def _clean_text(html: str, max_chars: int = _MAX_PAGE_CHARS) -> str:
    try:
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "footer"]):
            tag.decompose()
        return " ".join(soup.get_text(" ", strip=True).split())[:max_chars]
    except Exception:
        return ""


def _strip_shared_boilerplate(pages: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """Strip nav/header/footer chrome shared with the reference (first) page
    out of every other page's text, so the same menu block isn't repeated
    once per fetched page and crowding out real product content within the
    per-request char budget.

    Different pages' chrome can differ slightly (e.g. a "current page"
    highlight in the nav), so this compares each page against the reference
    individually via difflib rather than requiring one exact global match —
    it strips up to a few of the largest shared chunks (nav, footer, ...)
    per page rather than a single fixed block.
    """
    if len(pages) < 2:
        return pages
    from difflib import SequenceMatcher

    ref_text = pages[0][1]
    out: List[Tuple[str, str]] = [pages[0]]
    for url, text in pages[1:]:
        working = text
        for _ in range(3):
            sm = SequenceMatcher(None, ref_text, working, autojunk=False)
            match = sm.find_longest_match(0, len(ref_text), 0, len(working))
            if match.size < _MIN_BOILERPLATE_CHARS:
                break
            working = (working[: match.b] + " " + working[match.b + match.size:]).strip()
        working = re.sub(r"\s{2,}", " ", working)
        out.append((url, working))
    return out


def _discover_nav_links(base: str, html: str) -> List[str]:
    """Pull nav/header links whose href or text looks product/solution-related."""
    found: Set[str] = set()
    try:
        soup = BeautifulSoup(html, "html.parser")
        candidates = soup.find_all("a", href=True)
        for a in candidates:
            href = a["href"].strip()
            text = (a.get_text(" ", strip=True) or "").lower()
            haystack = f"{href.lower()} {text}"
            if not any(kw in haystack for kw in _NAV_KEYWORDS):
                continue
            full = urljoin(base + "/", href)
            parsed = urlparse(full)
            base_parsed = urlparse(base)
            if parsed.netloc and parsed.netloc != base_parsed.netloc:
                continue  # skip external links
            # Strip query/fragment, keep path shallow (avoid deep product-detail pages)
            path = parsed.path.rstrip("/")
            if path.count("/") > 2:
                continue
            found.add(f"{base_parsed.scheme}://{base_parsed.netloc}{path}")
    except Exception:
        pass
    return list(found)


def _slug_to_title(url: str) -> str:
    slug = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
    words = [w for w in re.split(r"[-_]", slug) if w]
    return " ".join(w.capitalize() for w in words)


def _dedicated_product_names(urls: List[str]) -> List[str]:
    """Derive candidate product names straight from crawled /product/ or
    /solution/ detail-page URLs — this is ground truth (the company itself
    gave each one its own page/slug), so it's a far more reliable coverage
    signal than asking the LLM to infer the count from prose."""
    names: List[str] = []
    for u in urls:
        path = urlparse(u).path.lower()
        if re.search(r"/(product|solution)s?/[\w\-]+", path):
            title = _slug_to_title(u)
            if title and title not in names:
                names.append(title)
    return names


def crawl(website: str) -> Tuple[str, List[str], List[str]]:
    """
    Fetch the homepage, discover product/solutions nav links, fetch those
    pages too, and return (combined_text, pages_fetched, dedicated_product_names).
    dedicated_product_names lists the distinct products the company itself
    gave a dedicated /product//solution/ detail page to — ground truth for
    coverage-checking the LLM's drafted list.
    """
    base = website.rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = f"https://{base}"

    home_html = _fetch_raw(base)
    urls_to_fetch: Set[str] = {base}

    if home_html:
        for link in _discover_nav_links(base, home_html):
            urls_to_fetch.add(link)
    else:
        for path in _GUESSED_PATHS:
            urls_to_fetch.add(base + path)

    # Deterministic, prioritized ordering before capping at _MAX_PAGES — a
    # plain set() has arbitrary iteration order, so which pages survive the
    # cap used to be effectively random from run to run. Prioritize the
    # homepage, then dedicated /product//solution/ detail pages (the ones
    # most likely to name an actual distinct offering), then the generic
    # guessed paths last.
    def _priority(u: str) -> tuple:
        path = urlparse(u).path.lower()
        is_home = 0 if (u == base or path in ("", "/")) else 1
        is_detail_page = 0 if re.search(r"/(product|solution)s?/[\w\-]+", path) else 1
        return (is_home, is_detail_page, u)

    ordered_urls = sorted(urls_to_fetch, key=_priority)[:_MAX_PAGES]

    pages_fetched: List[str] = []
    fetched_pages: List[Tuple[str, str]] = []

    def _fetch_and_clean(url: str) -> Tuple[str, str]:
        html = home_html if url == base and home_html else _fetch_raw(url)
        return url, _clean_text(html)

    with ThreadPoolExecutor(max_workers=min(len(ordered_urls), _MAX_PAGES)) as ex:
        futures = {ex.submit(_fetch_and_clean, u): u for u in ordered_urls}
        for fut in as_completed(futures):
            try:
                url, text = fut.result()
                if text and len(text) >= 60:
                    fetched_pages.append((url, text))
            except Exception:
                pass

    # Keep output order stable/deterministic (priority order) rather than
    # whatever order threads happened to finish in.
    order_index = {u: i for i, u in enumerate(ordered_urls)}
    fetched_pages.sort(key=lambda pair: order_index.get(pair[0], 999))
    fetched_pages = _strip_shared_boilerplate(fetched_pages)

    texts: List[str] = []
    for url, text in fetched_pages:
        pages_fetched.append(url)
        texts.append(f"[{url}]\n{text}")

    return "\n\n".join(texts), pages_fetched, _dedicated_product_names(pages_fetched)
