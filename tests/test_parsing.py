import json
import unittest
from pathlib import Path

from helpers import Base, tool
from agent_context_budget.common import (
    InputError, compact, parse_amount, parse_json, read_text, split_frontmatter,
)
from agent_context_budget.instructions import find_imports
from agent_context_budget.tokens import estimate, estimate_schema
from agent_context_budget import toml


class TokenTests(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(estimate(""), 0)
        self.assertEqual(estimate("", method="chars4"), 0)

    def test_nonempty_minimum(self):
        for value in ("a", " ", "\n", "?"):
            self.assertGreaterEqual(estimate(value), 1)

    def test_chars4(self):
        self.assertEqual(estimate("abcd", method="chars4"), 1)
        self.assertEqual(estimate("abcde", method="chars4"), 2)

    def test_deterministic(self):
        text = "Always run the tests before committing changes."
        self.assertEqual(estimate(text), estimate(text))

    def test_longer_repeated_content_costs_more(self):
        text = "Write concise documentation for every public interface. "
        self.assertGreater(estimate(text * 4), estimate(text * 2))

    def test_code_differs_from_markdown(self):
        text = "get_user_id(x); return set_value(y);"
        self.assertNotEqual(estimate(text, "code"), estimate(text, "markdown"))

    def test_fenced_code_uses_code_weights(self):
        fence = chr(96) * 3
        body = "def f(x):\n    return x + get_value(x)\n"
        text = fence + "python\n" + body + fence + "\n"
        self.assertEqual(estimate(text), estimate(text, "code"))

    def test_unterminated_fence(self):
        text = "~~~python\nprint('hello')\n"
        self.assertEqual(estimate(text), estimate(text, "code"))

    def test_unicode(self):
        self.assertGreaterEqual(estimate("日本語の指示"), 6)

    def test_auto_json(self):
        data = '{"name": "x", "items": [1, 2, 3]}'
        self.assertEqual(estimate(data, "auto"), estimate(data, "json"))
        self.assertEqual(estimate("[not json", "auto"), estimate("[not json", "markdown"))

    def test_schema_uses_compact_json(self):
        t = tool()
        self.assertEqual(estimate_schema(t), estimate(compact(t), "json"))

    def test_invalid_options(self):
        with self.assertRaises(InputError):
            estimate("abc", method="unknown")
        with self.assertRaises(InputError):
            estimate("abc", kind="unknown")


class ParsingTests(Base):
    def test_amount_formats(self):
        for value, expected in [("0", 0), ("8000", 8000), ("8k", 8000),
                                ("1.5K", 1500), ("2m", 2000000), ("10,000", 10000)]:
            with self.subTest(value=value):
                self.assertEqual(parse_amount(value), expected)

    def test_invalid_amounts(self):
        for value in ("", "-1", "abc", "1.2", "nan", "1,,000"):
            with self.subTest(value=value), self.assertRaises(InputError):
                parse_amount(value)

    def test_jsonc(self):
        text = '{\n// comment\n"a": "http://example.com/*x*/", /* block */\n"b": [1,2,],\n}'
        self.assertEqual(parse_json(text, True), {"a": "http://example.com/*x*/", "b": [1, 2]})

    def test_jsonc_preserves_escaped_quotes(self):
        obj = {"text": 'quote " and comma,] and slash \\', "next": 1}
        self.assertEqual(parse_json(json.dumps(obj), True), obj)

    def test_invalid_json(self):
        with self.assertRaises(InputError):
            parse_json("{bad}")
        with self.assertRaises(InputError):
            parse_json("{/*", True)
        with self.assertRaises(InputError):
            parse_json('{"a":1,}', False)

    def test_frontmatter_variants(self):
        text = """---
name: review
description: >
  Review changes
  for regressions.
globs: ["src/**", 'tests/**']
alwaysApply: false
paths:
  - src/a.py
  - src/b.py
---
Body text.
"""
        raw, meta, body = split_frontmatter(text)
        self.assertTrue(raw.startswith("---"))
        self.assertEqual(meta["description"], "Review changes for regressions.")
        self.assertEqual(meta["globs"], ["src/**", "tests/**"])
        self.assertIs(meta["alwaysApply"], False)
        self.assertEqual(meta["paths"], ["src/a.py", "src/b.py"])
        self.assertEqual(body, "Body text.\n")

    def test_unterminated_frontmatter(self):
        text = "---\nnot closed\n"
        self.assertEqual(split_frontmatter(text), ("", {}, text))

    def test_import_extraction(self):
        tick = chr(96)
        text = (
            "See @AGENTS.md and @docs/a.md.\n"
            + tick + "@ignored.md" + tick + "\n"
            + tick * 3 + "\n@also-ignored.md\n" + tick * 3 + "\n"
            + "Contact person@example.com\n"
            + "<!-- @commented.md -->\n"
            + r"@My\ Docs/rules.md" + "\n"
            + '    @indented.md\n'
            + '@"quoted.md"\n'
        )
        self.assertEqual(find_imports(text), ["AGENTS.md", "docs/a.md", "My Docs/rules.md"])

    def test_toml_subset(self):
        text = r'''
title = "demo" # comment
[mcp_servers."my.server"]
command = 'python3'
args = [
  "-m", # comment
  "server",
]
enabled = true
timeout = 2.5
env = { API_KEY = "x", OTHER = "y\nz" }
[mcp_servers."my.server".headers]
Authorization = "none"

[[profiles]]
name = "one"
[[profiles]]
name = "two"
'''
        data = toml.loads(text, force_fallback=True)
        s = data["mcp_servers"]["my.server"]
        self.assertEqual(s["command"], "python3")
        self.assertEqual(s["args"], ["-m", "server"])
        self.assertEqual(s["env"]["OTHER"], "y\nz")
        self.assertEqual(s["headers"]["Authorization"], "none")
        self.assertEqual(len(data["profiles"]), 2)
        try:
            import tomllib
        except ImportError:
            pass
        else:
            self.assertEqual(data, tomllib.loads(text))

    def test_toml_strings_and_dotted_keys(self):
        text = 'a.b = 1\n"""ignored""" = 2\n'.replace('"""ignored"""', '"ignored"')
        text += 'multi = """\nhello\nworld"""\nliteral = \'\'\'raw\\n\'\'\'\n'
        data = toml.loads(text, force_fallback=True)
        self.assertEqual(data["a"]["b"], 1)
        self.assertEqual(data["multi"], "hello\nworld")
        self.assertEqual(data["literal"], "raw\\n")

    def test_invalid_toml(self):
        for text in ("a =", "a = [1,", 'a = "unterminated', "a=1\na=2", "[broken", "a = unknown"):
            with self.subTest(text=text), self.assertRaises(InputError):
                toml.loads(text, force_fallback=True)

    def test_read_bom_and_limits(self):
        p = self.root / "a"
        p.write_bytes(b"\xef\xbb\xbfhello")
        self.assertEqual(read_text(p), "hello")
        with self.assertRaises(InputError):
            read_text(p, limit=2)
        p.write_bytes(b"a\x00b")
        with self.assertRaises(InputError):
            read_text(p)

    def test_invalid_utf8_warns(self):
        p = self.root / "a"
        p.write_bytes(b"hello \xff")
        warnings = []
        self.assertIn("\ufffd", read_text(p, warnings=warnings))
        self.assertEqual(len(warnings), 1)
