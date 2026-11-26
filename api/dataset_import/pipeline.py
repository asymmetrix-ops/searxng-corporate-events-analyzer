"""
pipeline.py — dataset page URL → table, or an honest "needs help".

Tiers run in order (file → embedded → table → browser). Each leaves a line in `attempts` saying what it found or why it
failed. The result is checked against the count the page states ("11 484 providers"): a short table is not trusted.
When nothing works, or the table is short, the status is "needs_help" and report_export_issue() tells the developer
(and the person who pasted the link) in the CMS notifications.
"""

from __future__ import annotations

import csv
import io
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib import robotparser
from urllib.parse import urlparse

import requests

from . import extract as x

UA = os.getenv("DATASET_IMPORT_UA", "Mozilla/5.0 (compatible; AsymmetrixDatasetImport/1.0)")
TIMEOUT = float(os.getenv("DATASET_IMPORT_TIMEOUT", "60"))
MAX_BYTES = int(os.getenv("DATASET_IMPORT_MAX_BYTES", str(60 * 1024 * 1024)))
MAX_PAGES = int(os.getenv("DATASET_IMPORT_MAX_PAGES", "400"))
COMPLETE_RATIO = 0.98  # the table must hold at least this share of the count the page states

Fetch = Callable[[str], Tuple[bytes, str]]  # url -> (body, content-type)


def default_fetch(url: str) -> Tuple[bytes, str]:
    with requests.get(url, headers={"User-Agent": UA, "Accept": "*/*"}, timeout=TIMEOUT, stream=True) as r:
        r.raise_for_status()
        body = bytearray()
        for chunk in r.iter_content(1 << 20):
            body += chunk
            if len(body) > MAX_BYTES:
                raise ValueError(f"the page is larger than {MAX_BYTES // 1048576} MB")
        return bytes(body), r.headers.get("content-type", "")


def allowed_by_robots(url: str, fetch: Fetch = default_fetch) -> Tuple[bool, str]:
    p = urlparse(url)
    try:
        body, _ = fetch(f"{p.scheme}://{p.netloc}/robots.txt")
    except Exception:
        return True, "no robots.txt"
    rp = robotparser.RobotFileParser()
    rp.parse(body.decode("utf-8", errors="replace").splitlines())
    ok = rp.can_fetch(UA, url) or rp.can_fetch("*", url)
    return ok, "allowed" if ok else "robots.txt disallows this path"


def tidy(records: List[dict]) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Flat rows sharing one column list (a column a record lacks is None). Built in place: no second copy of the table."""
    flat = [x.flatten(r) for r in records]
    cols = list(dict.fromkeys(k for r in flat for k in r))
    for r in flat:
        for c in cols:
            r.setdefault(c, None)
    return cols, flat


def iter_csv(cols: List[str], rows: List[Dict[str, Any]], batch: int = 500):
    """The table as CSV text in chunks, so a big table is never held a second time as one string."""
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for i, r in enumerate(rows, 1):
        w.writerow(r)
        if i % batch == 0:
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate()
    yield buf.getvalue()


def to_csv(cols: List[str], rows: List[Dict[str, Any]]) -> str:
    return "".join(iter_csv(cols, rows))


def _browser_records(url: str) -> List[dict]:
    """Optional last resort: a real browser, JSON the page loads is captured. Needs Playwright and its Chromium."""
    from playwright.sync_api import sync_playwright
    found: List[List[dict]] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(user_agent=UA)

        def on_response(resp):
            try:
                if "json" in (resp.headers.get("content-type") or ""):
                    x._walk_lists(resp.json(), found)
            except Exception:
                pass

        page.on("response", on_response)
        page.goto(url, wait_until="networkidle", timeout=int(TIMEOUT * 1000))
        html = page.content()
        browser.close()
    return x._group(found) or x.embedded_records(html) or x.table_records(html)


def import_dataset(url: str, *, fetch: Fetch = default_fetch, browser: Optional[Callable[[str], List[dict]]] = _browser_records,
                   max_pages: int = MAX_PAGES) -> Dict[str, Any]:
    """→ {status: ok | needs_help, tier, columns, rows, row_count, expected, attempts, warnings}."""
    attempts: Dict[str, str] = {}
    warnings: List[str] = []
    result: Dict[str, Any] = {"url": url, "status": "needs_help", "tier": None, "columns": [], "rows": [], "row_count": 0,
                              "expected": None, "attempts": attempts, "warnings": warnings}
    if not re.match(r"^https?://", url or ""):
        attempts["url"] = "not an http(s) link"
        return result
    ok, why = allowed_by_robots(url, fetch)
    if not ok:
        attempts["robots"] = why
        return result
    try:
        body, ctype = fetch(url)
    except Exception as exc:
        attempts["fetch"] = f"could not load the page: {str(exc)[:200]}"
        body, ctype = b"", ""
    is_file = x.is_file_url(url, ctype)
    page = b"" if is_file else body  # kept as bytes: decoded to text only if a later tier needs it
    expected = x.expected_total(page) if page else None
    result["expected"] = expected

    def finish(tier: str, records: List[dict]) -> bool:
        cols, rows = tidy(records)
        records.clear()  # the flat rows replace the raw records: one copy of the table, not two
        result.update(tier=tier, columns=cols, rows=rows, row_count=len(rows))
        if expected and len(rows) < COMPLETE_RATIO * expected:
            attempts[tier] = f"incomplete: {len(rows)} rows, the page states {expected}"
            return False
        attempts[tier] = f"{len(rows)} rows"
        if not expected:
            warnings.append("the page does not state a total, so completeness could not be checked")
        result["status"] = "ok"
        return True

    # 1. file (the link itself, or one on the page)
    if body and is_file:
        try:
            recs = x.file_records(body, url, ctype)
            if len(recs) >= 1 and finish("file", recs):
                return result
            attempts.setdefault("file", "no rows")
        except Exception as exc:
            attempts["file"] = f"could not read the file: {str(exc)[:200]}"
    elif page:
        # 2. data embedded in the page (works on the raw bytes, so a big page is never held as text)
        try:
            recs = x.embedded_records(page)
        except Exception as exc:
            recs, attempts["embedded"] = [], f"error: {str(exc)[:150]}"
        if recs and finish("embedded", recs):
            return result
        attempts.setdefault("embedded", "no table of records inside the page")
        del recs
        html = page.decode("utf-8", errors="replace")
        page = body = b""

        # 1b. a file linked from the page
        links = x.file_links(html, url)
        if links:
            try:
                fb, fct = fetch(links[0])
                recs = x.file_records(fb, links[0], fct)
                if recs and finish("file", recs):
                    return result
                attempts.setdefault("file", f"{links[0]}: {len(recs)} rows")
            except Exception as exc:
                attempts["file"] = f"{links[0]}: {str(exc)[:150]}"
        else:
            attempts["file"] = "no file link on the page"

        # 3. HTML table, following "next" links
        try:
            recs, page_html, seen, n = x.table_records(html), html, {url}, 1
            nxt = x.next_page_url(page_html, url) if recs else None
            while nxt and nxt not in seen and n < max_pages:
                seen.add(nxt)
                page_html = fetch(nxt)[0].decode("utf-8", errors="replace")
                more = x.table_records(page_html)
                if not more:
                    break
                recs += more
                n, nxt = n + 1, x.next_page_url(page_html, nxt)
            if recs and finish("table", recs):
                return result
            attempts.setdefault("table", "no HTML table")
        except Exception as exc:
            attempts["table"] = f"error: {str(exc)[:150]}"

    # 4. real browser
    if browser:
        try:
            recs = browser(url)
            if recs and finish("browser", recs):
                return result
            attempts.setdefault("browser", "the rendered page gave no table")
        except Exception as exc:
            attempts["browser"] = f"not available or failed: {str(exc)[:150]}"
    return result
