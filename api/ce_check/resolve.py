"""
resolve.py — find the source for a field that is wrong or empty and has no proposed value yet.

Example: a corporate event is Completed but has no closed date. Code alone can only say "empty". The skill's answer:
search the buyer's own newsroom for the completion release, then a wire copy, then a register, and only then trade
press (sources.py order), read the page, and take the date from a sentence that states it.

Nothing is invented. A value is accepted only if
  - the quote is copied word for word from the page (checked against the page text),
  - the date is written in that quote,
  - the quote names the company or the other party, and
  - for a closed date, the quote says the deal completed (an announcement is not enough).
Else the finding stays as it was (no proposed value). The accepted value goes in `suggested_value`, the quote in
`evidence` (found_by = resolver) and then runs through verify like every other finding.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from . import drafts, matching as m, sources
from .verify import COMPLETION_RE

RESOLVABLE_FIELDS = {"closed_date", "announcement_date"}
MAX_PAGES = 4  # pages read per finding
SNIPPET_CHARS = 3500

Extract = Callable[[str, str, str], Dict[str, Any]]  # (field, deal context, page snippet) -> {"value", "quote"}

EXTRACT_PROMPT = """Read the page text and answer one question about ONE deal.

Deal: {context}
Question: what is the {what}?

Rules:
- Use ONLY the text. If it does not state this for THIS deal, answer null.
- {extra}
- "quote" must be ONE sentence copied word for word from the text, and it must contain the date.

Answer JSON only: {{"value": "YYYY-MM-DD" or null, "quote": "<sentence>"}}

Text:
{text}"""

WHAT = {"closed_date": "date the deal was completed (closed)", "announcement_date": "date the deal was announced"}
EXTRA = {
    "closed_date": 'Only a sentence saying the deal completed/closed counts. "to acquire", "agreed to" or "subject to" is not a completion.',
    "announcement_date": "Use the date the deal was first announced, not a later closing date.",
}


def needs_resolving(f: dict) -> bool:
    return (f.get("finding_type") == "data_issue" and f.get("field") in RESOLVABLE_FIELDS
            and f.get("suggested_value") in (None, "") and f.get("issue_type") in ("missing_data", "inconsistency")
            and not f.get("evidence"))


_VERB = re.compile(r"\b(acquired by|bought by|sold to|acquires|acquired|to acquire|acquire|buys|bought|merges with|"
                   r"merge with|partners with|partner with|invests in|invest in|sells|sold)\b", re.I)
_CUT = re.compile(r"\s+(for|to|in|from|after|amid|as|with|and|via|through|by|following)\s+|[,:;(]|\s[–-]\s", re.I)


def title_party(title: str, company_name: str) -> Optional[str]:
    """The other side of a deal, read from the event title: 'JETNET Acquires WINGX' → 'WINGX'. The database often lists
    only one counterparty, and the title is then the only place that names the other. None when the title does not say."""
    hit = _VERB.search(title or "")
    if not hit:
        return None
    left, right = title[:hit.start()].strip(), title[hit.end():].strip()
    mine = m.normalize_name(company_name)
    for cand in (right, left):
        cand = _CUT.split(cand)[0].strip(" .\"'")
        if not cand or len(cand.split()) > 4:
            continue
        norm = m.normalize_name(cand)
        if norm and mine and (norm == mine or mine in norm or norm in mine):
            continue  # that side is the company itself
        return cand
    return None


def _parties(ev: dict, company: dict) -> Tuple[List[str], List[str]]:
    others = [c["name"] for c in ev["counterparties"] if c["name"] and not m.cps_equal(c, company)]
    if not others:
        named = title_party(ev.get("title") or "", company.get("name", ""))
        if named:
            others = [named]
    return [company.get("name", "")] + others, others


def build_queries(field: str, ev: dict, company: dict, company_url: Optional[str]) -> List[str]:
    """Primary-first: the company's own site, then wires, then the open web."""
    names, others = _parties(ev, company)
    name, other = company.get("name", ""), (others[0] if others else "")
    deal = "acquisition" if ev["deal_type"] in ("acquisition", "sale", "merger") else (ev["deal_type_raw"] or "deal")
    verb = "completes OR completed OR closes" if field == "closed_date" else "announces OR announced OR agrees"
    year = (ev["announcement_date"] or ev["closed_date"])
    year = str(year.year) if year else ""
    core = f'"{name}" "{other}" {verb} {deal} {year}'.strip() if other else f'"{name}" {verb} {deal} {year}'.strip()
    queries: List[str] = []
    own = sources.host_of(company_url or "")
    if own:
        queries.append(f"site:{own} {core}")
    other_site = ""
    for c in ev["counterparties"]:  # the counterparty's own release
        if c["announcement_url"] and not m.cps_equal(c, company):
            other_site = sources.host_of(c["announcement_url"])
            break
    if other_site:
        queries.append(f"site:{other_site} {core}")
    queries.append(f"{core} (prnewswire OR businesswire OR globenewswire)")
    queries.append(core)
    return queries


DEAL_URL_WORDS = ("acqui", "complet", "closes", "merger", "buy", "deal", "partner", "invest", "fund", "announce")


def _compact(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def url_relevance(url: str, others: List[str]) -> Tuple[int, int]:
    """(party score, deal-word score) read from the address alone: a page about another deal or another topic
    (a market report on the same site) must not push the real press release out of the few pages we read."""
    low, path = _compact(url), (url or "").lower()
    party = sum(1 for o in others if len(_compact(o)) >= 3 and _compact(o) in low)
    return party, sum(1 for w in DEAL_URL_WORDS if w in path)


def candidate_urls(queries: List[str], search: Callable[[str], List[str]], company_url: Optional[str],
                   limit: int = MAX_PAGES, others: Optional[List[str]] = None) -> List[str]:
    seen: List[str] = []
    for q in queries:
        try:
            urls = search(q) or []
        except Exception as exc:
            print(f"[ce_check] resolve search failed ({q[:60]!r}): {exc}", flush=True)
            continue
        for u in urls:
            if u and u.startswith("http") and u not in seen and not drafts.is_redirect(u) \
                    and sources.source_tier(u, company_url) != "blocked":
                seen.append(u)
    others = others or []

    def key(u: str):
        party, deal = url_relevance(u, others)
        relevant = party > 0 if others else deal > 0  # a page that names neither side cannot state this deal
        return (0 if relevant else 1, sources.source_rank(u, company_url), -(party * 3 + deal))

    return sorted(seen, key=key)[:limit]


def snippet(text: str, names: List[str], limit: int = SNIPPET_CHARS) -> str:
    """The sentences of the page that mention a party or a completion word, so the model reads the part that matters."""
    sents = re.split(r"(?<=[.!?])\s+", re.sub(r"\s+", " ", text or ""))
    low = [n.lower() for n in names if n]
    keep = [s for s in sents if len(s) <= 500 and (any(n in s.lower() for n in low) or COMPLETION_RE.search(s))]
    return " ".join(keep)[:limit]


def accept(field: str, raw: Dict[str, Any], page_text: str, names: List[str], ev: dict) -> Optional[Tuple[str, str]]:
    """(iso date, quote) if the answer passes every guard, else None."""
    value, quote = raw.get("value"), (raw.get("quote") or "").strip()
    if not value or not quote:
        return None
    d, approx = m.parse_date(value)
    if d is None or approx:
        return None
    norm = lambda t: re.sub(r"\s+", " ", t or "").strip().lower()  # noqa: E731
    if norm(quote) not in norm(page_text):
        return None  # a quote that is not on the page is made up
    if not any(n.lower() in quote.lower() for n in drafts.date_needles(d)):
        return None  # the date must be written in the quote
    if not any(n and n.lower() in quote.lower() for n in names):
        return None  # the sentence must be about this deal
    if field == "closed_date":
        if not COMPLETION_RE.search(quote):
            return None
        if ev["announcement_date"] and d < ev["announcement_date"]:
            return None
    if d > m.today():
        return None
    return m.iso(d), quote[:300]


def resolve_one(f: dict, ev: dict, company: dict, company_url: Optional[str], search: Callable[[str], List[str]],
                fetch_text: Callable[[str], str], extract: Extract) -> Optional[dict]:
    field = f["field"]
    names, others = _parties(ev, company)
    urls = candidate_urls(build_queries(field, ev, company, company_url), search, company_url, others=others)
    context = (f"{company.get('name')} and {', '.join(others) or 'its counterparty'}; {ev['deal_type_raw'] or 'deal'}; "
               f"announced {m.iso(ev['announcement_date']) or 'unknown'}")
    for url in urls:
        text = fetch_text(url)
        if not text:
            continue
        snip = snippet(text, names)
        if not snip or (field == "closed_date" and not COMPLETION_RE.search(snip)):
            continue  # nothing on the page about this deal (or no completion at all): no model call
        try:
            raw = extract(field, context, snip)
        except Exception as exc:
            print(f"[ce_check] resolve extract failed ({url[:60]!r}): {exc}", flush=True)
            continue
        got = accept(field, raw or {}, text, names, ev)
        if got:
            return {"value": got[0], "quote": got[1], "url": url, "tier": sources.source_tier(url, company_url)}
    return None


def resolve_findings(findings: List[dict], db_events: List[dict], company: dict, *, search: Callable[[str], List[str]],
                     fetch_text: Callable[[str], str], extract: Extract, company_url: Optional[str] = None,
                     max_resolve: int = 5) -> Tuple[List[dict], Dict[str, int]]:
    by_id = {e["id"]: e for e in db_events if e.get("id") is not None}
    stats = {"tried": 0, "resolved": 0, "not_found": 0, "skipped_cap": 0}
    for f in findings:
        if not needs_resolving(f):
            continue
        ev = by_id.get(f.get("corporate_event_id"))
        if ev is None:
            continue
        if stats["tried"] >= max_resolve:
            stats["skipped_cap"] += 1
            continue
        stats["tried"] += 1
        got = resolve_one(f, ev, company, company_url, search, fetch_text, extract)
        if not got:
            stats["not_found"] += 1
            continue
        f["suggested_value"] = got["value"]
        f["confidence"] = "medium"
        f["evidence"] = [{"field": f["field"], "source_url": got["url"], "quote": got["quote"], "found_by": "resolver"}]
        stats["resolved"] += 1
    return findings, stats


def default_extract() -> Extract:
    from llm_profiles import MODEL_FACT_EXTRACT, MODEL_FACT_EXTRACT_FALLBACKS
    from searxng_analyzer import openrouter_chat

    def extract(field: str, context: str, text: str) -> Dict[str, Any]:
        prompt = EXTRACT_PROMPT.format(context=context, what=WHAT[field], extra=EXTRA[field], text=text)
        raw = ""
        for model in (MODEL_FACT_EXTRACT, *MODEL_FACT_EXTRACT_FALLBACKS):
            raw = openrouter_chat(model, prompt, "ce_check resolve", timeout=30)
            if raw:
                break
        match = re.search(r"\{.*\}", raw or "", re.S)
        if not match:
            return {}
        try:
            data = json.loads(match.group(0))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    return extract
