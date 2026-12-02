#!/usr/bin/env python3
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
PLUGIN_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hansa.project_memory.project import get_data_root, load_config, resolve_project
from hansa.project_memory.store import apply_checkpoint, search_memory
from hansa.project_memory.trigger import get_active_conversation

SERVER_NAME = "project-memory"
SERVER_VERSION = "0.2.0"
SUPPORTED_PROTOCOL_VERSIONS = {
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
}
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "memory_save",
        "description": (
            "Save incremental cross-session memories scoped exclusively to a single project. "
            "Supports add, update (by existing ID like D-01), delete (by ID), or skip=true when nothing durable changed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {
                    "type": "string",
                    "description": "Absolute path to the project root or working directory.",
                },
                "conversation_id": {
                    "type": "string",
                    "description": "Optional conversation ID for episode provenance (auto-detected if omitted).",
                },
                "skip": {
                    "type": "boolean",
                    "description": "Set true when there are no durable new project facts to save.",
                },
                "episode_summary": {
                    "type": "string",
                    "description": "1-2 sentence summary of what was accomplished/decided (stored in L2 episodes).",
                },
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Relevant file paths touched or discussed.",
                },
                "ops": {
                    "type": "array",
                    "description": "Structured mutations to the project's L1 index.md.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "action": {
                                "type": "string",
                                "enum": ["add", "update", "delete"],
                            },
                            "section": {
                                "type": "string",
                                "enum": ["decisions", "gotchas", "preferences", "active_work"],
                            },
                            "id": {
                                "type": "string",
                                "description": "Existing item ID (e.g. D-01, W-02); required for update/delete.",
                            },
                            "text": {
                                "type": "string",
                                "description": "Concise 1-2 sentence fact; required for add/update.",
                            },
                        },
                        "required": ["action", "section"],
                    },
                },
            },
        },
    },
    {
        "name": "memory_search",
        "description": (
            "Search the current project's isolated persistent memories (both L1 index.md and L2 historical episodes via FTS5 + substring matching). "
            "Pass query='*' to inspect recent episodes and index stats."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {
                    "type": "string",
                    "description": "Absolute path to the project root or working directory.",
                },
                "query": {
                    "type": "string",
                    "description": "Keyword, phrase, or '*' for recent episodes.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of matches to return (1-30, default 5).",
                    "default": 5,
                },
            },
            "required": ["query"],
        },
    },
]


def _log(msg: str) -> None:
    try:
        log_dir = get_data_root() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        ts = dt.datetime.now(dt.timezone.utc).isoformat()
        with open(log_dir / "mcp.log", "a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def _read_message() -> Tuple[Optional[Dict[str, Any]], str]:
    """Read one JSON-RPC message (NDJSON or Content-Length framed)."""
    stdin = sys.stdin.buffer
    while True:
        line = stdin.readline()
        if not line:
            return None, "ndjson"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(b"{"):
            return json.loads(stripped.decode("utf-8")), "ndjson"
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            # Consume remaining headers until blank line
            while True:
                hdr = stdin.readline()
                if not hdr or hdr.strip() == b"":
                    break
            body = stdin.read(length)
            return json.loads(body.decode("utf-8")), "lsp"


def _write_message(msg: Dict[str, Any], mode: str = "ndjson") -> None:
    payload = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    stdout = sys.stdout.buffer
    if mode == "lsp":
        header = f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii")
        stdout.write(header + payload)
    else:
        stdout.write(payload + b"\n")
    stdout.flush()


def _handle_tool_call(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    cfg = load_config()
    raw_cwd = arguments.get("cwd") or os.environ.get("PROJECT_MEMORY_DEFAULT_CWD")
    if not raw_cwd:
        fallback = Path.cwd().resolve()
        if fallback == PLUGIN_ROOT.resolve():
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "status": "error",
                                "error": "Missing required `cwd` argument (MCP process cwd is the plugin directory). Pass the active project workspace path.",
                            },
                            ensure_ascii=False,
                        ),
                    }
                ],
                "isError": True,
            }
        raw_cwd = str(fallback)
    project = resolve_project(str(raw_cwd), config=cfg)

    if name == "memory_save":
        mode = (os.environ.get("PROJECT_MEMORY_MODE") or "full").strip().lower()
        if mode in ("readonly", "read-only", "ro", "helper", "off", "0", "false", "disabled"):
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {"status": "denied", "error": f"memory_save disabled under PROJECT_MEMORY_MODE={mode}"},
                            ensure_ascii=False,
                        ),
                    }
                ],
                "isError": True,
            }
        ops = arguments.get("ops") if isinstance(arguments.get("ops"), list) else []
        files = arguments.get("files") if isinstance(arguments.get("files"), list) else []
        summary = str(arguments.get("episode_summary") or "")
        skip = bool(arguments.get("skip", False))
        conv_id = str(
            arguments.get("conversation_id")
            or get_active_conversation(project.key)
            or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
            or ""
        )
        res = apply_checkpoint(
            project,
            ops=ops,
            episode_summary=summary,
            files=[str(f) for f in files],
            skip=skip,
            conversation_id=conv_id,
            config=cfg,
        )
        return {
            "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
            "isError": False,
        }

    if name == "memory_search":
        query = str(arguments.get("query") or "")
        limit = int(arguments.get("limit") or 5)
        res = search_memory(project, query, limit=limit)
        return {
            "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
            "isError": False,
        }

    return {
        "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
        "isError": True,
    }


def _handle_request(req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") if isinstance(req.get("params"), dict) else {}

    # Notifications have no id and require no response
    if req_id is None:
        return None

    try:
        if method == "initialize":
            client_ver = str(params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION)
            proto = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {
                        "tools": {"listChanged": False},
                    },
                    "serverInfo": {
                        "name": SERVER_NAME,
                        "version": SERVER_VERSION,
                    },
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            result = _handle_tool_call(tool_name, tool_args)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}

        if method == "resources/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}

        if method == "prompts/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    except Exception as exc:
        _log(f"method={method} error={exc}\n{traceback.format_exc()}")
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32603, "message": f"Internal error: {exc}"},
        }


def main() -> int:
    while True:
        try:
            req, mode = _read_message()
        except Exception as exc:
            _log(f"read error: {exc}")
            break
        if req is None:
            break
        resp = _handle_request(req)
        if resp is not None:
            _write_message(resp, mode=mode)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
