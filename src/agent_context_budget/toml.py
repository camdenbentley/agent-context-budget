"""TOML loading with a small fallback parser for Python 3.9 and 3.10."""
from __future__ import annotations

import re
from typing import Any, Dict, List

from .common import InputError


class FallbackTOML:
    def __init__(self, text: str):
        self.s = text.replace("\r\n", "\n")
        self.i = 0
        self.root: Dict[str, Any] = {}

    def fail(self, message: str = "invalid TOML"):
        line = self.s.count("\n", 0, self.i) + 1
        raise InputError("%s at line %d" % (message, line))

    def peek(self) -> str:
        return self.s[self.i:self.i + 1]

    def space(self, newlines: bool = False):
        while self.i < len(self.s):
            c = self.s[self.i]
            if c in " \t" or (newlines and c == "\n"):
                self.i += 1
            elif c == "#" and newlines:
                self.comment()
            else:
                break

    def comment(self):
        if self.peek() == "#":
            j = self.s.find("\n", self.i)
            self.i = len(self.s) if j < 0 else j

    def string(self) -> str:
        q = self.peek()
        triple = self.s.startswith(q * 3, self.i)
        delim = q * 3 if triple else q
        self.i += len(delim)
        if triple and self.peek() == "\n":
            self.i += 1
        out = []
        while self.i < len(self.s):
            if self.s.startswith(delim, self.i):
                # Up to two extra quotes may precede a closing triple delimiter.
                extra = 0
                if triple:
                    while extra < 2 and self.s.startswith(q, self.i + 3):
                        out.append(q)
                        self.i += 1
                        extra += 1
                self.i += len(delim)
                return "".join(out)
            c = self.s[self.i]
            self.i += 1
            if c == "\n" and not triple:
                self.fail("unterminated TOML string")
            if c == "\\" and q == '"':
                if triple:
                    m = re.match(r"[ \t]*\n[ \t\n]*", self.s[self.i:])
                    if m:
                        self.i += m.end()
                        continue
                e = self.peek()
                self.i += 1
                escapes = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}
                if e in escapes:
                    out.append(escapes[e])
                elif e in ("u", "U"):
                    size = 4 if e == "u" else 8
                    h = self.s[self.i:self.i + size]
                    try:
                        if len(h) != size or not re.fullmatch("[0-9a-fA-F]+", h):
                            raise ValueError()
                        out.append(chr(int(h, 16)))
                    except ValueError:
                        self.fail("invalid TOML escape")
                    self.i += size
                else:
                    self.fail("invalid TOML escape")
            else:
                out.append(c)
        self.fail("unterminated TOML string")
        return ""

    def key(self) -> List[str]:
        parts = []
        while True:
            self.space()
            if self.peek() in ('"', "'"):
                parts.append(self.string())
            else:
                m = re.match(r"[A-Za-z0-9_-]+", self.s[self.i:])
                if not m:
                    self.fail("invalid TOML key")
                    return []
                parts.append(m.group())
                self.i += m.end()
            self.space()
            if self.peek() != ".":
                return parts
            self.i += 1

    def descend(self, table: Dict[str, Any], keys: List[str]) -> Dict[str, Any]:
        for k in keys:
            if k not in table:
                table[k] = {}
            v = table[k]
            if isinstance(v, list) and v and isinstance(v[-1], dict):
                v = v[-1]
            if not isinstance(v, dict):
                self.fail("conflicting TOML table")
            table = v
        return table

    def assign(self, table: Dict[str, Any]):
        keys = self.key()
        if self.peek() != "=":
            self.fail("expected '=' in TOML")
        self.i += 1
        self.space()
        target = self.descend(table, keys[:-1])
        if keys[-1] in target:
            self.fail("duplicate TOML key")
        target[keys[-1]] = self.value()

    def value(self) -> Any:
        c = self.peek()
        if c in ('"', "'"):
            return self.string()
        if c == "[":
            self.i += 1
            arr = []
            while True:
                self.space(True)
                if self.peek() == "]":
                    self.i += 1
                    return arr
                if not self.peek():
                    self.fail("unterminated TOML array")
                arr.append(self.value())
                self.space(True)
                if self.peek() == ",":
                    self.i += 1
                elif self.peek() == "]":
                    self.i += 1
                    return arr
                else:
                    self.fail("invalid TOML array")
        if c == "{":
            self.i += 1
            obj: Dict[str, Any] = {}
            self.space()
            if self.peek() == "}":
                self.i += 1
                return obj
            while True:
                self.assign(obj)
                self.space()
                if self.peek() == "}":
                    self.i += 1
                    return obj
                if self.peek() != ",":
                    self.fail("invalid TOML inline table")
                self.i += 1
        m = re.match(r"[^\s,\]}#]+(?:[ T][0-9]{2}:[0-9:.+-]+)?", self.s[self.i:])
        if not m:
            self.fail("missing TOML value")
            return None
        raw = m.group()
        self.i += m.end()
        if raw in ("true", "false"):
            return raw == "true"
        num = raw.replace("_", "")
        try:
            if re.fullmatch(r"[+-]?[0-9]+", num):
                return int(num)
            if re.fullmatch(r"0(?:x[0-9a-fA-F]+|o[0-7]+|b[01]+)", num):
                return int(num, 0)
            if re.fullmatch(r"[+-]?(?:inf|nan|[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)", num):
                return float(num)
        except ValueError:
            pass
        if re.match(r"\d{4}-\d{2}-\d{2}|\d{2}:\d{2}", raw):
            return raw
        self.fail("invalid TOML value")

    def parse(self) -> Dict[str, Any]:
        current = self.root
        declared = set()
        while self.i < len(self.s):
            self.space()
            self.comment()
            if self.peek() in ("", "\n"):
                self.i += 1
                continue
            if self.peek() == "[":
                array = self.s.startswith("[[", self.i)
                self.i += 2 if array else 1
                keys = self.key()
                close = "]]" if array else "]"
                if not self.s.startswith(close, self.i):
                    self.fail("invalid TOML table header")
                self.i += len(close)
                if array:
                    parent = self.descend(self.root, keys[:-1])
                    if keys[-1] not in parent:
                        parent[keys[-1]] = []
                    if not isinstance(parent[keys[-1]], list):
                        self.fail("conflicting TOML array table")
                    current = {}
                    parent[keys[-1]].append(current)
                else:
                    name = tuple(keys)
                    if name in declared:
                        self.fail("duplicate TOML table")
                    declared.add(name)
                    current = self.descend(self.root, keys)
            else:
                self.assign(current)
            self.space()
            self.comment()
            if self.peek() not in ("", "\n"):
                self.fail("unexpected characters after TOML value")
            self.i += 1
        return self.root


def loads(text: str, force_fallback: bool = False) -> Dict[str, Any]:
    try:
        if not force_fallback:
            try:
                import tomllib  # type: ignore
            except ImportError:
                pass
            else:
                try:
                    return tomllib.loads(text)
                except tomllib.TOMLDecodeError as e:
                    raise InputError("invalid TOML: %s" % e) from None
        return FallbackTOML(text).parse()
    except RecursionError:
        raise InputError("TOML is nested too deeply") from None
