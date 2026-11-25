"""
xano.py — read-only Xano access for the Company Classification Generator.

Reuses the same "Peers & Competitors" Xano API group (api:1HMAPNSY) already
wired into api/competitors/xano.py — search_companies and get_company_details
now also return product_type / revenue_model / data_collection_method.

This module intentionally has no write/patch calls: the generator only ever
produces a draft Change Request for human review, never writes to Xano.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from api.competitors.xano import get_company_details as _get_company_details_raw
from api.competitors.xano import search_companies as _search_companies_raw


def search_companies(query: str, per_page: int = 10) -> List[Dict[str, Any]]:
    """GET /search_companies — simple name search (ILIKE)."""
    return _search_companies_raw(query, per_page=per_page)


def _parse_json_field(value: Any) -> list:
    """Xano returns product_type/revenue_model/data_collection_method/sectors
    as JSON-encoded strings (e.g. "[]" or a stringified array of objects)."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        try:
            parsed = json.loads(stripped)
            return parsed if isinstance(parsed, list) else []
        except (json.JSONDecodeError, TypeError):
            return []
    return []


def get_company_details(company_id: int) -> Optional[Dict[str, Any]]:
    """GET /get_company_details, with the classification fields (and sectors)
    decoded from Xano's JSON-string encoding into plain Python lists/dicts.

    Returns None if the company has no row. If the classification keys are
    absent entirely (older Xano deploy without them), they come back as None
    so the caller can distinguish "empty ([] returned)" from
    "not returned by MCP" per the workflow's MCP_MISSING_FIELDS flag.
    """
    row = _get_company_details_raw(company_id)
    if row is None:
        return None

    out = dict(row)
    for field in ("product_type", "revenue_model", "data_collection_method"):
        if field in row:
            out[field] = _parse_json_field(row[field])
        else:
            out[field] = None  # key missing entirely from Xano response

    sectors = row.get("sectors")
    if isinstance(sectors, str):
        try:
            out["sectors"] = json.loads(sectors)
        except (json.JSONDecodeError, TypeError):
            out["sectors"] = {}
    elif sectors is None:
        out["sectors"] = {}

    return out
