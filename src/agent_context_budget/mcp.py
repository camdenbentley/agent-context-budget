"""Read MCP configuration and saved tool listings without exposing credentials."""
from __future__ import annotations

import copy
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

from .common import InputError, as_strings, parse_json, read_text
from .instructions import Environment


@dataclass
class Server:
    name: str
    config: Dict[str, Any]
    transport: str
    sources: List[str] = field(default_factory=list)
    agents: Set[str] = field(default_factory=set)
    state: str = "enabled"  # enabled, disabled, overridden, invalid
    status: str = "unmeasured"
    error: str = ""
    tools: List[Dict[str, Any]] = field(default_factory=list)
    server_instructions: str = ""
    id: str = ""
    reasons: Dict[str, str] = field(default_factory=dict)

    def public(self) -> dict:
        host = ""
        url = self.config.get("url") or self.config.get("httpUrl") or self.config.get("serverUrl")
        if isinstance(url, str):
            try:
                parsed = urlsplit(url)
                host = parsed.hostname or ""
                if parsed.port:
                    host += ":%d" % parsed.port
            except ValueError:
                host = ""
        command = self.config.get("command")
        executable = ""
        if isinstance(command, str) and command:
            executable = os.path.basename(command)
        elif isinstance(command, dict) and isinstance(command.get("path"), str):
            executable = os.path.basename(command["path"])
        return {
            "id": self.id,
            "name": self.name,
            "transport": self.transport,
            "sources": list(self.sources),
            "agents": sorted(self.agents),
            "state": self.state,
            "status": self.status,
            "error": self.error,
            "command": executable,
            "host": host,
            "tool_count": len(self.tools) if self.status in ("probed", "saved") else None,
        }


def classify(config: dict) -> str:
    kind = config.get("type", config.get("transport", ""))
    if kind is None:
        kind = ""
    if not isinstance(kind, str):
        return "invalid"
    kind = kind.lower().replace("_", "-")
    has_url = any(config.get(k) for k in ("url", "httpUrl", "serverUrl"))
    has_command = bool(config.get("command"))
    if kind in ("sse",):
        return "sse" if has_url else "invalid"
    if kind in ("http", "https", "streamable-http", "streamablehttp", "remote"):
        return "http" if has_url else "invalid"
    if kind in ("stdio", "local"):
        return "stdio" if has_command and not has_url else "invalid"
    if kind:
        return "invalid"
    if has_url and has_command:
        return "invalid"
    if has_url:
        if config.get("serverUrl") and not config.get("url") and not config.get("httpUrl"):
            return "sse"
        return "http"
    if has_command:
        return "stdio"
    return "invalid"


@dataclass
class Entry:
    agent: str
    name: str
    config: dict
    source: str


class Discovery:
    def __init__(self, env: Environment, agents: List[str]):
        self.env = env
        self.agents = agents
        self.selected: Dict[str, Dict[str, Entry]] = {a: {} for a in agents}
        self.overridden: List[Entry] = []

    def add(self, agent: str, name: str, config: Any, source: str):
        if agent not in self.selected:
            return
        if not isinstance(config, dict):
            self.env.warn("%s: server %s must be an object" % (source, name))
            config = {}
        previous = self.selected[agent].get(name)
        config = copy.deepcopy(config)
        # Codex project tables may override only some fields of a user-level server.
        if previous and agent == "codex" and not any(
            k in config for k in ("command", "url", "httpUrl", "serverUrl")
        ):
            merged = copy.deepcopy(previous.config)
            merged.update(config)
            config = merged
        if previous:
            self.overridden.append(previous)
        self.selected[agent][name] = Entry(agent, name, config, source)

    def load(self, path: Path, agent: str, key: str = "mcpServers", data: Optional[dict] = None):
        if agent not in self.selected:
            return
        if data is None:
            data = self.env.config(path)
        if data is None or key not in data:
            return
        source = self.env.display(path)
        servers = data[key]
        if not isinstance(servers, dict):
            self.env.warn("%s: %s must be an object" % (source, key))
            return
        for name, config in servers.items():
            self.add(agent, str(name), config, source)

    def collect(self, extra: Optional[List[Tuple[Path, List[str]]]] = None) -> List[Server]:
        env = self.env
        r, h = env.root, env.home
        claude_data: dict = {}
        project: dict = {}
        project_label = ""
        if env.user:
            cp = h / ".claude.json"
            claude_data = env.config(cp) or {} if "claude" in self.agents else {}
            self.load(cp, "claude", data=claude_data)
            projects = claude_data.get("projects", {})
            if isinstance(projects, dict):
                for key in (str(r), str(r).replace("/", "\\") if os.name == "nt" else str(r)):
                    if key in projects and isinstance(projects[key], dict):
                        project = projects[key]
                if not project:
                    for key, value in projects.items():
                        try:
                            if isinstance(value, dict) and Path(key).expanduser().resolve() == r:
                                project = value
                                break
                        except (OSError, RuntimeError):
                            continue
                if project:
                    project_label = env.display(cp) + "#projects[" + str(r) + "]"
            elif projects:
                env.warn("%s: projects must be an object" % env.display(cp))

        self.load(r / ".mcp.json", "claude")
        if project:
            local = project.get("mcpServers", {})
            if isinstance(local, dict):
                for name, config in local.items():
                    self.add("claude", str(name), config, project_label)
            else:
                env.warn("%s: mcpServers must be an object" % project_label)

        if env.user:
            self.load(h / ".cursor/mcp.json", "cursor")
            self.load(h / ".codex/config.toml", "codex", "mcp_servers")
            self.load(h / ".gemini/settings.json", "gemini")
            self.load(h / ".codeium/windsurf/mcp_config.json", "windsurf")
            self.load(h / ".copilot/mcp-config.json", "copilot", "mcpServers")
            if sys.platform == "darwin":
                vscode = h / "Library/Application Support/Code/User/mcp.json"
            elif sys.platform == "win32":
                vscode = h / "AppData/Roaming/Code/User/mcp.json"
            else:
                vscode = h / ".config/Code/User/mcp.json"
            self.load(vscode, "copilot", "servers")

        self.load(r / ".cursor/mcp.json", "cursor")
        self.load(r / ".codex/config.toml", "codex", "mcp_servers")
        self.load(r / ".vscode/mcp.json", "copilot", "servers")
        self.load(r / ".github/mcp.json", "copilot", "mcpServers")
        self.load(r / ".gemini/settings.json", "gemini")

        for path, agents in extra or []:
            data = env.config(path)
            if data is None:
                raise InputError("cannot load additional MCP configuration: %s" % path)
            found = False
            for key, allowed in (
                ("mcpServers", None), ("servers", None), ("mcp_servers", None)
            ):
                if key in data:
                    found = True
                    for a in agents:
                        self.load(path, a, key, data)
                    break
            if not found:
                raise InputError("no MCP server mapping in %s" % path)

        disabled_claude = set(as_strings(project.get("disabledMcpServers")))
        disabled_project = set(as_strings(project.get("disabledMcpjsonServers")))
        if "claude" in self.agents:
            for rel in (".claude/settings.json", ".claude/settings.local.json"):
                settings = env.config(r / rel) or {}
                disabled_project.update(as_strings(settings.get("disabledMcpjsonServers")))

        result: List[Server] = []
        groups: Dict[Tuple[str, str, str], Server] = {}

        def append(entry: Entry, state: str):
            config = entry.config
            transport = classify(config)
            if state == "enabled":
                if config.get("disabled") is True or config.get("enabled") is False:
                    state = "disabled"
                elif entry.agent == "claude" and (
                    entry.name in disabled_claude or
                    (entry.source.endswith(".mcp.json") and entry.name in disabled_project)
                ):
                    state = "disabled"
                elif transport == "invalid":
                    state = "invalid"
                    env.warn("%s: invalid or unsupported transport for server %s" % (entry.source, entry.name))
            fingerprint = json.dumps(config, sort_keys=True, default=str, ensure_ascii=False)
            key = (entry.name, fingerprint, state)
            server = groups.get(key)
            if server is None:
                server = Server(entry.name, config, transport, state=state)
                server.status = "unmeasured" if state == "enabled" else state
                groups[key] = server
                result.append(server)
            if entry.source not in server.sources:
                server.sources.append(entry.source)
            server.agents.add(entry.agent)

        for agent in self.agents:
            for entry in self.selected[agent].values():
                append(entry, "enabled")
        for entry in self.overridden:
            append(entry, "overridden")
        assign_ids(result)
        return result


def assign_ids(servers: List[Server]):
    counts: Dict[str, int] = {}
    for s in servers:
        counts[s.name] = counts.get(s.name, 0) + 1
    used: Set[str] = set()
    for s in servers:
        base = s.name
        if counts[s.name] > 1:
            base = "%s [%s]" % (s.name, s.sources[0] if s.sources else "saved")
        candidate = base
        i = 2
        while candidate in used:
            candidate = "%s #%d" % (base, i)
            i += 1
        s.id = candidate
        used.add(candidate)


def validate_tools(value: Any) -> List[dict]:
    if not isinstance(value, list):
        raise InputError("expected a list of MCP tools")
    tools = []
    for i, tool in enumerate(value):
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"]:
            raise InputError("MCP tool %d must be an object with a non-empty name" % (i + 1))
        tools.append(tool)
    return tools


def single_listing(data: Any) -> Optional[Tuple[List[dict], str]]:
    if isinstance(data, list):
        return validate_tools(data), ""
    if not isinstance(data, dict):
        return None
    if "error" in data and ("jsonrpc" in data or "id" in data):
        raise InputError("saved tools/list file contains a JSON-RPC error")
    result = data.get("result") if isinstance(data.get("result"), dict) else data
    if "tools" in result:
        return validate_tools(result["tools"]), str(result.get("instructions") or data.get("instructions") or "")
    return None


def split_binding(value: str) -> Tuple[Optional[str], Path]:
    # A real path wins, allowing '=' in filenames.
    if Path(value).is_file():
        return None, Path(value)
    if "=" in value:
        name, path = value.split("=", 1)
        if name and path:
            return name, Path(path)
    return None, Path(value)


def tool_allowed(server: Server, name: str, agent: Optional[str] = None) -> bool:
    c = server.config
    include = c.get("enabled_tools", c.get("includeTools", c.get("enabledTools")))
    exclude = c.get("disabled_tools", c.get("excludeTools", c.get("disabledTools")))
    if isinstance(include, list) and name not in include:
        return False
    if isinstance(exclude, list) and name in exclude:
        return False
    return True


def load_saved(servers: List[Server], specs: List[str], env: Environment, agents: List[str]):
    seen: Set[int] = set()

    def attach(name: Optional[str], listing: Tuple[List[dict], str], path: Path, allow_create: bool):
        if name is None:
            active = [s for s in servers if s.state == "enabled"]
            if len(active) == 1:
                targets = active
            else:
                raise InputError(
                    "%s contains one tool list; specify --tools-json SERVER=FILE (found %d enabled servers)"
                    % (path, len(active))
                )
        else:
            targets = [s for s in servers if s.id == name]
            targets = [s for s in targets if s.state == "enabled"]
            if not targets:
                targets = [s for s in servers if s.name == name and s.state == "enabled"]
            if not targets and not any(s.name == name for s in servers) and allow_create:
                s = Server(name=name, config={}, transport="saved", sources=[str(path)],
                           agents=set(agents), id=name)
                servers.append(s)
                targets = [s]
                env.warn("%s: saved server %s is not enabled in discovered configurations; counted as a standalone server for all selected agents" % (path, name))
            if not targets:
                raise InputError("%s: server %s is disabled, overridden, or invalid" % (path, name))
        for s in targets:
            if id(s) in seen:
                raise InputError("multiple saved tool lists supplied for server %s" % s.id)
            seen.add(id(s))
            s.tools = list(listing[0])
            s.server_instructions = listing[1]
            s.status = "saved"

    for spec in specs:
        name, path = split_binding(spec)
        data = parse_json(read_text(path, 32 * 1024 * 1024), allow_jsonc=False)
        listing = single_listing(data)
        if name is not None:
            if listing is None:
                raise InputError("%s: expected a tools/list response or an array of tools" % path)
            if data_has_more(data):
                env.warn("%s: saved tool list contains nextCursor; it may be incomplete" % path)
            attach(name, listing, path, True)
            continue
        if listing is not None:
            if data_has_more(data):
                env.warn("%s: saved tool list contains nextCursor; it may be incomplete" % path)
            attach(None, listing, path, False)
            continue
        mapping = data.get("servers") if isinstance(data, dict) and "servers" in data else data
        if not isinstance(mapping, dict):
            raise InputError("%s: unrecognized saved tool list format" % path)
        for server_name, value in mapping.items():
            part = single_listing(value)
            if part is None:
                raise InputError("%s: invalid tool list for server %s" % (path, server_name))
            if data_has_more(value):
                env.warn("%s: saved tool list for %s contains nextCursor; it may be incomplete" % (path, server_name))
            attach(server_name, part, path, True)


def data_has_more(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    result = data.get("result") if isinstance(data.get("result"), dict) else data
    return bool(result.get("nextCursor"))
