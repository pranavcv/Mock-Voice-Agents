"""Call a tool on the local backend's MCP endpoint (the `netra-local-server` entry in ~/.claude.json).

Usage: uv run python scripts/mcp_local.py <tool> '<json args>'   |   scripts/mcp_local.py --list
The API key is read from the config and sent only to that URL; it is never printed.
"""

import json
import os
import sys
import urllib.request

with open(os.path.expanduser("~/.claude.json")) as _fh:
    cfg = json.load(_fh)["mcpServers"]["netra-local-server"]
URL = cfg["url"]
HEADERS = {
    **cfg["headers"],
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


def post(body, session=None):
    h = dict(HEADERS)
    if session:
        h["mcp-session-id"] = session
    req = urllib.request.Request(URL, data=json.dumps(body).encode(), headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        sid = r.headers.get("mcp-session-id")
        raw = r.read().decode()
    if not raw.strip():
        return sid, None
    if raw.lstrip().startswith("{"):
        return sid, json.loads(raw)
    data = [line[5:].strip() for line in raw.splitlines() if line.startswith("data:")]
    return sid, json.loads(data[-1]) if data else None


sid, _ = post(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "loadlab", "version": "1"},
        },
    }
)
post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
tool = sys.argv[1]
args = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
if tool == "--list":
    _, res = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, sid)
    print("\n".join(t["name"] for t in res["result"]["tools"]))
    sys.exit()
_, res = post(
    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": args}}, sid
)
if "error" in res:
    print("RPC ERROR", json.dumps(res["error"]))
    sys.exit(1)
r = res["result"]
for c in r.get("content", []):
    print(c.get("text", ""))
if r.get("isError"):
    sys.exit(2)
