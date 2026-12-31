#!/usr/bin/env python3
"""Small MCP server used by the local probing example. No tools are executed."""
import json
import sys

TOOLS = [
    {
        "name": "search_issues",
        "description": "Search project issues by text, status, and assignee.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Text to search for in issue titles and descriptions."},
                "status": {"type": "string", "enum": ["open", "closed", "all"]},
            },
            "required": ["query"],
        },
    }
]


def main():
    initialized = False
    for line in sys.stdin:
        message = json.loads(line)
        method = message.get("method")
        if method == "notifications/initialized":
            initialized = True
            continue
        if "id" not in message:
            continue
        if method == "initialize":
            result = {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "demo-issues", "version": "1.0.0"},
            }
        elif method == "tools/list" and initialized:
            result = {"tools": TOOLS}
        else:
            print(json.dumps({"jsonrpc": "2.0", "id": message["id"],
                              "error": {"code": -32601, "message": "Method not found"}}), flush=True)
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)


if __name__ == "__main__":
    main()
