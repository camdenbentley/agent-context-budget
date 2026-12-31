import contextlib
import io
import json
import os
import subprocess
import sys
import unittest

from helpers import Base, ROOT, tool
from agent_context_budget.analysis import find_overlaps, normalize_tool, overlap_score
from agent_context_budget.cli import main
from agent_context_budget.common import InputError
from agent_context_budget.report import render


class AnalysisTests(Base):
    def two_servers(self, a="search", b="search"):
        self.write(".mcp.json", {"mcpServers": {
            "one": {"command": "one"}, "two": {"command": "two"}}})
        return self.saved({"one": [tool(a)], "two": [tool(b)]})

    def test_exact_duplicate_tools(self):
        r = self.scan(tools_json=[self.two_servers()])
        d = r["duplicate_tools"][0]
        self.assertEqual(d["kind"], "exact")
        self.assertEqual(d["shared_agents"], ["claude"])

    def test_normalized_duplicate_tools(self):
        r = self.scan(tools_json=[self.two_servers("search_items", "searchItems")])
        self.assertEqual(r["duplicate_tools"][0]["kind"], "normalized")
        self.assertEqual(normalize_tool("HTTP-get"), "http_get")

    def test_same_server_not_cross_server_duplicate(self):
        self.write(".mcp.json", {"mcpServers": {"one": {"command": "one"}}})
        r = self.scan(tools_json=[self.saved([tool(), tool()])])
        self.assertEqual(r["duplicate_tools"], [])

    def test_exact_instruction_overlap_and_savings(self):
        self.write("AGENTS.md", "- Run the complete test suite before committing changes.")
        self.write(".cursor/rules/a.mdc", "---\nalwaysApply: true\n---\nRUN the complete test suite before committing changes!")
        r = self.scan()
        d = r["instruction_overlaps"][0]
        self.assertEqual(d["kind"], "exact")
        self.assertEqual(list(d["savings_by_agent"]), ["cursor"])
        self.assertGreater(d["savings_by_agent"]["cursor"], 0)

    def test_similar_instruction_overlap(self):
        self.write("AGENTS.md", "Always write descriptive commit messages for every code change.")
        self.write("CLAUDE.md", "Always write descriptive commit messages for each code change.")
        r = self.scan()
        self.assertEqual(r["instruction_overlaps"][0]["kind"], "similar")

    def test_cross_agent_duplicates_do_not_claim_savings(self):
        self.write("CLAUDE.md", "Keep the public interface backward compatible.")
        self.write("GEMINI.md", "Keep the public interface backward compatible.")
        r = self.scan()
        self.assertEqual(r["instruction_overlaps"][0]["savings_by_agent"], {})
        s = [x for x in r["suggestions"] if x["code"] == "DUPLICATE_INSTRUCTIONS"]
        self.assertIn("prevent drift", s[0]["message"])

    def test_negation_and_numbers_are_distinguished(self):
        self.assertEqual(overlap_score("always commit the generated output files", "never always commit the generated output files"), 0)
        self.assertEqual(overlap_score("wait 10 seconds before retrying the request", "wait 20 seconds before retrying the request"), 0)

    def test_short_and_unrelated_instructions(self):
        self.write("AGENTS.md", "# Setup\n\nRun tests.\n\nThe database stores customer orders in PostgreSQL tables.")
        self.write("CLAUDE.md", "# Setup\n\nRun tests.\n\nTranslate documentation into Spanish before publishing releases.")
        self.assertEqual(self.scan()["instruction_overlaps"], [])

    def test_overlap_comparison_limit(self):
        items = [
            {"id": str(i), "category": "instruction", "_text": text, "loads": {"claude": "startup"}}
            for i, text in enumerate(["Run the complete test suite before committing.", 
                                      "Run the complete test suite after committing."])
        ]
        _, truncated = find_overlaps(items, ["claude"], max_comparisons=0)
        self.assertTrue(truncated)

    def test_scoped_rule_suggestion(self):
        self.write("AGENTS.md", "# Project\n\n## Testing\n\n" +
                   "Write isolated tests for every change and keep fixtures independent of external services. " * 5)
        r = self.scan(agents=["cursor"])
        s = [x for x in r["suggestions"] if x["code"] == "SCOPE_RULES"]
        self.assertEqual(len(s), 1)
        self.assertIn(".cursor/rules/*.mdc", s[0]["message"])
        self.assertIn("tests/**/*", s[0]["message"])

    def test_large_instruction_and_skill_suggestions(self):
        self.write("AGENTS.md", "General guidance about maintaining this project.\n" * 100)
        self.write(".agents/skills/x/SKILL.md", "---\nname: x\ndescription: " + "very detailed description " * 40 + "\n---\nBody.")
        codes = {s["code"] for s in self.scan()["suggestions"]}
        self.assertIn("TRIM_INSTRUCTIONS", codes)
        self.assertIn("TRIM_SKILL", codes)

    def test_usage_suggestions(self):
        p = self.two_servers("a", "b")
        usage = self.saved({"one": 100, "two": 0}, "usage.json")
        r = self.scan(tools_json=[p], usage_json=usage)
        usage_advice = [(s["code"], s["target"]) for s in r["suggestions"] if s["code"] in ("RARE_SERVER", "REVIEW_SERVER")]
        self.assertEqual(usage_advice, [("RARE_SERVER", "two")])
        without = self.scan(tools_json=[p])
        self.assertEqual(len([s for s in without["suggestions"] if s["code"] == "REVIEW_SERVER"]), 2)

    def test_invalid_usage(self):
        for value in ([1], {"one": -1}, {"one": True}, {"one": "3"}):
            with self.subTest(value=value), self.assertRaises(InputError):
                self.scan(usage_json=self.saved(value))

    def test_output_schema_suggestion(self):
        self.write(".mcp.json", {"mcpServers": {"one": {"command": "one"}}})
        t = tool()
        t["outputSchema"] = {"type": "object", "properties": {
            "field%d" % i: {"type": "string", "description": "Returned field value"} for i in range(20)}}
        r = self.scan(tools_json=[self.saved([t])])
        self.assertIn("OUTPUT_SCHEMAS", [s["code"] for s in r["suggestions"]])

    def test_ranking_startup_before_deferred(self):
        self.write("AGENTS.md", "Short startup instructions.")
        self.write("CLAUDE.md", "A somewhat longer set of instructions that applies to Claude Code sessions.")
        self.write(".cursor/rules/manual.mdc", "Manual instructions. " * 100)
        r = self.scan()
        self.assertEqual([i["id"] for i in r["ranking"]],
                         ["CLAUDE.md", "AGENTS.md", ".cursor/rules/manual.mdc"])
        self.assertEqual([i["rank"] for i in r["ranking"]], [1, 2, 3])

    def test_budget_boundaries(self):
        self.write("AGENTS.md", "Run all tests before submitting the changes.")
        n = self.scan(agents=["codex"])["agents"]["codex"]["startup_tokens"]
        self.assertFalse(self.scan(budget=n)["exceeded"])
        self.assertTrue(self.scan(budget=n - 1)["exceeded"])
        self.assertTrue(self.scan(budget=0)["exceeded"])
        self.assertEqual(self.scan(budget=n)["agents"]["codex"]["budget_status"], "warning")
        self.assertEqual(self.scan(budget=n * 2)["agents"]["codex"]["budget_status"], "ok")

    def test_per_agent_budget(self):
        self.write("CLAUDE.md", "Claude instructions are present.")
        r = self.scan(budget=0, agent_budgets={"claude": "1k"})
        self.assertFalse(r["exceeded"])
        self.assertEqual(r["agents"]["claude"]["budget"], 1000)

    def test_deferred_budget(self):
        self.write(".cursor/rules/manual.mdc", "Manual instructions loaded only on request.")
        self.assertFalse(self.scan(budget=0)["exceeded"])
        self.assertTrue(self.scan(budget=0, include_deferred=True)["exceeded"])

    def test_cost_and_context_percentage(self):
        self.write("AGENTS.md", "Calculate the cost of these instructions.")
        r = self.scan(agents=["codex"], context_window=1000, price_per_million=3)
        a = r["agents"]["codex"]
        n = a["startup_tokens"]
        self.assertEqual(a["context_window_percent"], round(n / 10, 2))
        self.assertEqual(a["estimated_input_cost_usd"], round(n * 3 / 1000000, 6))

    def test_invalid_scan_options(self):
        cases = [
            {"agents": ["unknown"]}, {"timeout": 0}, {"timeout": float("nan")},
            {"budget": -1}, {"budget": True}, {"similarity": .1},
            {"context_window": 0}, {"price_per_million": -1},
            {"estimator": "bad"}, {"warn_at": 101},
            {"probe_only": ["missing"]}, {"home": self.base / "missing"},
            {"agents": ["codex"], "agent_budgets": {"claude": 2}},
        ]
        for case in cases:
            with self.subTest(case=case), self.assertRaises(InputError):
                self.scan(**case)
        with self.assertRaises(InputError):
            from agent_context_budget import scan
            scan(self.base / "missing")


class CLITests(Base):
    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_formats(self):
        self.write("AGENTS.md", "Write tests for changes.")
        for fmt, marker in (("text", "Per-agent startup context"), ("markdown", "## Per-agent"), ("md", "## Per-agent")):
            code, out, err = self.cli(str(self.root), "--format", fmt)
            self.assertEqual(code, 0, err)
            self.assertIn(marker, out)
        code, out, _ = self.cli("-C", str(self.root), "-f", "json", "-a", "codex,cursor")
        self.assertEqual(code, 0)
        self.assertEqual(list(json.loads(out)["agents"]), ["codex", "cursor"])

    def test_exit_codes(self):
        self.write("AGENTS.md", "Write tests for changes.")
        self.write(".mcp.json", {"mcpServers": {"one": {"command": "one"}}})
        self.assertEqual(self.cli(str(self.root))[0], 0)
        self.assertEqual(self.cli(str(self.root), "--budget", "1")[0], 1)
        self.assertEqual(self.cli(str(self.root), "--strict")[0], 3)
        self.assertEqual(self.cli(str(self.root), "--strict", "--budget=1")[0], 1)
        self.assertEqual(self.cli(str(self.base / "missing"))[0], 2)

    def test_invalid_cli_arguments(self):
        cases = [
            ["--unknown"], ["--agent", "bad"], ["--top", "-1"],
            [str(self.root), "-C", str(self.root)],
            ["--probe-server", "one"], ["--agent-budget", "claude"],
            ["--budget", "bad"],
            ["--agent-budget", "claude=1", "--agent-budget", "claude=2"],
        ]
        for args in cases:
            with self.subTest(args=args):
                code, _, err = self.cli(*args)
                self.assertEqual(code, 2)
                self.assertIn("error:", err)

    def test_output_file_and_overwrite_protection(self):
        source = self.write("AGENTS.md", "Keep these instructions unchanged.")
        dest = self.base / "report.md"
        code, out, _ = self.cli(str(self.root), "-f", "markdown", "-o", str(dest), "--budget", "0")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertTrue(dest.read_text(encoding="utf-8").startswith("# agent-context-budget"))
        code, _, err = self.cli(str(self.root), "-o", str(source))
        self.assertEqual(code, 2)
        self.assertIn("refusing to overwrite", err)
        self.assertEqual(source.read_text(encoding="utf-8"), "Keep these instructions unchanged.")

    def test_output_directory_error(self):
        code, _, err = self.cli(str(self.root), "-o", str(self.base / "missing" / "out"))
        self.assertEqual(code, 2)
        self.assertIn("cannot write", err)

    def test_top_and_details(self):
        for i in range(3):
            self.write("AGENTS.md" if i == 0 else ("CLAUDE.md" if i == 1 else "GEMINI.md"), "Instruction number %d is here." % i)
        code, out, _ = self.cli(str(self.root), "--top", "1")
        self.assertIn("2 more items", out)
        _, all_out, _ = self.cli(str(self.root), "--top", "0", "--details")
        self.assertNotIn("more items", all_out)
        self.assertIn("Context inventory", all_out)

    def test_rendering_escapes_untrusted_text(self):
        self.write(".mcp.json", {"mcpServers": {"bad\x1b[31m|name": {"command": "x"}}})
        r = self.scan()
        text = render(r, "text")
        markdown = render(r, "markdown")
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\x1b", markdown)
        self.assertIn("\\|name", markdown)
        with self.assertRaises(InputError):
            render(r, "xml")

    def test_unmeasured_marker(self):
        self.write(".mcp.json", {"mcpServers": {"one": {"command": "one"}}})
        _, out, _ = self.cli(str(self.root))
        self.assertIn("lower bound", out)

    def test_module_execution_and_version(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        p = subprocess.run([sys.executable, "-m", "agent_context_budget", "--version"],
                           capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0)
        from agent_context_budget import __version__
        self.assertIn(__version__, p.stdout)

    def test_example_project(self):
        code, out, err = self.cli(str(ROOT / "examples" / "demo"),
                                  "--tools-json", str(ROOT / "examples" / "tools.json"), "-f", "json")
        self.assertEqual(code, 0, err)
        r = json.loads(out)
        self.assertTrue(r["complete"])
        self.assertEqual(r["warnings"], [])
        code, out, err = self.cli(str(ROOT / "examples" / "demo"), "--probe", "-f", "json")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.server(json.loads(out), "issues")["status"], "probed")
