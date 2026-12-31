import json
import os
import subprocess
import sys
import time

mode = sys.argv[1] if len(sys.argv) > 1 else "normal"
log = sys.argv[2] if len(sys.argv) > 2 else None


def send(data):
    sys.stdout.write(json.dumps(data) + "\n")
    sys.stdout.flush()


def record(data):
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(data) + "\n")


if mode == "hang":
    record({"pid": os.getpid()})
    time.sleep(60)
if mode == "exit":
    sys.exit(0)

initialized = False
for line in sys.stdin:
    msg = json.loads(line)
    record(msg)
    method = msg.get("method")
    if method == "notifications/initialized":
        initialized = True
    elif method == "initialize":
        if mode == "invalid":
            print("not json", flush=True)
            continue
        if mode == "stubborn":
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            record({"child": child.pid, "pid": os.getpid()})
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {
            "protocolVersion": "2025-06-18",
            "capabilities": {} if mode == "no-tools" else {"tools": {}},
            "serverInfo": {"name": "fake", "version": "1"},
            "instructions": "Fake server instructions for testing.",
        }})
        if mode == "stubborn":
            time.sleep(60)
    elif method == "tools/list":
        if not initialized:
            sys.exit(3)
        if mode == "no-tools":
            send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "none"}})
            continue
        if mode == "error":
            send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32000, "message": "SECRET ERROR"}})
            continue
        send({"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info", "data": "hello"}})
        if mode == "ping":
            send({"jsonrpc": "2.0", "id": "server-ping", "method": "ping"})
        cursor = msg.get("params", {}).get("cursor")
        if cursor is None:
            result = {"tools": [{"name": "first", "description": os.environ.get("ACB_TEST", ""), "inputSchema": {"type": "object"}}],
                      "nextCursor": "page2"}
        else:
            result = {"tools": [{"name": "second", "inputSchema": {"type": "object"}}]}
            if mode == "loop":
                result["nextCursor"] = "page2"
        if mode == "bad-schema":
            result = {"tools": "invalid"}
        send({"jsonrpc": "2.0", "id": msg["id"], "result": result})
