"""Command-line interface."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import List, Optional

from . import __version__
from .common import InputError, parse_amount
from .core import scan
from .instructions import AGENTS
from .report import clean, render


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise InputError(message)


def amount(value: str) -> int:
    try:
        return parse_amount(value)
    except InputError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def agents_list(value: str) -> List[str]:
    if value == "all":
        return list(AGENTS)
    result = []
    aliases = {"claude-code": "claude", "claude_code": "claude"}
    for part in value.split(","):
        p = aliases.get(part.strip().lower(), part.strip().lower())
        if p not in AGENTS:
            raise argparse.ArgumentTypeError("unknown agent %r; choose from %s" % (part, ", ".join(AGENTS)))
        result.append(p)
    return result


def build_parser() -> argparse.ArgumentParser:
    p = Parser(
        prog="agent-context-budget",
        description="Estimate the context consumed by AI coding agent instructions and MCP tools before the first prompt. Offline by default.",
    )
    p.add_argument("path", nargs="?", default=None, help="repository directory (default: current directory)")
    p.add_argument("-C", "--directory", dest="directory", help="repository directory; alternative to positional path")
    p.add_argument("--version", action="version", version="%(prog)s " + __version__)
    p.add_argument("-a", "--agent", action="append", type=agents_list, metavar="AGENT",
                   help="agent to analyze: claude, cursor, codex, copilot, gemini, windsurf; repeat or comma-separate")
    p.add_argument("-u", "--user", action="store_true", help="include user-level instructions, skills, and MCP configuration")
    p.add_argument("--home", metavar="DIR", help="read user-level files from DIR (implies --user)")
    p.add_argument("--nested", action="store_true", help="include nested instruction files as deferred context")
    p.add_argument("--parents", action="store_true", help="include instruction files from parent directories")
    p.add_argument("--allow-external", action="store_true", help="read imported files and symlinks outside the scanned roots")
    p.add_argument("--probe", action="store_true", help="launch enabled local stdio MCP servers and list their tools")
    p.add_argument("--probe-remote", action="store_true", help="connect to enabled remote HTTP/SSE MCP servers and list their tools")
    p.add_argument("--probe-server", action="append", default=[], metavar="NAME", help="limit probing to this server; repeatable")
    p.add_argument("--timeout", type=float, default=10.0, metavar="SEC", help="timeout for each server probe (default: 10)")
    p.add_argument("--tools-json", action="append", default=[], metavar="[SERVER=]FILE",
                   help="use a saved tools/list JSON file; repeatable")
    p.add_argument("--mcp-snapshot", metavar="FILE", help="reuse a saved MCP snapshot without adding servers that are no longer configured")
    p.add_argument("--save-mcp-snapshot", metavar="FILE", help="save measured MCP tools for offline reuse; with probing, refresh existing snapshot data")
    p.add_argument("--mcp-config", action="append", default=[], metavar="[AGENT=]FILE",
                   help="read an additional MCP configuration file; repeatable")
    p.add_argument("--usage-json", metavar="FILE", help="JSON mapping of MCP server names to usage counts")
    p.add_argument("-b", "--budget", type=amount, metavar="N", help="fail if any selected agent exceeds N startup tokens")
    p.add_argument("--agent-budget", action="append", default=[], metavar="AGENT=N",
                   help="override the budget for one agent; repeatable")
    p.add_argument("--warn-at", type=float, default=80.0, metavar="PERCENT",
                   help="mark a budget as warning at this percentage (default: 80)")
    p.add_argument("--include-deferred", action="store_true", help="include deferred context in budget checks")
    p.add_argument("--strict", action="store_true", help="exit with 3 if enabled MCP servers are unmeasured or warnings exist")
    p.add_argument("--estimator", choices=("calibrated", "chars4"), default="calibrated", help="token estimation method")
    p.add_argument("--context-window", type=amount, default=200000, metavar="N", help="context window size (default: 200000)")
    p.add_argument("--price-per-million", type=float, metavar="USD", help="estimate input cost using this USD price per million tokens")
    p.add_argument("--similarity", type=float, default=0.8, metavar="RATIO", help="instruction similarity threshold, 0.5 to 1 (default: 0.8)")
    p.add_argument("-f", "--format", choices=("text", "json", "markdown", "md"), default="text", help="output format (default: text)")
    p.add_argument("-o", "--output", metavar="FILE", help="write the report to FILE")
    p.add_argument("--top", type=int, default=10, metavar="N", help="maximum entries in ranked sections; 0 shows all (default: 10)")
    p.add_argument("--diff", metavar="REV", help="compare a Git revision with the current working tree")
    p.add_argument("--to", metavar="REV", help="with --diff, compare against this Git revision instead of the working tree")
    p.add_argument("--max-increase", type=amount, metavar="N",
                   help="with --diff, fail if any agent gains more than N checked tokens")
    p.add_argument("--details", action="store_true", help="include a full inventory of instructions and tools")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if args.path is not None and args.directory is not None:
            raise InputError("use either a positional path or -C/--directory, not both")
        if args.top < 0:
            raise InputError("--top must be zero or greater")
        if args.probe_server and not (args.probe or args.probe_remote):
            raise InputError("--probe-server requires --probe or --probe-remote")
        selected = None
        if args.agent:
            selected = []
            for group in args.agent:
                for a in group:
                    if a not in selected:
                        selected.append(a)
        budgets = {}
        for value in args.agent_budget:
            if "=" not in value:
                raise InputError("--agent-budget must be AGENT=N")
            name, n = value.split("=", 1)
            name = {"claude-code": "claude"}.get(name.strip(), name.strip())
            if name in budgets:
                raise InputError("duplicate budget for agent %s" % name)
            budgets[name] = parse_amount(n)

        from . import snapshots
        if args.save_mcp_snapshot:
            if args.diff is not None:
                raise InputError("--save-mcp-snapshot cannot be combined with --diff")
            snapshots.check_destination(args.save_mcp_snapshot)
        if args.diff is None and (args.to is not None or args.max_increase is not None):
            raise InputError("--to and --max-increase require --diff REV")
        from functools import partial
        from .revisions import compare
        runner = scan if args.diff is None else partial(
            compare, base=args.diff, target=args.to, max_increase=args.max_increase)
        captured = {}
        extra_options = {}
        if args.mcp_snapshot:
            extra_options["mcp_snapshot"] = args.mcp_snapshot
        if args.save_mcp_snapshot:
            extra_options["_snapshot_capture"] = captured
        report = runner(
            **extra_options,
            path=args.path or args.directory or ".",
            agents=selected, user=args.user, home=args.home,
            nested=args.nested, parents=args.parents, allow_external=args.allow_external,
            probe=args.probe, probe_remote=args.probe_remote, timeout=args.timeout,
            probe_only=args.probe_server, tools_json=args.tools_json,
            mcp_configs=args.mcp_config, budget=args.budget, agent_budgets=budgets,
            warn_at=args.warn_at, include_deferred=args.include_deferred,
            estimator=args.estimator, usage_json=args.usage_json,
            context_window=args.context_window, price_per_million=args.price_per_million,
            similarity=args.similarity,
        )
        fmt = "markdown" if args.format == "md" else args.format
        if args.diff is not None:
            from .revisions import render_comparison
            output = render_comparison(report, fmt, args.top, args.details)
        else:
            output = render(report, fmt, args.top, args.details)
        if args.output or args.save_mcp_snapshot or args.mcp_snapshot:
            # Avoid overwriting files that contributed to this analysis.
            protected = set()
            inventories = report.inventories if args.diff is not None else [report]
            for inventory in inventories:
                root = Path(inventory["root"])
                for item in inventory["items"]:
                    for label in [item.get("path", "")]:
                        if label and not label.startswith("~/"):
                            protected.add((root / label).resolve() if not Path(label).is_absolute() else Path(label).resolve())
                for s in inventory["servers"]:
                    for label in s["sources"]:
                        if not label.startswith("~/"):
                            protected.add((root / label).resolve())
            for spec in args.tools_json:
                from .mcp import split_binding
                protected.add(split_binding(spec)[1].resolve())
            if args.usage_json:
                protected.add(Path(args.usage_json).resolve())

            if args.output and Path(args.output).resolve() in protected:
                raise InputError("refusing to overwrite an input file: %s" % args.output)
            if args.output and args.mcp_snapshot and Path(args.output).resolve() == Path(args.mcp_snapshot).expanduser().resolve():
                raise InputError("refusing to overwrite an input file: %s" % args.output)
            if args.save_mcp_snapshot:
                snap = Path(args.save_mcp_snapshot).expanduser()
                if snap.resolve() in protected:
                    raise InputError("refusing to overwrite an input file: %s" % snap)
                for spec in args.mcp_config:
                    candidates = [Path(spec).expanduser()]
                    if "=" in spec:
                        candidates.append(Path(spec.split("=", 1)[1]).expanduser())
                    if any(p.resolve() == snap.resolve() for p in candidates):
                        raise InputError("refusing to overwrite an input file: %s" % snap)
                if args.output and Path(args.output).resolve() == snap.resolve():
                    raise InputError("report and MCP snapshot must be written to different files")
                count = snapshots.save(snap, captured)
                sys.stderr.write("agent-context-budget: saved %d MCP server(s) to %s\n" % (count, clean(str(snap))))
            if args.mcp_snapshot:
                protected.add(Path(args.mcp_snapshot).expanduser().resolve())
        if args.output:
            dest = Path(args.output)
            if dest.resolve() in protected:
                raise InputError("refusing to overwrite an input file: %s" % dest)
            try:
                with dest.open("w", encoding="utf-8", newline="\n") as f:
                    f.write(output)
            except OSError as e:
                raise InputError("cannot write %s: %s" % (dest, e.strerror or type(e).__name__)) from None
        else:
            try:
                sys.stdout.write(output)
            except UnicodeEncodeError:
                encoding = getattr(sys.stdout, "encoding", None) or "ascii"
                sys.stdout.write(output.encode(encoding, errors="replace").decode(encoding))
        if report["exceeded"]:
            return 1
        if args.strict and (report["warnings"] or not report["complete"]):
            return 3
        return 0
    except InputError as e:
        sys.stderr.write("agent-context-budget: error: %s\n" % clean(e))
        return 2
    except KeyboardInterrupt:
        sys.stderr.write("agent-context-budget: interrupted\n")
        return 130
    except BrokenPipeError:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
            os.close(devnull)
        except OSError:
            pass
        return 0
