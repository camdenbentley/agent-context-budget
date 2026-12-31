import contextlib
import io
import json
import shutil
import subprocess
import sys
import unittest

from helpers import Base, ROOT, tool
from agent_context_budget.cli import main
from agent_context_budget.common import InputError
from agent_context_budget.revisions import compare


class SnapshotTests(Base):
    def setUp(self):
        super().setUp()
        self.snapshot = self.base / "snapshot.json"
        self.configure()

    def configure(self, mode="normal", **extra):
        self.log = self.base / "log.jsonl"
        config = {"command": sys.executable,
                  "args": [str(ROOT / "tests" / "fake_mcp.py"), mode, str(self.log)],
                  "env": {"ACB_TEST": "Search records", "PRIVATE_TOKEN": "do-not-save-this"}}
        config.update(extra)
        self.write(".mcp.json", {"mcpServers": {"fake": config}})

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([str(self.root), "-a", "claude", "-f", "json"] + list(args))
        return code, out.getvalue(), err.getvalue()

    def create(self):
        code, out, err = self.cli("--probe", "--save-mcp-snapshot", str(self.snapshot), "--strict")
        self.assertEqual(code, 0, err + out)
        return json.loads(out)

    def test_probe_save_and_offline_reuse(self):
        live = self.create()
        content = self.snapshot.read_text(encoding="utf-8")
        self.assertNotIn("do-not-save-this", content)
        self.assertNotIn("fake_mcp.py", content)
        self.log.unlink()
        code, out, err = self.cli("--mcp-snapshot", str(self.snapshot), "--strict")
        self.assertEqual(code, 0, err + out)
        reused = json.loads(out)
        self.assertEqual(live["agents"]["claude"]["startup_tokens"], reused["agents"]["claude"]["startup_tokens"])
        self.assertEqual(self.server(reused, "fake")["status"], "saved")
        self.item(reused, "mcp:fake#instructions")
        self.assertFalse(self.log.exists())

    def test_refresh_and_reuse_when_probing(self):
        self.create()
        self.log.unlink()
        code, _, err = self.cli("--mcp-snapshot", str(self.snapshot), "--probe")
        self.assertEqual(code, 0, err)
        self.assertFalse(self.log.exists())
        data = json.loads(self.snapshot.read_text(encoding="utf-8"))
        data["servers"][0]["tools"] = []
        self.snapshot.write_text(json.dumps(data), encoding="utf-8")
        code, _, err = self.cli("--mcp-snapshot", str(self.snapshot), "--probe",
                                "--save-mcp-snapshot", str(self.snapshot))
        self.assertEqual(code, 0, err)
        self.assertTrue(self.log.exists())
        data = json.loads(self.snapshot.read_text(encoding="utf-8"))
        self.assertEqual(len(data["servers"][0]["tools"]), 2)

    def test_failed_probe_preserves_previous_snapshot(self):
        self.create()
        before = self.snapshot.read_bytes()
        self.configure("error")
        code, _, err = self.cli("--probe", "--save-mcp-snapshot", str(self.snapshot))
        self.assertEqual(code, 2)
        self.assertIn("snapshot was not written", err)
        self.assertEqual(self.snapshot.read_bytes(), before)

    def test_changed_configuration_is_stale(self):
        self.create()
        self.configure(command="different-server")
        r = self.scan(agents=["claude"], mcp_snapshot=self.snapshot)
        self.assertEqual(self.server(r, "fake")["status"], "unmeasured")
        self.assertTrue(any("snapshot does not match" in w for w in r["warnings"]))

    def test_removed_and_disabled_servers_are_not_added(self):
        self.create()
        self.write(".mcp.json", {"mcpServers": {}})
        r = self.scan(agents=["claude"], mcp_snapshot=self.snapshot)
        self.assertEqual(r["servers"], [])
        self.assertEqual(r["warnings"], [])
        self.configure(disabled=True)
        r = self.scan(agents=["claude"], mcp_snapshot=self.snapshot)
        self.assertFalse([i for i in r["items"] if i["category"] == "tool" and i["loads"]])

    def test_explicit_saved_tools_take_precedence(self):
        self.create()
        saved = self.saved([tool("custom")])
        r = self.scan(agents=["claude"], mcp_snapshot=self.snapshot, tools_json=["fake=" + saved])
        self.assertEqual([i["name"] for i in r["items"] if i["category"] == "tool"], ["custom"])

    def test_duplicate_server_name_across_configurations(self):
        self.create()
        config = json.loads((self.root / ".mcp.json").read_text(encoding="utf-8"))
        config["mcpServers"]["fake"]["env"]["ACB_TEST"] = "different"
        self.write(".cursor/mcp.json", config)
        r = self.scan(mcp_snapshot=self.snapshot)
        self.assertEqual(len([s for s in r["servers"] if s["status"] == "saved"]), 1, r["servers"])

    def test_invalid_snapshot(self):
        for content in ("bad", "[]", "{}", json.dumps({
            "format": "agent-context-budget-mcp-snapshot", "snapshot_version": 1,
            "servers": [{"id": "fake"}]})):
            with self.subTest(content=content):
                self.snapshot.write_text(content, encoding="utf-8")
                code, out, err = self.cli("--mcp-snapshot", str(self.snapshot))
                self.assertEqual(code, 2)
                self.assertTrue(err.strip())
                self.assertEqual(out, "")
        with self.assertRaises(InputError):
            self.scan(mcp_snapshot=self.base / "missing.json")

    def test_output_protection(self):
        config = self.root / ".mcp.json"
        before = config.read_bytes()
        self.assertEqual(self.cli("--probe", "--save-mcp-snapshot", str(config))[0], 2)
        self.assertEqual(config.read_bytes(), before)
        self.assertFalse(self.log.exists())
        self.create()
        before = self.snapshot.read_bytes()
        self.assertEqual(self.cli("--mcp-snapshot", str(self.snapshot), "-o", str(self.snapshot))[0], 2)
        self.assertEqual(self.cli("--mcp-snapshot", str(self.snapshot), "--save-mcp-snapshot", str(self.snapshot),
                                  "-o", str(self.snapshot))[0], 2)
        self.assertEqual(self.snapshot.read_bytes(), before)
        self.assertEqual(self.cli("--diff", "HEAD", "--save-mcp-snapshot", str(self.base / "new.json"))[0], 2)

    @unittest.skipUnless(shutil.which("git"), "Git is required")
    def test_revision_comparison_counts_new_server_only_when_configured(self):
        def git(*args):
            subprocess.check_call(["git", "-C", str(self.root), "-c", "user.name=Test",
                                   "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false",
                                   "-c", "core.hooksPath=" + str(self.base / "no-hooks")] + list(args),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.create()
        saved_config = (self.root / ".mcp.json").read_text(encoding="utf-8")
        git("init", "-q")
        (self.root / ".mcp.json").unlink()
        git("commit", "-q", "--allow-empty", "-m", "initial")
        self.write(".mcp.json", saved_config)
        r = compare(self.root, "HEAD", agents=["claude"], mcp_snapshot=self.snapshot)
        self.assertEqual(r["agents"]["claude"]["before_startup"], 0)
        self.assertGreater(r["agents"]["claude"]["after_startup"], 0)
        self.assertTrue(r["complete"])
        self.assertEqual(r["warnings"], [])


if __name__ == "__main__":
    unittest.main()
