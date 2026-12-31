"""Shared errors, bounded file access, and configuration parsing."""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional


class InputError(ValueError):
    """Invalid command input or configuration."""


def within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def exists(path: Path) -> bool:
    try:
        return path.exists() or path.is_symlink()
    except OSError:
        return False


def read_text(path: Path, limit: int = 2 * 1024 * 1024, warnings: Optional[List[str]] = None) -> str:
    try:
        if not path.is_file():
            raise InputError("not a readable regular file: %s" % path)
        with path.open("rb") as f:
            data = f.read(limit + 1)
    except OSError as e:
        raise InputError("cannot read %s: %s" % (path, e.strerror or type(e).__name__)) from None
    if len(data) > limit:
        raise InputError("file is too large (limit %d bytes): %s" % (limit, path))
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    if b"\x00" in data:
        raise InputError("binary file skipped: %s" % path)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        if warnings is not None:
            warnings.append("invalid UTF-8 replaced in %s" % path)
        return data.decode("utf-8", errors="replace")


def strip_jsonc(text: str) -> str:
    """Remove comments and trailing commas while preserving string contents."""
    out = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == '"':
                    j += 1
                    break
                j += 1
            out.append(text[i:j])
            i = j
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                raise InputError("unterminated comment in JSONC")
            out.append(" ")
            i = j + 2
        else:
            out.append(c)
            i += 1
    cleaned = "".join(out)
    return re.sub(r'"(?:\\.|[^"\\])*"|,(?=\s*[}\]])', lambda m: "" if m.group() == "," else m.group(), cleaned)


def parse_json(text: str, allow_jsonc: bool = False) -> Any:
    try:
        return json.loads(strip_jsonc(text) if allow_jsonc else text)
    except json.JSONDecodeError as e:
        raise InputError("invalid JSON at line %d, column %d" % (e.lineno, e.colno)) from None
    except RecursionError:
        raise InputError("JSON is nested too deeply") from None


def split_frontmatter(text: str):
    """Return (frontmatter text, parsed mapping, body). Supports common YAML frontmatter."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return "", {}, text
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() in ("---", "..."):
            end = i
            break
    if end is None:
        return "", {}, text
    raw = "".join(lines[: end + 1])
    body = "".join(lines[end + 1 :])
    meta: Dict[str, Any] = {}
    inner = [l.rstrip("\r\n") for l in lines[1:end]]
    i = 0
    while i < len(inner):
        line = inner[i]
        m = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        i += 1
        if not m:
            continue
        key, value = m.group(1), m.group(2).strip()
        children = []
        while i < len(inner) and (
            not inner[i].strip() or inner[i][0].isspace() or inner[i].startswith("- ")
        ):
            children.append(inner[i].strip())
            i += 1
        if value in (">", ">-", ">+", "|", "|-", "|+"):
            sep = "\n" if value.startswith("|") else " "
            meta[key] = sep.join(children).strip()
        elif value:
            meta[key] = scalar(value)
        elif any(c.startswith("- ") for c in children):
            meta[key] = [scalar(c[2:].strip()) for c in children if c.startswith("- ")]
        else:
            meta[key] = ""
    return raw, meta, body


def scalar(value: str) -> Any:
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1].strip()
        if not inner:
            return []
        parts = re.findall(r"""(?:"(?:\\.|[^"\\])*"|'[^']*'|[^,]+)""", inner)
        return [scalar(p.strip()) for p in parts if p.strip()]
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        if value[0] == '"':
            try:
                return json.loads(value)
            except ValueError:
                return value[1:-1]
        return value[1:-1].replace("''", "'")
    value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
    if value.lower() == "true":
        return True
    if value.lower() == "false":
        return False
    return value


def truthy(value: Any) -> bool:
    return value is True or (isinstance(value, str) and value.strip().lower() == "true")


def nonempty_list(value: Any) -> bool:
    if isinstance(value, list):
        return any(bool(v) for v in value)
    return bool(value)


def as_strings(value: Any) -> List[str]:
    if isinstance(value, list):
        return [str(v) for v in value if isinstance(v, (str, int))]
    return []


def compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=False)


def parse_amount(value: str) -> int:
    """Parse token budgets such as 8000, 8,000, 8k or 1.5k."""
    m = re.fullmatch(r"\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?)\s*([kKmM]?)\s*", str(value))
    if not m:
        raise InputError("invalid token amount: %r (use e.g. 8000 or 8k)" % value)
    number = float(m.group(1).replace(",", ""))
    mult = {"": 1, "k": 1000, "m": 1000000}[m.group(2).lower()]
    amount = number * mult
    if not math.isfinite(amount) or amount != int(amount):
        raise InputError("token amount must be a whole number: %r" % value)
    return int(amount)
