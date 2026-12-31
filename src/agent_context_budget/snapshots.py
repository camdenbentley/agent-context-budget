"""Save and reuse MCP tool listings without storing server credentials."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Callable, List, Optional

from .common import InputError, parse_json, read_text
from .mcp import Server, validate_tools

FORMAT = "agent-context-budget-mcp-snapshot"
LIMIT = 32 * 1024 * 1024


def identity(s: Server) -> dict:
    p = s.public()
    return {"transport": s.transport, "command": p["command"], "host": p["host"]}


def load(path) -> List[dict]:
    p = Path(path).expanduser()
    try:
        data = parse_json(read_text(p, LIMIT))
        if (not isinstance(data, dict) or data.get("format") != FORMAT
                or type(data.get("snapshot_version")) is not int or data["snapshot_version"] != 1
                or not isinstance(data.get("servers"), list)):
            raise InputError("not a version 1 agent-context-budget MCP snapshot")
        ids = set()
        for entry in data["servers"]:
            if not isinstance(entry, dict):
                raise InputError("invalid snapshot server entry")
            if not all(isinstance(entry.get(k), str) and entry[k] for k in ("id", "name")):
                raise InputError("snapshot server must have an id and a name")
            if entry["id"] in ids:
                raise InputError("duplicate snapshot server: %s" % entry["id"])
            ids.add(entry["id"])
            ident = entry.get("identity")
            if not isinstance(ident, dict) or not all(
                isinstance(ident.get(k), str) for k in ("transport", "command", "host")
            ):
                raise InputError("invalid identity for snapshot server %s" % entry["id"])
            if not isinstance(entry.get("source", ""), str):
                raise InputError("invalid source for snapshot server %s" % entry["id"])
            validate_tools(entry.get("tools"))
            if not isinstance(entry.get("instructions", ""), str):
                raise InputError("invalid instructions for snapshot server %s" % entry["id"])
        return data["servers"]
    except InputError as e:
        message = str(e)
        if str(p) in message:
            raise
        raise InputError("%s: %s" % (p, message)) from None


def portable_source(s: Server) -> str:
    if not s.sources:
        return ""
    value = s.sources[0]
    if Path(value).is_absolute():
        return "external:" + Path(value).name
    return value


def apply(servers: List[Server], entries: List[dict], env,
          refresh: Optional[Callable[[Server], bool]] = None) -> None:
    assigned = {}
    used = set()

    def source(s):
        return portable_source(s)

    # Prefer the same server from the same configuration file.
    for s in servers:
        for e in entries:
            if e["id"] not in used and e["name"] == s.name and e.get("source") and e.get("source") == source(s):
                assigned[id(s)] = e
                used.add(e["id"])
                break

    by_id = {e["id"]: e for e in entries if e["id"] not in used}
    for s in servers:
        if id(s) in assigned:
            continue
        e = by_id.get(s.id)
        if e is not None and e["name"] == s.name and e["id"] not in used:
            assigned[id(s)] = e
            used.add(e["id"])

    # Fall back to the name only when there is no ambiguity.
    for s in servers:
        if id(s) in assigned:
            continue
        same_servers = [x for x in servers if x.name == s.name and id(x) not in assigned]
        candidates = [e for e in entries if e["name"] == s.name and e["id"] not in used]
        if len(same_servers) == 1 and len(candidates) == 1:
            assigned[id(s)] = candidates[0]
            used.add(candidates[0]["id"])

    for s in servers:
        e = assigned.get(id(s))
        if e is None or s.state != "enabled" or s.status == "saved":
            continue
        if refresh is not None and refresh(s):
            continue
        if e["identity"] != identity(s):
            env.warn("MCP server %s: snapshot does not match the current server configuration; probe and save a new snapshot" % s.id)
            continue
        s.tools = list(e["tools"])
        s.server_instructions = e.get("instructions", "")
        s.status = "saved"


def capture(servers: List[Server]) -> dict:
    entries = []
    failures = []
    for s in servers:
        if s.state != "enabled":
            continue
        if s.status == "error":
            failures.append(s.id)
        if s.status in ("saved", "probed"):
            entries.append({
                "id": s.id,
                "name": s.name,
                "source": portable_source(s),
                "identity": identity(s),
                "tools": s.tools,
                "instructions": s.server_instructions,
            })
    entries.sort(key=lambda e: e["id"])
    return {"format": FORMAT, "snapshot_version": 1, "servers": entries,
            "_failures": failures}


def check_destination(path) -> None:
    p = Path(path).expanduser()
    if p.is_symlink():
        raise InputError("refusing to write an MCP snapshot to a symbolic link: %s" % p)
    if p.exists():
        if not p.is_file():
            raise InputError("MCP snapshot destination is not a regular file: %s" % p)
        try:
            load(p)
        except InputError:
            raise InputError("refusing to overwrite a file that is not an MCP snapshot: %s" % p) from None
    if not p.parent.is_dir():
        raise InputError("MCP snapshot directory does not exist: %s" % p.parent)


def save(path, data: dict) -> int:
    check_destination(path)
    failures = data.get("_failures", [])
    if failures:
        raise InputError("MCP snapshot was not written because probing failed for: %s" % ", ".join(failures))
    content = json.dumps({k: v for k, v in data.items() if not k.startswith("_")},
                         indent=2, ensure_ascii=False) + "\n"
    p = Path(path).expanduser()
    tmp = None
    try:
        encoded = content.encode("utf-8")
        if len(encoded) > LIMIT:
            raise InputError("MCP snapshot exceeds the 32 MiB limit")
        fd, tmp = tempfile.mkstemp(prefix="." + p.name + ".", suffix=".tmp", dir=str(p.parent))
        with os.fdopen(fd, "wb") as f:
            f.write(encoded)
        os.replace(tmp, str(p))
        tmp = None
    except (OSError, UnicodeError) as e:
        raise InputError("cannot write MCP snapshot %s: %s" % (p, getattr(e, "strerror", None) or type(e).__name__)) from None
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return len(data["servers"])
