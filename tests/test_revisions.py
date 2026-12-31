import contextlib
import io
import json
import os
import shutil
import subprocess
import unittest
from unittest import mock

from helpers import Base, tool
from agent_context_budget.cli import main
from agent_context_budget.common import InputError
from agent_context_budget.revisions import compare


@unittest.skipUnless(shutil.which("git"), "Git is required")
class RevisionTests(Base):
    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.root), "-c", "user.name=Test", "-c", "user.email=test@example.com",
             "-c", "commit.gpgsign=false", "-c", "core.hooksPath=" + str(self.base / "no-hooks")] + list(args),
            stderr=subprocess.STDOUT,
        ).decode().strip()

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "snapshot")
        return self.git("rev-parse", "HEAD")

    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        self.write("AGENTS.md", "# Project\nRun the unit tests before opening a pull request.\n")
        self.write("CLAUDE.md", "@docs/rules.md\n")
        self.write("docs/rules.md", "Use descriptive names for variables.\n")
        self.first = self.commit()

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([str(self.root), "-a", "codex,claude"] + list(args))
        return code, out.getvalue(), err.getvalue()

    def test_unchanged_repository(self):
        r = compare(self.root, "HEAD", agents=["codex"])
        self.assertEqual(r["changes"], [])
        self.assertEqual(r["agents"]["codex"]["delta_startup"], 0)
        self.assertEqual(r["base"]["commit"], self.first)

    def test_added_removed_and_changed_files(self):
        self.write("AGENTS.md", "Run tests. " * 100)
        (self.root / "docs/rules.md").unlink()
        self.write("GEMINI.md", "Write documentation for every public function.")
        before = self.git("status", "--porcelain")
        r = compare(self.root, "HEAD")
        changes = {c["path"]: c["status"] for c in r["changes"]}
        self.assertEqual(changes.get("AGENTS.md"), "changed")
        self.assertEqual(changes.get("docs/rules.md"), "removed")
        self.assertEqual(changes.get("GEMINI.md"), "added")
        self.assertGreater(r["agents"]["codex"]["delta_startup"], 0)
        self.assertLess(r["agents"]["claude"]["delta_startup"], 0)
        self.assertEqual(self.git("status", "--porcelain"), before)
        self.assertNotIn("agent-context-budget-", json.dumps(r))

    def test_same_size_content_change_is_reported(self):
        original = (self.root / "AGENTS.md").read_text(encoding="utf-8")
        self.write("AGENTS.md", original.replace("unit", "lint"))
        r = compare(self.root, "HEAD", agents=["codex"])
        self.assertEqual(len(r["changes"]), 1)
        self.assertEqual(r["changes"][0]["status"], "changed")
        self.assertEqual(r["agents"]["codex"]["delta_startup"], 0)

    def test_two_commits_ignore_working_tree(self):
        self.write("AGENTS.md", "Always check the generated documentation.\n" * 8)
        second = self.commit()
        self.write("AGENTS.md", "uncommitted " * 200)
        r = compare(self.root, "HEAD~1", "HEAD", agents=["codex"])
        self.assertEqual(r["target"]["commit"], second)
        current = compare(self.root, "HEAD", agents=["codex"])
        self.assertLess(r["agents"]["codex"]["after_startup"], current["agents"]["codex"]["after_startup"])

    def test_subdirectory_and_later_directory(self):
        self.write("packages/app[1]/AGENTS.md", "Application instructions.")
        self.commit()
        self.write("packages/app[1]/AGENTS.md", "Application instructions with additional details.")
        self.write("AGENTS.md", "Unrelated root change " * 100)
        r = compare(self.root / "packages/app[1]", "HEAD", agents=["codex"])
        self.assertEqual([c["path"] for c in r["changes"]], ["AGENTS.md"])
        old = compare(self.root / "packages/app[1]", self.first, agents=["codex"])
        self.assertEqual(old["agents"]["codex"]["before_startup"], 0)
        self.assertTrue(any("does not exist" in w for w in old["warnings"]))

    def test_export_ignore_does_not_hide_files(self):
        self.write(".gitattributes", "AGENTS.md export-ignore\n")
        self.commit()
        r = compare(self.root, "HEAD", agents=["codex"])
        self.assertEqual(r["changes"], [])
        self.assertGreater(r["agents"]["codex"]["before_startup"], 0)

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks required")
    def test_symlinks_are_preserved(self):
        os.symlink("docs/rules.md", str(self.root / "GEMINI.md"))
        external = self.base / "external.md"
        external.write_text("Private external instructions " * 50, encoding="utf-8")
        os.symlink(str(external), str(self.root / ".windsurfrules"))
        self.commit()
        r = compare(self.root, "HEAD", agents=["gemini", "windsurf"])
        self.assertEqual(r["changes"], [])
        self.assertGreater(r["agents"]["gemini"]["before_startup"], 0)
        self.assertTrue(any("outside the scanned roots" in w for w in r["warnings"]))
        self.assertNotIn("agent-context-budget-", json.dumps(r["warnings"]))

    def test_mcp_changes_with_saved_tools(self):
        self.write(".mcp.json", {"mcpServers": {"issues": {"command": "issues-server"}}})
        self.commit()
        saved = self.saved({"servers": {"issues": {"tools": [tool()]}}})
        self.write(".mcp.json", {"mcpServers": {"issues": {"command": "issues-server", "disabledTools": ["search"]}}})
        r = compare(self.root, "HEAD", agents=["claude"], tools_json=[saved])
        self.assertLess(r["agents"]["claude"]["delta_startup"], 0)
        self.assertTrue(any(c["category"] == "tool" for c in r["changes"]))

        self.write(".mcp.json", {"mcpServers": {}})
        removed = compare(self.root, "HEAD", agents=["claude"])
        self.assertTrue(removed["server_changes"])

    def test_cli_limits_and_formats(self):
        self.write("AGENTS.md", "Additional required project instructions. " * 50)
        code, out, err = self.cli("--diff", "HEAD", "--max-increase", "10", "-f", "json")
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertEqual(data["mode"], "diff")
        self.assertTrue(data["agents"]["codex"]["increase_exceeded"])
        self.assertEqual(self.cli("--diff", "HEAD", "--max-increase", "10k")[0], 0)
        self.assertEqual(self.cli("--diff", "HEAD", "--budget", "1")[0], 1)
        for fmt in ("text", "markdown"):
            code, out, err = self.cli("--diff", "HEAD", "-f", fmt, "--top", "1")
            self.assertEqual(code, 0, err)
            self.assertIn("revision comparison", out)
            self.assertIn("AGENTS.md", out)

    def test_invalid_and_incompatible_options(self):
        for args in [
            ["--diff", "does-not-exist"], ["--to", "HEAD"], ["--max-increase", "2"],
            ["--diff=--help"], ["--diff", "HEAD", "--probe"], ["--diff", "HEAD", "--parents"],
            ["--diff", "HEAD", "--allow-external"],
        ]:
            with self.subTest(args=args):
                code, out, err = self.cli(*args)
                self.assertEqual(code, 2, err)
                self.assertEqual(out, "")

    def test_non_repository_and_unborn_repository(self):
        with self.assertRaises(InputError):
            compare(self.home, "HEAD")
        empty = self.base / "empty"
        empty.mkdir()
        subprocess.check_call(["git", "init", "-q", str(empty)])
        with self.assertRaises(InputError):
            compare(empty, "HEAD")

    def test_output_protection(self):
        code, _, err = self.cli("--diff", "HEAD", "-o", str(self.root / "AGENTS.md"))
        self.assertEqual(code, 2)
        self.assertIn("refusing to overwrite", err)
        out = self.base / "diff.md"
        self.assertEqual(self.cli("--diff", "HEAD", "-o", str(out), "-f", "markdown")[0], 0)
        self.assertIn("No context changes", out.read_text(encoding="utf-8"))

    def test_deferred_context(self):
        self.write("nested/AGENTS.md", "Nested package instructions for coding agents.")
        r = compare(self.root, "HEAD", agents=["codex"], nested=True, max_increase=0)
        self.assertFalse(r["exceeded"])
        self.assertGreater(r["agents"]["codex"]["delta_deferred"], 0)
        r = compare(self.root, "HEAD", agents=["codex"], nested=True, max_increase=0, include_deferred=True)
        self.assertTrue(r["exceeded"])

    def test_cleanup_after_scan_error(self):
        created = []

        def fail(path, **kwargs):
            created.append(path)
            raise InputError("scan failed")

        with mock.patch("agent_context_budget.core.scan", side_effect=fail):
            with self.assertRaises(InputError):
                compare(self.root, "HEAD")
        self.assertTrue(created)
        self.assertFalse(created[0].exists())

    def test_normal_report_has_no_content_hashes(self):
        r = self.scan(agents=["codex"])
        self.assertNotIn("content_hash", r["items"][0])


if __name__ == "__main__":
    unittest.main()
