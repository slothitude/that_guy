#!/usr/bin/env python3
"""that_guy MCP server — websearch + fetch as an MCP tool server.

Transport: MCP Streamable HTTP (JSON-RPC over POST /mcp). Claude Desktop
adds it as a custom connector (http://<lappy>:8897/mcp); any MCP client
speaks to it directly. Backed by the LAN SearXNG (search) and jina-reader
(fetch) on this same host — the house search stack.

Tools:
  websearch {query, max_results?} -> formatted results with URLs
  fetch     {url, max_chars?}     -> page as markdown (jina-reader)

Stdlib only. Env: MCP_BIND (default 0.0.0.0:8897),
MCP_SEARXNG (default http://127.0.0.1:8896/search),
MCP_JINA (default http://127.0.0.1:8899/).
"""

import json
import os
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SEARCH_URL = os.environ.get("MCP_SEARXNG", "http://127.0.0.1:8896/search")
READER_URL = os.environ.get("MCP_JINA", "http://127.0.0.1:8899/")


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


class Handler(BaseHTTPRequestHandler):
    def _json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _rpc_result(self, rpc_id, result):
        return {"jsonrpc": "2.0", "id": rpc_id, "result": result}

    def do_GET(self):
        if self.path.split("?")[0] in ("/mcp", "/"):
            self._json(405, {"error": "POST JSON-RPC to /mcp"})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path.split("?")[0] not in ("/mcp", "/"):
            return self._json(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            rpc = json.loads(self.rfile.read(length) or b"{}")
        except Exception as e:
            return self._json(400, {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32700,
                          "message": "parse error: " + str(e)}})
        method = rpc.get("method") or ""
        rpc_id = rpc.get("id")
        if method == "initialize":
            return self._json(200, self._rpc_result(rpc_id, {
                "protocolVersion": (rpc.get("params") or {}).get(
                    "protocolVersion", "2025-03-26"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "that-guy-websearch",
                               "version": "1.0.0"}}))
        if method == "notifications/initialized":
            return self._json(202, {})
        if method == "tools/list":
            return self._json(200, self._rpc_result(rpc_id, {"tools": TOOLS}))
        if method == "tools/call":
            params = rpc.get("params") or {}
            name = params.get("name") or ""
            args = params.get("arguments") or {}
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
        if method == "ping":
            return self._json(200, self._rpc_result(rpc_id, {}))
        if rpc_id is not None:
            return self._json(200, self._rpc_result(rpc_id, {}))
        return self._json(202, {})

    def log_message(self, fmt, *args):
        pass


def main():
    bind = os.environ.get("MCP_BIND", "0.0.0.0:8897")
    host, _, port = bind.rpartition(":")
    srv = ThreadingHTTPServer((host or "0.0.0.0", int(port)), Handler)
    print("[mcp] that-guy websearch/fetch MCP on " + bind
          + " (searxng " + SEARCH_URL + ", jina " + READER_URL + ")", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
