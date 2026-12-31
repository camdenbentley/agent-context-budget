"""Render analysis reports as plain text, JSON, or Markdown."""
from __future__ import annotations

import json
import re
from typing import List, Sequence

from .common import InputError


def clean(value) -> str:
    text = str(value)
    # Prevent untrusted file names or descriptions from injecting terminal controls.
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)
    return text.replace("\r", " ").replace("\n", " ").replace("\t", " ")


def shorten(text: str, width: int) -> str:
    if len(text) <= width:
        return text
    if width <= 3:
        return text[:width]
    return text[: width - 3] + "..."


def md(value) -> str:
    return clean(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("|", "\\|")


class Writer:
    def __init__(self, markdown: bool):
        self.markdown = markdown
        self.lines: List[str] = []

    def heading(self, text: str, first: bool = False):
        if self.markdown:
            self.lines.extend([("# " if first else "## ") + text, ""])
        else:
            if not first and self.lines:
                self.lines.append("")
            self.lines.append(text)

    def para(self, text: str):
        self.lines.append(md(text) if self.markdown else clean(text))
        if self.markdown:
            self.lines.append("")

    def bullet(self, text: str):
        self.lines.append(("  - " if not self.markdown else "- ") + (md(text) if self.markdown else clean(text)))

    def end(self):
        if self.markdown and self.lines and self.lines[-1] != "":
            self.lines.append("")

    def table(self, headers: Sequence[str], rows: Sequence[Sequence], numeric: Sequence[int] = ()):
        data = [[clean(c) for c in row] for row in rows]
        if self.markdown:
            self.lines.append("| " + " | ".join(md(h) for h in headers) + " |")
            self.lines.append("| " + " | ".join("---:" if i in numeric else "---" for i in range(len(headers))) + " |")
            for row in data:
                self.lines.append("| " + " | ".join(md(c) for c in row) + " |")
            self.lines.append("")
            return
        # Keep plain reports readable in a terminal; full values remain in JSON.
        widths = []
        for i, h in enumerate(headers):
            widths.append(max(len(h), max([len(r[i]) for r in data] or [0])))
        for i in range(len(widths)):
            widths[i] = min(widths[i], 60)
        for index, row in enumerate([list(headers)] + data):
            cells = []
            for i, c in enumerate(row):
                c = shorten(c, widths[i])
                cells.append(c.rjust(widths[i]) if i in numeric else c.ljust(widths[i]))
            self.lines.append("  " + "  ".join(cells).rstrip())
            if index == 0:
                self.lines.append("  " + "  ".join("-" * w for w in widths))


def number(n) -> str:
    return "{:,}".format(n) if isinstance(n, int) else "-"


def render(report: dict, format: str = "text", top: int = 10, details: bool = False) -> str:
    if format == "json":
        return json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if format not in ("text", "markdown"):
        raise InputError("unknown output format: %s" % format)
    w = Writer(format == "markdown")
    w.heading("agent-context-budget", first=True)
    w.para("Root: %s" % report["root"])
    w.para("Estimator: %s (estimated tokens). User-level files: %s." % (
        report["estimator"], "included" if report["user_included"] else "not included"))
    if w.markdown:
        w.end()
    else:
        w.lines.append("")

    def limited(values):
        return values if top == 0 or details else values[:top]

    def more(values, label: str):
        shown = len(limited(values))
        if shown < len(values):
            w.para("... %d more %s (use --top 0 to show all)." % (len(values) - shown, label))

    w.heading("Per-agent startup context")
    rows = []
    for a in report["agents"].values():
        budget = "-"
        if a["budget"] is not None:
            budget = "%s %s" % (number(a["budget"]), a["budget_status"].upper())
        row = [
            a["name"], number(a["instructions_tokens"]), number(a["skills_tokens"]),
            number(a["mcp_tokens"]), number(a["startup_tokens"]) + ("" if a["complete"] else "+"),
            number(a["deferred_tokens"]), "%.2f%%" % a["context_window_percent"], budget,
        ]
        if "estimated_input_cost_usd" in a:
            row.append("$%.6f" % a["estimated_input_cost_usd"])
        rows.append(row)
    headers = ["Agent", "Instructions", "Skills/meta", "MCP", "Startup", "Deferred", "Window", "Budget"]
    if rows and len(rows[0]) > len(headers):
        headers.append("Input cost")
    w.table(headers, rows, numeric=tuple(range(1, 7)))
    if not report["complete"]:
        w.para("+ Startup counts are a lower bound because some enabled MCP servers have not been measured.")
    if report["include_deferred"]:
        w.para("Budget checks include deferred context.")

    instruction_items = [i for i in report["items"] if i["category"] not in ("tool",)]
    if details:
        w.heading("Context inventory")
        w.table(
            ["Tokens", "Category", "Item", "Startup for", "Deferred for"],
            [[number(i["tokens"]), i["category"], i["id"],
              ", ".join(a for a, m in i["loads"].items() if m == "startup") or "-",
              ", ".join(a for a, m in i["loads"].items() if m == "deferred") or "-"]
             for i in report["items"]],
            numeric=(0,),
        )

    w.heading("MCP servers")
    if report["servers"]:
        w.table(
            ["Server", "Transport", "State", "Measurement", "Tools", "Tokens", "Agents"],
            [[s["id"], s["transport"], s["state"], s["status"],
              number(s["tool_count"]), number(s["tokens"]), ", ".join(s["agents"])]
             for s in report["servers"]],
            numeric=(4, 5),
        )
    else:
        w.para("No MCP servers found.")

    w.heading("Biggest context consumers")
    if report["ranking"]:
        w.table(
            ["#", "Tokens", "Category", "Item", "Startup for"],
            [[r["rank"], number(r["tokens"]), r["category"], r["id"],
              ", ".join(r["startup_for"]) or "(deferred)"] for r in limited(report["ranking"])],
            numeric=(0, 1),
        )
        more(report["ranking"], "items")
    else:
        w.para("No context found.")

    w.heading("Duplicate MCP tool names")
    if report["duplicate_tools"]:
        for d in limited(report["duplicate_tools"]):
            tools = ", ".join("%s/%s" % (t["server"], t["name"]) for t in d["tools"])
            shared = "; shared by " + ", ".join(d["shared_agents"]) if d["shared_agents"] else "; no single agent loads both"
            w.bullet("%s (%s): %s%s" % (d["name"], d["kind"], tools, shared))
        w.end()
        more(report["duplicate_tools"], "duplicate tools")
    else:
        w.para("None found.")

    w.heading("Overlapping instructions")
    if report["instruction_overlaps"]:
        rows = []
        for o in limited(report["instruction_overlaps"]):
            locations = ", ".join("%s:%d" % (x["file"], x["line"]) for x in o["occurrences"])
            savings = ", ".join("%s %d" % (a, n) for a, n in o["savings_by_agent"].items()) or "-"
            rows.append([o["kind"], "%d%%" % round(o["similarity"] * 100),
                         locations, savings, shorten(o["occurrences"][0]["text"], 60)])
        w.table(["Match", "Similarity", "Locations", "Startup savings", "Text"], rows)
        more(report["instruction_overlaps"], "overlaps")
    else:
        w.para("None found.")

    w.heading("Suggestions")
    if report["suggestions"]:
        for s in limited(report["suggestions"]):
            saving = " [up to ~%s tokens]" % number(s["estimated_savings"]) if s["estimated_savings"] else ""
            w.bullet("%s: %s%s" % (s["target"], s["message"], saving))
        w.end()
        more(report["suggestions"], "suggestions")
    else:
        w.para("None.")

    if report["warnings"]:
        w.heading("Warnings")
        for warning in report["warnings"]:
            w.bullet(warning)
        w.end()
    return "\n".join(w.lines).rstrip() + "\n"
