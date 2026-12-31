import json
import os
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from helpers import Base, ROOT, tool
from agent_context_budget.mcp import Server
from agent_context_budget.probe import ProbeError, expand, probe_server


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        with open("/proc/%d/stat" % pid, encoding="utf-8") as f:
            state = f.read().rsplit(")", 1)[1].split()[0]
        return state != "Z"
    except OSError:
        return True


class StdioTests(Base):
    def configure(self, mode="normal", **extra):
        self.log = self.base / "log.jsonl"
        config = {
            "command": sys.executable,
            "args": [str(ROOT / "tests" / "fake_mcp.py"), mode, str(self.log)],
        }
        config.update(extra)
        self.write(".mcp.json", {"mcpServers": {"fake": config}})
        return config

    def records(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_default_does_not_launch(self):
        self.configure()
        r = self.scan()
        self.assertEqual(self.records(), [])
        self.assertEqual(self.server(r, "fake")["status"], "unmeasured")

    def test_handshake_pagination_and_instructions(self):
        self.configure()
        with mock.patch.dict(os.environ, {"ACB_SOURCE": "expanded"}):
            self.configure(env={"ACB_TEST": "${ACB_SOURCE}"})
            r = self.scan(probe=True)
        s = self.server(r, "fake")
        self.assertEqual(s["status"], "probed", s["error"])
        self.assertEqual([i["name"] for i in r["items"] if i["category"] == "tool"], ["first", "second"])
        methods = [m.get("method") for m in self.records()]
        self.assertEqual(methods, ["initialize", "notifications/initialized", "tools/list", "tools/list"])
        self.item(r, "mcp:fake#instructions")

    def test_environment_expansion_reaches_server(self):
        config = self.configure(env={"ACB_TEST": "${ACB_SOURCE}"})
        server = Server("fake", config, "stdio")
        with mock.patch.dict(os.environ, {"ACB_SOURCE": "expanded"}):
            tools, _ = probe_server(server, self.root, self.home, timeout=3)
        self.assertEqual(tools[0]["description"], "expanded")

    def test_server_ping(self):
        self.configure("ping")
        r = self.scan(probe=True)
        self.assertEqual(self.server(r, "fake")["status"], "probed")

    def test_saved_data_prevents_launch(self):
        self.configure()
        r = self.scan(probe=True, tools_json=["fake=" + self.saved([tool()])])
        self.assertEqual(self.server(r, "fake")["status"], "saved")
        self.assertEqual(self.records(), [])

    def test_disabled_server_not_launched(self):
        self.configure(disabled=True)
        self.scan(probe=True)
        self.assertEqual(self.records(), [])

    def test_probe_selection(self):
        self.configure()
        data = json.loads((self.root / ".mcp.json").read_text())
        data["mcpServers"]["other"] = {"command": "missing-command-acb"}
        self.write(".mcp.json", data)
        r = self.scan(probe=True, probe_only=["fake"])
        self.assertEqual(self.server(r, "fake")["status"], "probed")
        self.assertEqual(self.server(r, "other")["status"], "unmeasured")

    def test_timeout_terminates_process(self):
        self.configure("hang")
        start = time.monotonic()
        r = self.scan(probe=True, timeout=0.6)
        self.assertLess(time.monotonic() - start, 5)
        s = self.server(r, "fake")
        self.assertEqual(s["status"], "error")
        self.assertEqual(s["error"], "timed out")
        records = self.records()
        if records and os.name == "posix":
            self.assertFalse(alive(records[0]["pid"]))

    @unittest.skipUnless(os.name == "posix", "requires process groups")
    def test_cleanup_kills_child_processes(self):
        self.configure("stubborn")
        self.scan(probe=True, timeout=1)
        children = [r["child"] for r in self.records() if "child" in r]
        self.assertEqual(len(children), 1)
        deadline = time.monotonic() + 2
        while alive(children[0]) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(alive(children[0]))

    def test_protocol_errors(self):
        expected = {
            "invalid": "invalid JSON",
            "exit": "server",
            "error": "JSON-RPC error",
            "loop": "repeated pagination",
            "bad-schema": "expected a list",
        }
        for mode, message in expected.items():
            with self.subTest(mode=mode):
                self.configure(mode)
                r = self.scan(probe=True, timeout=3)
                s = self.server(r, "fake")
                self.assertEqual(s["status"], "error")
                self.assertIn(message, s["error"])
                self.assertNotIn("SECRET ERROR", json.dumps(r))

    def test_server_without_tools(self):
        self.configure("no-tools")
        s = self.server(self.scan(probe=True), "fake")
        self.assertEqual(s["status"], "probed")
        self.assertEqual(s["tool_count"], 0)

    def test_missing_command(self):
        self.write(".mcp.json", {"mcpServers": {"fake": {"command": "missing-command-acb"}}})
        r = self.scan(probe=True)
        self.assertIn("could not start", self.server(r, "fake")["error"])

    def test_invalid_arguments_and_cwd(self):
        for extra in ({"args": "bad"}, {"cwd": "missing"}, {"env": {"X": 1}}, {"command": ["x"]}):
            with self.subTest(extra=extra):
                config = self.configure()
                config.update(extra)
                self.write(".mcp.json", {"mcpServers": {"fake": config}})
                self.assertEqual(self.server(self.scan(probe=True), "fake")["status"], "error")

    def test_variable_expansion(self):
        env = {"A": "1", "EMPTY": ""}
        self.assertEqual(expand("${A}-${env:A}", self.root, self.home, env), "1-1")
        self.assertEqual(expand("${MISSING:-fallback}", self.root, self.home, env), "fallback")
        self.assertEqual(expand("${workspaceFolder}", self.root, self.home, env), str(self.root))
        for value in ("${MISSING}", "${input:token}"):
            with self.assertRaises(ProbeError):
                expand(value, self.root, self.home, env)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def respond(self, status, body=b"", content="application/json", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_DELETE(self):
        self.respond(200)

    def do_GET(self):
        state = self.server.state
        state["requests"].append(("GET", self.path))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        endpoint = "/messages" if state["mode"] != "cross-origin" else "http://example.invalid/messages"
        self.wfile.write(("event: endpoint\ndata: %s\n\n" % endpoint).encode())
        self.wfile.flush()
        stop = time.monotonic() + 3
        while time.monotonic() < stop:
            with state["condition"]:
                if not state["events"]:
                    state["condition"].wait(timeout=0.1)
                events, state["events"] = state["events"], []
            for event in events:
                self.wfile.write(("event: message\ndata: " + json.dumps(event) + "\n\n").encode())
                self.wfile.flush()
                if event.get("id") == 2:
                    return

    def do_POST(self):
        state = self.server.state
        msg = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        state["requests"].append((msg.get("method"), self.path))
        state["headers"].append(dict(self.headers))
        mode = state["mode"]
        if mode == "redirect":
            self.respond(302, headers={"Location": "/other"})
            return
        if mode == "unauthorized":
            self.respond(401)
            return
        if mode == "slow":
            time.sleep(1)
        if "id" not in msg:
            self.respond(202)
            return
        if msg["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
        else:
            result = {"tools": [tool("remote_tool")]}
        response = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
        if self.path == "/messages":
            with state["condition"]:
                state["events"].append(response)
                state["condition"].notify_all()
            self.respond(202)
            return
        try:
            headers = {"Mcp-Session-Id": "session-123"}
            if mode == "sse-stream":
                data = ("event: message\ndata: " + json.dumps(response) + "\n\n").encode()
                self.respond(200, data, "text/event-stream", headers)
            else:
                self.respond(200, json.dumps(response).encode(), headers=headers)
        except (BrokenPipeError, ConnectionResetError):
            pass


class RemoteTests(Base):
    def setUp(self):
        super().setUp()
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.http.state = {"mode": "normal", "requests": [], "headers": [],
                           "events": [], "condition": threading.Condition()}
        self.thread = threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)
        self.url = "http://127.0.0.1:%d/mcp" % self.http.server_port

    def stop(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=2)

    def configure(self, kind="http"):
        self.write(".mcp.json", {"mcpServers": {
            "remote": {"type": kind, "url": self.url, "headers": {"Authorization": "Bearer test-token"}}
        }})

    def test_local_probe_does_not_contact_remote(self):
        self.configure()
        r = self.scan(probe=True)
        self.assertEqual(self.http.state["requests"], [])
        self.assertEqual(self.server(r, "remote")["status"], "unmeasured")

    def test_direct_remote_call_requires_permission(self):
        s = Server("remote", {"url": self.url}, "http")
        with self.assertRaises(ProbeError):
            probe_server(s, self.root, self.home)
        self.assertEqual(self.http.state["requests"], [])

    def test_http_json(self):
        self.configure()
        r = self.scan(probe_remote=True)
        s = self.server(r, "remote")
        self.assertEqual(s["status"], "probed", s["error"])
        self.item(r, "mcp:remote/remote_tool")
        headers = self.http.state["headers"]
        later = {k.lower(): v for k, v in headers[-1].items()}
        self.assertEqual(later["mcp-session-id"], "session-123")
        self.assertEqual(later["mcp-protocol-version"], "2025-06-18")
        self.assertEqual(later["authorization"], "Bearer test-token")

    def test_http_event_stream(self):
        self.configure()
        self.http.state["mode"] = "sse-stream"
        s = self.server(self.scan(probe_remote=True), "remote")
        self.assertEqual(s["status"], "probed", s["error"])

    def test_legacy_sse(self):
        self.configure("sse")
        s = self.server(self.scan(probe_remote=True), "remote")
        self.assertEqual(s["status"], "probed", s["error"])

    def test_legacy_sse_rejects_other_origin(self):
        self.configure("sse")
        self.http.state["mode"] = "cross-origin"
        s = self.server(self.scan(probe_remote=True, timeout=2), "remote")
        self.assertEqual(s["status"], "error")
        self.assertIn("different origin", s["error"])

    def test_http_failures(self):
        self.configure()
        for mode, expected in (("redirect", "redirect"), ("unauthorized", "401")):
            with self.subTest(mode=mode):
                self.http.state["mode"] = mode
                s = self.server(self.scan(probe_remote=True), "remote")
                self.assertEqual(s["status"], "error")
                self.assertIn(expected, s["error"])

    def test_remote_timeout(self):
        self.configure()
        self.http.state["mode"] = "slow"
        s = self.server(self.scan(probe_remote=True, timeout=0.2), "remote")
        self.assertEqual(s["status"], "error")
        self.assertIn("timed out", s["error"])

    def test_remote_only_does_not_launch_stdio(self):
        self.write(".mcp.json", {"mcpServers": {"local": {"command": sys.executable, "args": ["-c", "raise SystemExit(1)"]}}})
        r = self.scan(probe_remote=True)
        self.assertEqual(self.server(r, "local")["status"], "unmeasured")

    def test_reject_non_http_url(self):
        self.write(".mcp.json", {"mcpServers": {"remote": {"url": "file:///etc/passwd"}}})
        s = self.server(self.scan(probe_remote=True), "remote")
        self.assertEqual(s["status"], "error")
        self.assertIn("HTTP or HTTPS", s["error"])
