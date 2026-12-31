"""Discover instruction files and model which coding agents load them."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from .common import (
    InputError, as_strings, compact, exists, nonempty_list, parse_json,
    read_text, split_frontmatter, truthy, within,
)
from . import toml

AGENTS = ("claude", "cursor", "codex", "copilot", "gemini", "windsurf")
AGENT_NAMES = {
    "claude": "Claude Code",
    "cursor": "Cursor",
    "codex": "Codex",
    "copilot": "GitHub Copilot",
    "gemini": "Gemini CLI",
    "windsurf": "Windsurf",
}
STARTUP = "startup"
DEFERRED = "deferred"
SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__",
    "dist", "build", "target", ".tox", ".mypy_cache", ".pytest_cache",
}
MAX_FILES = 2000


@dataclass
class Item:
    id: str
    category: str
    text: str
    path: str = ""
    loads: Dict[str, str] = field(default_factory=dict)
    note: str = ""
    imported_by: List[str] = field(default_factory=list)
    tokens: int = 0


class Environment:
    def __init__(self, root: Path, home: Path, user: bool = False, allow_external: bool = False):
        self.root = root.resolve()
        self.home = home.resolve()
        self.user = user
        self.allow_external = allow_external
        self.warnings: List[str] = []
        self._cache: Dict[Path, Optional[str]] = {}
        self.parents = False
        self.explicit_files: Set[Path] = set()

    def warn(self, message: str):
        if message not in self.warnings:
            self.warnings.append(message)

    def display(self, path: Path) -> str:
        p = Path(os.path.abspath(str(path)))
        # Resolve parent directories but preserve a useful symlink name.
        try:
            normalized = p.parent.resolve() / p.name
        except OSError:
            normalized = p
        for candidate in (p, normalized):
            if within(candidate, self.root):
                rel = candidate.relative_to(self.root).as_posix()
                return rel or "."
        if self.user:
            for candidate in (p, normalized):
                if within(candidate, self.home):
                    return "~/" + candidate.relative_to(self.home).as_posix()
        return str(normalized)

    def allowed(self, path: Path) -> bool:
        if self.allow_external:
            return True
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):
            return False
        if within(resolved, self.root) or (self.user and within(resolved, self.home)):
            return True
        if resolved in self.explicit_files:
            return True
        if self.parents:
            for ancestor in self.root.parents:
                if resolved in (
                    ancestor / "AGENTS.md", ancestor / "AGENTS.override.md",
                    ancestor / "CLAUDE.md", ancestor / "CLAUDE.local.md",
                    ancestor / "GEMINI.md", ancestor / ".cursorrules",
                    ancestor / ".windsurfrules",
                ):
                    return True
                if within(resolved, ancestor / ".claude") or within(resolved, ancestor / ".cursor"):
                    return True
        return False

    def present(self, path: Path) -> bool:
        return exists(path)

    def read(self, path: Path, config: bool = False) -> Optional[str]:
        label = self.display(path)
        if not exists(path):
            return None
        if not self.allowed(path):
            self.warn("%s: outside the scanned roots; skipped (use --allow-external to include it)" % label)
            return None
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):
            self.warn("%s: unresolvable path; skipped" % label)
            return None
        if not config and resolved in self._cache:
            return self._cache[resolved]
        try:
            local_warnings: List[str] = []
            text = read_text(resolved, 32 * 1024 * 1024 if config else 2 * 1024 * 1024, local_warnings)
            for _ in local_warnings:
                self.warn("invalid UTF-8 replaced in %s" % label)
        except InputError as e:
            message = str(e).replace(str(resolved), label).replace(str(path), label)
            self.warn(message)
            text = None
        if not config:
            self._cache[resolved] = text
        return text

    def config(self, path: Path) -> Optional[dict]:
        text = self.read(path, config=True)
        if text is None:
            return None
        try:
            data = toml.loads(text) if path.suffix == ".toml" else parse_json(text, allow_jsonc=True)
            if not isinstance(data, dict):
                raise InputError("expected an object at the top level")
            return data
        except InputError as e:
            self.warn("%s: %s" % (self.display(path), e))
            return None


_INLINE = re.compile(r"(`+)(.+?)\1")
_IMPORT = re.compile(r"(?:^|(?<=[\s(\[]))@((?:\\ |[^\s])+)")


def find_imports(text: str) -> List[str]:
    """Extract @path imports, ignoring Markdown code and HTML comments."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    found = []
    fence = ""
    for line in text.splitlines():
        m = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if m:
            marker = m.group(1)
            if not fence:
                fence = marker
                continue
            if marker[0] == fence[0] and len(marker) >= len(fence) and not m.group(2).strip():
                fence = ""
                continue
        if fence:
            continue
        if line.startswith("    ") or line.startswith("\t"):
            # Indented code blocks are not imports.
            continue
        line = _INLINE.sub("", line)
        for match in _IMPORT.finditer(line):
            value = match.group(1)
            if value.startswith(("\"", "'", "<")):
                continue
            value = value.rstrip(".,;:!?)']}")
            if value:
                found.append(value.replace("\\ ", " "))
    return found


def walk_files(env: Environment, base: Path, suffix: str) -> List[Path]:
    if not base.is_dir():
        return []
    result = []
    for current, dirs, files in os.walk(str(base), followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            if name.endswith(suffix):
                result.append(Path(current) / name)
    return result


class Instructions:
    def __init__(self, env: Environment, agents: List[str], nested: bool = False, parents: bool = False):
        self.env = env
        self.agents = agents
        self.nested = nested
        self.parents = parents
        self.items: Dict[str, Item] = {}

    def add(self, item_id: str, category: str, text: str, agent: str, mode: str,
            path: str = "", note: str = "") -> Item:
        if item_id not in self.items:
            if len(self.items) >= MAX_FILES:
                self.env.warn("instruction discovery limit reached (%d items)" % MAX_FILES)
                return Item(item_id, category, text)
            self.items[item_id] = Item(item_id, category, text, path or item_id, note=note)
        item = self.items[item_id]
        if item.loads.get(agent) != STARTUP:
            item.loads[agent] = mode
        if category != "import" and item.category == "import":
            item.category = category
        return item

    def file(self, path: Path, agent: str, mode: str = STARTUP, category: str = "instruction",
             imports: bool = False, note: str = "", seen: Optional[Set[Tuple[Path, str]]] = None,
             stack: Optional[List[Path]] = None, depth: int = 0) -> Optional[str]:
        text = self.env.read(path)
        if text is None:
            return None
        resolved = path.resolve()
        label = self.env.display(path)
        # Canonicalize internal symlinks, but keep symlinks whose target has another name
        # under one identity when they load the same content for the same agent.
        for existing in self.items.values():
            if existing.category in ("instruction", "import", "rule") and existing.path:
                try:
                    if getattr(existing, "_resolved", None) == resolved:
                        label = existing.id
                        break
                except AttributeError:
                    pass
        item = self.add(label, category, text, agent, mode, label, note)
        setattr(item, "_resolved", resolved)
        if imports:
            if seen is None:
                seen = set()
            if stack is None:
                stack = []
            key = (resolved, mode)
            if key in seen:
                return text
            seen.add(key)
            stack = stack + [resolved]
            for ref in find_imports(text):
                target = self.resolve_import(path, ref)
                target_label = self.env.display(target)
                if depth >= 4:
                    if exists(target):
                        self.env.warn("%s: import depth limit (4) reached; skipped %s" % (label, target_label))
                    continue
                if not exists(target):
                    if "/" in ref or re.search(r"\.[A-Za-z0-9]{1,8}$", ref):
                        self.env.warn("%s: imported file not found: %s" % (label, ref))
                    continue
                try:
                    target_resolved = target.resolve()
                except (OSError, RuntimeError):
                    self.env.warn("%s: cannot resolve import %s" % (label, ref))
                    continue
                if target_resolved in stack:
                    self.env.warn("%s: import cycle; skipped %s" % (label, target_label))
                    continue
                child = self.file(target, agent, mode, "import", True, "imported file", seen, stack, depth + 1)
                if child is not None:
                    for it in self.items.values():
                        if getattr(it, "_resolved", None) == target_resolved:
                            parent = self.env.display(path)
                            if parent not in it.imported_by:
                                it.imported_by.append(parent)
                            break
        return text

    def resolve_import(self, source: Path, ref: str) -> Path:
        if ref == "~" or ref.startswith("~/"):
            return Path(os.path.abspath(str(self.env.home / ref[2:])))
        p = Path(ref)
        if not p.is_absolute():
            p = source.parent / p
        return Path(os.path.abspath(str(p)))

    def rule(self, path: Path, agent: str, kind: str, nested: bool = False):
        text = self.env.read(path)
        if text is None:
            return
        _, meta, body = split_frontmatter(text)
        label = self.env.display(path)
        mode = STARTUP
        note = "always loaded"
        description = ""

        if kind == "cursor":
            if truthy(meta.get("alwaysApply")):
                pass
            elif nonempty_list(meta.get("globs")):
                mode, note = DEFERRED, "loaded for matching globs"
            elif nonempty_list(meta.get("description")):
                mode, note = DEFERRED, "agent-selected rule; description at startup"
                description = str(meta["description"])
            else:
                mode, note = DEFERRED, "manual rule"
        elif kind == "claude":
            if nonempty_list(meta.get("paths")):
                mode, note = DEFERRED, "loaded for matching paths"
        elif kind == "copilot":
            apply = meta.get("applyTo")
            if apply and apply not in ("**", "**/*", "*"):
                mode, note = DEFERRED, "loaded for matching applyTo paths"
            elif not apply and meta.get("description"):
                mode, note = DEFERRED, "agent-selected instruction; description at startup"
                description = str(meta["description"])
        elif kind == "windsurf":
            trigger = meta.get("trigger", "always_on")
            if trigger != "always_on":
                mode, note = DEFERRED, "trigger: %s" % trigger
                if trigger == "model_decision" and meta.get("description"):
                    description = str(meta["description"])
        if nested:
            mode, note = DEFERRED, "nested directory rule"
        if kind == "claude":
            self.file(path, agent, mode, "rule", imports=True, note=note)
        else:
            self.add(label, "rule", text, agent, mode, note=note)
        if description and not nested:
            self.add(label + "#description", "rule-metadata", description, agent, STARTUP, label,
                     "description used to select a rule")

    def skill(self, directory: Path, agent: str):
        if not directory.is_dir():
            return
        paths = []
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            self.env.warn("cannot list %s" % self.env.display(directory))
            return
        for entry in entries:
            p = entry / "SKILL.md"
            if exists(p):
                paths.append(p)
        for path in paths:
            text = self.env.read(path)
            if text is None:
                continue
            label = self.env.display(path)
            raw_meta, meta, body = split_frontmatter(text)
            name = meta.get("name") or path.parent.name
            description = meta.get("description") or ""
            if not raw_meta or not meta.get("name") or not description:
                self.env.warn("%s: skill should have name and description in YAML frontmatter" % label)
            data = {"name": str(name), "description": str(description)}
            if meta.get("when_to_use") and agent == "claude":
                data["when_to_use"] = str(meta["when_to_use"])
            metadata = compact(data)
            manual = truthy(meta.get("disable-model-invocation"))
            # Claude Code permits separate metadata fields; keep distinct metadata variants
            # only if their content differs, while sharing the body.
            meta_id = label + "#metadata"
            self.add(meta_id, "skill-metadata", metadata, agent, DEFERRED if manual else STARTUP,
                     label, "manual skill" if manual else "skill name and description")
            self.add(label + "#body", "skill-body", body.strip(), agent, DEFERRED, label,
                     "skill body; loaded when the skill is invoked")

    def codex_doc(self, directory: Path, fallbacks: List[str]) -> Optional[Path]:
        for name in ["AGENTS.override.md", "AGENTS.md"] + fallbacks:
            p = directory / name
            if exists(p):
                return p
        return None

    def gemini_names(self) -> List[str]:
        names: List[str] = ["GEMINI.md"]
        configs = []
        if self.env.user:
            configs.append(self.env.home / ".gemini/settings.json")
        configs.append(self.env.root / ".gemini/settings.json")
        for p in configs:
            data = self.env.config(p)
            if data:
                context = data.get("context")
                value = context.get("fileName") if isinstance(context, dict) else None
                if isinstance(value, str):
                    names = [value]
                elif isinstance(value, list) and all(isinstance(v, str) for v in value):
                    names = value
        # Context filenames must be simple names, not absolute paths.
        return [n for n in names if n and not Path(n).is_absolute() and ".." not in Path(n).parts]

    def nested_dirs(self) -> List[Path]:
        result = []
        for current, dirs, _ in os.walk(str(self.env.root), followlinks=False):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
            p = Path(current)
            if p != self.env.root:
                result.append(p)
        return result

    def collect(self) -> List[Item]:
        env = self.env
        root, home = env.root, env.home
        directories: List[Tuple[Path, bool]] = [(root, False)]
        if self.parents:
            directories = [(p, False) for p in reversed(root.parents)] + directories
        if self.nested:
            directories += [(p, True) for p in self.nested_dirs()]

        fallbacks: List[str] = []
        if "codex" in self.agents:
            configs = ([home / ".codex/config.toml"] if env.user else []) + [root / ".codex/config.toml"]
            for p in configs:
                data = env.config(p)
                if data and "project_doc_fallback_filenames" in data:
                    fallbacks = [n for n in as_strings(data["project_doc_fallback_filenames"])
                                 if n and Path(n).name == n]

        gemini = self.gemini_names() if "gemini" in self.agents else []

        # Claude falls back to AGENTS.md only if no CLAUDE file exists in this directory
        # or the scanned ancestor directories.
        claude_present = any(
            exists(d / n)
            for d, nested in directories if not nested
            for n in ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md")
        )

        for agent in self.agents:
            seen: Set[Tuple[Path, str]] = set()
            if env.user:
                self.user_files(agent, seen, gemini)

            for d, nested in directories:
                mode = DEFERRED if nested else STARTUP
                note = "nested directory; loaded for work in that directory" if nested else ""

                def load(name: str, imports: bool = False):
                    return self.file(d / name, agent, mode, "instruction", imports, note, seen)

                if agent == "claude":
                    local_claude = False
                    for n in ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md"):
                        if exists(d / n):
                            local_claude = True
                            load(n, True)
                    if not claude_present:
                        load("AGENTS.md")
                    for p in walk_files(env, d / ".claude/rules", ".md"):
                        self.rule(p, agent, "claude", nested)
                elif agent == "cursor":
                    load("AGENTS.md")
                    load(".cursorrules")
                    for p in walk_files(env, d / ".cursor/rules", ".mdc"):
                        self.rule(p, agent, "cursor", nested)
                elif agent == "codex":
                    p = self.codex_doc(d, fallbacks)
                    if p is not None:
                        self.file(p, agent, mode, "instruction", False, note, seen)
                elif agent == "copilot":
                    load("AGENTS.md")
                    if not nested and d == root:
                        load(".github/copilot-instructions.md")
                        for p in walk_files(env, d / ".github/instructions", ".md"):
                            self.rule(p, agent, "copilot")
                elif agent == "gemini":
                    for n in gemini:
                        load(n, True)
                elif agent == "windsurf":
                    load("AGENTS.md")
                    load(".windsurfrules")
                    for p in walk_files(env, d / ".windsurf/rules", ".md"):
                        self.rule(p, agent, "windsurf", nested)

            skill_dirs = {
                "claude": [".claude/skills"],
                "cursor": [".agents/skills", ".cursor/skills", ".claude/skills", ".codex/skills"],
                "codex": [".agents/skills", ".codex/skills"],
                "copilot": [".github/skills", ".claude/skills", ".agents/skills"],
                "gemini": [".gemini/skills", ".agents/skills"],
                "windsurf": [".windsurf/skills", ".agents/skills"],
            }
            for sd in skill_dirs[agent]:
                self.skill(root / sd, agent)
        return list(self.items.values())

    def user_files(self, agent: str, seen, gemini: List[str]):
        h = self.env.home
        env = self.env
        if agent == "claude":
            self.file(h / ".claude/CLAUDE.md", agent, imports=True, seen=seen)
            for p in walk_files(env, h / ".claude/rules", ".md"):
                self.rule(p, agent, "claude")
            self.skill(h / ".claude/skills", agent)
        elif agent == "cursor":
            self.skill(h / ".cursor/skills", agent)
            self.skill(h / ".agents/skills", agent)
            self.skill(h / ".claude/skills", agent)
            self.skill(h / ".codex/skills", agent)
        elif agent == "codex":
            for n in ("AGENTS.override.md", "AGENTS.md"):
                p = h / ".codex" / n
                t = env.read(p)
                if t is not None and t.strip():
                    self.file(p, agent, seen=seen)
                    break
            self.skill(h / ".codex/skills", agent)
            self.skill(h / ".agents/skills", agent)
        elif agent == "copilot":
            self.file(h / ".copilot/copilot-instructions.md", agent)
            self.skill(h / ".copilot/skills", agent)
            self.skill(h / ".agents/skills", agent)
        elif agent == "gemini":
            for n in gemini:
                self.file(h / ".gemini" / n, agent, imports=True, seen=seen)
            self.skill(h / ".gemini/skills", agent)
            self.skill(h / ".agents/skills", agent)
        elif agent == "windsurf":
            self.file(h / ".codeium/windsurf/memories/global_rules.md", agent)
            self.skill(h / ".codeium/windsurf/skills", agent)
            self.skill(h / ".agents/skills", agent)
