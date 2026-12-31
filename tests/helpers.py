import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_context_budget import scan


def tool(name="search", description="Search the available records."):
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
    }


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / "repo"
        self.home = self.base / "home"
        self.root.mkdir()
        self.home.mkdir()

    def write(self, name, content, home=False):
        path = (self.home if home else self.root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if not isinstance(content, str):
            content = json.dumps(content)
        path.write_text(content, encoding="utf-8")
        return path

    def scan(self, **kwargs):
        return scan(self.root, **kwargs)

    def user_scan(self, **kwargs):
        return scan(self.root, home=self.home, **kwargs)

    def item(self, report, ident):
        for item in report["items"]:
            if item["id"] == ident:
                return item
        self.fail("item not found: %s; found %s" % (ident, [i["id"] for i in report["items"]]))

    def server(self, report, name):
        for s in report["servers"]:
            if s["name"] == name or s["id"] == name:
                return s
        self.fail("server not found: %s" % name)

    def saved(self, data, name="saved.json"):
        p = self.base / name
        p.write_text(json.dumps(data), encoding="utf-8")
        return str(p)
