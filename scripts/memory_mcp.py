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

import loop_evaluator  # noqa: E402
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
    {
        "name": "loops_list",
        "description": (
            "List Open Loops with evaluator status (needs_confirm, auto_closed, open, snoozed, done), "
            "probe traces, confidence scores, and 7-day closure velocity."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "description": "Filter status: all, needs_confirm, auto_closed, open, snoozed, done",
                    "default": "all",
                }
            },
        },
    },
    {
        "name": "loops_resolve",
        "description": (
            "Resolve an Open Loop after explicit user confirmation: confirm (check off [x] & log), "
            "close_manual (check off [x] & log), keep_open (dismiss suggestion until newer evidence), "
            "snooze (hide suggestion for snooze_days), or undo (revert [x] -> [ ] and disable auto-close probe)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "loop_id": {"type": "string", "description": "Stable loop_id from loops_list"},
                "action": {
                    "type": "string",
                    "enum": ["confirm", "close_manual", "keep_open", "snooze", "undo"],
                    "description": "Resolution action to apply",
                },
                "note": {"type": "string", "description": "Optional short outcome note for memory/log.md", "default": ""},
                "snooze_days": {"type": "integer", "description": "Days to snooze (when action=snooze)", "default": 3},
            },
            "required": ["loop_id", "action"],
        },
    },
    {
        "name": "loops_suggest_close",
        "description": (
            "Propose a Suggested Closure for an Open Loop when conversation evidence indicates it may be done. "
            "Never silently closes the loop; marks it needs_confirm for user approval."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "loop_id": {"type": "string", "description": "Stable loop_id from loops_list"},
                "confidence": {"type": "number", "description": "Confidence between 0.0 and 1.0", "default": 0.8},
                "rationale": {"type": "string", "description": "Why this loop appears closed"},
                "proof_tag": {"type": "string", "description": "Short tag e.g. CHAT_SIGNAL", "default": "CHAT_SIGNAL"},
                "evidence_detail": {"type": "string", "description": "Specific quote or signal supporting the suggestion", "default": ""},
            },
            "required": ["loop_id", "rationale"],
        },
    },
    {
        "name": "loops_split",
        "description": (
            "Split a partially completed Open Loop into a closed [x] item (logged to memory/log.md) "
            "and a new [ ] follow-up Open Loop for the remaining work."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "loop_id": {"type": "string", "description": "Stable loop_id from loops_list"},
                "completed_part": {"type": "string", "description": "Description of the completed portion"},
                "remaining_part": {"type": "string", "description": "Description of the remaining follow-up loop"},
            },
            "required": ["loop_id", "completed_part", "remaining_part"],
        },
    },
    {
        "name": "loops_evaluate",
        "description": "Run an on-demand Open-Loop Sweep (deterministic probes + heuristic suggestions).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run": {"type": "boolean", "description": "Preview without writing changes", "default": False}
            },
        },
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
    elif name == "loops_list":
        result = loop_evaluator.get_loops_dashboard(status_filter=str(arguments.get("status", "all")))
    elif name == "loops_resolve":
        result = loop_evaluator.resolve_loop(
            loop_id=str(arguments["loop_id"]),
            action=str(arguments["action"]),
            note=str(arguments.get("note", "")),
            snooze_days=int(arguments.get("snooze_days", loop_evaluator.DEFAULT_SNOOZE_DAYS)),
        )
    elif name == "loops_suggest_close":
        result = loop_evaluator.suggest_close_loop(
            loop_id=str(arguments["loop_id"]),
            confidence=float(arguments.get("confidence", 0.8)),
            rationale=str(arguments["rationale"]),
            proof_tag=str(arguments.get("proof_tag", "CHAT_SIGNAL")),
            evidence_detail=str(arguments.get("evidence_detail", "")),
        )
    elif name == "loops_split":
        result = loop_evaluator.split_loop(
            loop_id=str(arguments["loop_id"]),
            completed_part=str(arguments["completed_part"]),
            remaining_part=str(arguments["remaining_part"]),
        )
    elif name == "loops_evaluate":
        result = loop_evaluator.run_sweep(trigger="mcp", dry_run=bool(arguments.get("dry_run", False)))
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
