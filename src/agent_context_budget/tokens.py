"""Deterministic, dependency-free token estimation."""
from __future__ import annotations

import json
import math
import re
from functools import lru_cache

from .common import InputError, compact

_LEX = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+|[^\W\d_]+", re.UNICODE)
_STRUCT = set('{}[]":,')
BT = chr(96)

# Blend of the classic characters/4 estimate, word-like pieces and structural punctuation.
# Coefficients are documented in README.md.
_COEFS = {
    "markdown": (0.729, 0.394, 0.284),
    "code": (0.139, 1.320, 0.492),
    "json": (0.556, 0.194, 0.200),
}

_FENCE = re.compile(r"^ {0,3}(" + BT + r"{3,}|~{3,})(.*)$")


@lru_cache(maxsize=8192)
def _raw(text: str, kind: str) -> float:
    if not text:
        return 0.0
    a, b, c = _COEFS[kind]
    ascii_text = text
    unicode_cost = 0.0
    if any(ord(ch) > 127 for ch in text):
        ascii_text = "".join(ch if ord(ch) < 128 else " " for ch in text)
        unicode_cost = sum(
            max(1.0, len(ch.encode("utf-8", errors="replace")) / 3.0)
            for ch in text if ord(ch) > 127
        )
    punct = sum(1 for ch in ascii_text if ch in _STRUCT)
    return a * len(ascii_text) / 4.0 + b * len(_LEX.findall(ascii_text)) + c * punct + unicode_cost


def estimate(text: str, kind: str = "markdown", method: str = "calibrated") -> int:
    """Estimate tokens. kind is markdown, code, json, or auto."""
    if not text:
        return 0
    if method == "chars4":
        return math.ceil(len(text) / 4.0)
    if method != "calibrated":
        raise InputError("unknown token estimator: %s" % method)
    if kind == "auto":
        stripped = text.lstrip()
        kind = "markdown"
        if stripped[:1] in ("{", "["):
            try:
                json.loads(stripped)
                kind = "json"
            except (ValueError, RecursionError):
                pass
    if kind not in _COEFS:
        raise InputError("unknown content kind: %s" % kind)
    if kind == "markdown":
        parts = []
        bucket = []
        mode = "markdown"
        fence = ""
        for line in text.splitlines(keepends=True):
            m = _FENCE.match(line.rstrip("\r\n"))
            if not fence and m:
                parts.append((mode, "".join(bucket)))
                fence = m.group(1)
                mode = "json" if m.group(2).strip().lower() in ("json", "jsonc") else "code"
                bucket = [line]
            elif fence and m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not m.group(2).strip():
                bucket.append(line)
                parts.append((mode, "".join(bucket)))
                bucket = []
                mode = "markdown"
                fence = ""
            else:
                bucket.append(line)
        parts.append((mode, "".join(bucket)))
        total = sum(_raw(t, k) for k, t in parts)
    else:
        total = _raw(text, kind)
    return max(1, int(math.floor(total + 0.5)))


def estimate_schema(tool: dict, method: str = "calibrated") -> int:
    return estimate(compact(tool), "json", method)
