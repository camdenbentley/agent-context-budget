"""Opt-in MCP probing. Only initialize and tools/list are used; tools are never called."""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib import error, parse, request

from .common import InputError, compact
from .mcp import Server, validate_tools

PROTOCOL = "2025-06-18"
MAX_MESSAGE = 8 * 1024 * 1024
MAX_PAGES = 100


class ProbeError(Exception):
    pass


_VAR = re.compile(r"\$\{([^{}]+)\}")


def expand(value: str, root: Path, home: Path, env: Optional[Dict[str, str]] = None) -> str:
    environ = os.environ if env is None else env

    def replace(m):
        key = m.group(1)
        special = {
            "workspaceFolder": str(root),
            "workspaceRoot": str(root),
            "workspaceFolderBasename": root.name,
            "userHome": str(home),
            "CLAUDE_PROJECT_DIR": str(root),
            "pathSeparator": os.sep,
            "/": os.sep,
        }
        if key in special:
            return special[key]
        if key.startswith("input:"):
            raise ProbeError("configuration requires an interactive VS Code input")
        default = None
        has_default = False
        if ":-" in key:
            key, default = key.split(":-", 1)
            has_default = True
        if key.startswith("env:"):
            key = key[4:]
        if key in environ and (environ[key] != "" or not has_default):
            return environ[key]
        if has_default:
            return default or ""
        raise ProbeError("required environment variable is not set: %s" % key)

    return _VAR.sub(replace, value)


def string_map(value: Any, root: Path, home: Path, what: str) -> Dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ProbeError("%s must be an object" % what)
    out = {}
    for k, v in value.items():
        if not isinstance(v, str):
            raise ProbeError("%s values must be strings" % what)
        out[str(k)] = expand(v, root, home)
    return out


def reply_to_server(message: dict) -> Optional[dict]:
    if "method" not in message or "id" not in message:
        return None
    method = message.get("method")
    if method == "ping":
        return {"jsonrpc": "2.0", "id": message["id"], "result": {}}
    if method == "roots/list":
        return {"jsonrpc": "2.0", "id": message["id"], "result": {"roots": []}}
    return {
        "jsonrpc": "2.0", "id": message["id"],
        "error": {"code": -32601, "message": "Method not supported"},
    }


class Protocol:
    def __init__(self, timeout: float):
        self.deadline = time.monotonic() + timeout
        self.next_id = 0

    def remaining(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise ProbeError("timed out")
        return left

    def new_id(self) -> int:
        self.next_id += 1
        return self.next_id

    def send(self, message: dict) -> Optional[Any]:
        raise NotImplementedError

    def rpc(self, method: str, params: Optional[dict] = None) -> dict:
        ident = self.new_id()
        message: dict = {"jsonrpc": "2.0", "id": ident, "method": method}
        if params is not None:
            message["params"] = params
        self.remaining()
        response = self.send(message)
        if not isinstance(response, dict):
            raise ProbeError("invalid JSON-RPC response to %s" % method)
        if "error" in response:
            err = response["error"]
            code = err.get("code") if isinstance(err, dict) else None
            raise RPCError(method, code)
        result = response.get("result")
        if not isinstance(result, dict):
            raise ProbeError("invalid result for %s" % method)
        return result

    def notify(self, method: str):
        self.send({"jsonrpc": "2.0", "method": method})

    def discover(self) -> Tuple[List[dict], str]:
        init = self.rpc("initialize", {
            "protocolVersion": PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "agent-context-budget", "version": "0.2.0"},
        })
        version = init.get("protocolVersion")
        if isinstance(version, str):
            self.protocol_version = version
        self.notify("notifications/initialized")
        tools: List[dict] = []
        cursor = None
        seen = set()
        for _ in range(MAX_PAGES):
            try:
                result = self.rpc("tools/list", {"cursor": cursor} if cursor is not None else None)
            except RPCError as e:
                caps = init.get("capabilities")
                if e.code == -32601 and isinstance(caps, dict) and "tools" not in caps and not tools:
                    return [], str(init.get("instructions") or "")
                raise
            try:
                tools.extend(validate_tools(result.get("tools")))
            except InputError as e:
                raise ProbeError(str(e)) from None
            cursor = result.get("nextCursor")
            if cursor is None or cursor == "":
                return tools, str(init.get("instructions") or "")
            if not isinstance(cursor, str):
                raise ProbeError("invalid pagination cursor")
            if cursor in seen:
                raise ProbeError("repeated pagination cursor")
            seen.add(cursor)
        raise ProbeError("too many tools/list pages")


class RPCError(ProbeError):
    def __init__(self, method: str, code: Any):
        self.code = code
        super().__init__("JSON-RPC error from %s (code %s)" % (method, code if isinstance(code, int) else "unknown"))


def server_url(config: dict) -> str:
    for k in ("url", "httpUrl", "serverUrl"):
        if config.get(k):
            if not isinstance(config[k], str):
                raise ProbeError("server URL must be a string")
            return config[k]
    raise ProbeError("server URL is missing")


class Stdio(Protocol):
    def __init__(self, server: Server, root: Path, home: Path, timeout: float):
        super().__init__(timeout)
        c = server.config
        command = c.get("command")
        args = c.get("args", [])
        if not isinstance(command, str) or not command:
            raise ProbeError("command must be a non-empty string")
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            raise ProbeError("args must be a list of strings")
        command = expand(command, root, home)
        argv = [command] + [expand(a, root, home) for a in args]
        env = dict(os.environ)
        env.update(string_map(c.get("env"), root, home, "env"))

        cwd = root
        if c.get("cwd"):
            if not isinstance(c["cwd"], str):
                raise ProbeError("cwd must be a string")
            cwd = Path(expand(c["cwd"], root, home))
            if not cwd.is_absolute():
                cwd = root / cwd
        if not cwd.is_dir():
            raise ProbeError("server working directory does not exist")

        if os.name == "nt":
            found = shutil.which(command, path=env.get("PATH"))
            if found:
                argv[0] = found

        kwargs: Dict[str, Any] = {}
        if os.name == "posix":
            kwargs["start_new_session"] = True
        try:
            self.proc = subprocess.Popen(
                argv, cwd=str(cwd), env=env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                shell=False, bufsize=0, **kwargs
            )
        except OSError as e:
            raise ProbeError("could not start server: %s" % (e.strerror or type(e).__name__)) from None
        except ValueError:
            raise ProbeError("could not start server: invalid command") from None

        self.queue: "queue.Queue[Any]" = queue.Queue(maxsize=1000)
        self.closed = threading.Event()

        def put(value):
            while not self.closed.is_set():
                try:
                    self.queue.put(value, timeout=0.1)
                    return
                except queue.Full:
                    continue

        def read():
            buffer = b""
            try:
                fd = self.proc.stdout.fileno()
                while not self.closed.is_set():
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    buffer += chunk
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        if len(line) > MAX_MESSAGE:
                            put(ProbeError("server response exceeds size limit"))
                            return
                        if line.strip():
                            put(line)
                    if len(buffer) > MAX_MESSAGE:
                        put(ProbeError("server response exceeds size limit"))
                        return
                if buffer.strip():
                    put(buffer)
            except (OSError, ValueError):
                pass
            finally:
                put(None)

        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()

    def write(self, message: dict):
        data = (compact(message) + "\n").encode("utf-8")
        done: "queue.Queue[Optional[str]]" = queue.Queue(maxsize=1)

        def writer():
            try:
                view = memoryview(data)
                fd = self.proc.stdin.fileno()
                while view:
                    n = os.write(fd, view)
                    view = view[n:]
                done.put(None)
            except (OSError, ValueError):
                done.put("server closed its input")

        threading.Thread(target=writer, daemon=True).start()
        try:
            failure = done.get(timeout=self.remaining())
        except queue.Empty:
            raise ProbeError("timed out") from None
        if failure:
            raise ProbeError(failure)

    def send(self, message: dict):
        self.write(message)
        if "id" not in message:
            return None
        while True:
            try:
                line = self.queue.get(timeout=self.remaining())
            except queue.Empty:
                raise ProbeError("timed out") from None
            if line is None:
                raise ProbeError("server exited or closed its output before responding")
            if isinstance(line, ProbeError):
                raise line
            try:
                data = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                raise ProbeError("server wrote invalid JSON to stdout") from None
            if not isinstance(data, dict):
                continue
            response = reply_to_server(data)
            if response is not None:
                self.write(response)
                continue
            if "method" not in data and data.get("id") == message["id"]:
                return data

    def close(self):
        self.closed.set()
        proc = self.proc
        # Kill the whole process group so wrapper commands such as npx do not leave children.
        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        else:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=0.3)
        except subprocess.TimeoutExpired:
            pass
        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        elif proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if fp is not None:
            fp.close()
        raise ProbeError("remote server returned a redirect; configure the final URL directly")



def check_url(url: str):
    try:
        p = parse.urlsplit(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            raise ProbeError("remote URL must be an absolute HTTP or HTTPS URL")
        # Accessing port validates it.
        p.port
    except ValueError:
        raise ProbeError("invalid remote URL") from None
    if p.username is not None or p.password is not None:
        raise ProbeError("credentials embedded in remote URLs are not supported; use headers")


def iter_sse(response):
    event = "message"
    data: List[str] = []
    size = 0
    while True:
        line = response.readline(MAX_MESSAGE + 1)
        if not line:
            if data:
                yield event, "\n".join(data)
            return
        size += len(line)
        if size > MAX_MESSAGE:
            raise ProbeError("remote response exceeds size limit")
        try:
            text = line.decode("utf-8").rstrip("\r\n")
        except UnicodeDecodeError:
            raise ProbeError("remote server returned invalid UTF-8") from None
        if not text:
            if data:
                yield event, "\n".join(data)
            event, data, size = "message", [], 0
        elif text.startswith(":"):
            continue
        else:
            field, sep, value = text.partition(":")
            if value.startswith(" "):
                value = value[1:]
            if field == "data":
                data.append(value)
            elif field == "event":
                event = value


def decode_json(data: bytes):
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ProbeError("remote server returned invalid JSON") from None


class HTTP(Protocol):
    def __init__(self, server: Server, root: Path, home: Path, timeout: float):
        super().__init__(timeout)
        c = server.config
        self.url = expand(server_url(c), root, home)
        check_url(self.url)
        self.headers = string_map(c.get("headers", c.get("http_headers")), root, home, "headers")
        mappings = c.get("env_http_headers") or {}
        if not isinstance(mappings, dict):
            raise ProbeError("env_http_headers must be an object")
        for header, variable in mappings.items():
            if not isinstance(variable, str) or variable not in os.environ:
                raise ProbeError("required environment variable for a remote header is not set")
            self.headers[str(header)] = os.environ[variable]
        bearer = c.get("bearer_token_env_var")
        if bearer:
            if not isinstance(bearer, str) or bearer not in os.environ:
                raise ProbeError("required bearer token environment variable is not set")
            self.headers["Authorization"] = "Bearer " + os.environ[bearer]
        self.opener = request.build_opener(NoRedirect())
        self.session = None
        self.protocol_version = ""
        self.negotiated = False
        self.closed = False

    def req_headers(self) -> Dict[str, str]:
        headers = dict(self.headers)
        headers["Connection"] = "close"
        headers["Content-Type"] = "application/json"
        headers["Accept"] = "application/json, text/event-stream"
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        if self.negotiated and self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        return headers

    def open(self, url: str, method: str = "POST", message: Optional[dict] = None):
        headers = self.req_headers()
        data = None
        if message is not None:
            data = compact(message).encode("utf-8")
        if method == "GET":
            headers.pop("Content-Type", None)
            headers["Accept"] = "text/event-stream"
        try:
            req = request.Request(url, data=data, headers=headers, method=method)
            return self.opener.open(req, timeout=self.remaining())
        except error.HTTPError as e:
            code = e.code
            e.close()
            raise ProbeError("remote server returned HTTP %d" % code) from None
        except error.URLError as e:
            if isinstance(e.reason, TimeoutError) or isinstance(e.reason, OSError) and "timed out" in str(e.reason):
                raise ProbeError("timed out") from None
            raise ProbeError("could not connect to remote server") from None
        except (TimeoutError, OSError):
            if time.monotonic() >= self.deadline:
                raise ProbeError("timed out") from None
            raise ProbeError("remote connection failed or timed out") from None
        except ValueError:
            raise ProbeError("invalid remote request configuration") from None

    def discover(self):
        # Keep the original initialize request free of a negotiated-version header.
        ident_result = None
        orig = self.notify

        def notify(method):
            self.negotiated = True
            return orig(method)

        self.notify = notify  # type: ignore
        return super().discover()

    def send(self, message: dict):
        with self.open(self.url, "POST", message) as response:
            session = response.headers.get("Mcp-Session-Id")
            if session:
                self.session = session
            if "id" not in message:
                return None
            content = response.headers.get("Content-Type", "").lower()
            if "text/event-stream" in content:
                for _, payload in iter_sse(response):
                    self.remaining()
                    data = decode_json(payload.encode("utf-8"))
                    if not isinstance(data, dict):
                        continue
                    callback = reply_to_server(data)
                    if callback is not None:
                        with self.open(self.url, "POST", callback):
                            pass
                        continue
                    if "method" not in data and data.get("id") == message["id"]:
                        return data
                raise ProbeError("remote event stream ended before responding")
            body = response.read(MAX_MESSAGE + 1)
            if len(body) > MAX_MESSAGE:
                raise ProbeError("remote response exceeds size limit")
            data = decode_json(body)
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and item.get("id") == message["id"]:
                        return item
                raise ProbeError("remote response did not match the request")
            if not isinstance(data, dict) or data.get("id") != message["id"]:
                raise ProbeError("remote response did not match the request")
            return data

    def close(self):
        # Delete a streamable HTTP session without delaying the report if the server ignores it.
        self.closed = True
        if self.session:
            def delete():
                try:
                    headers = self.req_headers()
                    req = request.Request(self.url, headers=headers, method="DELETE")
                    with self.opener.open(req, timeout=1):
                        pass
                except Exception:
                    pass
            threading.Thread(target=delete, daemon=True).start()


class LegacySSE(HTTP):
    def __init__(self, server: Server, root: Path, home: Path, timeout: float):
        super().__init__(server, root, home, timeout)
        self.stream = self.open(self.url, "GET")
        self.events = iter_sse(self.stream)
        self.endpoint = ""
        try:
            for event, data in self.events:
                self.remaining()
                if event == "endpoint":
                    endpoint = parse.urljoin(self.url, data.strip())
                    check_url(endpoint)
                    a, b = parse.urlsplit(self.url), parse.urlsplit(endpoint)
                    if (a.scheme, a.hostname, a.port or (443 if a.scheme == "https" else 80)) != (
                        b.scheme, b.hostname, b.port or (443 if b.scheme == "https" else 80)
                    ):
                        raise ProbeError("SSE endpoint points to a different origin")
                    self.endpoint = endpoint
                    break
            if not self.endpoint:
                raise ProbeError("SSE stream did not provide an endpoint")
        except BaseException:
            self.stream.close()
            raise

    def post(self, message: dict):
        with self.open(self.endpoint, "POST", message):
            pass

    def send(self, message: dict):
        self.post(message)
        if "id" not in message:
            return None
        for _, payload in self.events:
            self.remaining()
            data = decode_json(payload.encode("utf-8"))
            if not isinstance(data, dict):
                continue
            callback = reply_to_server(data)
            if callback is not None:
                self.post(callback)
                continue
            if "method" not in data and data.get("id") == message["id"]:
                return data
        raise ProbeError("SSE stream ended before responding")

    def close(self):
        self.closed = True
        try:
            self.stream.close()
        except Exception:
            pass


def probe_server(server: Server, root: Path, home: Path, timeout: float = 10.0,
                 allow_remote: bool = False) -> Tuple[List[dict], str]:
    """Probe one server. Remote transports require explicit permission."""
    if server.transport == "stdio":
        client = Stdio(server, root, home, timeout)
        try:
            return client.discover()
        finally:
            client.close()
    if server.transport in ("http", "sse"):
        if not allow_remote:
            raise ProbeError("remote probing requires --probe-remote")
        result: "queue.Queue[Any]" = queue.Queue(maxsize=1)

        def run():
            client = None
            try:
                cls = LegacySSE if server.transport == "sse" else HTTP
                client = cls(server, root, home, timeout)
                result.put(client.discover())
            except ProbeError as e:
                result.put(e)
            except Exception:
                # Do not expose exception text: it may contain URLs or credentials.
                result.put(ProbeError("remote connection failed or timed out"))
            finally:
                if client is not None:
                    client.close()

        threading.Thread(target=run, daemon=True).start()
        try:
            value = result.get(timeout=timeout)
        except queue.Empty:
            raise ProbeError("timed out") from None
        if isinstance(value, ProbeError):
            raise value
        return value
    raise ProbeError("unsupported transport")


def probe_servers(servers: List[Server], env, root: Path, home: Path,
                  local: bool = False, remote: bool = False, timeout: float = 10.0,
                  only: Optional[List[str]] = None, workers: int = 4):
    targets = []
    for s in servers:
        if s.state != "enabled":
            continue
        if only and s.name not in only and s.id not in only:
            continue
        if s.status == "saved":
            continue
        if (local and s.transport == "stdio") or (remote and s.transport in ("http", "sse")):
            targets.append(s)

    # Daemon workers let an interrupted CLI exit without waiting indefinitely.
    tasks: "queue.Queue[Server]" = queue.Queue()
    for s in targets:
        tasks.put(s)

    def worker():
        while True:
            try:
                s = tasks.get_nowait()
            except queue.Empty:
                return
            try:
                tools, instructions = probe_server(s, root, home, timeout, allow_remote=remote)
                s.tools = tools
                s.server_instructions = instructions
                s.status = "probed"
            except ProbeError as e:
                s.status = "error"
                s.error = str(e)
            except Exception as e:
                s.status = "error"
                s.error = "probe failed (%s)" % type(e).__name__
            finally:
                tasks.task_done()

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(min(workers, len(targets)))]
    for t in threads:
        t.start()
    for t in threads:
        while t.is_alive():
            t.join(timeout=0.1)
    for s in targets:
        if s.status == "error":
            env.warn("MCP server %s: %s" % (s.id, s.error))
