"""
roles.py — what a party of a corporate event IS, from the role the platform gives it.

The platform's counterparty roles (Xano counterparty_roles catalog):
  principals : Target (17) · Acquirer (18) · Bidder (34) · Divestor (30) ·
               Investor majority (19) · minority (33) · unknown size (24)
  advisors   : Investment Banker (39) · Financial Due Diligence (40) · Accounting Adviser (42) · Lender (32) ·
               Debt Provider (35) · Restructuring Advisor (37) · Technology Advisor (38) · Pricing Study (36) …
A "Partner" role does not exist in the catalog: the reviewer picks the sides of a partnership in the CMS.

category() turns a role (its text, or its id when the text is empty) into one of
  target · acquirer · seller · investor · advisor · partner · other
so the checks ask "is this an investor / an advisor / a deal side?" the same way everywhere, and never decide that
from a company's name.
"""

from __future__ import annotations

from typing import Optional

ID_CATEGORY = {17: "target", 18: "acquirer", 34: "acquirer", 30: "seller", 19: "investor", 24: "investor", 33: "investor",
               25: "investor", 26: "investor", 20: "partner"}  # 25 / 26 / 20: the older ids of the fallback catalog
_ADVISOR_FRAGMENTS = ("advis", "banker", "lender", "debt provider", "due diligence", "counsel", "legal", "law firm", "accounting",
                      "auditor", "pricing study", "restructuring", "consult", "management team", "broker")


def category(type_text: Optional[str], type_id: Optional[int] = None) -> str:
    t = (type_text or "").strip().lower()
    if t:
        if "investor" in t:
            return "investor"
        if any(f in t for f in _ADVISOR_FRAGMENTS):
            return "advisor"
        if "target" in t:
            return "target"
        if "acquirer" in t or "bidder" in t or "buyer" in t:
            return "acquirer"
        if "seller" in t or "divest" in t or "vendor" in t:
            return "seller"
        if "partner" in t or "joint venture" in t or t == "jv":
            return "partner"
    try:
        return ID_CATEGORY.get(int(type_id), "other") if type_id else "other"
    except (TypeError, ValueError):
        return "other"


def of(cp: dict) -> str:
    """Category of a normalized counterparty (keys type / type_id) or of a payload party (source_type / source_type_id)."""
    if cp.get("source_type") or cp.get("source_type_id"):
        return category(cp.get("source_type"), cp.get("source_type_id"))
    return category(cp.get("type"), cp.get("type_id"))


# deal sides: the parties that ARE the deal (not its money, not its advisers)
SIDES = ("target", "acquirer", "seller", "partner")
