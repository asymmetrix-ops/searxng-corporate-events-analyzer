import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup

SERPER_KEY = (
    os.getenv("SERPER_API_KEY") or os.getenv("SERPER_KEY") or ""
).strip()
SERPER_URL = "https://google.serper.dev/search"

OPENROUTER_KEY = (os.getenv("OPENROUTER_API_KEY") or os.getenv("OPEN_ROUTER_KEY") or "").strip()
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
MODEL_PRIMARY = os.getenv("MODEL_DESCRIPTION", "deepseek/deepseek-chat")
MODEL_FALLBACK = os.getenv("MODEL_DESCRIPTION_FALLBACK", "deepseek/deepseek-chat-v3-0324")

FETCH_TIMEOUT = float(os.getenv("FETCH_TIMEOUT", "4"))
SERPER_TIMEOUT = float(os.getenv("SERPER_TIMEOUT", "6"))
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "35"))

_UA_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
_SESSION = requests.Session()
_SESSION.headers.update(_UA_HEADERS)


def fetch_plain(url: str, timeout: Optional[float] = None) -> Tuple[str, bool]:
    """(html, reachable). reachable=False = network/bot-block, not a 404."""
    t = timeout if timeout is not None else FETCH_TIMEOUT
    try:
        resp = _SESSION.get(url, timeout=(2, t))
        if resp.status_code == 200:
            return resp.text, True
        if resp.status_code in (403, 429, 503):
            return "", False
        return "", True
    except Exception:
        return "", False


def html_to_text(html: str, max_chars: int = 3000) -> str:
    try:
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "nav", "footer"]):
            tag.decompose()
        return " ".join(soup.get_text(" ", strip=True).split())[:max_chars]
    except Exception:
        return ""


def fetch_website_context(website: str) -> Tuple[str, str]:
    """Fetch homepage + about paths in parallel; return (path_label, text)."""
    base = website.rstrip("/")
    paths = ("", "/about", "/about-us")

    def _try(path: str) -> Tuple[str, str]:
        html, _ = fetch_plain(base + path)
        if not html:
            return path, ""
        return path, html_to_text(html, max_chars=2500)

    results: List[Tuple[str, str]] = []
    with ThreadPoolExecutor(max_workers=len(paths)) as ex:
        futures = {ex.submit(_try, p): p for p in paths}
        for fut in as_completed(futures):
            try:
                results.append(fut.result())
            except Exception:
                pass

    for path, text in results:
        if path == "" and len(text) >= 80:
            return "/", text
    if results:
        best = max(results, key=lambda x: len(x[1]))
        if len(best[1]) >= 80:
            return best[0] or "/", best[1]
    return "", ""


def serper_search(queries: List[str], num_results: int = 5) -> List[Dict[str, Any]]:
    if not SERPER_KEY or not queries:
        return []

    def _one(query: str) -> List[Dict[str, Any]]:
        try:
            resp = _SESSION.post(
                SERPER_URL,
                headers={"X-API-KEY": SERPER_KEY, "Content-Type": "application/json"},
                json={"q": query, "num": num_results},
                timeout=(2, SERPER_TIMEOUT),
            )
            if resp.status_code != 200:
                return []
            return [
                {"snippet": i.get("snippet", ""), "link": i.get("link", "")}
                for i in resp.json().get("organic", [])
            ]
        except Exception:
            return []

    if len(queries) == 1:
        return _one(queries[0])
    out: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=min(len(queries), 4)) as ex:
        for batch in ex.map(_one, queries):
            out.extend(batch)
    return out


def wikipedia_summary(name: str) -> str:
    try:
        resp = _SESSION.get(
            f"https://en.wikipedia.org/api/rest_v1/page/summary/{requests.utils.quote(name)}",
            timeout=(2, FETCH_TIMEOUT),
        )
        if resp.status_code != 200:
            return ""
        data = resp.json()
        if data.get("type") == "disambiguation":
            return ""
        return data.get("extract", "") or ""
    except Exception:
        return ""


def openrouter_chat(model: str, prompt: str, tag: str = "") -> str:
    if not OPENROUTER_KEY:
        return ""
    try:
        resp = _SESSION.post(
            OPENROUTER_URL,
            headers={
                "Authorization": f"Bearer {OPENROUTER_KEY}",
                "Content-Type": "application/json",
                "X-Title": tag[:60] or "description-service",
            },
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2,
                "max_tokens": 350,
            },
            timeout=(3, LLM_TIMEOUT),
        )
        if resp.status_code != 200:
            return ""
        return resp.json()["choices"][0]["message"]["content"] or ""
    except Exception:
        return ""


def extract_domain(website: str) -> str:
    d = re.sub(r"https?://(?:www\.)?", "", (website or "").strip()).rstrip("/").split("/")[0]
    return d.lower()
