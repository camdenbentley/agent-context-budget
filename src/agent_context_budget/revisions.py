"""Compare context estimates between Git revisions without changing the working tree."""
from __future__ import annotations

import os
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import List, Optional

from . import __version__
from .common import InputError, within
from .report import Writer, number

MAX_FILES = 100000
MAX_TOTAL = 1024 * 1024 * 1024
MAX_FILE = 32 * 1024 * 1024


class Comparison(dict):
    """Comparison report retaining source inventories for output checks."""
    inventories: List[dict]


def _env():
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(root: Path, *args: str) -> bytes:
    try:
        p = subprocess.run(["git", "-C", str(root)] + list(args), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, env=_env(), timeout=120)
    except FileNotFoundError:
        raise InputError("Git is required for --diff but was not found") from None
    except (OSError, subprocess.TimeoutExpired) as e:
        raise InputError("cannot run Git: %s" % e) from None
    if p.returncode != 0:
        message = p.stderr.decode("utf-8", "replace").strip()
        raise InputError("Git command failed: %s" % (message or "unknown error"))
    return p.stdout


def _resolve(root: Path, revision: str) -> str:
    if not revision or revision.startswith("-") or "\x00" in revision or "\n" in revision:
        raise InputError("invalid Git revision: %r" % revision)
    try:
        value = _git(root, "rev-parse", "--verify", "--quiet", revision + "^{commit}")
    except InputError as e:
        if "Git is required" in str(e):
            raise
        raise InputError("unknown Git revision or non-commit revision: %s" % revision) from None
    return value.decode("ascii").strip()


def _safe_parts(name: str) -> List[str]:
    parts = name.split("/")
    if not name or name.startswith("/") or any(p in ("", ".", "..") or p.lower() == ".git" for p in parts):
        raise InputError("unsafe path in Git tree: %s" % name)
    if os.name == "nt" and any("\\" in p or ":" in p for p in parts):
        raise InputError("unsupported path in Git tree: %s" % name)
    return parts


def _extract(top: Path, prefix: str, commit: str, dest: Path, warnings: List[str], label: str) -> Path:
    listing = _git(top, "ls-tree", "-r", "-l", "-z", "--full-tree", commit, "--", *([":(literal)" + prefix.rstrip("/")] if prefix else []))
    entries = []
    total = 0
    for record in listing.split(b"\x00"):
        if not record:
            continue
        meta, raw_name = record.split(b"\t", 1)
        mode, kind, oid, size = meta.decode("ascii").split()
        name = os.fsdecode(raw_name)
        _safe_parts(name)
        if prefix and not name.startswith(prefix):
            continue
        if kind != "blob":
            warnings.append("%s: submodule %s was not loaded" % (label, name))
            continue
        n = int(size)
        total += n if n <= MAX_FILE else 0
        entries.append((mode, oid, name, n))
        if len(entries) > MAX_FILES or total > MAX_TOTAL:
            raise InputError("Git revision exceeds the comparison limit (100,000 files or 1 GiB)")

    links = []
    try:
        proc = subprocess.Popen(["git", "-C", str(top), "cat-file", "--batch"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=_env())
    except OSError as e:
        raise InputError("cannot run Git: %s" % e) from None

    def feed():
        try:
            for mode, oid, name, n in entries:
                if n <= MAX_FILE:
                    proc.stdin.write((oid + "\n").encode("ascii"))
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    writer = threading.Thread(target=feed, daemon=True)
    writer.start()
    try:
        for mode, oid, name, n in entries:
            path = dest.joinpath(*name.split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            if n > MAX_FILE:
                if mode == "120000":
                    raise InputError("symbolic link target is too large: %s" % name)
                # Preserve the fact that the file exceeds the analyzer's read limit.
                with path.open("wb") as f:
                    f.truncate(MAX_FILE + 1)
                continue
            header = proc.stdout.readline().decode("ascii", "replace").strip().split()
            if len(header) != 3 or header[1] != "blob":
                raise InputError("%s: cannot read Git object for %s" % (label, name))
            length = int(header[2])
            data = proc.stdout.read(length)
            end = proc.stdout.read(1)
            if len(data) != length or end != b"\n":
                raise InputError("%s: incomplete Git object for %s" % (label, name))
            if mode == "120000":
                links.append((path, os.fsdecode(data), name))
            else:
                with path.open("xb") as f:
                    f.write(data)
        writer.join(timeout=5)
        if proc.wait(timeout=30) != 0:
            raise InputError("%s: Git could not read all files" % label)
    except OSError as e:
        raise InputError("%s: cannot extract Git revision: %s" % (label, e)) from None
    except subprocess.TimeoutExpired:
        raise InputError("%s: Git timed out while reading files" % label) from None
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        writer.join(timeout=5)
        proc.stdout.close()

    # Create links last so no extracted file is written through a link.
    for path, target, name in links:
        try:
            os.symlink(target, str(path))
        except (OSError, NotImplementedError) as e:
            warnings.append("%s: cannot recreate symbolic link %s: %s" % (label, name, e))

    root = dest.joinpath(*prefix.rstrip("/").split("/")) if prefix else dest
    # A subdirectory may have been a file or symlink in an earlier revision.
    for parent in [root] + list(root.parents):
        if parent == dest:
            break
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            raise InputError("%s: %s is not a directory in this revision" % (label, prefix.rstrip("/")))
    if not root.exists():
        root.mkdir(parents=True, exist_ok=True)
        warnings.append("%s: directory %s does not exist in this revision; treated as empty" %
                        (label, prefix.rstrip("/")))
    return root


def _replace_temp(value, temporary: str, replacement: str):
    if isinstance(value, str):
        return value.replace(temporary, replacement)
    if isinstance(value, list):
        return [_replace_temp(v, temporary, replacement) for v in value]
    if isinstance(value, dict):
        return {_replace_temp(k, temporary, replacement): _replace_temp(v, temporary, replacement)
                for k, v in value.items()}
    return value


def _contribution(item: Optional[dict], agent: str, mode: str) -> int:
    if item is not None and item["loads"].get(agent) == mode:
        return int(item["tokens"])
    return 0


def compare(path=".", base: str = "HEAD", target: Optional[str] = None,
            max_increase: Optional[int] = None, **options) -> Comparison:
    from .core import scan

    if options.get("probe") or options.get("probe_remote") or options.get("probe_only"):
        raise InputError("--diff is offline; use --tools-json instead of probing MCP servers")
    if options.get("parents") or options.get("allow_external"):
        raise InputError("--diff cannot be combined with --parents or --allow-external")
    if max_increase is not None and (isinstance(max_increase, bool) or not isinstance(max_increase, int) or max_increase < 0):
        raise InputError("maximum increase must be a non-negative integer")

    root = Path(path).expanduser()
    if not root.is_dir():
        raise InputError("directory does not exist: %s" % root)
    root = root.resolve()
    top = Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel")).rstrip("\r\n")).resolve()
    if not within(root, top):
        raise InputError("directory is outside its Git working tree")
    rel = root.relative_to(top).as_posix()
    prefix = "" if rel == "." else rel + "/"

    base_commit = _resolve(root, base)
    target_commit = _resolve(root, target) if target is not None else None
    warnings: List[str] = []
    snapshots = []

    with tempfile.TemporaryDirectory(prefix="agent-context-budget-") as tmp:
        for index, (revision, commit) in enumerate(((base, base_commit), (target, target_commit))):
            hashes = {}
            temporary = None
            if commit is not None:
                dest = Path(tmp).resolve() / str(index)
                dest.mkdir()
                scan_root = _extract(top, prefix, commit, dest, warnings, str(revision))
                temporary = str(scan_root)
            else:
                scan_root = root
            result = scan(scan_root, _content_hashes=hashes, **options)
            if temporary is not None:
                replacement = "%s@%s" % (str(root), str(revision))
                result = _replace_temp(result, temporary, replacement)
                # Paths in the rest of the exported repository, if any.
                result = _replace_temp(result, str(Path(tmp).resolve() / str(index)), str(top))
            for w in result["warnings"]:
                warnings.append("%s: %s" % (revision if revision is not None else "working tree", w))
            snapshots.append((result, hashes))

    (old, old_hashes), (new, new_hashes) = snapshots
    agents = {}
    exceeded = new["exceeded"]
    for a, after in new["agents"].items():
        before = old["agents"][a]
        delta = after["checked_tokens"] - before["checked_tokens"]
        growth_exceeded = max_increase is not None and delta > max_increase
        if growth_exceeded:
            exceeded = True
        agents[a] = {
            "name": after["name"],
            "before_startup": before["startup_tokens"],
            "after_startup": after["startup_tokens"],
            "delta_startup": after["startup_tokens"] - before["startup_tokens"],
            "before_deferred": before["deferred_tokens"],
            "after_deferred": after["deferred_tokens"],
            "delta_deferred": after["deferred_tokens"] - before["deferred_tokens"],
            "before_checked": before["checked_tokens"],
            "after_checked": after["checked_tokens"],
            "delta_checked": delta,
            "percent_change": round(100.0 * delta / before["checked_tokens"], 1) if before["checked_tokens"] else None,
            "before_complete": before["complete"],
            "after_complete": after["complete"],
            "budget": after["budget"],
            "budget_status": after["budget_status"],
            "increase_exceeded": growth_exceeded,
        }
        if "estimated_input_cost_usd" in after:
            agents[a]["delta_estimated_input_cost_usd"] = round(
                after["estimated_input_cost_usd"] - before["estimated_input_cost_usd"], 6)

    old_items = {i["id"]: i for i in old["items"]}
    new_items = {i["id"]: i for i in new["items"]}
    changes = []
    for ident in sorted(set(old_items) | set(new_items)):
        a_item, b_item = old_items.get(ident), new_items.get(ident)
        if a_item is None:
            status = "added"
        elif b_item is None:
            status = "removed"
        elif (a_item["tokens"] != b_item["tokens"] or a_item["loads"] != b_item["loads"]
              or a_item["category"] != b_item["category"]
              or old_hashes.get(ident) != new_hashes.get(ident)):
            status = "changed"
        else:
            continue
        item = b_item if b_item is not None else a_item
        per_agent = {}
        for a in agents:
            ds = _contribution(b_item, a, "startup") - _contribution(a_item, a, "startup")
            dd = _contribution(b_item, a, "deferred") - _contribution(a_item, a, "deferred")
            if ds or dd:
                per_agent[a] = {"startup": ds, "deferred": dd}
        changes.append({
            "id": ident,
            "status": status,
            "category": item["category"],
            "path": item["path"],
            "before_tokens": a_item["tokens"] if a_item else 0,
            "after_tokens": b_item["tokens"] if b_item else 0,
            "before_loads": a_item["loads"] if a_item else {},
            "after_loads": b_item["loads"] if b_item else {},
            "agents": per_agent,
        })

    include_deferred = new["include_deferred"]

    def magnitude(change):
        values = [abs(v["startup"] + (v["deferred"] if include_deferred else 0)) for v in change["agents"].values()]
        return max(values or [0])

    changes.sort(key=lambda c: (-magnitude(c), -abs(c["after_tokens"] - c["before_tokens"]), c["id"]))

    old_servers = {s["id"]: s for s in old["servers"]}
    new_servers = {s["id"]: s for s in new["servers"]}
    server_changes = []
    for ident in sorted(set(old_servers) | set(new_servers)):
        def state(s):
            if s is None:
                return None
            return {"state": s["state"], "status": s["status"], "tokens": s["tokens"],
                    "tool_count": s["tool_count"], "agents": s["agents"]}
        before_s, after_s = state(old_servers.get(ident)), state(new_servers.get(ident))
        if before_s != after_s:
            server_changes.append({"id": ident, "before": before_s, "after": after_s})

    result = Comparison({
        "tool": "agent-context-budget",
        "version": __version__,
        "mode": "diff",
        "root": str(root),
        "base": {"revision": base, "commit": base_commit},
        "target": {"revision": target if target is not None else "working tree", "commit": target_commit},
        "estimator": new["estimator"],
        "user_included": new["user_included"],
        "include_deferred": include_deferred,
        "max_increase": max_increase,
        "exceeded": exceeded,
        "complete": old["complete"] and new["complete"],
        "agents": agents,
        "changes": changes,
        "server_changes": server_changes,
        "warnings": list(dict.fromkeys(warnings)),
    })
    current_items = new["items"] if target is None else []
    current_servers = new["servers"] if target is None else []
    old_user = {
        "root": str(root),
        "items": [i for r in (old, new) for i in r["items"] if i.get("path")],
        "servers": [s for r in (old, new) for s in r["servers"]],
    }
    result.inventories = [
        {"root": str(root), "items": current_items, "servers": current_servers},
        old_user,
    ]
    # Historical inventories use the same relative paths; protecting those paths
    # in the current working tree is conservative.
    return result


def signed(n: int) -> str:
    return "{:+,}".format(n) if n else "0"


def render_comparison(report: dict, format: str = "text", top: int = 10, details: bool = False) -> str:
    import json
    if format == "json":
        return json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if format not in ("text", "markdown"):
        raise InputError("unknown output format: %s" % format)
    w = Writer(format == "markdown")
    w.heading("agent-context-budget — revision comparison", first=True)
    w.para("Root: %s" % report["root"])

    def label(side):
        d = report[side]
        return d["revision"] + (" (%s)" % d["commit"][:10] if d["commit"] else "")

    w.para("%s -> %s" % (label("base"), label("target")))
    w.para("Estimated tokens. Budget checks %s deferred context." %
           ("include" if report["include_deferred"] else "exclude"))
    if not w.markdown:
        w.lines.append("")

    rows = []
    for a in report["agents"].values():
        pct = "-" if a["percent_change"] is None else "%+.1f%%" % a["percent_change"]
        budget = "-" if a["budget"] is None else "%s %s" % (number(a["budget"]), a["budget_status"].upper())
        row = [
            a["name"],
            number(a["before_startup"]) + ("" if a["before_complete"] else "+"),
            number(a["after_startup"]) + ("" if a["after_complete"] else "+"),
            signed(a["delta_startup"]), signed(a["delta_deferred"]), pct, budget,
        ]
        rows.append(row)
    w.heading("Per-agent changes")
    w.table(["Agent", "Before", "After", "Startup change", "Deferred change", "Checked %", "Budget"],
            rows, numeric=(1, 2, 3, 4, 5))
    if not report["complete"]:
        w.para("+ Some enabled MCP servers have not been measured; those startup counts are lower bounds.")
    if report["max_increase"] is not None:
        failed = [a["name"] for a in report["agents"].values() if a["increase_exceeded"]]
        w.para("Maximum allowed increase: %s tokens. %s" % (
            number(report["max_increase"]),
            ("Exceeded by: " + ", ".join(failed) + ".") if failed else "No agent exceeded this limit."))
    costs = [(a["name"], a["delta_estimated_input_cost_usd"]) for a in report["agents"].values()
             if "delta_estimated_input_cost_usd" in a]
    if costs:
        w.para("Estimated input cost change: " + "; ".join("%s %+.6f USD" % c for c in costs))

    w.heading("Changed context")
    changes = report["changes"]
    shown = changes if top == 0 or details else changes[:top]
    if shown:
        rows = []
        for ch in shown:
            effects = []
            for a, d in ch["agents"].items():
                parts = []
                if d["startup"]:
                    parts.append(signed(d["startup"]))
                if d["deferred"]:
                    parts.append(signed(d["deferred"]) + " deferred")
                effects.append("%s %s" % (a, ", ".join(parts)))
            rows.append([ch["status"], ch["id"], number(ch["before_tokens"]), number(ch["after_tokens"]),
                         "; ".join(effects) or "-"])
        w.table(["Change", "Item", "Before", "After", "Effect by agent"], rows, numeric=(2, 3))
        if len(shown) < len(changes):
            w.para("... %d more changes (use --top 0 to show all)." % (len(changes) - len(shown)))
    else:
        w.para("No context changes.")

    if report["server_changes"]:
        w.heading("Changed MCP servers")
        for change in report["server_changes"]:
            def describe(s):
                if s is None:
                    return "absent"
                return "%s, %s" % (s["state"], s["status"])
            w.bullet("%s: %s -> %s" % (change["id"], describe(change["before"]), describe(change["after"])))
        w.end()
    if report["warnings"]:
        w.heading("Warnings")
        for warning in report["warnings"]:
            w.bullet(warning)
        w.end()
    return "\n".join(w.lines).rstrip() + "\n"
