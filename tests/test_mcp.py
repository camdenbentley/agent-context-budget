import json
import unittest
from pathlib import Path

from helpers import Base, tool
from agent_context_budget.common import InputError
from agent_context_budget.mcp import classify


class MCPConfigTests(Base):
    def test_all_project_configuration_formats(self):
        self.write(".mcp.json", {"mcpServers": {"a": {"command": "a"}}})
        self.write(".cursor/mcp.json", {"mcpServers": {"b": {"command": "b"}}})
        self.write(".codex/config.toml", '[mcp_servers.c]\ncommand = "c"')
        self.write(".vscode/mcp.json", {"servers": {"d": {"type": "stdio", "command": "d"}}})
        self.write(".gemini/settings.json", {"mcpServers": {"e": {"command": "e"}}})
        r = self.scan()
        actual = {s["name"]: s["agents"] for s in r["servers"]}
        self.assertEqual(actual, {
            "a": ["claude"], "b": ["cursor"], "c": ["codex"],
            "d": ["copilot"], "e": ["gemini"],
        })
        self.assertFalse(r["complete"])

    def test_identical_servers_merge(self):
        cfg = {"command": "server", "args": ["--stdio"]}
        self.write(".mcp.json", {"mcpServers": {"same": cfg}})
        self.write(".cursor/mcp.json", {"mcpServers": {"same": cfg}})
        r = self.scan()
        self.assertEqual(len(r["servers"]), 1)
        self.assertEqual(r["servers"][0]["agents"], ["claude", "cursor"])
        self.assertEqual(len(r["servers"][0]["sources"]), 2)

    def test_different_servers_with_same_name_remain_distinct(self):
        self.write(".mcp.json", {"mcpServers": {"same": {"command": "one"}}})
        self.write(".cursor/mcp.json", {"mcpServers": {"same": {"command": "two"}}})
        r = self.scan()
        self.assertEqual(len(r["servers"]), 2)
        self.assertEqual(len({s["id"] for s in r["servers"]}), 2)

    def claude(self, **project):
        path = self.write(".claude.json", {
            "mcpServers": {
                "user": {"command": "user-server"},
                "shared": {"command": "user-shared"},
            },
            "oauthAccount": {"secret": "PRIVATE-ACCOUNT-DATA"},
            "projects": {
                str(self.root): project,
                str(self.base / "other"): {"mcpServers": {"other": {"command": "other"}}},
            },
        }, home=True)
        return path

    def test_claude_local_project_precedence(self):
        self.claude(mcpServers={"shared": {"command": "local-shared"}})
        self.write(".mcp.json", {"mcpServers": {"shared": {"command": "project-shared"}}})
        r = self.user_scan(agents=["claude"])
        by_command = {s["command"]: s for s in r["servers"]}
        self.assertEqual(by_command["local-shared"]["state"], "enabled")
        self.assertEqual(by_command["project-shared"]["state"], "overridden")
        self.assertEqual(by_command["user-shared"]["state"], "overridden")
        self.assertEqual(by_command["user-server"]["state"], "enabled")
        self.assertNotIn("other", [s["name"] for s in r["servers"]])
        self.assertNotIn("PRIVATE-ACCOUNT-DATA", json.dumps(r))

    def test_user_mcp_not_read_by_default(self):
        self.claude()
        self.assertEqual(self.scan()["servers"], [])

    def test_claude_disabled_servers(self):
        self.claude(disabledMcpServers=["user"], disabledMcpjsonServers=["project"])
        self.write(".mcp.json", {"mcpServers": {"project": {"command": "p"}}})
        r = self.user_scan()
        self.assertEqual(self.server(r, "user")["state"], "disabled")
        self.assertEqual(self.server(r, "project")["state"], "disabled")

    def test_codex_partial_override(self):
        self.write(".codex/config.toml", '[mcp_servers.x]\ncommand="x"\n', home=True)
        self.write(".codex/config.toml", '[mcp_servers.x]\nenabled=false')
        r = self.user_scan(agents=["codex"])
        states = sorted(s["state"] for s in r["servers"])
        self.assertEqual(states, ["disabled", "overridden"])

    def test_disabled_cursor_and_codex(self):
        self.write(".cursor/mcp.json", {"mcpServers": {"a": {"command": "a", "disabled": True}}})
        self.write(".codex/config.toml", '[mcp_servers.b]\ncommand="b"\nenabled=false')
        r = self.scan()
        self.assertEqual([s["state"] for s in r["servers"]], ["disabled", "disabled"])
        self.assertTrue(r["complete"])

    def test_transport_classification(self):
        cases = [
            ({"command": "x"}, "stdio"),
            ({"url": "https://example.com"}, "http"),
            ({"type": "sse", "url": "https://example.com"}, "sse"),
            ({"type": "streamable-http", "url": "https://example.com"}, "http"),
            ({"httpUrl": "https://example.com"}, "http"),
            ({"serverUrl": "https://example.com"}, "sse"),
            ({"type": "websocket", "url": "wss://example.com"}, "invalid"),
            ({"command": "x", "url": "https://example.com"}, "invalid"),
            ({"type": "http", "command": "x"}, "invalid"),
            ({}, "invalid"),
        ]
        for config, expected in cases:
            with self.subTest(config=config):
                self.assertEqual(classify(config), expected)

    def test_reports_hide_credentials(self):
        self.write(".mcp.json", {"mcpServers": {
            "local": {"command": "/usr/bin/example", "args": ["--token", "ARG-SECRET"],
                      "env": {"TOKEN": "ENV-SECRET"}},
            "remote": {"url": "https://user:PASS-SECRET@example.com:8443/private/URL-SECRET?q=QUERY-SECRET",
                       "headers": {"Authorization": "HEADER-SECRET"}},
        }})
        output = json.dumps(self.scan())
        for secret in ("ARG-SECRET", "ENV-SECRET", "PASS-SECRET", "URL-SECRET", "QUERY-SECRET", "HEADER-SECRET"):
            self.assertNotIn(secret, output)
        r = self.scan()
        self.assertEqual(self.server(r, "remote")["host"], "example.com:8443")

    def test_malformed_config_warns(self):
        self.write(".mcp.json", "{broken")
        self.write(".cursor/mcp.json", {"mcpServers": []})
        self.write(".codex/config.toml", "broken = [")
        self.write(".vscode/mcp.json", {"servers": {"bad": 4}})
        r = self.scan()
        self.assertEqual(len(r["warnings"]), 5)
        self.assertEqual(self.server(r, "bad")["state"], "invalid")

    def test_additional_configuration_outside_root(self):
        p = self.saved({"mcpServers": {"extra": {"command": "x"}}})
        r = self.scan(mcp_configs=["cursor=" + p])
        self.assertEqual(self.server(r, "extra")["agents"], ["cursor"])

    def test_additional_configuration_invalid(self):
        with self.assertRaises(InputError):
            self.scan(mcp_configs=[str(self.base / "missing.json")])
        with self.assertRaises(InputError):
            self.scan(mcp_configs=[self.saved({"nothing": {}})])


class SavedToolsTests(Base):
    def configure(self):
        self.write(".mcp.json", {"mcpServers": {"one": {"command": "one"}}})

    def test_single_saved_formats(self):
        self.configure()
        for data in ([tool()], {"tools": [tool()]}, {"jsonrpc": "2.0", "id": 2, "result": {"tools": [tool()]}}):
            with self.subTest(data=data):
                r = self.scan(tools_json=[self.saved(data)])
                self.assertEqual(self.server(r, "one")["status"], "saved")
                self.assertEqual(self.server(r, "one")["tool_count"], 1)
                self.assertTrue(r["complete"])

    def test_combined_saved_formats(self):
        self.configure()
        self.write(".cursor/mcp.json", {"mcpServers": {"two": {"command": "two"}}})
        mapping = {"one": [tool("a")], "two": {"tools": [tool("b")]}}
        for data in (mapping, {"servers": mapping}):
            r = self.scan(tools_json=[self.saved(data)])
            self.assertTrue(r["complete"])
            self.assertEqual(r["agents"]["cursor"]["mcp_tokens"], self.server(r, "two")["tokens"])

    def test_ambiguous_saved_list(self):
        with self.assertRaises(InputError):
            self.scan(tools_json=[self.saved([tool()])])
        self.configure()
        self.write(".mcp.json", {"mcpServers": {"one": {"command": "a"}, "two": {"command": "b"}}})
        with self.assertRaises(InputError):
            self.scan(tools_json=[self.saved([tool()])])

    def test_standalone_named_list(self):
        r = self.scan(agents=["codex"], tools_json=["snapshot=" + self.saved([tool()])])
        self.assertEqual(self.server(r, "snapshot")["transport"], "saved")
        self.assertGreater(r["agents"]["codex"]["startup_tokens"], 0)
        self.assertTrue(r["warnings"])

    def test_invalid_saved_tools(self):
        self.configure()
        for data in ([1], [{"description": "missing name"}], {"jsonrpc": "2.0", "error": {"code": -1}}, "text"):
            with self.subTest(data=data), self.assertRaises(InputError):
                self.scan(tools_json=[self.saved(data)])

    def test_duplicate_saved_inputs(self):
        self.configure()
        p = self.saved([tool()])
        with self.assertRaises(InputError):
            self.scan(tools_json=[p, p])

    def test_saved_data_does_not_enable_disabled_server(self):
        self.write(".mcp.json", {"mcpServers": {"one": {"command": "one", "disabled": True}}})
        with self.assertRaises(InputError):
            self.scan(tools_json=["one=" + self.saved([tool()])])

    def test_tool_filters(self):
        self.write(".codex/config.toml",
                   '[mcp_servers.one]\ncommand="one"\nenabled_tools=["a","b"]\ndisabled_tools=["b"]')
        r = self.scan(tools_json=["one=" + self.saved([tool("a"), tool("b"), tool("c")])])
        s = self.server(r, "one")
        self.assertEqual(s["filtered_tools"], 2)
        self.assertEqual(s["tokens"], self.item(r, "mcp:one/a")["tokens"])

    def test_server_initialization_instructions_counted(self):
        self.configure()
        r = self.scan(tools_json=[self.saved({"tools": [], "instructions": "Use this server to retrieve project records."})])
        self.assertGreater(self.item(r, "mcp:one#instructions")["tokens"], 0)

    def test_saved_pagination_warning(self):
        self.configure()
        r = self.scan(tools_json=[self.saved({"tools": [tool()], "nextCursor": "next"})])
        self.assertTrue(any("incomplete" in w for w in r["warnings"]))
