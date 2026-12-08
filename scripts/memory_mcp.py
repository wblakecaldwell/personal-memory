#!/usr/bin/env python3
"""
Zero-dependency stdio JSON-RPC 2.0 MCP Server (protocol 2024-11-05)
wrapping scripts/memory_store.py.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import memory_store  # noqa: E402

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "personal-memory", "version": "1.0.0"}

TOOLS = [
    {
        "name": "memory_search",
        "description": (
            "Search the user's private personal memory vault (hybrid vector + SQLite FTS5 + recency). "
            "Only call inside the private memory vault workspace or when the user explicitly asks."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Natural language search query"},
                "k": {"type": "integer", "description": "Number of results to return", "default": 6},
                "topic": {"type": "string", "description": "Optional topic filter (e.g. projects, interests, log, open-loops)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_add",
        "description": "Add a durable fact or decision to the private personal memory store (with same-topic cosine deduplication).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Fact or decision to remember"},
                "topic": {"type": "string", "description": "Topic bucket", "default": "general"},
                "source": {"type": "string", "description": "Origin tag", "default": "chat"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "memory_condense",
        "description": "Find tight complete-linkage clusters of similar memories and condense them (or preview with dry_run=true).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sim_threshold": {"type": "number", "default": memory_store.DEFAULT_CONDENSE_THRESHOLD},
                "min_cluster_size": {"type": "integer", "default": 3},
                "dry_run": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "memory_stats",
        "description": "Return active/archived memory counts, topic breakdown, DB size, and active embedding backend.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _write_response(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def _handle_tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "memory_search":
        result = memory_store.search_memories(
            query=str(arguments["query"]),
            k=int(arguments.get("k", 6)),
            topic=arguments.get("topic"),
        )
    elif name == "memory_add":
        result = memory_store.add_memory(
            text=str(arguments["text"]),
            topic=str(arguments.get("topic", "general")),
            source=str(arguments.get("source", "chat")),
        )
    elif name == "memory_condense":
        result = memory_store.condense_clusters(
            sim_threshold=float(arguments.get("sim_threshold", memory_store.DEFAULT_CONDENSE_THRESHOLD)),
            min_cluster_size=int(arguments.get("min_cluster_size", 3)),
            dry_run=bool(arguments.get("dry_run", False)),
        )
    elif name == "memory_stats":
        result = memory_store.get_stats()
    else:
        raise ValueError(f"Unknown tool: {name}")

    return {"content": [{"type": "text", "text": json.dumps(result, indent=2)}]}


def handle_request(req: dict[str, Any]) -> dict[str, Any] | None:
    req_id = req.get("id")
    method = req.get("method", "")
    params = req.get("params") or {}

    if req_id is None and method.startswith("notifications/"):
        return None

    try:
        if method == "initialize":
            result = {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            result = _handle_tool_call(params.get("name", ""), params.get("arguments") or {})
        else:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        return {"jsonrpc": "2.0", "id": req_id, "result": result}
    except Exception as exc:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32000, "message": str(exc)},
        }


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            _write_response(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            )
            continue
        resp = handle_request(req)
        if resp is not None:
            _write_response(resp)


if __name__ == "__main__":
    main()
