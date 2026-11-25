"""
drafts.py — turn an AI event that is missing in the DB into a missing_event finding.

Pure helpers: dedupe keys, confidence, evidence quotes, fuzzy people matching.
Lookups (company ids, enrichment, page text) are injected by service.py.
"""

from __future__ import annotations

import difflib
import re
from datetime import date
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from . import matching as m, roles, sources

PRESS_DOMAINS = (
    "prnewswire.com", "businesswire.com", "globenewswire.com", "newswire.com", "sec.gov",
    "reuters.com", "bloomberg.com", "ft.com", "wsj.com",
)
AGGREGATOR_DOMAINS = (
    "crunchbase.com", "pitchbook.com", "dealroom.co", "tracxn.com", "cbinsights.com",
    "zoominfo.com", "owler.com", "growjo.com", "craft.co", "wikipedia.org", "clay.com", "rocketreach.co",
    "cbinsights.com", "dealroom.co", "latka.com", "getlatka.com", "tofler.in",
)
SOFT_TYPES = {"award", "accelerator", "grant"}
PEOPLE_MATCH_RATIO = 0.88
LAW_FIRM = re.compile(r"\b(llp|law|legal|solicitors?|attorneys?|counsel|avocats?|rechtsanw\w*)\b", re.I)


def _role_name(name: str) -> str:
    """Data Steward ruling: the platform's role for a debt provider is "Debt Provider", never "Lender"."""
    return "Debt Provider" if (name or "").strip().lower() == "lender" else name


def _host(url: str) -> str:
    try:
        return (urlparse(url).netloc or "").lower().removeprefix("www.")
    except Exception:
        return ""


def _is(url: str, domains) -> bool:
    h = _host(url)
    return any(h == d or h.endswith("." + d) for d in domains)


# ── source url ─────────────────────────────────────────────────────────────

def is_redirect(url: str) -> bool:
    """Search-engine wrapper links (google.com/goto, /url) — not a usable source for a reviewer."""
    try:
        u = urlparse(url or "")
    except Exception:
        return False
    return _host(url) in ("google.com", "news.google.com") and u.path.startswith(("/goto", "/url", "/rss/articles"))


def clean_source_url(url: str, fallbacks: Optional[List[str]] = None) -> str:
    """Unwrap a redirect link; if it is opaque, take the first direct fallback (e.g. a counterparty announcement URL)."""
    url = url or ""
    if _is(url, AGGREGATOR_DOMAINS):  # a generic funding overview is no source: prefer a direct press link
        for fb in fallbacks or []:
            if fb and fb.startswith("http") and not is_redirect(fb) and not _is(fb, AGGREGATOR_DOMAINS):
                return fb
        return url
    if not is_redirect(url):
        return url
    q = parse_qs(urlparse(url).query)
    for key in ("q", "url"):
        for cand in q.get(key, []):
            if cand.startswith("http") and not is_redirect(cand):
                return cand
    for fb in fallbacks or []:
        if fb and fb.startswith("http") and not is_redirect(fb):
            return fb
    return url


# ── dedupe key ─────────────────────────────────────────────────────────────

def missing_dedupe_key(company_id: int, ev: dict, target: Optional[dict], company: Optional[dict] = None) -> str:
    """{company_id}|missing|{deal_type}|{target id or name}|{year}|{funding_stage}.
    A year, not a month: sources drift. For an acquisition / sale / merger of ANOTHER company the year is left out: the
    deal is that company's, and the date the search reads for it changes from run to run (StrategyWise came as 2021,
    2022 and 2020 in three runs, and each run stored it again)."""
    d = ev["announcement_date"] or ev["closed_date"]
    target_ref = (target or {}).get("id") or m.normalize_name((target or {}).get("name", ""))
    named_other = bool(ev["deal_type"] in ("acquisition", "sale", "merger") and target and company
                       and not (target.get("id") == company.get("id") or m.cps_equal(target, company)))
    year = "" if named_other else (d.year if d else "")
    return f"{company_id}|missing|{ev['deal_type_raw'] or ev['deal_type']}|{target_ref}|{year}|{ev['funding_stage']}"


# ── evidence ───────────────────────────────────────────────────────────────

def date_needles(d: Optional[date], exact: bool = False) -> List[str]:
    if not d:
        return []
    day = str(d.day)
    ord_day = day + ("th" if 10 <= d.day % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(d.day % 10, "th"))
    month, mon = d.strftime("%B"), d.strftime("%b")
    mons = {mon, "Sept"} if d.month == 9 else {mon}  # Sep / Sept
    out = [f"{month} {day}, {d.year}", f"{month} {day} {d.year}", f"{month} {ord_day}, {d.year}", f"{month} {ord_day} {d.year}",
           f"{day} {month} {d.year}", f"{day} {month}, {d.year}", f"{ord_day} {month} {d.year}", f"{ord_day} of {month} {d.year}",
           d.isoformat(), f"{d.day:02d}.{d.month:02d}.{d.year}", f"{d.day:02d}/{d.month:02d}/{d.year}",
           f"{d.month:02d}/{d.day:02d}/{d.year}", f"{day}.{d.month}.{d.year}"]
    for s in mons:  # Mar 15, 2023 · Mar. 15, 2023 · 15 Mar 2023 · 15 Mar. 2023
        out += [f"{s} {day}, {d.year}", f"{s}. {day}, {d.year}", f"{s} {day} {d.year}", f"{s}. {day} {d.year}",
                f"{day} {s} {d.year}", f"{day} {s}. {d.year}", f"{ord_day} {s} {d.year}"]
    if not exact:
        out += [d.strftime("%B %Y"), d.strftime("%b %Y")]  # month only: weakest match, kept last
    return out


_ABBREV_END = re.compile(r"\b(Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec|Inc|Ltd|Corp|Co|Mr|Mrs|Ms|Dr|St|No|vs|U\.S|e\.g|i\.e)\.$")


def split_sentences(text: str) -> List[str]:
    """Sentences of a page. A full stop after an abbreviation ('Mar.', 'Inc.') is not the end of a sentence:
    splitting there would cut 'on Mar. 15, 2023' in two and lose the date."""
    parts = re.split(r"(?<=[.!?])\s+", re.sub(r"\s+", " ", text or ""))
    out: List[str] = []
    for part in parts:
        if out and _ABBREV_END.search(out[-1]):
            out[-1] = f"{out[-1]} {part}"
        else:
            out.append(part)
    return out


def find_quote(text: str, needles: List[str], max_len: int = 300, require_any: Optional[List[str]] = None) -> str:
    """First sentence of the page that contains any needle (and any of require_any, e.g. company names).
    Navigation/menu text comes as one huge "sentence" — those are skipped. '' if none — never fabricate a quote."""
    if not text:
        return ""
    low_needles = [n.lower() for n in needles if n]
    require = [r.lower() for r in (require_any or []) if r]
    if not low_needles:
        return ""
    for sent in split_sentences(text):
        if len(sent) > 400:
            continue
        s = sent.lower()
        is_meta = sent.startswith("Published:") and "(page metadata)" in sent  # page.py: the date lives in the metadata only
        if require and not is_meta and not any(r in s for r in require):
            continue
        if any(n in s for n in low_needles):
            return sent.strip()[:max_len]
    return ""


def build_evidence(ev: dict, field: str, value: Any, fetch_text: Callable[[str], str]) -> List[dict]:
    """[{field, source_url, quote}] for one field of an AI event; quote is taken verbatim from the source page."""
    url = ev["source_url"]
    if not url:
        return []
    if field == "announcement_date":
        d = value if isinstance(value, date) else m.parse_date(value)[0]
        needles = date_needles(d)
    elif field == "deal_type":
        needles = [str(value), "acquire", "acquisition", "raise", "funding", "merger", "divest"]
    else:  # counterparties / other
        needles = [c["name"] for c in ev["counterparties"] if c["name"]]
    names = [c["name"] for c in ev["counterparties"] if c["name"]] + list(ev.get("aliases") or [])  # + former names of the company
    if field == "deal_type":
        # A deal's quote must name the other side ("Insurity acquires Systema"), else any sentence about the company's
        # "strategic acquisitions" passes and the judge, rightly, cannot confirm THIS deal (seen live: Oceanwide, Systema).
        selfs = [str(x) for x in (ev.get("self_names") or [])] + list(ev.get("aliases") or [])
        others = [c["name"] for c in ev["counterparties"] if c["name"] and roles.of(c) in roles.SIDES
                  and not any(m.related_names(c["name"], x) for x in selfs)]
        if others:
            names = others + [a for o in others for a in m.name_aliases(o)]
    text = fetch_text(url)
    quote = ""
    if field == "announcement_date" and d:  # a sentence with the exact day first, the month only after it
        quote = find_quote(text, date_needles(d, exact=True), require_any=names)
    quote = quote or find_quote(text, needles, require_any=names)
    return [{"field": field, "source_url": url, "quote": quote}]


def pick_source(ev: dict, candidates: List[str], fetch_text: Callable[[str], str], d: Any,
                search: Optional[Callable[[], List[str]]] = None, max_tries: int = 4,
                company_url: Optional[str] = None):
    """(source_url, evidence). Quotes are taken from the page itself, so a paywalled, login-walled or aggregator
    source gives none. Then try the event's other known addresses (counterparty announcements, enrichment links),
    then a web search for a free copy. First page that quotes both the date and the deal type wins; with none,
    the best partial page, and with none at all the original source (low confidence)."""
    def evidence_for(url: str) -> List[dict]:
        e = {**ev, "source_url": url}
        return (build_evidence(e, "announcement_date", d, fetch_text)
                + build_evidence(e, "deal_type", ev["deal_type_raw"], fetch_text))

    tried: set = set()
    best: list = [0, None, None]

    def go(urls: List[str], budget: int):
        n_tried = 0
        for u in urls:
            if n_tried >= budget:
                return None
            if not u or not u.startswith("http") or u in tried or is_redirect(u) or _is(u, AGGREGATOR_DOMAINS):
                continue
            tried.add(u)
            n_tried += 1
            evd = evidence_for(u)
            n = sum(1 for x in evd if x.get("quote"))
            if n == 2:
                return u, evd
            if n > best[0]:
                best[:] = [n, u, evd]
        return None

    # Data Steward order: the company's own page, then a wire copy, a register, and only then trade press
    found = go(sources.sort_by_tier([ev["source_url"]] + list(candidates or []), company_url), max_tries)
    if not found and search is not None:
        try:
            found = go(sources.sort_by_tier(search(), company_url), 3)
        except Exception as exc:  # the search is a bonus, never a reason to fail the run
            print(f"[ce_check] source search failed: {exc}", flush=True)
    if found:
        return found
    if best[1]:
        return best[1], best[2]
    url = ev["source_url"]
    return url, (evidence_for(url) if url else [])


# ── confidence ─────────────────────────────────────────────────────────────

def doubtful_fields(ev: dict, evidence: List[dict]) -> List[str]:
    """Fields the checker cannot back up. The event itself is confirmed by the deal-type quote; a date without a
    quote on the page, or an approximate date, is what a reviewer should look at (shown as a highlight in the CMS)."""
    quoted = {e["field"] for e in evidence if e.get("quote")}
    out = []
    if "deal_type" not in quoted:
        out.append("deal_type")
    if "announcement_date" not in quoted or ev["announcement_approx"]:
        out.append("announcement_date")
    return out


def draft_confidence(ev: dict, evidence: List[dict], *, enrich_ok: bool, extra_sources: int, cap: Optional[str] = None) -> str:
    """
    high:   press release OR two independent sources, key fields filled and quoted
    medium: one reliable source; also an event whose type is quoted but whose date is doubtful (flagged, see
            doubtful_fields) — the data is right, the date needs a look
    low:    no usable source (none, aggregator), enrichment failed, or the deal type itself is not quoted
    """
    quoted = {e["field"] for e in evidence if e.get("quote")}
    url = ev["source_url"]
    if not url or _is(url, AGGREGATOR_DOMAINS) or not enrich_ok or "deal_type" not in quoted:
        level = "low"
    elif doubtful_fields(ev, evidence):
        level = "medium"
    else:
        filled = bool(ev["announcement_date"] and ev["deal_type"] and ev["counterparties"])
        if filled and (_is(url, PRESS_DOMAINS) or extra_sources >= 1):
            level = "high"
        else:
            level = "medium"
    if (ev["deal_type_raw"] or "").strip().lower() in SOFT_TYPES and not ev["amount"]:
        level = "low"  # an award / accelerator / grant with no amount is not confirmed as a deal
    order = ["low", "medium", "high"]
    if cap and order.index(cap) < order.index(level):
        level = cap
    return level


def prerank(ev: dict) -> int:
    """Cheap score before any network call: how likely a draft of this event ends up medium/high."""
    url = ev["source_url"] or ""
    score = 0
    if url and not is_redirect(url) and not _is(url, AGGREGATOR_DOMAINS):
        score += 3
        if _is(url, PRESS_DOMAINS):
            score += 2
    if not ev["announcement_approx"]:
        score += 2
    if ev["announcement_date"] and ev["deal_type"]:
        score += 2
    score += min(len(ev["counterparties"]), 3)
    return score


# ── people ─────────────────────────────────────────────────────────────────

def match_person(name: str, known: List[dict]) -> Optional[int]:
    """Fuzzy name → individual_id against known people [{name, id}]. None when no confident match."""
    n = m.normalize_name(name)
    if not n:
        return None
    best, best_ratio = None, 0.0
    for p in known:
        pn = m.normalize_name(p.get("name", ""))
        if not pn:
            continue
        ratio = difflib.SequenceMatcher(None, n, pn).ratio()
        a, b = n.split(), pn.split()
        if a and b and a[-1] == b[-1] and a[0][0] == b[0][0]:  # "J. Smith" vs "John Smith"
            ratio = max(ratio, PEOPLE_MATCH_RATIO)
        if ratio > best_ratio:
            best, best_ratio = p, ratio
    return int(best["id"]) if best and best_ratio >= PEOPLE_MATCH_RATIO and best.get("id") else None


# ── description / closing date sanity ──────────────────────────────────────

_SENT = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")
_CLOSE_SENT = re.compile(r"\b(closed|completed|finali[sz]ed)\b[^.]*\b\d{4}\b", re.I)


_ICO = re.compile(r"\b(ico|initial coin offering|token sale|token offering|pre-?ico|presale)\b", re.I)
_YEAR = re.compile(r"\b(19|20)\d{2}\b")
_CLAUSE = re.compile(r",\s+(?:with|which|including|while|as well as|and the funds|the funds)\b")


_STAGE = re.compile(r"\b(pre-?seed|seed|angel|series\s+[a-k]\d?\+?|growth equity|bridge|pre-?ipo|venture round|mezzanine|convertible)\b", re.I)


def settle_stage(stage, *texts: str):
    """Funding stage only when the event itself states it, and only a real stage: "closed" or "round" is no stage (found
    live: "closed" in "has closed its Series C", the real stage). An ICO / token sale has no stage tag on the platform
    (reviewer, Chainlink: "this is not a Series A ... left blank"), and a stage named only for another round is dropped."""
    blob = " ".join(t or "" for t in texts)
    if _ICO.search(blob):
        return None
    if stage and not _STAGE.fullmatch(str(stage).strip()):
        found = _STAGE.search(blob)  # the given label is no stage: read it from the event's own words
        stage = re.sub(r"\s+", " ", found.group(0)).strip().title().replace("Pre-Seed", "Pre-Seed") if found else None
    if stage and str(stage).lower() not in blob.lower():
        return None
    return stage or None


def tighten_long_description(text: str, ann_year: Optional[int], max_sentences: int = 3, max_len: int = 450) -> str:
    """Drop sentences about a later year (another round), then keep the first few sentences within max_len."""
    out = []
    for sent in _SENT.split((text or "").strip()):
        years = [int(m_.group(0)) for m_ in _YEAR.finditer(sent)]
        if ann_year and years and min(years) > ann_year + 1:
            continue
        out.append(sent)
    res = ""
    for sent in out[:max_sentences]:
        if res and len(res) + 1 + len(sent) > max_len:
            break
        res = f"{res} {sent}".strip()
    return res


def short_description(text: str, max_len: int = 220) -> str:
    """Reviewer feedback (GovExec): the short description is one sentence."""
    text = (text or "").strip()
    first = _SENT.split(text, 1)[0] if text else ""
    if len(first) > 100:
        first = _CLAUSE.split(first, 1)[0].rstrip(".") + "."
    return first if len(first) <= max_len else first[:max_len].rsplit(" ", 1)[0].rstrip(",;:") + "."


_CUR = {"USD": "$", "EUR": "€", "GBP": "£"}


def _money(value, currency) -> str:
    """14 (millions) -> "$14m"; 0.5 -> "$500k"; 1400 -> "$1.4bn". Unknown currency keeps its code."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    cur = (currency or "USD").upper()
    sym = _CUR.get(cur, cur + " ")
    if v >= 1000:
        num, unit = v / 1000, "bn"
    elif v >= 1:
        num, unit = v, "m"
    else:
        num, unit = v * 1000, "k"
    return f"{sym}{num:.1f}".rstrip("0").rstrip(".") + unit


def headline(deal_type: str, cps: List[dict], amount, currency, stage, fallback_target: str = "") -> str:
    """The short description as the platform writes it: "Tango raises $14m in Series A round", "Octus acquires Acme".
    Empty when the event has no clear sides: the caller then keeps the model's one-sentence description."""
    names = lambda role: [c["name"] for c in cps if roles.of(c) == role and c.get("name")]
    targets, buyers = names("target"), names("acquirer")
    if deal_type == "investment":
        who = (targets or ([fallback_target] if fallback_target else []))[:1]
        if not who:
            return ""
        money, st = _money(amount, currency), (stage or "").strip()
        if money and st:
            return f"{who[0]} raises {money} in {st} round"
        if money:
            return f"{who[0]} raises {money}"
        return f"{who[0]} raises {st} round" if st else ""
    if deal_type == "acquisition" and targets and buyers:
        return f"{buyers[0]} acquires {targets[0]}"
    if deal_type == "partnership":
        sides = [c["name"] for c in cps if c.get("name")][:2]
        return f"{sides[0]} and {sides[1]} partner" if len(sides) == 2 else ""
    return ""


NOT_CLOSED_STATUSES = {"announced", "pending", "in progress", "expected", "proposed", "terminated", "cancelled", "canceled", "withdrawn", "rumoured", "rumored"}


def settle_closing(ann, closed, status: str, deal_type: str, long_description: str):
    """(closed_date, long_description). A closing date more than a year after the announcement is almost always
    the model reading today's date, so drop it; a completed non-partnership deal with no usable closing date
    closed on the announcement day (reviewer rule: announced and closed on the same day, nothing after)."""
    bad = bool(closed and ann and (closed < ann or (closed - ann).days > 365))
    if bad:
        long_description = " ".join(x for x in _SENT.split(long_description or "") if not _CLOSE_SENT.search(x))
        closed = None
    if closed and (status or "").strip().lower() in NOT_CLOSED_STATUSES:
        closed = None  # a deal that is only announced, pending or ended has no closing date (found live: Announced + a closed date)
    if not closed and ann and (status or "").lower() == "completed" and deal_type != "partnership":
        closed = ann
    return closed, long_description


# ── draft payload ──────────────────────────────────────────────────────────

def build_payload(ev: dict, *, resolve_company: Callable[[str], Optional[int]], known_people: List[dict],
                  enriched: Optional[dict] = None, company: Optional[dict] = None) -> Dict[str, Any]:
    enriched = enriched or {}
    cps = []
    # An acquisition / sale / merger that already names its buyer and its target has two sides. The investors the
    # search lists next to them are mostly the buyer's own backers (E Source: Align Capital, Allianz), not parties
    # of this deal, and the platform records such events with the two sides only. They go to dropped_parties.
    cats = [roles.of(c) for c in ev["counterparties"]]
    drop_investors = ev["deal_type"] in ("acquisition", "sale", "merger") and "acquirer" in cats and "target" in cats
    dropped_parties = []
    # one company listed twice with two roles (Vector Capital as Acquirer and as Investor): keep the side of the deal
    twice: Dict[str, dict] = {}
    for cp in ev["counterparties"]:
        key = m.normalize_name(cp["name"])
        if key and (key not in twice or (roles.of(twice[key]) == "investor" and roles.of(cp) != "investor")):
            twice[key] = cp
    for cp in ev["counterparties"]:
        key = m.normalize_name(cp["name"])
        if key and twice.get(key) is not cp:
            dropped_parties.append({"name": cp["name"], "role": cp["type"], "reason": "the same company is already listed with its role in the deal"})
            continue
        if drop_investors and roles.of(cp) == "investor":
            dropped_parties.append({"name": cp["name"], "role": cp["type"], "reason": "investor listed next to the buyer and the target, not a party of this deal"})
            continue
        is_self = bool(company and (cp["id"] == company.get("id") or m.cps_equal(cp, company)))
        cid = company["id"] if is_self else (cp["id"] or resolve_company(cp["name"]))
        people = []
        for ind in cp["individuals"]:
            if not m.plausible_person(ind.get("name", "")):
                continue  # a role, not a person ("Tapad CEO")
            iid = match_person(ind.get("name", ""), known_people)
            people.append({"name": ind.get("name", ""), "title": ind.get("title", ""),
                           "individual_id": iid, "is_new": iid is None})
        type_id, type_name = cp["type_id"] or None, cp["type"]
        if ev["deal_type"] == "partnership":  # Target/Acquirer make no sense here — the reviewer picks the role in the CMS
            type_id, type_name = None, "Partner"
        cps.append({"name": cp["name"], "source_type_id": cp["type_id"] or None, "source_type": cp["type"],  # the role the search gave it
                    "type_id": type_id, "type": _role_name(type_name),
                    "announcement_url": cp["announcement_url"], "company_id": cid, "is_new": cid is None,
                    "key_people": people})
    advisors = []
    for a in ev["advisors"]:
        name = a.get("advisor_name") or a.get("name") or ""
        if LAW_FIRM.search(name) or LAW_FIRM.search(str(a.get("advisor_type", ""))):
            continue  # Data Steward ruling: never ask for a law firm as an adviser; financial advisers only
        cid = resolve_company(name) if name else None
        advisors.append({"name": name, "role": a.get("advisor_type", ""), "advised_party": a.get("advised_party", ""),
                         "announcement_url": a.get("announcement_url", ""), "company_id": cid, "is_new": cid is None})
    closed, long_desc = settle_closing(ev["announcement_date"], ev["closed_date"], ev["deal_status"], ev["deal_type"],
                                       enriched.get("long_description") or ev["long_description"])
    src = ev["source_url"] or ""
    if _is(src, AGGREGATOR_DOMAINS):
        better = [u for u in (enriched.get("evidence_links") or []) if u and not _is(u, AGGREGATOR_DOMAINS) and not is_redirect(u)]
        if better:
            src = better[0]
    ann = ev["announcement_date"]
    approx = bool(ev["announcement_approx"] or (ann and ann.day == 1 and (ann.month == 1 or _is(ev["source_url"] or "", AGGREGATOR_DOMAINS))))
    long_desc = tighten_long_description(long_desc, (ann or ev["closed_date"] or date.today()).year if (ann or ev["closed_date"]) else None)
    stage = settle_stage(enriched.get("stage") or ev["funding_stage"], ev["title"], ev["description"], long_desc)
    return {
        "description": headline(ev["deal_type"], cps, enriched.get("amount") if enriched.get("amount") is not None else ev["amount"],
                                enriched.get("currency") or ev["currency"], stage,
                                (company or {}).get("name") or "") or short_description(enriched.get("description") or ev["description"]),
        "long_description": long_desc,
        "announcement_date": m.iso(ev["announcement_date"]) or None,
        "announcement_date_approximate": approx,
        "closed_date": m.iso(closed) or None,
        "deal_type": ev["deal_type_raw"] or None,
        "deal_status": ev["deal_status"] or None,
        "counterparties": cps,
        "advisors": advisors,
        "amount": {
            "value": enriched.get("amount") if enriched.get("amount") is not None else ev["amount"],
            "currency": enriched.get("currency") or ev["currency"] or None,
            "funding_stage": stage,
        },
        "source_url": src or None,
        **({"dropped_parties": dropped_parties + list(ev.get("_dropped_parties") or [])} if (dropped_parties or ev.get("_dropped_parties")) else {}),
    }
