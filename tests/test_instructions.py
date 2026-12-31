import os
import unittest

from helpers import Base


class InstructionTests(Base):
    def loads(self, report, ident):
        return report["items"] and self.item(report, ident)["loads"]

    def test_empty_repository(self):
        r = self.scan()
        self.assertEqual(r["items"], [])
        self.assertTrue(r["complete"])
        self.assertTrue(all(a["startup_tokens"] == 0 for a in r["agents"].values()))

    def test_agents_md_shared_and_claude_fallback(self):
        self.write("AGENTS.md", "Follow the shared project conventions.")
        loads = self.item(self.scan(), "AGENTS.md")["loads"]
        self.assertEqual(set(loads), {"claude", "cursor", "codex", "copilot", "windsurf"})

    def test_claude_file_suppresses_direct_agents_fallback(self):
        self.write("AGENTS.md", "Shared instructions for every compatible agent.")
        self.write("CLAUDE.md", "Specific instructions for Claude Code.")
        r = self.scan()
        self.assertNotIn("claude", self.item(r, "AGENTS.md")["loads"])
        self.assertEqual(self.item(r, "CLAUDE.md")["loads"], {"claude": "startup"})

    def test_claude_alternative_and_local_files(self):
        self.write(".claude/CLAUDE.md", "Alternative Claude instructions.")
        self.write("CLAUDE.local.md", "Local private instructions.")
        r = self.scan(agents=["claude"])
        self.assertEqual({i["id"] for i in r["items"]}, {".claude/CLAUDE.md", "CLAUDE.local.md"})

    def test_recursive_imports_relative_to_containing_file(self):
        self.write("CLAUDE.md", "@docs/one.md")
        self.write("docs/one.md", "@two.md")
        self.write("docs/two.md", "Nested imported instruction content.")
        self.write("two.md", "This file should not be loaded.")
        r = self.scan(agents=["claude"])
        self.assertEqual({i["id"] for i in r["items"]}, {"CLAUDE.md", "docs/one.md", "docs/two.md"})
        self.assertEqual(self.item(r, "docs/two.md")["imported_by"], ["docs/one.md"])
        self.assertEqual(r["agents"]["claude"]["startup_tokens"], sum(i["tokens"] for i in r["items"]))

    def test_import_cycle(self):
        self.write("CLAUDE.md", "@a.md")
        self.write("a.md", "@CLAUDE.md")
        r = self.scan(agents=["claude"])
        self.assertEqual(len(r["items"]), 2)
        self.assertTrue(any("cycle" in w for w in r["warnings"]))

    def test_repeated_import_counted_once(self):
        self.write("CLAUDE.md", "@a.md\n@a.md")
        self.write("a.md", "Only count this imported content once.")
        r = self.scan()
        self.assertEqual(len([i for i in r["items"] if i["id"] == "a.md"]), 1)

    def test_import_depth_limit(self):
        self.write("CLAUDE.md", "@1.md")
        for n in range(1, 6):
            self.write("%d.md" % n, "@%d.md" % (n + 1))
        r = self.scan(agents=["claude"])
        ids = {i["id"] for i in r["items"]}
        self.assertIn("4.md", ids)
        self.assertNotIn("5.md", ids)
        self.assertTrue(any("depth limit" in w for w in r["warnings"]))

    def test_missing_import(self):
        self.write("CLAUDE.md", "@missing.md\n@mention")
        r = self.scan()
        self.assertEqual(len(r["warnings"]), 1)
        self.assertIn("missing.md", r["warnings"][0])

    def test_external_import_requires_opt_in(self):
        (self.base / "outside.md").write_text("External content.", encoding="utf-8")
        self.write("CLAUDE.md", "@../outside.md")
        r = self.scan()
        self.assertEqual(len(r["items"]), 1)
        self.assertTrue(any("--allow-external" in w for w in r["warnings"]))
        allowed = self.scan(allow_external=True)
        self.assertEqual(len(allowed["items"]), 2)

    @unittest.skipUnless(hasattr(os, "symlink") and os.name == "posix", "requires symlinks")
    def test_internal_symlink_deduplicated(self):
        self.write("AGENTS.md", "Shared content through a symbolic link.")
        os.symlink(self.root / "AGENTS.md", self.root / "CLAUDE.md")
        r = self.scan()
        self.assertEqual(len(r["items"]), 1)
        self.assertIn("claude", r["items"][0]["loads"])

    @unittest.skipUnless(hasattr(os, "symlink") and os.name == "posix", "requires symlinks")
    def test_external_symlink_blocked(self):
        outside = self.base / "secret.md"
        outside.write_text("Do not read this.", encoding="utf-8")
        os.symlink(outside, self.root / "AGENTS.md")
        r = self.scan()
        self.assertEqual(r["items"], [])
        self.assertTrue(r["warnings"])

    def test_codex_override(self):
        self.write("AGENTS.md", "Normal instructions.")
        self.write("AGENTS.override.md", "Override instructions.")
        r = self.scan()
        self.assertEqual(self.item(r, "AGENTS.override.md")["loads"], {"codex": "startup"})
        self.assertNotIn("codex", self.item(r, "AGENTS.md")["loads"])

    def test_codex_configured_fallback(self):
        self.write(".codex/config.toml", 'project_doc_fallback_filenames = ["TEAM.md"]')
        self.write("TEAM.md", "Team instructions.")
        r = self.scan(agents=["codex"])
        self.assertEqual(self.item(r, "TEAM.md")["loads"], {"codex": "startup"})

    def test_codex_size_warning(self):
        self.write("AGENTS.md", "Keep this instruction concise.\n" * 1200)
        r = self.scan(agents=["codex"])
        self.assertTrue(any("truncate" in w for w in r["warnings"]))

    def test_cursor_rule_modes(self):
        self.write(".cursor/rules/always.mdc", "---\nalwaysApply: true\n---\nAlways follow this.")
        self.write(".cursor/rules/web.mdc", "---\nglobs: src/**/*.ts\nalwaysApply: false\n---\nWeb rules.")
        self.write(".cursor/rules/auto.mdc", "---\ndescription: Use when deploying the service\nalwaysApply: false\n---\nDeployment details.")
        self.write(".cursor/rules/manual.mdc", "---\nalwaysApply: false\n---\nManual rule.")
        self.write(".cursor/rules/ignored.md", "Cursor ignores plain markdown here.")
        r = self.scan(agents=["cursor"])
        self.assertEqual(self.item(r, ".cursor/rules/always.mdc")["loads"]["cursor"], "startup")
        for n in ("web", "auto", "manual"):
            self.assertEqual(self.item(r, ".cursor/rules/%s.mdc" % n)["loads"]["cursor"], "deferred")
        self.assertEqual(self.item(r, ".cursor/rules/auto.mdc#description")["loads"]["cursor"], "startup")
        self.assertNotIn(".cursor/rules/ignored.md", [i["id"] for i in r["items"]])

    def test_other_agent_specific_files(self):
        self.write(".github/copilot-instructions.md", "Copilot instructions.")
        self.write("GEMINI.md", "Gemini instructions.")
        self.write(".windsurfrules", "Windsurf instructions.")
        r = self.scan()
        self.assertEqual(self.item(r, ".github/copilot-instructions.md")["loads"], {"copilot": "startup"})
        self.assertEqual(self.item(r, "GEMINI.md")["loads"], {"gemini": "startup"})
        self.assertEqual(self.item(r, ".windsurfrules")["loads"], {"windsurf": "startup"})

    def test_gemini_custom_context_and_imports(self):
        self.write(".gemini/settings.json", {"context": {"fileName": ["GEMINI.md", "AGENTS.md"]}})
        self.write("GEMINI.md", "@extra.md")
        self.write("extra.md", "Extra Gemini context.")
        self.write("AGENTS.md", "Shared context.")
        r = self.scan(agents=["gemini"])
        self.assertEqual({i["id"] for i in r["items"]}, {"GEMINI.md", "extra.md", "AGENTS.md"})

    def test_path_scoped_rules(self):
        self.write(".claude/rules/api.md", "---\npaths:\n  - api/**\n---\nValidate API input.")
        self.write(".claude/rules/general.md", "General Claude rule.")
        self.write(".github/instructions/tests.instructions.md", "---\napplyTo: tests/**\n---\nWrite tests.")
        self.write(".windsurf/rules/manual.md", "---\ntrigger: manual\n---\nManual instructions.")
        r = self.scan()
        expected = {
            ".claude/rules/api.md": "deferred",
            ".claude/rules/general.md": "startup",
            ".github/instructions/tests.instructions.md": "startup",
            ".windsurf/rules/manual.md": "deferred",
        }
        # applyTo paths are conditional.
        expected[".github/instructions/tests.instructions.md"] = "deferred"
        for name, mode in expected.items():
            self.assertEqual(list(self.item(r, name)["loads"].values()), [mode])

    def test_skill_metadata_and_body(self):
        self.write(".claude/skills/review/SKILL.md",
                   "---\nname: review\ndescription: Review code changes\nlicense: MIT\n---\nRead the entire diff and report problems.")
        r = self.scan()
        meta = self.item(r, ".claude/skills/review/SKILL.md#metadata")
        body = self.item(r, ".claude/skills/review/SKILL.md#body")
        self.assertEqual(meta["loads"]["claude"], "startup")
        self.assertEqual(body["loads"]["claude"], "deferred")
        self.assertNotIn("codex", meta["loads"])
        self.assertEqual(r["agents"]["claude"]["startup_tokens"], meta["tokens"])

    def test_manual_skill_is_deferred(self):
        self.write(".agents/skills/deploy/SKILL.md",
                   "---\nname: deploy\ndescription: Deploy the application\ndisable-model-invocation: true\n---\nDeploy now.")
        r = self.scan(agents=["codex"])
        self.assertEqual(r["agents"]["codex"]["startup_tokens"], 0)
        self.assertGreater(r["agents"]["codex"]["deferred_tokens"], 0)

    def test_skill_without_frontmatter_warns(self):
        self.write(".agents/skills/broken/SKILL.md", "Just a body.")
        r = self.scan()
        self.assertTrue(any("frontmatter" in w for w in r["warnings"]))

    def test_user_files_opt_in(self):
        self.write(".claude/CLAUDE.md", "User Claude instructions.", home=True)
        self.write(".codex/AGENTS.md", "User Codex instructions.", home=True)
        self.write(".agents/skills/help/SKILL.md", "---\nname: help\ndescription: Help the user\n---\nHelp.", home=True)
        self.assertEqual(self.scan()["items"], [])
        r = self.user_scan()
        self.assertEqual(self.item(r, "~/.claude/CLAUDE.md")["loads"], {"claude": "startup"})
        self.assertIn("~/.codex/AGENTS.md", [i["id"] for i in r["items"]])

    def test_home_import(self):
        self.write("shared.md", "Shared user instructions.", home=True)
        self.write("CLAUDE.md", "@~/shared.md")
        self.assertNotIn("~/shared.md", [i["id"] for i in self.scan()["items"]])
        self.assertIn("~/shared.md", [i["id"] for i in self.user_scan()["items"]])

    def test_nested_instructions_are_deferred(self):
        self.write("packages/app/AGENTS.md", "Instructions for the application package.")
        self.write("node_modules/pkg/AGENTS.md", "Ignore dependency instructions.")
        self.assertEqual(self.scan()["items"], [])
        r = self.scan(nested=True)
        self.assertEqual([i["id"] for i in r["items"]], ["packages/app/AGENTS.md"])
        self.assertEqual(set(r["items"][0]["loads"].values()), {"deferred"})

    def test_parent_instructions(self):
        (self.base / "CLAUDE.md").write_text("Parent directory instructions.", encoding="utf-8")
        self.write("AGENTS.md", "Project instructions.")
        r = self.scan(parents=True)
        parent = self.item(r, str(self.base / "CLAUDE.md"))
        self.assertEqual(parent["loads"], {"claude": "startup"})
        self.assertNotIn("claude", self.item(r, "AGENTS.md")["loads"])

    def test_selected_agents(self):
        self.write("CLAUDE.md", "Claude only.")
        self.write("AGENTS.md", "Shared instructions.")
        r = self.scan(agents=["codex"])
        self.assertEqual(list(r["agents"]), ["codex"])
        self.assertEqual([i["id"] for i in r["items"]], ["AGENTS.md"])

    def test_oversized_instruction_warns(self):
        self.write("AGENTS.md", "x" * (2 * 1024 * 1024 + 1))
        r = self.scan()
        self.assertEqual(r["items"], [])
        self.assertTrue(any("too large" in w for w in r["warnings"]))
