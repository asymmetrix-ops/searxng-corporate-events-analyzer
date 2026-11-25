"""
page.py — read the page a source URL leads to, the way /smart_enrich_event does.

  text  : smart_enrich_helpers.fetch_page_text — direct GET, then Scrapfly (JavaScript rendered), then Jina reader;
          clean article text, a blocked or empty page is rejected
  date  : the page's own date from JSON-LD / meta tags (extract_structured_data) or the publish date, put in front of
          the text as one labelled sentence, "Published: 2023-03-15 (page metadata).", so the quote search can quote it
          when the date is only in the metadata (a press release often shows it nowhere else)

fetch_text(url) is what ce_check passes to drafts.build_evidence / pick_source as `fetch_text`.
"""

from __future__ import annotations

import importlib
import re
from typing import Optional

from . import matching as m


def _page_text(url: str) -> str:
    from smart_enrich_helpers import fetch_page_text  # direct → Scrapfly → Jina, the same loader as smart enrich
    text, _method = fetch_page_text(url)
    return text or ""


def meta_date(url: str) -> str:
    """ISO date from the page's JSON-LD / meta tags, '' when there is none. Never raises."""
    try:
        server = importlib.import_module("server")
        html = server.fetch_html(url)
        if not html:
            return ""
        raw = (server.extract_structured_data(html, url) or {}).get("announcement_date") \
            or server.extract_publish_date_from_html(html)
        d, approx = m.parse_date(raw)
        return m.iso(d) if d and not approx else ""
    except Exception as exc:
        print(f"[ce_check] page meta date failed for {url[:80]!r}: {exc}", flush=True)
        return ""


def _strip_reader_header(text: str):
    """The Jina reader puts 'Title: … URL Source: … Published Time: … Markdown Content:' in front of the article. That header
    is no sentence about a deal (seen live: a quote that started with it). → (the article, its published time as ISO or '')."""
    if "Markdown Content:" not in text[:1500]:
        return text, ""
    head, body = text.split("Markdown Content:", 1)
    mt = re.search(r"Published Time:\s*([0-9T:\-+.Z ]+)", head)
    stamp = (mt.group(1).split() or [""])[0].split("T")[0] if mt else ""  # "Published Time:" can be followed by nothing
    d, approx = m.parse_date(stamp) if stamp else (None, False)
    return body.strip(), (m.iso(d) if d and not approx else "")


def fetch_text(url: str) -> str:
    text = ""
    try:
        text = _page_text(url)
    except Exception as exc:
        print(f"[ce_check] fetch_text({url}) failed: {exc}", flush=True)
    if not text:
        return ""
    try:
        text, head_date = _strip_reader_header(text)
    except Exception as exc:  # a page whose header cannot be read still has its text
        print(f"[ce_check] reader header of {url[:80]!r} unreadable: {exc}", flush=True)
        head_date = ""
    d = meta_date(url) or head_date
    return (f"Published: {d} (page metadata). " if d else "") + text
