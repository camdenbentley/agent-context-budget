# agent-context-budget

**Measure the context tax your repository imposes on AI coding agents before the first prompt.**

agent-context-budget is an offline command-line tool that estimates how many tokens coding agents load from instruction files, rules, skills, and MCP tool schemas. It reports a separate breakdown for Claude Code, Cursor, Codex, GitHub Copilot, Gemini CLI, and Windsurf, ranks the largest consumers, finds repeated instructions and duplicate tool names, and can fail CI when a setup exceeds its budget.

It requires only Python 3.9+ and the standard library. No API keys are needed. By default it does not launch servers or use the network.

## Why use it?

Coding agents receive much of their configuration before a user asks anything:

- One post on X described [loading 300,000+ tokens of tool schemas before the first question](https://x.com/i/status/2138640639642538449).
- Another compared [typing "hi" into four coding agents and sending 6.8k–12.4k tokens before any work](https://x.com/i/status/2138642103106445705).
- A third described [four MCP servers in one .mcp.json consuming about 28k tokens before turn one](https://x.com/i/status/2138711991011156444).
- [Duplicate MCP tool names](https://x.com/i/status/2138646525643571401) add further overlap between servers.

Run this tool when adding an MCP server, changing shared agent instructions, or reviewing context growth in a pull request.

### Difference from prompt-slim

[prompt-slim](https://github.com/camdenbentley/prompt-slim) audits the quality of the rules in a single prompt, looking for vague, contradictory, or unnecessary instructions. agent-context-budget measures the combined startup footprint of a whole repository and, optionally, a user's setup across multiple coding agents, including MCP servers and skills. Use prompt-slim to improve an individual prompt and agent-context-budget to set a budget for the entire setup.

## Install

```bash
pip install git+https://github.com/camdenbentley/agent-context-budget
```

To run from a checkout without installing:

```bash
PYTHONPATH=src python3 -m agent_context_budget .
```

## Quick start

```bash
agent-context-budget examples/demo --tools-json examples/tools.json --usage-json examples/usage.json --budget 2k --top 5
```

Output:

```text
agent-context-budget
Root: /workspace/oss-daily/agent-context-budget/examples/demo
Estimator: calibrated (estimated tokens). User-level files: not included.


Per-agent startup context
  Agent           Instructions  Skills/meta  MCP  Startup  Deferred  Window  Budget
  --------------  ------------  -----------  ---  -------  --------  ------  --------
  Claude Code              255           17  233      505        38   0.25%  2,000 OK
  Cursor                   223           35  147      405        98   0.20%  2,000 OK
  Codex                    177           18  147      342        24   0.17%  2,000 OK
  GitHub Copilot           207           35   86      328        62   0.16%  2,000 OK
  Gemini CLI                30           18    0       48        24   0.02%  2,000 OK
  Windsurf                 199           18    0      217        24   0.11%  2,000 OK

MCP servers
  Server  Transport  State    Measurement  Tools  Tokens  Agents
  ------  ---------  -------  -----------  -----  ------  ---------------------
  issues  stdio      enabled  saved            2     147  claude, cursor, codex
  docs    http       enabled  saved            2      86  claude, copilot

Biggest context consumers
  #  Tokens  Category     Item                       Startup for
  -  ------  -----------  -------------------------  ----------------------------------------
  1     177  instruction  AGENTS.md                  claude, cursor, codex, copilot, windsurf
  2      91  tool         mcp:issues/search_issues   claude, cursor, codex
  3      56  tool         mcp:issues/create_issue    claude, cursor, codex
  4      50  tool         mcp:docs/read_document     claude, copilot
  5      46  rule         .cursor/rules/general.mdc  cursor
... 11 more items (use --top 0 to show all).

Duplicate MCP tool names
  - search_issues (normalized): issues/search_issues, docs/searchIssues; shared by claude

Overlapping instructions
  Match    Similarity  Locations                                              Startup savings  Text
  -------  ----------  -----------------------------------------------------  ---------------  ------------------------------------------------------------
  similar  85%         CLAUDE.md:6, AGENTS.md:6                               claude 18        - Use clear, short commit messages that explain why the c...
  exact    100%        AGENTS.md:7, .github/copilot-instructions.md:3         copilot 15       - Never commit credentials, tokens, or local environment ...
  exact    100%        AGENTS.md:5, .cursor/rules/general.mdc:6, GEMINI.md:3  cursor 13        - Run the test suite before opening a pull request.

Suggestions
  - AGENTS.md: Move the "Frontend components" section into .cursor/rules/*.mdc with globs: src/**/*.{tsx,jsx,css} and alwaysApply: false; use an equivalent path-scoped rule or skill for the other agents. [up to ~93 tokens]
  - search_issues: Tool name search_issues is exposed by multiple servers (issues, docs). Keep one implementation or filter redundant tools in the server configuration. [up to ~91 tokens]
  - docs: Disable MCP server docs unless you need it: the usage file records 1 call(s). [up to ~86 tokens]
  - AGENTS.md, CLAUDE.md: Remove repeated instructions and keep one shared copy in a single canonical file. Found 1 repeated or similar passage(s). [up to ~18 tokens]
  - .github/copilot-instructions.md, AGENTS.md: Remove repeated instructions and keep one shared copy in a single canonical file. Found 1 repeated or similar passage(s). [up to ~15 tokens]
... 1 more suggestions (use --top 0 to show all).
```

Skill bodies and conditional rules are reported separately as **Deferred**. If an enabled MCP server has not been measured, the startup total is marked with **+** to show that it is a lower bound.

To scan your own project, including your personal configuration:

```bash
agent-context-budget /path/to/project --user
```

## Usage examples

```bash
# List instruction costs and configured MCP servers without running anything
agent-context-budget .

# Only Claude Code, Cursor, and Codex
agent-context-budget . --agent claude,cursor,codex

# Launch trusted local stdio MCP servers and measure their tools
agent-context-budget examples/demo --probe --timeout 5

# Measure only one local server and also contact remote servers
agent-context-budget . --probe --probe-remote --probe-server github

# Use saved tool listings, with no server processes
agent-context-budget examples/demo --tools-json examples/tools.json --format json

# Fail CI if either selected agent exceeds its budget
agent-context-budget . --agent claude,codex --budget 10k --agent-budget claude=8k

# Save a full Markdown report
agent-context-budget . --user --nested --details --format markdown --output context-budget.md
```

## What is loaded

| Agent | Startup instructions | Other or deferred instructions | Skills | MCP configuration |
|---|---|---|---|---|
| Claude Code | `CLAUDE.md`, `.claude/CLAUDE.md`, `CLAUDE.local.md`, and recursive imports; `AGENTS.md` as a fallback when no project Claude file exists | `.claude/rules/**/*.md`, deferred when `paths` is set | `.claude/skills` | `.mcp.json` |
| Cursor | `AGENTS.md`, legacy `.cursorrules`, `.cursor/rules/**/*.mdc` with `alwaysApply: true` | Glob and manual rules; agent-requested rules contribute their description at startup | `.agents/skills`, `.cursor/skills`, `.claude/skills`, `.codex/skills` | `.cursor/mcp.json` |
| Codex | `AGENTS.override.md`, otherwise `AGENTS.md`, otherwise a configured `project_doc_fallback_filenames` entry | Nested instruction files with `--nested` | `.agents/skills`, `.codex/skills` | `.codex/config.toml` |
| GitHub Copilot | `AGENTS.md`, `.github/copilot-instructions.md` | `.github/instructions/**/*.md` according to `applyTo` | `.github/skills`, `.claude/skills`, `.agents/skills` | `.vscode/mcp.json`, `.github/mcp.json` |
| Gemini CLI | `GEMINI.md` and its imports, or filenames configured in `context.fileName` | Nested instruction files with `--nested` | `.gemini/skills`, `.agents/skills` | `.gemini/settings.json` |
| Windsurf | `AGENTS.md`, `.windsurfrules` | `.windsurf/rules/**/*.md` according to `trigger` | `.windsurf/skills`, `.agents/skills` | User-level Windsurf MCP configuration |

Claude and Gemini imports use `@path` syntax and are followed for up to four hops. Imports inside Markdown code are ignored. Cycles and missing imports produce warnings. A file reached more than once is counted once per agent.

For skills, the startup estimate contains only the name and description. The body is deferred until the skill is used. Supporting files bundled with a skill are not counted.

With `--user`, the tool also reads corresponding personal files:

- Claude: `~/.claude/CLAUDE.md`, `~/.claude/rules`, `~/.claude/skills`, and `~/.claude.json`. Both global MCP servers and the entry for the scanned project under `projects` are included. Local project entries override `.mcp.json`, which overrides user-level servers.
- Cursor: `~/.cursor/mcp.json` and personal skills.
- Codex: `~/.codex/AGENTS.md` (or its override), `~/.codex/config.toml`, and personal skills.
- Gemini, Copilot, and Windsurf: personal Gemini, Copilot, and Windsurf instructions and MCP settings, plus applicable personal skills.

User-level files are excluded by default, which keeps CI runs independent of a developer's home directory. `--home DIR` reads a specific home directory and implies `--user`.

## MCP measurement

Without probing options, configured servers are listed with status `unmeasured`. Their unknown tool sizes are not guessed.

### Live probing

`--probe` starts enabled **stdio** servers, sends JSON-RPC `initialize`, sends `notifications/initialized`, and calls `tools/list`, following pagination. It never calls a tool. Commands run directly without a shell, in the scanned directory unless the server specifies `cwd`. Each probe has a timeout, and the tool terminates the server's process group afterward.

Launching a local server executes the command in its configuration with your permissions. **Only probe configurations you trust.**

`--probe-remote` contacts remote streamable HTTP and legacy SSE servers. It probes remote servers only; combine it with `--probe` to measure both kinds. Redirects are not followed.

Disabled servers are not probed. Saved tool data takes precedence over live probing for the same server.

### Saved tool listings

```bash
agent-context-budget . --tools-json server-name=tools.json
agent-context-budget . --tools-json all-servers.json
```

A single-server file can be an array of tools, a `{"tools": [...]}` object, or a complete JSON-RPC `tools/list` response. An unnamed single list is accepted when exactly one server is enabled.

To supply several servers in one file, use this format:

```json
{
  "servers": {
    "issues": {
      "tools": [
        {
          "name": "list_issues",
          "description": "List open issues.",
          "inputSchema": {"type": "object", "properties": {}}
        }
      ]
    }
  }
}
```

If a saved list names a server that is not configured, the tool adds it as a standalone server for every selected agent and emits a warning. See [examples/tools.json](examples/tools.json).

### Reusable MCP snapshots

Save the results of probing once and reuse them offline, locally or in CI:

```bash
agent-context-budget . --probe --save-mcp-snapshot .agent-context-mcp.json
agent-context-budget . --mcp-snapshot .agent-context-mcp.json
agent-context-budget . --diff origin/main --mcp-snapshot .agent-context-mcp.json

# Refresh all local servers
agent-context-budget . --mcp-snapshot .agent-context-mcp.json --probe \
  --save-mcp-snapshot .agent-context-mcp.json
```

Unlike `--tools-json`, `--mcp-snapshot` applies tool data only to configured, enabled servers. If a server has been removed, its saved tools are ignored. This makes snapshots useful when comparing Git revisions in which MCP servers were added or removed. The snapshot includes tool schemas and the instructions returned by each server. It does not include server command arguments, environment variables, request headers, or remote URL paths. Review tool descriptions before committing a snapshot, because servers may return private information in those descriptions.

Explicit `--tools-json` data takes precedence. If you load a snapshot and also probe, only servers without saved data are probed, unless you also save a snapshot; saving while probing refreshes the selected servers. If a server's transport, executable name, or remote host changes, its previous data is not reused and a warning is issued.

`--save-mcp-snapshot` can replace an existing snapshot but refuses to overwrite other kinds of files. If any probe fails, the previous snapshot is left unchanged. Snapshots contain only the servers successfully measured in that run.

### Usage data

The tool cannot tell from configuration how often you use a server. Give it usage counts to get more specific suggestions:

```bash
agent-context-budget . --usage-json usage.json --probe
```

`usage.json` maps server names to call counts, for example `{"issues": 42, "docs": 1}`. Servers with two or fewer recorded calls are flagged.

## Compare Git revisions

See how a branch or your uncommitted changes affect each agent's context before merging. This requires Git.

```bash
# Compare the last commit with the working tree, including untracked files
agent-context-budget . --diff HEAD

# Compare two committed revisions
agent-context-budget . --diff v1.0 --to HEAD -f markdown

# Fail a pull request if any agent gains more than 1,000 tokens
agent-context-budget . --diff origin/main --max-increase 1k --tools-json tools-snapshot.json
```

The comparison reads committed files into a temporary directory without checking out branches or changing your working tree. It reports added, removed, and changed instructions, skills, and MCP tools, along with per-agent totals. An increase equal to `--max-increase` is allowed. Normal budget limits apply to the target state.

Comparisons are offline. Supply the same saved MCP tool data to both sides with `--tools-json`; live probing cannot be used with `--diff`. As in a normal scan, a saved listing for a server that is absent on one side is counted as a standalone server and produces a warning. Use `--mcp-snapshot` instead to ignore saved data for servers that are absent on either side. `--parents` and `--allow-external` are also unavailable in comparison mode. With `--user`, the same current user-level files are used on both sides. Submodules are not loaded and produce a warning. In CI, check out enough history to include the base revision (for example, `fetch-depth: 0`).

From Python:

```python
from agent_context_budget.revisions import compare

changes = compare(".", base="HEAD", agents=["claude"])
print(changes["agents"]["claude"]["delta_startup"])
```

## Token estimation

The default `calibrated` estimator starts with the usual characters/4 approximation and adjusts it for word-like pieces and structural punctuation:

```text
estimate = a × characters / 4 + b × word-like pieces + c × structural punctuation
```

| Content | a | b | c |
|---|---:|---:|---:|
| Markdown | 0.729 | 0.394 | 0.284 |
| Code | 0.139 | 1.320 | 0.492 |
| JSON | 0.556 | 0.194 | 0.200 |

Fenced code blocks in Markdown use the code or JSON weights. Word-like pieces are split at camel case boundaries. Structural punctuation is `{ } [ ] " : ,`. Non-ASCII characters receive a separate charge of at least one token each, or more according to their UTF-8 length. Results are rounded to whole tokens. `--estimator chars4` uses `ceil(characters / 4)` instead.

MCP tools are measured as compact JSON containing the complete tool definition, including any output schema and annotations. Your agent may transform that definition or omit some of its fields.

### Accuracy

The estimator was compared with OpenAI's `tiktoken` tokenizers on 206 held-out chunks: 30 Markdown chunks and 150 Python chunks from open-source projects, and 26 synthetic MCP tool schemas. Error is the absolute difference divided by the tokenizer's count for each chunk.

| Content | Default vs. o200k_base, mean / 90th percentile | chars/4 vs. o200k_base, mean / 90th percentile | Default vs. cl100k_base, mean / 90th percentile |
|---|---:|---:|---:|
| Markdown | 7.2% / 15.5% | 7.2% / 15.5% | 7.1% / 15.5% |
| Code | 5.2% / 11.5% | 10.9% / 21.1% | 5.6% / 11.2% |
| JSON | 6.4% / 23.3% | 16.6% / 22.2% | 7.3% / 23.3% |
| All | 5.7% / 13.2% | 11.1% / 21.9% | 6.0% / 13.3% |

This is a small benchmark, and the JSON samples are synthetic. Claude, Gemini, and other models use different tokenizers, and short or non-English text can differ considerably. Treat the results as estimates for finding and limiting growth, not as billing figures.

## Options

| Option | Description |
|---|---|
| `path` | Repository directory. Default: current directory. |
| `-C`, `--directory DIR` | Alternative way to specify the repository directory. |
| `-a`, `--agent AGENT` | Select `claude`, `cursor`, `codex`, `copilot`, `gemini`, or `windsurf`. Repeatable; accepts comma-separated values or `all`. |
| `-u`, `--user` | Include user-level instructions, skills, and MCP configuration. |
| `--home DIR` | Use DIR as the home directory; implies `--user`. |
| `--nested` | Include nested instruction files as deferred context. |
| `--parents` | Include standard instruction files in parent directories. |
| `--allow-external` | Allow imports and symlinks to files outside the scanned roots. |
| `--probe` | Start enabled local stdio MCP servers and list their tools. |
| `--probe-remote` | Contact enabled remote HTTP/SSE MCP servers and list their tools. |
| `--probe-server NAME` | Restrict probing to a named server. Repeatable. |
| `--timeout SEC` | Timeout in seconds for each server. Default: 10. |
| `--mcp-snapshot FILE` | Reuse an MCP snapshot for currently configured servers. |
| `--save-mcp-snapshot FILE` | Save measured MCP tools and server instructions for offline reuse. |
| `--tools-json [SERVER=]FILE` | Load saved MCP tools. Repeatable. |
| `--mcp-config [AGENT=]FILE` | Load an additional MCP JSON or TOML configuration. Without AGENT, apply it to all selected agents. Repeatable. |
| `--usage-json FILE` | Load MCP server usage counts. |
| `-b`, `--budget N` | Maximum startup tokens for each selected agent. Accepts `8000`, `8k`, or `1m`. |
| `--agent-budget AGENT=N` | Set an agent-specific budget, overriding `--budget`. Repeatable. |
| `--warn-at PERCENT` | Mark the budget as a warning when usage reaches this percentage. Default: 80. |
| `--include-deferred` | Include deferred instructions, skills, and rules in budget checks. |
| `--diff REV` | Compare a Git revision with the current working tree. |
| `--to REV` | With `--diff`, use this Git revision as the target. |
| `--max-increase N` | With `--diff`, fail if any agent gains more than N tokens counted toward its budget. |
| `--strict` | Return exit code 3 if there are warnings or unmeasured enabled servers. |
| `--estimator {calibrated,chars4}` | Token estimation method. Default: `calibrated`. |
| `--context-window N` | Context window used for percentages. Default: 200000. |
| `--price-per-million USD` | Show estimated input cost per session at this price. |
| `--similarity RATIO` | Minimum similarity for overlapping instructions, from 0.5 to 1. Default: 0.8. |
| `-f`, `--format FORMAT` | `text`, `json`, `markdown`, or `md`. Default: `text`. |
| `-o`, `--output FILE` | Write the report to a file. |
| `--top N` | Limit ranked report sections; 0 shows all. Default: 10. JSON always contains everything. |
| `--details` | Add a complete inventory to text or Markdown output. |
| `--version` | Show the installed version. |

## Exit codes and CI

| Code | Meaning |
|---|---|
| 0 | Completed without exceeding a budget. |
| 1 | At least one selected agent exceeded its budget or its `--max-increase` limit. Equal to the limit is allowed. |
| 2 | Invalid arguments, unreadable required input, or unwritable output. |
| 3 | `--strict` found warnings or unmeasured enabled servers, and no budget was exceeded. |
| 130 | Interrupted. |

An unmeasured server does not by itself fail a budget check, because its size is unknown. Use `--strict` with saved tool listings or probing to require a complete measurement.

```yaml
name: Agent context budget

on: [push, pull_request]

jobs:
  context:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.13"
      - run: pip install git+https://github.com/camdenbentley/agent-context-budget
      - name: Check context budget
        run: |
          status=0
          agent-context-budget . --tools-json tools-snapshot.json --budget 12000 --strict --format markdown --output context-budget.md || status=$?
          cat context-budget.md >> "$GITHUB_STEP_SUMMARY"
          exit "$status"
```

If the project has no MCP servers, omit `--tools-json`. Use a pinned release or commit in your installation command for reproducible CI.

## Python API

```python
from agent_context_budget import scan

report = scan("examples/demo", agents=["claude", "codex"],
              tools_json=["examples/tools.json"], budget=2000)
for agent, data in report["agents"].items():
    print(agent, data["startup_tokens"])
```

## Privacy and limitations

- Reports do not include MCP command arguments, environment variable values, request headers, or URL paths and query strings. They include short excerpts of overlapping instructions.
- Imports and symlinks outside the repository are skipped unless they are in the home directory enabled with `--user`, or `--allow-external` is given.
- Agent behavior differs between versions and settings. This tool models common default behavior; it does not inspect a running agent's actual prompt.
- Built-in system prompts, native tool definitions, plugins, conversation history, and organization-managed policies are not included.
- The reported total assumes MCP tools are loaded eagerly. Some agents defer tool loading or expose tools through search, so their actual startup cost can be lower.
- Suggested savings overlap when several suggestions affect the same content; do not add them together.
- On Windows, stopping a probed server terminates the launched process; on POSIX systems, the entire process group is stopped.

## Contributing

Issues and pull requests are welcome. Add tests for behavior changes and run:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

Keep the project dependency-free and compatible with Python 3.9+. When reporting an incorrect per-agent breakdown, include the agent version and a small example of the relevant files.

## License

[MIT](LICENSE). Copyright (c) 2026 Camden Bentley.
