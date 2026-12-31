"""Find duplicate tools, repeated instructions, and opportunities to save context."""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Dict, List, Optional, Set, Tuple

from .tokens import estimate

STOP = set("a an the and or to of in on for with is are be as it this that by at from your you".split())


def normalize(text: str) -> str:
    text = text.lower()
    text = re.sub(r"^\s*(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s*)", "", text)
    return " ".join(re.findall(r"[^\W_]+(?:['’][^\W_]+)*", text, flags=re.UNICODE))


def normalize_tool(name: str) -> str:
    # Treat search_issues, search-issues, and searchIssues as the same name.
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return re.sub(r"[^a-z0-9\u0080-\uffff]+", "_", name.lower()).strip("_")


def duplicate_tools(tools: List[dict]) -> List[dict]:
    groups: Dict[str, List[dict]] = defaultdict(list)
    for t in tools:
        key = normalize_tool(t["name"]) or t["name"]
        groups[key].append(t)
    result = []
    for key, entries in groups.items():
        if len({e["server"] for e in entries}) < 2:
            continue
        exact = len({e["name"] for e in entries}) == 1
        shared: Set[str] = set()
        counts: Dict[str, int] = defaultdict(int)
        for e in entries:
            for a in e["agents"]:
                counts[a] += 1
        shared = {a for a, n in counts.items() if n > 1}
        result.append({
            "name": key,
            "kind": "exact" if exact else "normalized",
            "tools": [
                {"server": e["server"], "name": e["name"], "tokens": e["tokens"], "agents": e["agents"]}
                for e in entries
            ],
            "shared_agents": sorted(shared),
        })
    return sorted(result, key=lambda d: (-sum(t["tokens"] for t in d["tools"]), d["name"]))


def units(item: dict) -> List[dict]:
    """Split instructions into meaningful lines, joining wrapped prose paragraphs."""
    result = []
    lines = item["_text"].splitlines()
    paragraph: List[str] = []
    start = 0

    def flush():
        if paragraph:
            text = " ".join(paragraph)
            norm = normalize(text)
            words = norm.split()
            if len(words) >= 4 and len(norm) >= 20:
                result.append({"file": item["id"], "line": start, "text": text, "norm": norm})
            paragraph.clear()

    offset = 0
    # Skip YAML frontmatter: metadata names are not instruction text.
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() in ("---", "..."):
                offset = i + 1
                break

    for idx in range(offset, len(lines)):
        line = lines[idx]
        stripped = line.strip()
        if not stripped:
            flush()
            continue
        if stripped.startswith("#") and re.match(r"^#{1,6}\s", stripped):
            flush()
            continue
        if re.match(r"^(?:`{3,}|~{3,})", stripped):
            flush()
            continue
        bullet = bool(re.match(r"^(?:[-*+]\s+|\d+[.)]\s+|\|)", stripped))
        if bullet:
            flush()
        if not paragraph:
            start = idx + 1
        paragraph.append(stripped)
        if stripped.startswith("|") or (bullet and line.lstrip().startswith("-") and False):
            flush()
        # Markdown instruction lists commonly use one complete instruction per line.
        if stripped.endswith((".", "!", "?", ":", ";")):
            flush()
    flush()
    return result


def overlap_score(a: str, b: str) -> float:
    if a == b:
        return 1.0
    wa, wb = a.split(), b.split()
    sa, sb = set(wa), set(wb)
    if not sa or not sb:
        return 0.0
    intersection = len(sa & sb)
    union = len(sa | sb)
    jaccard = intersection / union
    # Opposing instructions should not be presented as removable duplicates.
    negations = {"not", "no", "never", "don't", "dont", "avoid", "without", "disable", "disabled"}
    if (sa & negations) != (sb & negations):
        return 0.0
    na = set(w for w in sa if w.isdigit())
    nb = set(w for w in sb if w.isdigit())
    if na != nb:
        return 0.0
    smaller = min(len(wa), len(wb))
    if smaller >= 6 and (a in b or b in a):
        if smaller / max(len(wa), len(wb)) >= 0.6:
            return max(jaccard, smaller / max(len(wa), len(wb)))
    return jaccard


def find_overlaps(items: List[dict], agents: List[str], method: str = "calibrated",
                  threshold: float = 0.8, max_comparisons: int = 200000) -> Tuple[List[dict], bool]:
    by_id = {i["id"]: i for i in items}
    all_units = []
    for item in items:
        if item["category"] in ("instruction", "import", "rule", "skill-body"):
            all_units.extend(units(item))

    exact: Dict[str, List[dict]] = defaultdict(list)
    for u in all_units:
        exact[u["norm"]].append(u)

    findings: List[dict] = []

    def add(kind: str, occurrences: List[dict], similarity: float):
        files = sorted({o["file"] for o in occurrences})
        costs = [estimate(o["text"], "markdown", method) for o in occurrences]
        savings_by_agent = {}
        for a in agents:
            active = [
                cost for o, cost in zip(occurrences, costs)
                if by_id[o["file"]]["loads"].get(a) == "startup"
            ]
            if len(active) > 1:
                savings_by_agent[a] = max(0, sum(active) - max(active))
        findings.append({
            "kind": kind,
            "similarity": round(similarity, 3),
            "files": files,
            "occurrences": [
                {"file": o["file"], "line": o["line"], "text": o["text"]} for o in occurrences
            ],
            "savings_by_agent": savings_by_agent,
        })

    representatives = []
    for norm, occurrences in exact.items():
        # Keep the first occurrence from each distinct file.
        unique = []
        seen = set()
        for o in occurrences:
            if o["file"] not in seen:
                unique.append(o)
                seen.add(o["file"])
        representatives.append(unique)
        if len(unique) > 1:
            add("exact", unique, 1.0)

    # Inverted index avoids comparing every pair of unrelated instructions.
    index: Dict[str, List[int]] = defaultdict(list)
    comparisons = 0
    truncated = False
    for i, group in enumerate(representatives):
        current = group[0]
        words = set(current["norm"].split())
        candidates: Dict[int, int] = defaultdict(int)
        meaningful = (words - STOP) or words
        for w in meaningful:
            for j in index[w]:
                candidates[j] += 1
        for j in sorted(candidates):
            if comparisons >= max_comparisons:
                truncated = True
                break
            comparisons += 1
            other = representatives[j]
            ow = set(other[0]["norm"].split())
            max_possible = len(words & ow) / max(1, len(words | ow))
            if max_possible < min(threshold, 0.6):
                continue
            score = overlap_score(other[0]["norm"], current["norm"])
            if score >= threshold:
                pairs = [o for o in other] + [o for o in group]
                if len({o["file"] for o in pairs}) > 1:
                    add("similar", pairs, score)
        if truncated:
            break
        for w in meaningful:
            index[w].append(i)

    findings.sort(key=lambda f: (
        -max(f["savings_by_agent"].values() or [0]),
        0 if f["kind"] == "exact" else 1,
        f["files"],
        f["occurrences"][0]["line"],
    ))
    return findings, truncated


TOPIC_GLOBS = [
    (r"\b(react|jsx|tsx|frontend|front-end|css|tailwind|components?)\b", "src/**/*.{tsx,jsx,css}", "frontend"),
    (r"\b(tests?|testing|pytest|jest|fixtures?)\b", "tests/**/*", "testing"),
    (r"\b(database|sql|migrations?|postgres|schema)\b", "db/**/*.sql", "database"),
    (r"\b(deploy|deployment|docker|kubernetes|terraform|ci/cd)\b", ".github/workflows/**", "deployment"),
    (r"\b(api endpoints?|rest api|http handlers?)\b", "src/api/**/*", "api"),
    (r"\b(python|typescript|javascript|rust|golang|swift)\b", "", "language"),
]
LANG_GLOBS = {
    "python": "**/*.py", "typescript": "**/*.{ts,tsx}", "javascript": "**/*.{js,jsx}",
    "rust": "**/*.rs", "golang": "**/*.go", "swift": "**/*.swift",
}


def scoped_sections(item: dict, method: str) -> List[dict]:
    sections = []
    title = ""
    content: List[str] = []

    def flush():
        if not title:
            return
        text = "".join(content)
        tokens = estimate(text, "markdown", method)
        if tokens < 40:
            return
        lower = title.lower()
        for pattern, glob, topic in TOPIC_GLOBS:
            if re.search(pattern, lower):
                if topic == "language":
                    m = re.search(pattern, lower)
                    glob = LANG_GLOBS.get(m.group(1), "**/*") if m else "**/*"
                sections.append({"section": title, "tokens": tokens, "glob": glob})
                return

    fence = ""
    for line in item["_text"].splitlines(keepends=True):
        m = re.match(r"^\s*(`{3,}|~{3,})", line)
        if m:
            if not fence:
                fence = m.group(1)[0]
            elif fence == m.group(1)[0]:
                fence = ""
        h = re.match(r"^#{1,6}\s+(.+?)\s*#*\s*$", line) if not fence else None
        if h:
            flush()
            title = h.group(1)
            content = [line]
        elif title:
            content.append(line)
    flush()
    return sections


def suggestions(items: List[dict], servers: List[dict], duplicates: List[dict],
                overlaps: List[dict], agents: List[str], method: str,
                usage: Optional[Dict[str, int]] = None, rare_threshold: int = 2) -> List[dict]:
    out: List[dict] = []

    def add(code: str, target: str, message: str, savings: int = 0):
        out.append({"code": code, "target": target, "message": message, "estimated_savings": max(0, savings)})

    for s in servers:
        if s["state"] != "enabled":
            continue
        size = s.get("tokens") or 0
        name = s["name"]
        if usage is not None and (s["id"] in usage or name in usage):
            count = usage.get(s["id"], usage.get(name, 0))
            if count <= rare_threshold:
                add("RARE_SERVER", s["id"],
                    "Disable MCP server %s unless you need it: the usage file records %d call(s)." % (name, count),
                    size)
        elif size > 0:
            add("REVIEW_SERVER", s["id"],
                "If you rarely use MCP server %s, disable it or enable it only for projects that need it." % name,
                size)
        if s["status"] in ("unmeasured", "error"):
            action = "--probe-remote" if s["transport"] in ("http", "sse") else "--probe"
            add("MEASURE_SERVER", s["id"],
                "Measure this server with %s or provide a saved tool list with --tools-json." % action)
        if s.get("output_schema_tokens", 0) >= 100:
            add("OUTPUT_SCHEMAS", s["id"],
                "Review output schemas if your agent sends them to the model; this server exposes %d estimated tokens of outputSchema data." % s["output_schema_tokens"])
        if s["status"] in ("saved", "probed") and s.get("tool_count") == 0:
            add("EMPTY_SERVER", s["id"], "This server exposes no tools; disable it if you do not use its other capabilities.")

    for item in items:
        active = [a for a in agents if item["loads"].get(a) == "startup"]
        if not active:
            continue
        category = item["category"]
        tokens = item["tokens"]
        if category in ("instruction", "import", "rule"):
            sections = scoped_sections(item, method)
            for sec in sections:
                cursor = "cursor" in active
                if cursor or category == "rule":
                    dest = ".cursor/rules/*.mdc with globs: %s and alwaysApply: false" % sec["glob"]
                    if "cursor" not in active:
                        dest = "a path-scoped rule or an on-demand skill (for example, .claude/rules/ with paths: %s)" % sec["glob"]
                    else:
                        if len(active) > 1:
                            dest += "; use an equivalent path-scoped rule or skill for the other agents"
                else:
                    dest = "a path-scoped .cursor/rules/*.mdc rule for Cursor, or a path-scoped rule or on-demand skill for your agent (suggested glob: %s)" % sec["glob"]
                add("SCOPE_RULES", item["id"],
                    'Move the "%s" section into %s.' % (sec["section"], dest), sec["tokens"])
            if tokens >= 500:
                add("TRIM_INSTRUCTIONS", item["id"],
                    "Trim this startup file: keep only rules needed for every task and turn lengthy procedures into on-demand skills.",
                    0)
        elif category == "skill-metadata" and tokens >= 80:
            add("TRIM_SKILL", item["id"], "Shorten this skill description to state when the skill should be used.", 0)

    if overlaps:
        files: Dict[Tuple[str, ...], List[dict]] = defaultdict(list)
        for o in overlaps:
            files[tuple(o["files"])].append(o)
        for fs, group in files.items():
            totals: Dict[str, int] = defaultdict(int)
            for o in group:
                for a, n in o["savings_by_agent"].items():
                    totals[a] += n
            saving = max(totals.values() or [0])
            if saving:
                msg = "Remove repeated instructions and keep one shared copy in a single canonical file."
            else:
                msg = "These files repeat instructions across separate or deferred contexts. Consolidate them into a shared source to prevent drift."
            add("DUPLICATE_INSTRUCTIONS", ", ".join(fs),
                "%s Found %d repeated or similar passage(s)." % (msg, len(group)), saving)

    for d in duplicates:
        names = ", ".join(t["server"] for t in d["tools"])
        active_savings = 0
        for a in d["shared_agents"]:
            costs = [t["tokens"] for t in d["tools"] if a in t["agents"]]
            if costs:
                active_savings = max(active_savings, sum(costs) - min(costs))
        add("DUPLICATE_TOOL", d["name"],
            "Tool name %s is exposed by multiple servers (%s). Keep one implementation or filter redundant tools in the server configuration." % (d["name"], names),
            active_savings)

    for t in items:
        if t["category"] == "tool" and t.get("description_tokens", 0) >= 200:
            add("TRIM_TOOL", t["id"], "Shorten this tool description and remove redundant parameter explanations.", 0)

    out.sort(key=lambda s: (-s["estimated_savings"], s["code"], s["target"]))
    return out
