#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any, BinaryIO, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
MODULE_DIR = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hansa import session_value  # noqa: E402
from hansa.project_memory.project import (  # noqa: E402
    ALLOWED_ROOTS_ENV,
    DEFAULT_CWD_ENV,
    allowed_roots_from_env,
    load_config,
    path_within_roots,
    resolve_project,
)
from hansa.project_memory.store import (  # noqa: E402
    MAX_EPISODE_FILES, MAX_EPISODE_SUMMARY_BYTES, IndexReadError, append_log, apply_checkpoint, search_memory,
)
from hansa.project_memory.trigger import get_active_conversation, save_origin_for  # noqa: E402

MAX_MESSAGE_BYTES = 8 * 1024 * 1024
MAX_LINE_BYTES = 1024 * 1024


class _ParseError(Exception):
    """A framing or JSON-RPC error. Stop when the next frame cannot be located."""

    def __init__(self, message: str, mode: str, code: int = -32700, *, stop: bool = False) -> None:
        super().__init__(message)
        self.mode = mode
        self.code = code
        self.stop = stop


def _memory_mode() -> str:
    """'full', 'readonly' or 'off' from PROJECT_MEMORY_MODE (same vocabulary as agy_hook)."""
    raw = (os.environ.get("PROJECT_MEMORY_MODE") or "full").strip().lower()
    if raw in ("off", "0", "false", "disabled"):
        return "off"
    if raw in ("readonly", "read-only", "ro", "helper"):
        return "readonly"
    return "full"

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
                    "description": f"1-2 sentence summary for the L2 episode, up to {MAX_EPISODE_SUMMARY_BYTES} UTF-8 bytes.",
                },
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": MAX_EPISODE_FILES,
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
    append_log("mcp.log", msg)


def _read_line(stdin: BinaryIO, mode: str) -> bytes:
    line = stdin.readline(MAX_LINE_BYTES + 2)  # room for CRLF
    ending = 2 if line.endswith(b"\r\n") else int(line.endswith(b"\n"))
    if len(line) - ending > MAX_LINE_BYTES:
        message = f"Request line exceeds {MAX_LINE_BYTES} bytes."
        if mode == "ndjson" and line.lstrip().lower().startswith(b"content-length:"):
            # Its body may contain newlines. Never dispatch it as a new request.
            raise _ParseError(message, "lsp", stop=True)
        while line and not line.endswith(b"\n"):
            line = stdin.readline(MAX_LINE_BYTES)
        raise _ParseError(message, mode)
    return line


def _read_message() -> Tuple[Optional[Dict[str, Any]], str]:
    """Read one JSON-RPC message (NDJSON or Content-Length framed)."""
    stdin = sys.stdin.buffer
    while True:
        line = _read_line(stdin, "ndjson")
        if not line:
            return None, "ndjson"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            try:
                length = int(stripped.split(b":", 1)[1].strip())
            except ValueError:
                raise _ParseError("invalid Content-Length header", "lsp") from None
            # Consume remaining headers until blank line
            header_error = None
            while True:
                try:
                    hdr = _read_line(stdin, "lsp")
                except _ParseError as exc:
                    header_error = exc
                    continue
                if not hdr or hdr.strip() == b"":
                    break
            if length < 0 or length > MAX_MESSAGE_BYTES:
                raise _ParseError("Content-Length out of range", "lsp")
            body = stdin.read(length)
            if header_error:
                raise header_error
            return _decode_message(body, "lsp"), "lsp"
        # Any other non-blank line is one NDJSON message (malformed ones get a parse error reply).
        return _decode_message(stripped, "ndjson"), "ndjson"


def _decode_message(raw: bytes, mode: str) -> Dict[str, Any]:
    try:
        msg = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise _ParseError(f"Parse error: {exc}", mode) from None
    if not isinstance(msg, dict):
        raise _ParseError("Invalid Request: expected a JSON object", mode, code=-32600)
    return msg


def _write_message(msg: Dict[str, Any], mode: str = "ndjson") -> None:
    payload = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    stdout = sys.stdout.buffer
    if mode == "lsp":
        header = f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii")
        stdout.write(header + payload)
    else:
        stdout.write(payload + b"\n")
    stdout.flush()


def _error_result(status: str, error: str) -> Dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps({"status": status, "error": error}, ensure_ascii=False),
            }
        ],
        "isError": True,
    }


def _resolve_tool_cwd(arguments: Dict[str, Any]) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Pick the project cwd for a tool call; (cwd, None) or (None, error_result).

    F-06: the cwd (given or defaulted) must resolve, with symlinks followed, to a path at or under
    one of the allowed roots: HANSA_MEMORY_ALLOWED_ROOTS when set, else PROJECT_MEMORY_DEFAULT_CWD
    (the desk, for the coordinator). Anything else is refused, including a sibling git worktree
    that happens to share the same memory store."""
    given = arguments.get("cwd")
    if given is not None and not isinstance(given, str):
        return None, _error_result("error", "`cwd` must be a string path.")
    raw_cwd = (given or "").strip() or (os.environ.get(DEFAULT_CWD_ENV) or "").strip()
    roots = allowed_roots_from_env()
    if not raw_cwd:
        fallback = Path.cwd().resolve()
        if fallback == MODULE_DIR.resolve():
            return None, _error_result(
                "error",
                "Missing required `cwd` argument (MCP process cwd is the project-memory package directory). "
                "Pass the active project workspace path.",
            )
        raw_cwd = str(fallback)
    if "\x00" in raw_cwd:
        return None, _error_result("error", "`cwd` contains a NUL byte.")
    if roots:
        pinned = path_within_roots(raw_cwd, roots)
        if pinned is None:
            return None, _error_result(
                "denied",
                f"`cwd` is outside the allowed project-memory roots ({ALLOWED_ROOTS_ENV}, "
                f"else {DEFAULT_CWD_ENV}).",
            )
        return str(pinned), None
    return raw_cwd, None


def _int_arg(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _handle_tool_call(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    if name not in ("memory_save", "memory_search"):
        return {
            "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
            "isError": True,
        }
    if name == "memory_save" and _memory_mode() != "full":
        mode = (os.environ.get("PROJECT_MEMORY_MODE") or "").strip().lower()
        return _error_result("denied", f"memory_save disabled under PROJECT_MEMORY_MODE={mode}")

    cfg = load_config()
    raw_cwd, err = _resolve_tool_cwd(arguments)
    if err is not None:
        return err
    project = resolve_project(str(raw_cwd), config=cfg)

    if name == "memory_save":
        ops = arguments.get("ops") if isinstance(arguments.get("ops"), list) else []
        files = arguments.get("files") if isinstance(arguments.get("files"), list) else []
        summary = str(arguments.get("episode_summary") or "")
        skip = bool(arguments.get("skip", False))
        known_conv = str(
            get_active_conversation(project.key)
            or session_value("ANTIGRAVITY_CONVERSATION_ID")  # kept by hansa/__init__.py, not in os.environ
            or ""
        )
        conv_id = str(arguments.get("conversation_id") or known_conv)
        # the kind of turn the items are saved on comes from the session's own runtime state, never from an
        # argument the model chose
        try:
            origin = save_origin_for(known_conv)
        except (OSError, ValueError):
            origin = "unknown"
        try:
            res = apply_checkpoint(
                project,
                ops=ops,
                episode_summary=summary,
                files=files,
                skip=skip,
                conversation_id=conv_id,
                config=cfg,
                origin=origin,
            )
        except IndexReadError as exc:
            return _error_result("refused", exc.strerror)
        return {
            "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
            "isError": res.get("status") == "refused",
        }

    query = arguments.get("query")
    query = query if isinstance(query, str) else ""
    limit = max(1, min(_int_arg(arguments.get("limit"), 5) or 5, 30))
    res = search_memory(project, query, limit=limit)
    return {
        "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
        "isError": False,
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
        except _ParseError as exc:
            # PM: a malformed line must not take the server down; answer per JSON-RPC and go on.
            _log(f"parse error: {exc}")
            _write_message(
                {"jsonrpc": "2.0", "id": None, "error": {"code": exc.code, "message": str(exc)[:300]}},
                mode=exc.mode,
            )
            if exc.stop:
                break
            continue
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
