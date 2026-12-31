"""Combine instruction discovery, MCP measurements, and budget checks."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Union

from . import __version__
from .analysis import duplicate_tools, find_overlaps, suggestions
from .common import InputError, compact, parse_amount, parse_json, read_text
from .instructions import AGENTS, AGENT_NAMES, DEFERRED, STARTUP, Environment, Instructions
from .mcp import Discovery, load_saved, tool_allowed
from .probe import probe_servers
from .tokens import estimate, estimate_schema


def parse_usage(path: Union[str, Path]) -> Dict[str, int]:
    data = parse_json(read_text(Path(path)))
    if not isinstance(data, dict):
        raise InputError("usage file must be a JSON object mapping server names to call counts")
    for k, v in data.items():
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise InputError("usage count for %s must be a non-negative integer" % k)
    return data


def _amount(value) -> int:
    if isinstance(value, bool):
        raise InputError("budget must be a non-negative integer")
    if isinstance(value, int):
        if value < 0:
            raise InputError("budget must be a non-negative integer")
        return value
    return parse_amount(str(value))


def scan(
    path: Union[str, Path] = ".",
    agents: Optional[Sequence[str]] = None,
    user: bool = False,
    home: Optional[Union[str, Path]] = None,
    nested: bool = False,
    parents: bool = False,
    allow_external: bool = False,
    probe: bool = False,
    probe_remote: bool = False,
    timeout: float = 10.0,
    probe_only: Optional[Sequence[str]] = None,
    tools_json: Optional[Sequence[str]] = None,
    mcp_configs: Optional[Sequence[str]] = None,
    budget=None,
    agent_budgets: Optional[Dict[str, object]] = None,
    warn_at: float = 80.0,
    include_deferred: bool = False,
    estimator: str = "calibrated",
    usage_json: Optional[Union[str, Path]] = None,
    context_window: int = 200000,
    price_per_million: Optional[float] = None,
    similarity: float = 0.8,
    _content_hashes: Optional[Dict[str, str]] = None,
    mcp_snapshot: Optional[Union[str, Path]] = None,
    _snapshot_capture: Optional[Dict[str, object]] = None,
) -> dict:
    root = Path(path).expanduser()
    if not root.is_dir():
        raise InputError("directory does not exist: %s" % root)
    root = root.resolve()

    selected: List[str] = []
    for a in agents or AGENTS:
        if a not in AGENTS:
            raise InputError("unknown agent: %s" % a)
        if a not in selected:
            selected.append(a)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise InputError("timeout must be a positive finite number")
    if not math.isfinite(warn_at) or warn_at < 0 or warn_at > 100:
        raise InputError("warning percentage must be between 0 and 100")
    if not math.isfinite(similarity) or not 0.5 <= similarity <= 1.0:
        raise InputError("similarity must be between 0.5 and 1.0")
    if isinstance(context_window, bool) or not isinstance(context_window, int) or context_window <= 0:
        raise InputError("context window must be a positive integer")
    if price_per_million is not None and (not math.isfinite(price_per_million) or price_per_million < 0):
        raise InputError("price per million tokens must be a non-negative finite number")
    if estimator not in ("calibrated", "chars4"):
        raise InputError("unknown token estimator: %s" % estimator)

    home_path = Path(home).expanduser() if home is not None else Path.home()
    if home is not None:
        user = True
        if not home_path.is_dir():
            raise InputError("home directory does not exist: %s" % home_path)
    env = Environment(root, home_path, user=user, allow_external=allow_external)
    env.parents = parents

    limits: Dict[str, Optional[int]] = {a: None for a in selected}
    if budget is not None:
        b = _amount(budget)
        for a in selected:
            limits[a] = b
    for a, value in (agent_budgets or {}).items():
        if a not in AGENTS:
            raise InputError("unknown agent in agent budget: %s" % a)
        if a not in selected:
            raise InputError("agent budget specified for an agent that is not selected: %s" % a)
        limits[a] = _amount(value)

    instruction_items = Instructions(env, selected, nested=nested, parents=parents).collect()

    extras = []
    for spec in mcp_configs or []:
        p = Path(spec).expanduser()
        targets = list(selected)
        if not p.is_file() and "=" in spec:
            prefix, rest = spec.split("=", 1)
            if prefix in AGENTS:
                p = Path(rest).expanduser()
                targets = [prefix] if prefix in selected else []
        if not p.is_file():
            raise InputError("additional MCP configuration does not exist: %s" % p)
        p = p.absolute()
        env.explicit_files.add(p.resolve())
        extras.append((p, targets))

    servers = Discovery(env, selected).collect(extras)
    load_saved(servers, list(tools_json or []), env, selected)
    if mcp_snapshot is not None:
        from .snapshots import apply as apply_snapshot, load as load_snapshot

        def refresh(s):
            if _snapshot_capture is None:
                return False
            if probe_only and s.name not in probe_only and s.id not in probe_only:
                return False
            return (probe and s.transport == "stdio") or (probe_remote and s.transport in ("http", "sse"))

        apply_snapshot(servers, load_snapshot(mcp_snapshot), env, refresh)

    if probe_only:
        known = {s.name for s in servers} | {s.id for s in servers}
        for name in probe_only:
            if name not in known:
                raise InputError("unknown server selected for probing: %s" % name)
    usage = parse_usage(usage_json) if usage_json is not None else None

    if probe or probe_remote:
        probe_servers(servers, env, root, env.home, local=probe, remote=probe_remote,
                      timeout=timeout, only=list(probe_only or []))

    if _snapshot_capture is not None:
        from .snapshots import capture
        _snapshot_capture.update(capture(servers))

    items: List[dict] = []
    for it in instruction_items:
        loads = {a: it.loads[a] for a in selected if a in it.loads}
        if not loads:
            continue
        kind = "markdown"
        suffix = Path(it.path).suffix.lower()
        if suffix in (".json",):
            kind = "json"
        elif suffix in (".py", ".js", ".ts", ".tsx", ".jsx", ".sh", ".toml", ".yaml", ".yml", ".go", ".rs"):
            kind = "code"
        elif it.category == "skill-metadata":
            kind = "json"
        items.append({
            "id": it.id, "category": it.category, "path": it.path,
            "tokens": estimate(it.text, kind, estimator),
            "chars": len(it.text), "loads": loads, "note": it.note,
            "imported_by": it.imported_by, "_text": it.text,
        })

    public_servers = []
    tool_entries = []
    for s in servers:
        pub = s.public()
        agents_for = [a for a in selected if a in s.agents]
        pub["agents"] = agents_for
        total = 0
        output_tokens = 0
        filtered = 0
        enabled = s.state == "enabled"
        for n, tool in enumerate(s.tools):
            tokens = estimate_schema(tool, estimator)
            allowed = tool_allowed(s, tool["name"])
            if not allowed:
                filtered += 1
            out_schema = tool.get("outputSchema")
            out_count = estimate_schema(out_schema, estimator) if isinstance(out_schema, dict) and out_schema else 0
            description = tool.get("description", "")
            desc_tokens = estimate(description, "markdown", estimator) if isinstance(description, str) else 0
            ident = "%s/%s" % (s.id, tool["name"])
            tid = "mcp:" + ident
            if any(i["id"] == tid for i in items if i["category"] == "tool"):
                tid += "#%d" % (n + 1)
            loads = {a: STARTUP for a in agents_for} if enabled and allowed else {}
            items.append({
                "id": tid, "category": "tool", "path": s.sources[0] if s.sources else "",
                "server": s.id, "name": tool["name"], "tokens": tokens,
                "chars": len(compact(tool)), "loads": loads,
                "note": "excluded by tool filter" if not allowed else ("" if enabled else s.state),
                "imported_by": [], "output_schema_tokens": out_count,
                "description_tokens": desc_tokens,
                "input_properties": len(tool.get("inputSchema", {}).get("properties", {}))
                    if isinstance(tool.get("inputSchema"), dict) and isinstance(tool.get("inputSchema", {}).get("properties"), dict) else 0,
                "_text": "",
            })
            if _content_hashes is not None:
                _content_hashes[tid] = hashlib.sha256(
                    json.dumps(tool, sort_keys=True, ensure_ascii=True).encode("ascii")).hexdigest()
            if allowed:
                total += tokens
                output_tokens += out_count
                if enabled:
                    tool_entries.append({"server": s.id, "name": tool["name"], "tokens": tokens, "agents": agents_for})
        if s.server_instructions:
            n = estimate(s.server_instructions, "markdown", estimator)
            items.append({
                "id": "mcp:%s#instructions" % s.id, "category": "mcp-instructions",
                "path": s.sources[0] if s.sources else "", "server": s.id,
                "tokens": n, "chars": len(s.server_instructions),
                "loads": {a: STARTUP for a in agents_for} if enabled else {},
                "note": "instructions returned by MCP initialize", "imported_by": [],
                "_text": "",
            })
            if _content_hashes is not None:
                _content_hashes["mcp:%s#instructions" % s.id] = hashlib.sha256(
                    s.server_instructions.encode("utf-8", "surrogatepass")).hexdigest()
            total += n
        pub["tokens"] = total if s.status in ("saved", "probed") else None
        pub["filtered_tools"] = filtered
        pub["output_schema_tokens"] = output_tokens
        public_servers.append(pub)

    # Recommend keeping Codex instructions within its configured limit.
    if "codex" in selected:
        codex_limit = 32 * 1024
        configs = ([env.home / ".codex/config.toml"] if user else []) + [root / ".codex/config.toml"]
        for p in configs:
            data = env.config(p)
            if data and isinstance(data.get("project_doc_max_bytes"), int):
                codex_limit = data["project_doc_max_bytes"]
        size = sum(
            len(i["_text"].encode("utf-8")) for i in items
            if i["category"] == "instruction" and i["loads"].get("codex") == "startup"
            and not i["path"].startswith("~/")
        )
        if size > codex_limit:
            env.warn("Codex project instructions are %d bytes, above the configured or default limit of %d bytes; Codex may truncate them" % (size, codex_limit))

    breakdown = {}
    exceeded = False
    for a in selected:
        startup = [i for i in items if i["loads"].get(a) == STARTUP]
        deferred = [i for i in items if i["loads"].get(a) == DEFERRED]
        categories = {
            "instructions": sum(i["tokens"] for i in startup if i["category"] in ("instruction", "import", "rule")),
            "skills": sum(i["tokens"] for i in startup if i["category"] in ("skill-metadata", "skill-body", "rule-metadata")),
            "mcp": sum(i["tokens"] for i in startup if i["category"] in ("tool", "mcp-instructions")),
        }
        total_start = sum(categories.values())
        total_deferred = sum(i["tokens"] for i in deferred)
        checked = total_start + (total_deferred if include_deferred else 0)
        limit = limits[a]
        unknown = [
            s["id"] for s in public_servers
            if s["state"] == "enabled" and a in s["agents"] and s["status"] not in ("saved", "probed")
        ]
        status = "none"
        percent = None
        if limit is not None:
            percent = round(100.0 * checked / limit, 1) if limit else None
            if checked > limit:
                status = "exceeded"
                exceeded = True
            elif limit > 0 and checked >= limit * warn_at / 100.0 and checked > 0:
                status = "warning"
            else:
                status = "ok"
        entry = {
            "name": AGENT_NAMES[a],
            "startup_tokens": total_start,
            **{k + "_tokens": v for k, v in categories.items()},
            "deferred_tokens": total_deferred,
            "checked_tokens": checked,
            "budget": limit,
            "budget_percent": percent,
            "budget_status": status,
            "context_window_percent": round(100.0 * total_start / context_window, 2),
            "complete": not unknown,
            "unmeasured_servers": unknown,
        }
        if price_per_million is not None:
            entry["estimated_input_cost_usd"] = round(total_start * price_per_million / 1000000.0, 6)
        breakdown[a] = entry

    duplicates = duplicate_tools(tool_entries)
    overlaps, truncated = find_overlaps(items, selected, estimator, similarity)
    if truncated:
        env.warn("instruction overlap analysis reached its comparison limit; some similar passages may be missing")
    advice = suggestions(items, public_servers, duplicates, overlaps, selected, estimator, usage)

    def active_rank(i):
        states = set(i["loads"].values())
        return 0 if STARTUP in states else 1

    ranking = [
        {
            "rank": n + 1, "id": i["id"], "category": i["category"], "tokens": i["tokens"],
            "startup_for": [a for a in selected if i["loads"].get(a) == STARTUP],
            "deferred_for": [a for a in selected if i["loads"].get(a) == DEFERRED],
        }
        for n, i in enumerate(sorted(
            [i for i in items if i["loads"] and i["tokens"] > 0],
            key=lambda i: (active_rank(i), -i["tokens"], i["id"])
        ))
    ]

    for i in items:
        text = i.pop("_text", None)
        if _content_hashes is not None and i["id"] not in _content_hashes:
            _content_hashes[i["id"]] = hashlib.sha256(
                (text or "").encode("utf-8", "surrogatepass")).hexdigest()

    return {
        "tool": "agent-context-budget",
        "version": __version__,
        "root": str(root),
        "user_included": user,
        "estimator": estimator,
        "include_deferred": include_deferred,
        "context_window": context_window,
        "exceeded": exceeded,
        "complete": all(v["complete"] for v in breakdown.values()),
        "agents": breakdown,
        "items": items,
        "servers": public_servers,
        "ranking": ranking,
        "duplicate_tools": duplicates,
        "instruction_overlaps": overlaps,
        "suggestions": advice,
        "warnings": list(env.warnings),
    }
