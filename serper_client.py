# serper_client.py
# Serper (google.serper.dev) search helpers for the parallel query-engine path (v1 + v2).
# Returns SerpAPI-compatible organic_results / images_results shapes for drop-in use.

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

import aiohttp
import requests

SERPER_URL = "https://google.serper.dev/search"
SERPER_IMAGES_URL = "https://google.serper.dev/images"

SERPER_MAX_RESULTS = int(os.getenv("SERPER_MAX_RESULTS", os.getenv("SERPAPI_MAX_RESULTS", "15")))
SERPAPI_MAX_RESULTS = SERPER_MAX_RESULTS  # legacy alias

SERPER_TIMEOUT = float(os.getenv("SERPER_TIMEOUT", "15"))


def get_serper_api_key() -> str:
    """Resolve Serper key from SERPER_API_KEY, SERPER_KEY, or legacy SERPAPI_KEY."""
    return (
        os.getenv("SERPER_API_KEY")
        or os.getenv("SERPER_KEY")
        or os.getenv("SERPAPI_KEY")
        or ""
    ).strip()


def get_serpapi_key() -> str:
    """Legacy alias kept for existing imports."""
    return get_serper_api_key()


def _normalize_organic(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for i, item in enumerate(items or []):
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "title": item.get("title", ""),
                "link": item.get("link", ""),
                "snippet": item.get("snippet", ""),
                "position": item.get("position", i + 1),
            }
        )
    return out


def _normalize_images(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "title": item.get("title", ""),
                "link": item.get("link", ""),
                "original": item.get("imageUrl") or item.get("image_url") or item.get("link", ""),
                "thumbnail": item.get("thumbnailUrl") or item.get("thumbnail", ""),
            }
        )
    return out


def _serper_post(url: str, api_key: str, payload: dict, timeout: Optional[float] = None) -> dict:
    if not api_key:
        return {"error": "Missing Serper API key"}
    try:
        resp = requests.post(
            url,
            headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
            json=payload,
            timeout=(3, timeout or SERPER_TIMEOUT),
        )
        if resp.status_code != 200:
            return {"error": f"HTTP {resp.status_code}: {resp.text[:200]}"}
        return resp.json()
    except Exception as exc:
        return {"error": str(exc)}


def serper_search_sync(
    query: str,
    api_key: str,
    num_results: int = 10,
    timeout: int = 15,
    hl: str = "en",
    gl: str = "us",
    tbs: Optional[str] = None,
) -> dict:
    """
    Synchronous Serper web search.
    Returns {"organic_results": [...]} or {"error": "...", "organic_results": []}.
    """
    payload: Dict[str, Any] = {"q": query, "num": num_results, "hl": hl, "gl": gl}
    if tbs:
        payload["tbs"] = tbs
    data = _serper_post(SERPER_URL, api_key, payload, timeout=timeout)
    if data.get("error"):
        return {"error": data["error"], "organic_results": []}
    return {"organic_results": _normalize_organic(data.get("organic", []))}


def serper_search_from_params(params: dict, api_key: Optional[str] = None) -> List[Dict[str, Any]]:
    """Run Serper from a legacy SerpAPI-style params dict (q, num, hl, gl, tbs)."""
    key = api_key or get_serper_api_key()
    query = (params or {}).get("q", "")
    if not query:
        return []
    result = serper_search_sync(
        query=query,
        api_key=key,
        num_results=int((params or {}).get("num") or 10),
        hl=(params or {}).get("hl") or "en",
        gl=(params or {}).get("gl") or "us",
        tbs=(params or {}).get("tbs"),
    )
    return result.get("organic_results", []) or []


def serper_images_sync(query: str, api_key: str, num_results: int = 5, timeout: int = 15) -> dict:
    """Synchronous Serper image search. Returns {"images_results": [...]}."""
    data = _serper_post(
        SERPER_IMAGES_URL,
        api_key,
        {"q": query, "num": num_results},
        timeout=timeout,
    )
    if data.get("error"):
        return {"error": data["error"], "images_results": []}
    return {"images_results": _normalize_images(data.get("images", []))}


async def serper_search_async(
    session: aiohttp.ClientSession,
    query: str,
    api_key: str,
    num_results: int = 10,
    hl: str = "en",
    gl: str = "us",
    tbs: Optional[str] = None,
) -> list:
    """Async Serper web search. Returns a list of organic-result dicts."""
    if not api_key:
        print(f"⚠️ Serper: no API key set, skipping query '{query[:50]}...'")
        return []
    payload: Dict[str, Any] = {"q": query, "num": num_results, "hl": hl, "gl": gl}
    if tbs:
        payload["tbs"] = tbs
    try:
        async with session.post(
            SERPER_URL,
            headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
            json=payload,
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                return _normalize_organic(data.get("organic", []))
            body = await resp.text()
            print(f"⚠️ Serper HTTP {resp.status} for query '{query[:50]}...': {body[:200]}")
    except Exception as exc:
        print(f"⚠️ Async Serper error for query '{query[:50]}...': {exc}")
    return []
