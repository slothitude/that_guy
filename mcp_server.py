#!/usr/bin/env python3
"""that_guy MCP server — websearch + fetch as an MCP tool server.

Transport: MCP Streamable HTTP (JSON-RPC over POST /mcp), spec-compliant:
- Accept: application/json, text/event-stream on every response
- Mcp-Session-Id issued on initialize, echoed accepted on later calls
- notifications (no id) -> HTTP 202 with empty body
- graceful empty results for resources/prompts probes (Claude Desktop
  asks for these on connect)

Tools:
  websearch {query, max_results?} -> formatted results with URLs
  fetch     {url, max_chars?}     -> page as markdown (jina-reader)

Backed by the LAN SearXNG (search) and jina-reader (fetch) on this host.
Stdlib only. Env: MCP_BIND (default 0.0.0.0:8897),
MCP_SEARXNG (default http://127.0.0.1:8896/search),
MCP_JINA (default http://127.0.0.1:8899/), MCP_LOG (log path).
"""

import json
import os
import threading
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SEARCH_URL = os.environ.get("MCP_SEARXNG", "http://127.0.0.1:8896/search")
READER_URL = os.environ.get("MCP_JINA", "http://127.0.0.1:8899/")
LOG_PATH = os.environ.get("MCP_LOG", "")
SESSION_ID = "mcp-" + uuid.uuid4().hex[:16]

TOOLS = [
    {"name": "websearch",
     "description": "Search the web via SearXNG. Returns numbered results "
                    "with title, URL and snippet.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string"},
         "max_results": {"type": "integer", "default": 5}},
         "required": ["query"]}},
    {"name": "fetch",
     "description": "Fetch a URL and return the page content as markdown "
                    "(via jina-reader).",
     "inputSchema": {"type": "object", "properties": {
         "url": {"type": "string"},
         "max_chars": {"type": "integer", "default": 6000}},
         "required": ["url"]}},
]

_lock = threading.Lock()


def log(msg):
    line = "[mcp] " + msg
    print(line, flush=True)
    if LOG_PATH:
        with _lock:
            try:
                with open(LOG_PATH, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass


def _http_get(url, timeout=30, accept="application/json"):
    req = urllib.request.Request(url, headers={"Accept": accept})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode(errors="replace"), r.headers.get("Content-Type", "")


def _get_json(url, timeout=30):
    body, _ = _http_get(url, timeout=timeout, accept="application/json")
    return json.loads(body)


def tool_websearch(args):
    query = str(args.get("query") or "").strip()
    n = max(1, min(10, int(args.get("max_results") or 5)))
    if not query:
        return "error: empty query"
    d = _get_json(SEARCH_URL + "?format=json&q="
                  + urllib.parse.quote(query) + "&language=en")
    results = d.get("results") or []
    if not results:
        unresp = ", ".join(u[0] for u in (d.get("unresponsive_engines") or []))
        return ("No results. Unresponsive engines: " + unresp) if unresp \
            else "No results."
    lines = []
    for i, res in enumerate(results[:n], 1):
        lines.append("{}. {}\n   {}\n   {}".format(
            i, res.get("title") or "(untitled)", res.get("url") or "",
            (res.get("content") or "")[:300]))
    return "\n\n".join(lines)


def tool_fetch(args):
    url = str(args.get("url") or "").strip()
    max_chars = max(200, min(20000, int(args.get("max_chars") or 6000)))
    body, _ = _http_get(READER_URL.rstrip("/") + "/" + url, timeout=60,
                        accept="text/plain")
    return body[:max_chars]


def call_tool(name, args):
    if name == "websearch":
        return tool_websearch(args)
    if name == "fetch":
        return tool_fetch(args)
    raise KeyError(name)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _json(self, code, payload):
        self._respond(code, json.dumps(payload, ensure_ascii=False).encode())

    def _respond(self, code, body_bytes, content_type="application/json",
                 session=False):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept", "application/json, text/event-stream")
        if session:
            self.send_header("Mcp-Session-Id", SESSION_ID)
        self.send_header("Content-Length", str(len(body_bytes)))
        self.end_headers()
        if body_bytes:
            self.wfile.write(body_bytes)

    def _rpc_result(self, rpc_id, result):
        return {"jsonrpc": "2.0", "id": rpc_id, "result": result}

    def _rpc_error(self, rpc_id, code, message):
        return {"jsonrpc": "2.0", "id": rpc_id,
                "error": {"code": code, "message": message}}

    def do_GET(self):
        # no server-initiated SSE streams offered -> method not allowed
        self._respond(405, json.dumps({"jsonrpc": "2.0", "id": None,
            "error": {"code": -32601,
                      "message": "GET streams not offered; POST JSON-RPC"}})
            .encode())

    def do_POST(self):
        if self.path.split("?")[0] not in ("/mcp", "/"):
            return self._respond(404, json.dumps(
                {"jsonrpc": "2.0", "id": None,
                 "error": {"code": -32601, "message": "not found"}}).encode())
        try:
            length = int(self.headers.get("Content-Length") or 0)
            rpc = json.loads(self.rfile.read(length) or b"{}")
        except Exception as e:
            body = json.dumps({"jsonrpc": "2.0", "id": None,
                "error": {"code": -32700,
                          "message": "parse error: " + str(e)}}).encode()
            return self._respond(400, body)
        method = rpc.get("method") or ""
        rpc_id = rpc.get("id")
        log("POST " + method + " id=" + repr(rpc_id))

        # notifications (no id): acknowledge with 202 + empty body
        if rpc_id is None:
            self._respond(202, b"", session=True)
            return

        if method == "initialize":
            requested = (rpc.get("params") or {}).get(
                "protocolVersion", "2025-03-26")
            result = {
                "protocolVersion": requested,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "logging": {},
                },
                "serverInfo": {"name": "that-guy-websearch",
                               "version": "1.0.0"},
            }
            self._respond(200, json.dumps(
                self._rpc_result(rpc_id, result), ensure_ascii=False
            ).encode(), session=True)
            return

        if method == "ping":
            return self._json(200, self._rpc_result(rpc_id, {}))

        if method == "tools/list":
            return self._json(200, self._rpc_result(rpc_id, {"tools": TOOLS}))

        if method == "tools/call":
            params = rpc.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}
            if not isinstance(name, str) or not name:
                return self._json(200, self._rpc_result(rpc_id, {
                    "content": [{"type": "text", "text": "missing tool name"}],
                    "isError": True}))
            log("tool call: " + name + " " + json.dumps(args)[:200])
            try:
                text = call_tool(name, args)
            except KeyError:
                return self._json(200, self._rpc_result(rpc_id, {
                    "content": [{"type": "text",
                                 "text": "unknown tool: " + name}],
                    "isError": True}))
            except Exception as e:
                return self._json(200, self._rpc_result(rpc_id, {
                    "content": [{"type": "text",
                                 "text": "tool failed: " + type(e).__name__
                                 + ": " + str(e)}],
                    "isError": True}))
            return self._json(200, self._rpc_result(rpc_id, {
                "content": [{"type": "text", "text": text}],
                "isError": False}))

        if method in ("resources/list", "prompts/list", "resources/templates"):
            empty = "prompts" if method == "prompts/list" else \
                ("resources" if "templates" not in method else
                 "resourceTemplates")
            return self._json(200, self._rpc_result(rpc_id, {empty: []}))

        if method.startswith("notifications/"):
            return self._respond(202, b"")

        return self._json(200, self._rpc_error(rpc_id, -32601,
                                               "method not found: " + method))

    def log_message(self, fmt, *args):
        pass


def call_tool(name, args):
    if name == "websearch":
        return tool_websearch(args)
    if name == "fetch":
        return tool_fetch(args)
    raise KeyError(name)


def tool_websearch(args):
    query = str(args.get("query") or "").strip()
    n = max(1, min(10, int(args.get("max_results") or 5)))
    if not query:
        return "error: empty query"
    d = _get_json(SEARCH_URL + "?format=json&q="
                  + urllib.parse.quote(query) + "&language=en")
    results = d.get("results") or []
    if not results:
        unresp = ", ".join(u[0] for u in (d.get("unresponsive_engines") or []))
        return ("No results. Unresponsive engines: " + unresp) if unresp \
            else "No results."
    lines = []
    for i, res in enumerate(results[:n], 1):
        lines.append("{}. {}\n   {}\n   {}".format(
            i, res.get("title") or "(untitled)", res.get("url") or "",
            (res.get("content") or "")[:300]))
    return "\n\n".join(lines)


def tool_fetch(args):
    url = str(args.get("url") or "").strip()
    max_chars = max(200, min(20000, int(args.get("max_chars") or 6000)))
    body, _ = _http_get(READER_URL.rstrip("/") + "/" + url, timeout=60,
                        accept="text/plain")
    return body[:max_chars]


def main():
    bind = os.environ.get("MCP_BIND", "0.0.0.0:8897")
    host, _, port = bind.rpartition(":")
    srv = ThreadingHTTPServer((host or "0.0.0.0", int(port)), Handler)
    log("that-guy websearch/fetch MCP on " + bind
        + " (searxng " + SEARCH_URL + ", jina " + READER_URL + ")")
    srv.serve_forever()


if __name__ == "__main__":
    main()
