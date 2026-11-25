"""
Encode structured data as TOON (Token-Oriented Object Notation) for LLM prompts.

Used for prompt *input* only — all pipelines keep JSON (or prose) response contracts.
"""

from __future__ import annotations

import json
from typing import Any

try:
    from toon_format import encode as _toon_encode
except ImportError:  # pragma: no cover - optional dep at runtime
    _toon_encode = None

TOON_INPUT_NOTE = (
    "Structured data below is in TOON format (Token-Oriented Object Notation): "
    "field names appear once in the header line; each following line is one record. "
    "Parse it as you would JSON — your response format is unchanged."
)


def encode_for_llm(data: Any) -> str:
    """Return TOON text for LLM input, falling back to compact JSON if encoding fails."""
    if _toon_encode is not None:
        try:
            return _toon_encode(data)
        except Exception:
            pass
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))
