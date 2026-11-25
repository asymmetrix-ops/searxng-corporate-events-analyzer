"""
extract.py — pull a table (list of flat records) out of whatever a dataset page gives.

Tiers, cheapest first (pipeline.py runs them in this order and records why each one failed):
  file      the URL (or a link on the page) is a CSV / XLSX / JSON file
  embedded  the page ships its data inside itself: Next.js flight data, __NEXT_DATA__, JSON-LD, inline JSON. The largest
            group of same-shaped records wins. (Brickroad's public index sends all 11 484 suppliers this way.)
  table     a plain HTML <table>
  browser   a real browser renders the page; JSON the page loads is captured (optional, needs Playwright)
"""

from __future__ import annotations

import csv
import io
import json
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

Records = List[Dict[str, Any]]

FILE_EXT = (".csv", ".tsv", ".xlsx", ".xls", ".json", ".jsonl", ".ndjson")
ID_KEYS = ("slug", "id", "uuid", "domain", "url", "website", "name")
MIN_ROWS = 3


# ── flattening ─────────────────────────────────────────────────────────────

_RSC_REF = re.compile(r"^\$[0-9a-f]+:")


def flatten(value: Any, prefix: str = "", out: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Nested record → flat {column: scalar}. Lists of scalars join with "; ", lists of records become JSON text."""
    out = {} if out is None else out
    if isinstance(value, dict):
        for k, v in value.items():
            flatten(v, f"{prefix}.{k}" if prefix else str(k), out)
    elif isinstance(value, list):
        if all(not isinstance(x, (dict, list)) for x in value):
            out[prefix] = "; ".join(str(x) for x in value if x is not None)
        else:
            out[prefix] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    else:
        out[prefix] = None if isinstance(value, str) and _RSC_REF.match(value) else value  # unresolved React reference
    return out


def _id_of(rec: dict) -> str:
    for k in ID_KEYS:
        if rec.get(k) not in (None, ""):
            return f"{k}={rec[k]}"
    return json.dumps(rec, sort_keys=True, default=str)


def _group(candidates: Iterable[Records]) -> Records:
    """Merge candidate lists that share their keys (the same data repeated in the payload), de-duplicate, take the biggest."""
    groups: Dict[Tuple[str, ...], Dict[str, dict]] = {}
    for rows in candidates:
        if len(rows) < 2:
            continue
        sig = tuple(sorted(set().union(*[set(r.keys()) for r in rows[:50]])))
        # same shape = at least 80% of the keys in common with a known group
        for known in list(groups):
            common = len(set(known) & set(sig))
            if common >= 0.8 * max(len(known), len(sig)):
                sig = known
                break
        bucket = groups.setdefault(sig, {})
        for r in rows:
            bucket.setdefault(_id_of(r), r)
    if not groups:
        return []
    best = max(groups.values(), key=lambda b: (len(b), len(next(iter(b.values())))))
    return list(best.values())


# ── tier: embedded JSON ────────────────────────────────────────────────────

_DEC = json.JSONDecoder()


def _walk_lists(node: Any, found: List[Records]) -> None:
    if isinstance(node, list):
        if len(node) >= 2 and all(isinstance(x, dict) for x in node):
            found.append(node)
        for x in node:
            _walk_lists(x, found)
    elif isinstance(node, dict):
        for v in node.values():
            _walk_lists(v, found)


def _arrays_in_text(text: str) -> List[Records]:
    """Every JSON array of objects that appears in free text (e.g. React flight data)."""
    found: List[Records] = []
    pos = 0
    while True:
        i = text.find('[{"', pos)
        if i < 0:
            break
        try:
            val, end = _DEC.raw_decode(text, i)
        except ValueError:
            pos = i + 3
            continue
        pos = end
        _walk_lists(val, found)
    return found


def embedded_records(html: str) -> Records:
    found: List[Records] = []
    for m in re.finditer(r'<script[^>]*(?:id="__NEXT_DATA__"|type="application/(?:ld\+)?json")[^>]*>(.*?)</script>', html, flags=re.S):
        try:
            _walk_lists(json.loads(m.group(1)), found)
        except ValueError:
            continue
    chunks = re.findall(r'self\.__next_f\.push\(\[1,(".*?")\]\)</script>', html, flags=re.S)  # Next.js flight data
    if chunks:
        parts = []
        for c in chunks:
            try:
                parts.append(json.loads(c))
            except ValueError:
                continue
        found.extend(_arrays_in_text("".join(parts)))
    return _group(found)


# ── tier: html table ───────────────────────────────────────────────────────

def table_records(html: str) -> Records:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    best: Records = []
    for t in soup.find_all("table"):
        rows = t.find_all("tr")
        if len(rows) < MIN_ROWS:
            continue
        head = [c.get_text(" ", strip=True) for c in rows[0].find_all(["th", "td"])]
        if not any(head):
            continue
        recs = []
        for r in rows[1:]:
            cells = [c.get_text(" ", strip=True) for c in r.find_all(["td", "th"])]
            if cells:
                recs.append({(head[i] or f"col{i + 1}"): cells[i] for i in range(min(len(head), len(cells)))})
        if len(recs) > len(best):
            best = recs
    return best


def next_page_url(html: str, url: str) -> Optional[str]:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    a = soup.find("a", rel=lambda v: v and "next" in v) or soup.find("link", rel="next")
    return urljoin(url, a["href"]) if a and a.get("href") else None


# ── tier: file ─────────────────────────────────────────────────────────────

def is_file_url(url: str, content_type: str = "") -> bool:
    path = urlparse(url).path.lower()
    return path.endswith(FILE_EXT) or any(t in content_type.lower() for t in ("text/csv", "spreadsheetml", "application/json", "ms-excel", "ndjson"))


def file_links(html: str, base: str) -> List[str]:
    from bs4 import BeautifulSoup
    out = []
    for a in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        href = urljoin(base, a["href"])
        if urlparse(href).path.lower().endswith(FILE_EXT) and href not in out:
            out.append(href)
    return out


def file_records(content: bytes, url: str, content_type: str = "") -> Records:
    path = urlparse(url).path.lower()
    if path.endswith((".xlsx", ".xls")) or "spreadsheetml" in content_type or "ms-excel" in content_type:
        import pandas as pd
        return json.loads(pd.read_excel(io.BytesIO(content)).to_json(orient="records", date_format="iso"))
    text = content.decode("utf-8-sig", errors="replace")
    if path.endswith((".jsonl", ".ndjson")):
        return [flatten(json.loads(line)) for line in text.splitlines() if line.strip()]
    if path.endswith(".json") or "json" in content_type or text.lstrip()[:1] in "[{":
        data = json.loads(text)
        found: List[Records] = []
        _walk_lists(data if isinstance(data, list) else [data] if not isinstance(data, dict) else data, found)
        if isinstance(data, list) and data and all(isinstance(x, dict) for x in data):
            found.append(data)
        return _group(found)
    delim = "\t" if path.endswith(".tsv") else (csv.Sniffer().sniff(text[:4096], delimiters=",;\t|").delimiter if text else ",")
    return list(csv.DictReader(io.StringIO(text), delimiter=delim))


# ── what the page says it holds ────────────────────────────────────────────

_COUNT = re.compile(r"(\d[\d\s,.  ]{0,12}\d|\d)\s*(?:matching|suppliers?|providers?|results?|records?|entries|rows|companies|vendors?|datasets?|total)\b", re.I)


def expected_total(html: str) -> Optional[int]:
    """The biggest "N suppliers / results / matching" figure in the page text ("11 484 PROVIDERS")."""
    from bs4 import BeautifulSoup
    body = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S)  # the data blob is not page text
    text = BeautifulSoup(body[:3_000_000], "html.parser").get_text(" ", strip=True)
    nums = []
    for m in _COUNT.finditer(text):
        digits = re.sub(r"[^\d]", "", m.group(1))
        if digits and len(digits) <= 9:
            nums.append(int(digits))
    return max(nums) if nums else None
