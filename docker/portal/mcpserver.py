"""MCP server (Streamable HTTP transport, JSON responses) over the tool registry in tools.py.

POST /mcp with a JSON-RPC request (or a batch, for 2025-03-26 clients) -> application/json.
Notifications and responses from the client -> 202. GET/DELETE /mcp -> 405 (no server-initiated
stream: every tool call completes within its request). Stateless: no Mcp-Session-Id is issued, so
any portal instance can answer any request. The caller is the user of the bearer token (oauth.py).
"""

import json

import tools

SUPPORTED = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "deephaven-questdb", "title": "Deephaven on QuestDB", "version": "1.0.0"}

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL = (
    -32700,
    -32600,
    -32601,
    -32602,
    -32603,
)


def tool_list(app):
    out = []
    for t in tools.available(app):
        out.append(
            {
                "name": t["name"],
                "title": t["title"],
                "description": t["description"],
                "inputSchema": t["input_schema"],
                "annotations": {"title": t["title"], **t["annotations"]},
            }
        )
    return out


class McpServer:
    def __init__(self, app, instructions):
        self.app = app
        self.instructions = instructions

    def handle(self, user, body):
        """(status, payload or None) for one POST body."""
        try:
            msg = json.loads(body)
        except ValueError:
            return 400, _err(None, PARSE_ERROR, "parse error")
        if isinstance(msg, list):
            if not msg:
                return 400, _err(None, INVALID_REQUEST, "empty batch")
            out = [r for r in (self._one(user, m) for m in msg) if r is not None]
            return (200, out) if out else (202, None)
        r = self._one(user, msg)
        return (200, r) if r is not None else (202, None)

    def _one(self, user, m):
        if not isinstance(m, dict) or m.get("jsonrpc") != "2.0":
            return _err(
                m.get("id") if isinstance(m, dict) else None, INVALID_REQUEST, "invalid request"
            )
        if "method" not in m:
            return None  # a response to a server request (we send none) or junk: ignore
        mid, method, params = m.get("id"), m["method"], m.get("params") or {}
        if mid is None:
            return None  # notification (initialized, cancelled, ...)
        try:
            if method == "initialize":
                want = params.get("protocolVersion")
                return _ok(
                    mid,
                    {
                        "protocolVersion": want if want in SUPPORTED else SUPPORTED[0],
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": SERVER_INFO,
                        "instructions": self.instructions(user),
                    },
                )
            if method == "ping":
                return _ok(mid, {})
            if method == "tools/list":
                return _ok(mid, {"tools": tool_list(self.app)})
            if method == "tools/call":
                name = params.get("name")
                args = params.get("arguments") or {}
                ctx = tools.Context(self.app, user, "mcp")
                # refused calls are audited too (tools.call is not reached for them)
                if name not in {t["name"] for t in tools.available(self.app)}:
                    ctx.log(name, args if isinstance(args, dict) else {}, {}, "unknown-tool")
                    return _err(mid, INVALID_PARAMS, f"unknown tool {name}")
                if not isinstance(args, dict):
                    ctx.log(name, {}, {}, "bad-arguments")
                    return _err(mid, INVALID_PARAMS, "arguments must be an object")
                res = tools.call(ctx, name, args)
                return _ok(
                    mid,
                    {
                        "content": [{"type": "text", "text": res["text"]}],
                        "isError": bool(res.get("is_error")),
                    },
                )
            if method in ("resources/list", "prompts/list", "resources/templates/list"):
                key = method.split("/")[0] if "templates" not in method else "resourceTemplates"
                return _ok(mid, {key: []})
            return _err(mid, METHOD_NOT_FOUND, f"method not found: {method}")
        except Exception as e:  # never kill the connection
            return _err(mid, INTERNAL, f"{type(e).__name__}: {e}")


def _ok(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _err(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}
