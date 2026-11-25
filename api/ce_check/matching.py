"""
matching.py — pure logic for comparing a searched (AI) event with a DB event.

An AI event counts as already recorded when it is the same deal: amount (with a tolerance), funding round,
principal parties and the words of the descriptions agree, and the type and date (±90 days) confirm. See
classify(). No network, no LLM.
"""

from __future__ import annotations

import os
import re
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from . import roles
from .xano import parse_maybe_json

DATE_WINDOW_DAYS = 90
TARGET_TYPE_ID = 17
ACQUIRER_TYPE_ID = 18

# Open question #1 (Piero): Sale / Acquisition / Divestment describe one deal from
# different sides. Default: treat them as one type when matching.
SALE_ACQ_EQUIVALENT = os.getenv("CE_CHECK_SALE_ACQ_EQUIVALENT", "1").lower() in ("1", "true", "yes")

_SUFFIX_RE = re.compile(
    r"\b(inc|incorporated|corp|corporation|ltd|limited|llc|llp|plc|co|company|sa|nv|gmbh|ag|se|bv|pty|pte)\b\.?",
    re.I,
)
_STOP_WORDS = {"the", "a", "an", "and", "or", "to", "of", "in", "for", "with", "by", "from", "its", "as"}


# ── names ───────────────────────────────────────────────────────────────────

def normalize_name(name: str) -> str:
    s = (name or "").lower().replace("&", " and ")
    s = re.sub(r"[^\w\s]", " ", s)
    s = _SUFFIX_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


# ── dates ───────────────────────────────────────────────────────────────────

_DATE_FORMATS = (
    "%Y-%m-%d", "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y",
    "%m/%d/%Y", "%Y/%m/%d", "%B %Y", "%b %Y", "%Y",
)


def parse_date(value: Any) -> Tuple[Optional[date], bool]:
    """→ (date | None, approximate). Handles ISO strings, 'Jan 1, 2023 (approximate)' and epoch ms."""
    if value in (None, "", 0):
        return None, False
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000, tz=timezone.utc).date(), False
        except (OverflowError, OSError, ValueError):
            return None, False
    if isinstance(value, datetime):
        return value.date(), False
    if isinstance(value, date):
        return value, False
    s = str(value).strip()
    approx = "approx" in s.lower()
    s = re.sub(r"\(.*?\)", "", s).strip()
    s = s.split("T")[0]
    for fmt in _DATE_FORMATS:
        try:
            d = datetime.strptime(s, fmt).date()
            # "Mar 2024" / "2024" carry no real day — mark as approximate
            return d, approx or fmt in ("%B %Y", "%b %Y", "%Y")
        except ValueError:
            continue
    return None, approx


def date_diff_days(a: Optional[date], b: Optional[date]) -> Optional[int]:
    if not a or not b:
        return None
    return abs((a - b).days)


# ── deal types ──────────────────────────────────────────────────────────────

def canon_deal_type(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    if "ipo" in s or "listing" in s:
        return "ipo"
    if "merger" in s:
        return "merger"
    if any(k in s for k in ("divest", "sale", "sell", "sold", "disposal")):
        return "sale"
    if any(k in s for k in ("acqui", "buyout", "takeover", "lbo", "closing", "completion")):
        return "acquisition"
    if any(k in s for k in ("invest", "fund", "raise", "series", "seed", "venture", "capital", "round")):
        return "investment"
    if any(k in s for k in ("partner", "joint venture", "collaborat")):
        return "partnership"
    return s


_APPOINTMENT = re.compile(
    r"\b(appoints?|appointed|appointment|names|named|hires?|hired|promotes?|promoted|welcomes|"
    r"joins (?:the )?(?:board|as)|steps? down|resigns?|new (?:ceo|cfo|coo|cto|chair(?:man|woman)?))\b"
    r"[^.]{0,80}\b(ceo|cfo|coo|cto|cro|chair(?:man|woman)?|president|director|board|head of|chief|officer|vp)\b", re.I)
_TRANSACTION = {"acquisition", "sale", "merger", "ipo", "investment"}


def is_appointment(ev: dict) -> bool:
    """A leadership or board appointment is not a corporate event (reviewer, BenchSci: "not a Partnership but an
    appointment"). Only a transaction type with the appointment in the title keeps the event (e.g. a deal that
    also names a new CEO)."""
    return bool(_APPOINTMENT.search(ev.get("title") or "")) and ev.get("deal_type") not in _TRANSACTION


def types_compatible(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    if SALE_ACQ_EQUIVALENT and {a, b} <= {"acquisition", "sale"}:
        return True
    return False


# ── event normalisation ────────────────────────────────────────────────────

def _first(d: dict, *keys: str, default: Any = "") -> Any:
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return default


def _norm_cp(cp: dict) -> dict:
    name = _first(cp, "company_name", "name", "Company_name")
    type_text = str(_first(cp, "type", "counterparty_status", "counterparty_type"))
    type_id = _first(cp, "type_id", "counterparty_type_id", default=0)
    try:
        type_id = int(type_id)
    except (TypeError, ValueError):
        type_id = 0
    cid = _first(cp, "company_id", "new_company_id", "id", default=None)
    try:
        cid = int(cid) if cid else None
    except (TypeError, ValueError):
        cid = None
    return {
        "name": str(name or "").strip(),
        "id": cid,
        "type_id": type_id,
        "type": type_text,
        "individuals": [i for i in (cp.get("individuals") or []) if isinstance(i, dict)],
        "announcement_url": str(_first(cp, "announcement_url", "counterparty_announcement_url", "press_release_url")),
        "raw": cp,
    }


_ROLE_WORDS = {"ceo", "cfo", "coo", "cto", "cro", "ciso", "cpo", "cmo", "clo", "chief", "president", "founder", "cofounder",
               "co-founder", "director", "manager", "head", "officer", "spokesperson", "spokesman", "spokeswoman", "executive",
               "chairman", "chairwoman", "chair", "vp", "vice", "owner", "partner", "analyst", "representative", "team", "management"}


def plausible_person(name: str) -> bool:
    """A person's name, not a role: "Tapad CEO" and "Chief Executive Officer" are no one (found live: a fake individual
    would have been created on Accept). Needs two or more words and no role word among them."""
    words = [w for w in re.split(r"[\s,]+", (name or "").strip()) if w]
    if len(words) < 2:
        return False
    return not any(w.strip(".,;:()").lower() in _ROLE_WORDS for w in words)


def _norm_event(raw: dict, *, ai: bool) -> dict:
    cps_raw = parse_maybe_json(raw.get("counterparties")) or []
    cps = [_norm_cp(c) for c in cps_raw if isinstance(c, dict)]
    advisors_raw = parse_maybe_json(raw.get("advisors")) or []
    ann, ann_approx = parse_date(_first(raw, "Announcement Date", "announcement_date"))
    closed, _ = parse_date(_first(raw, "Closed Date", "closed_date"))
    if ai and ann and ann.month == 1 and ann.day == 1:
        ann_approx = True  # the 1st of January is how a year-only date reads: a guess, not a day (found live: 2020-01-01, 2025-01-01)
    investment = parse_maybe_json(raw.get("investment_data")) or {}
    if not isinstance(investment, dict):
        investment = {}
    amount = _first(raw, "investment_amount_m", default=None)
    if amount is None:
        amount = investment.get("investment_amount_m")
    if amount is None and ai:
        amount = parse_value_usd(raw.get("Event value (USD)"))  # the search engine's own figure, e.g. "$75,000,000"
    return {
        "id": None if ai else _first(raw, "event_id", "id", "corporate_event_id", default=None),
        "title": str(_first(raw, "Event (short)", "event_short", "title", "description", "Description")),
        "description": str(_first(raw, "description", "Description", "Event (short)", "event_short", "title")),
        "long_description": str(_first(raw, "long_description", "description_long")),
        "announcement_date": ann,
        "announcement_approx": ann_approx,
        "announcement_raw": _first(raw, "Announcement Date", "announcement_date"),
        "closed_date": closed,
        "closed_raw": _first(raw, "Closed Date", "closed_date"),
        "deal_type_raw": str(_first(raw, "Deal Type", "deal_type")),
        "deal_type": canon_deal_type(_first(raw, "Deal Type", "deal_type")),
        "deal_status": str(_first(raw, "Deal Status", "deal_status")),
        "source_url": str(_first(raw, "Source URL", "source_url")),
        "counterparties": cps,
        "advisors": [a for a in advisors_raw if isinstance(a, dict)] if isinstance(advisors_raw, list) else [],
        "amount": amount,
        "currency": _first(raw, "investment_currency", default="") or investment.get("currency_id", ""),
        "funding_stage": str(_first(raw, "funding_stage", default="") or investment.get("Funding_stage", "")),
        "raw": raw,
    }


def normalize_db_event(raw: dict) -> dict:
    return _norm_event(raw, ai=False)


def normalize_ai_event(raw: dict) -> dict:
    return _norm_event(raw, ai=True)


# ── sides ───────────────────────────────────────────────────────────────────

_PAREN = re.compile(r"\(([^)]{2,40})\)")


def name_aliases(name: str, former: Any = ()) -> set:
    """The forms one party can be written in: the name without a suffix, an acronym in brackets ('Direct Sourcing
    Solutions Inc. (DSSI)' is also 'dssi', which is how the database writes 'DSSI LLC'), and former names."""
    raw = name or ""
    out = set()
    base = normalize_name(_PAREN.sub(" ", raw))
    if base:
        out.add(base)
    for acro in _PAREN.findall(raw):
        a = normalize_name(acro)
        if len(a) >= 3:  # a short bracket ('(AI)', '(US)') would match too much
            out.add(a)
    for f in (former or ()):
        n = normalize_name(str(f))
        if n:
            out.add(n)
    return out


def _initials(name: str) -> str:
    return "".join(t[0] for t in normalize_name(name).split() if t)


def related_names(a: str, b: str) -> bool:
    """One company written two ways: a short and a full name ('CHD' / 'CHD Expert', 'TROVE' / 'TROVE Predictive Data
    Science') or an acronym and its words ('DEFG' / 'Distributed Energy Financial Group')."""
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    short, long_ = sorted((na, nb), key=len)
    if len(short) >= 3 and long_.startswith(short + " "):
        return True
    return " " not in short and len(short) >= 3 and _initials(long_) == short


def cps_equal(a: Optional[dict], b: Optional[dict]) -> bool:
    if not a or not b:
        return False
    if a.get("id") and b.get("id") and a["id"] == b["id"]:
        return True
    return bool(name_aliases(a["name"], a.get("aliases")) & name_aliases(b["name"], b.get("aliases")))


def _is_target(cp: dict) -> bool:
    return cp["type_id"] == TARGET_TYPE_ID or "target" in cp["type"].lower()


def _is_acquirer(cp: dict) -> bool:
    return cp["type_id"] == ACQUIRER_TYPE_ID or "acquirer" in cp["type"].lower()


def event_target(ev: dict, company: dict) -> Optional[dict]:
    for cp in ev["counterparties"]:
        if _is_target(cp):
            return cp
    # Funding rounds etc.: the checked company itself is the target.
    return {"name": company.get("name", ""), "id": company.get("id"), "aliases": company.get("aliases"),
            "type_id": TARGET_TYPE_ID, "type": "Target"} if company else None


def _others(ev: dict, target: Optional[dict]) -> List[dict]:
    return [cp for cp in ev["counterparties"] if not cps_equal(cp, target) and cp["name"]]


def sides_match(a: dict, b: dict, company: dict) -> Optional[bool]:
    """True/False, or None when either event has no counterparties (sides can't be compared)."""
    if not a["counterparties"] or not b["counterparties"]:
        return None
    ta, tb = event_target(a, company), event_target(b, company)
    if not cps_equal(ta, tb):
        return False
    oa, ob = _others(a, ta), _others(b, tb)
    if not oa and not ob:
        return True
    return any(cps_equal(x, y) for x in oa for y in ob)


def sides_swapped(a: dict, b: dict, company: dict) -> bool:
    """Same two parties but target and acquirer are reversed."""
    ta = next((c for c in a["counterparties"] if _is_target(c)), None)
    aa = next((c for c in a["counterparties"] if _is_acquirer(c)), None)
    tb = next((c for c in b["counterparties"] if _is_target(c)), None)
    ab = next((c for c in b["counterparties"] if _is_acquirer(c)), None)
    return bool(ta and aa and tb and ab and cps_equal(ta, ab) and cps_equal(aa, tb))


# ── keyword fallback (only when a DB event has no counterparties) ──────────

def _keywords(text: str) -> set:
    return set((text or "").lower().split()) - _STOP_WORDS


def keyword_similarity(a: str, b: str) -> float:
    ka, kb = _keywords(a), _keywords(b)
    if not ka or not kb:
        return 0.0
    return len(ka & kb) / max(len(ka), len(kb))


# ── classification ─────────────────────────────────────────────────────────

def _event_date(ev: dict) -> Optional[date]:
    return ev["announcement_date"] or ev["closed_date"]


# ── layered identity: amount, round, principals, description words ──────────
#
# The investors a search model attaches to an event are noisy (it mixes the investors of different rounds), and the
# database lists are incomplete. So investors never decide whether two events are the same deal. What decides:
#   amount (with a tolerance) · funding round (Series B…) · the principal parties of an M&A or partnership ·
#   the words of the title / description / long description that tell the company's events apart.
# Date and type then confirm; they do not decide alone (a news article about a deal can come out months later).

AMOUNT_TIGHT = 0.05   # within 5 %: the same figure, rounded
AMOUNT_LOOSE = 0.15   # within 15 %: reports of one deal that differ a little ($48.8m vs $50m)
FAR_DATE_MIN_SCORE = 3.5  # identity needed to call two events one deal when their dates are over a year apart
ID_STRONG = 4.0       # identity score from which two events are the same deal even when the date or type differs
_UNIT = {"bn": 1000.0, "billion": 1000.0, "b": 1000.0, "mn": 1.0, "million": 1.0, "m": 1.0, "k": 0.001}
_CUR = {"$": "USD", "£": "GBP", "€": "EUR"}
_MONEY = re.compile(r"([$£€])?\s?(\d[\d,]*(?:\.\d+)?)\s?(bn|billion|mn|million|m|b|k)\b", re.I)
_VALUATION_BEFORE = re.compile(r"(valuation|valued|worth|market cap|post-money|pre-money|\bat an?\s*$)", re.I)
_VALUATION_AFTER = re.compile(r"\s*(valuation|post-money|pre-money)", re.I)
_ROUND = re.compile(r"\b(pre-?seed|seed|series\s+[a-k])\b", re.I)
_GENERIC_WORDS = {
    "raises", "raised", "raise", "raising", "funding", "round", "valuation", "million", "billion", "investment",
    "invested", "invests", "investor", "investors", "investing", "participation", "existing", "returning", "start",
    "startup", "company", "announced", "announces", "led", "with", "from", "that", "this", "which", "has", "have",
    "been", "will", "also", "their", "other", "including", "provides", "providing", "platform", "based", "data",
}


def parse_amount(text: str) -> Tuple[Optional[float], Optional[str]]:
    """(amount in millions, currency) of the deal itself, from words like '$75m', '£50 million', '200m+'.
    A valuation ('at a $1.5bn valuation', 'valued at $1bn') is not the amount of the deal and is skipped."""
    text = text or ""
    for mt in _MONEY.finditer(text):
        # the words in front of this figure only (back to the last comma, semicolon or full stop): a valuation named
        # earlier in the sentence ("valued at $1bn, it raised $100 million") must not discard the next figure
        before = re.split(r"[,;.]\s", text[max(0, mt.start() - 40):mt.start()])[-1]
        after = text[mt.end():mt.end() + 14]
        if _VALUATION_BEFORE.search(before) or _VALUATION_AFTER.match(after):
            continue
        try:
            num = float(mt.group(2).replace(",", ""))
        except ValueError:
            continue
        return num * _UNIT[mt.group(3).lower()], _CUR.get(mt.group(1) or "")
    return None, None


def parse_value_usd(raw: Any) -> Optional[float]:
    """Millions from the search engine's value field: '$75,000,000', '$1.5B', '$44,000,000,000 (enterprise value)';
    'Undisclosed' and empty give None."""
    text = str(raw or "").strip()
    if not text or "undisclosed" in text.lower():
        return None
    amount, _cur = parse_amount(text)
    if amount:
        return amount
    mt = re.search(r"\d[\d,]*(?:\.\d+)?", text)
    if not mt:
        return None
    try:
        num = float(mt.group(0).replace(",", ""))
    except ValueError:
        return None
    return num / 1_000_000 if num >= 10_000 else None


def round_label(text: str) -> Optional[str]:
    mt = _ROUND.search(text or "")
    if not mt:
        return None
    return re.sub(r"\s+", " ", mt.group(1).lower()).replace("pre-seed", "preseed")


def _ev_text(ev: dict) -> str:
    return " ".join(str(ev.get(k) or "") for k in ("title", "description", "long_description"))


def event_facts(ev: dict) -> Dict[str, Any]:
    """amount (millions; the stored field wins over the words), its currency when the words give one, round label."""
    amount, cur = parse_amount(_ev_text(ev))
    try:
        stored = float(ev["amount"]) if ev.get("amount") not in (None, "") else None
    except (TypeError, ValueError):
        stored = None
    if stored and stored > 0:
        amount = stored
    return {"amount": amount, "currency": cur, "round": round_label(_ev_text(ev) + " " + str(ev.get("funding_stage") or ""))}


def amount_points(fa: Dict[str, Any], fb: Dict[str, Any]) -> float:
    a, b = fa["amount"], fb["amount"]
    if not a or not b or (fa["currency"] and fb["currency"] and fa["currency"] != fb["currency"]):
        return 0.0  # one side has no figure, or two currencies: say nothing
    rel = abs(a - b) / max(a, b)
    return 3.0 if rel <= AMOUNT_TIGHT else 2.0 if rel <= AMOUNT_LOOSE else -3.0


def facts_conflict(a: dict, b: dict) -> bool:
    """Two events state different rounds, or amounts that cannot be one deal: not the same deal."""
    fa, fb = event_facts(a), event_facts(b)
    if fa["round"] and fb["round"] and fa["round"] != fb["round"]:
        return True
    return amount_points(fa, fb) < 0


def _is_investor(cp: dict) -> bool:
    return roles.of(cp) == "investor"


def _principals(ev: dict) -> List[dict]:
    """The sides of the deal itself: not the tagged target, not an investor, not an adviser."""
    return [c for c in ev["counterparties"] if c["name"] and not _is_target(c) and roles.of(c) in ("acquirer", "seller", "partner", "other")]


def _tagged_target(ev: dict) -> Optional[dict]:
    return next((c for c in ev["counterparties"] if _is_target(c)), None)


def _tokens(text: str) -> set:
    return {w for w in re.findall(r"[a-z]{4,}", (text or "").lower()) if w not in _STOP_WORDS and w not in _GENERIC_WORDS}


def build_idf(db_events: List[dict]) -> Dict[str, float]:
    """How well a word tells the company's events apart: ~0 for words in every event (its own name, 'raises'),
    high for a word in one event (an investor, a round, 'valuation')."""
    import math
    from collections import Counter
    docs = [_tokens(_ev_text(e) + " " + " ".join(c["name"] for c in e["counterparties"])) for e in db_events]
    df: Counter = Counter()
    for d in docs:
        df.update(d)
    n = len(docs)
    return {t: math.log((n + 1) / (c + 1)) for t, c in df.items()}


def keyword_points(ai: dict, db: dict, idf: Optional[Dict[str, float]]) -> float:
    """Distinctive words the web event's own text shares with the database event's text (its long description
    names the round, the amount, the lead investor). Counterparty names of the web event are not used: that is
    where the model puts the wrong investors."""
    if not idf:
        return 0.0
    shared = _tokens(_ev_text(ai)) & _tokens(_ev_text(db) + " " + " ".join(c["name"] for c in db["counterparties"]))
    return min(3.5, sum(idf.get(t, 0.0) for t in shared))  # a word only ONE event of the company has (an investor, a rare name) is strong


def _name_in_text(name: str, text: str) -> bool:
    n = normalize_name(name)
    return bool(n) and n in normalize_name(text)


def classify(ai: dict, db: dict, company: dict, idf: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
    """
    Same deal, same deal with a field that differs, or another deal.

      sides unknown (an event without counterparties)  → words + date (as before), capped at medium
      hard no   : different tagged targets · different principals (M&A, partnership) · different round
      identity  : amount ±5 % +3, ±15 % +2, further −3 · round equal +3 · same tagged target +1 and principals equal +3 (M&A / partnership)
                  · distinctive words up to +3.5 · investors overlap +0.5 (a funding round: a hint, never the decision)
      identity ≥ 4          → matched, or uncertain (reason date / type) when the date or the type differs
      date and type agree   → matched when the date is within 30 days, or with a little identity
      identity ≥ 2          → uncertain (reason date), e.g. an article without a date about the same round
      else                  → missing
    """
    diff = date_diff_days(_event_date(ai), _event_date(db))
    date_ok = diff is not None and diff <= DATE_WINDOW_DAYS
    type_ok = types_compatible(ai["deal_type"], db["deal_type"])
    funding = ai["deal_type"] == "investment" and db["deal_type"] == "investment"  # a funding round on BOTH sides

    if not ai["counterparties"] or not db["counterparties"]:
        kw = keyword_similarity(ai["title"], db["description"]) >= 0.4
        if kw and date_ok:
            return {"status": "matched", "reason": "keyword", "date_diff": diff, "confidence_cap": "medium"}
        return {"status": "missing", "reason": "no_sides_no_keyword", "date_diff": diff, "confidence_cap": None}

    def out(status: str, reason: Optional[str], score: float = 0.0) -> Dict[str, Any]:
        return {"status": status, "reason": reason, "date_diff": diff, "confidence_cap": None, "score": round(score, 2)}

    ta, tb = _tagged_target(ai), _tagged_target(db)
    score = 0.0
    if ta and tb:
        if not cps_equal(ta, tb):
            if sides_swapped(ai, db, company) and date_ok:
                return out("uncertain", "sides_swapped")
            # the same target written another way (short / full name, acronym) in a deal with the same buyer
            same_buyer = any(cps_equal(x, y) for x in _principals(ai) for y in _principals(db))
            if not (not funding and related_names(ta["name"], tb["name"]) and same_buyer):
                return out("missing", "sides")
        if not funding:
            score += 1.0  # M&A / partnership: the same tagged target is part of the identity (a funding round's target is always the company)
    elif ta and _name_in_text(ta["name"], _ev_text(db)):
        score += 2.0  # the database event does not list the target, but its title / description names it
    elif tb and _name_in_text(tb["name"], _ev_text(ai)):
        score += 2.0
    elif not funding and (ta is None) != (tb is None):
        # exactly one side names a target and the other side's text never mentions it: a deal that names no target
        # (a list page, "13 acquisitions by E Source") is not the specific deal the record is about
        return out("missing", "sides")

    if not funding:  # M&A, partnership: the principal parties are the deal
        pa, pb = _principals(ai), _principals(db)
        if pa and pb:
            if not any(cps_equal(x, y) for x in pa for y in pb):
                return out("missing", "sides")
            score += 3.0
    elif any(cps_equal(x, y) for x in ai["counterparties"] for y in db["counterparties"] if _is_investor(x) and _is_investor(y)):
        score += 0.5

    fa, fb = event_facts(ai), event_facts(db)
    same_round = bool(fa["round"] and fb["round"] and fa["round"] == fb["round"])
    if fa["round"] and fb["round"]:
        if not same_round:
            return out("missing", "round")
        score += 3.0
    ap = amount_points(fa, fb)
    if ap < 0 and not same_round:
        return out("missing", "amount")  # $50m and $75m are two rounds; the same round may be reported with a different figure
    score += ap + keyword_points(ai, db, idf)

    if score >= ID_STRONG:
        if not date_ok and not type_ok:
            # an equity round of 2018 and a debt facility of 2021 are not one deal because $80m is within 15% of $70m
            return out("missing", "type_and_date", score)
        if date_ok and type_ok:
            return out("matched", None, score)
        return out("uncertain", "date" if not date_ok else "type", score)
    if date_ok and type_ok and (diff <= 30 or score >= 1.0):
        return out("matched", None, score)
    far = diff is not None and diff > 365
    # A date more than a year away needs strong identity (a word only this event has, such as its investor) to stay
    # the same deal: else it is a different deal. A wrong date on the web ("2026" for a 2019 investment) is common.
    if score >= (FAR_DATE_MIN_SCORE if far else 2.0) and (diff is None or type_ok):
        return out("uncertain", "date", score)
    if date_ok and not type_ok and score >= 1.0:
        return out("uncertain", "type", score)
    return out("missing", "type_and_date" if not type_ok else "identity", score)


_RANK = {"matched": 0, "uncertain": 1, "missing": 2}


def find_match(ai: dict, db_events: List[dict], company: dict) -> Dict[str, Any]:
    """Best DB counterpart for an AI event: matched beats uncertain beats missing; the higher identity score,
    then the closer date, wins."""
    best: Optional[Dict[str, Any]] = None
    idf = build_idf(db_events) if db_events else None
    for db in db_events:
        res = classify(ai, db, company, idf)
        res["db_event"] = db
        key = (_RANK[res["status"]], -(res.get("score") or 0.0), res["date_diff"] if res["date_diff"] is not None else 10**9)
        if best is None or key < best["_key"]:
            res["_key"] = key
            best = res
    if best is None:
        return {"status": "missing", "reason": "no_db_events", "date_diff": None, "confidence_cap": None, "db_event": None}
    best.pop("_key", None)
    if best["status"] == "missing":
        best["db_event"] = None
    return best


def find_duplicates(db_events: List[dict], company: dict) -> List[Tuple[dict, dict]]:
    """Pairs of DB events with the same sides, type and a date within 90 days."""
    pairs: List[Tuple[dict, dict]] = []
    for i, a in enumerate(db_events):
        for b in db_events[i + 1:]:
            if sides_match(a, b, company) is not True:
                continue
            if not types_compatible(a["deal_type"], b["deal_type"]):
                continue
            if facts_conflict(a, b):
                continue  # a Series B and a Series C, or $50m and $100m: two deals
            diff = date_diff_days(_event_date(a), _event_date(b))
            if diff is not None and diff <= DATE_WINDOW_DAYS:
                pairs.append((a, b))
    return pairs


def iso(d: Optional[date]) -> str:
    return d.isoformat() if d else ""


def today() -> date:
    return date.today()
