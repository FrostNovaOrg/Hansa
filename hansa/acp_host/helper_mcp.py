#!/usr/bin/env python3
"""Stdlib-only stdio MCP proxy exposing `hansa_helper` to the Antigravity coordinator.

Injected per-session via ACP `session/new` `mcpServers` (zero global MCP config pollution).
Forwards `hansa_helper(role, prompt, cwd?, model?, thought_level?, max_turns?)` calls over
the private 0600 Unix socket (`$HANSA_HOOK_RPC_SOCKET`) to the ACP Host's `HelperBroker`, authenticated with
the per-launch token in `$HANSA_HELPER_RPC_TOKEN` (only this server's environment has it).

Requests are read continuously; each `tools/call` runs in a worker thread, so parallel helper calls run at the same
time, and every response frame is written whole under one stdout lock. Helpers run in the background by default
(`background` omitted or true): the host answers at once with a run id and delivers the helper's final summary to the
coordinator later, as an untrusted `[hansa]` turn. `background=false` waits and returns the output inline.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

SERVER_NAME = "hansa-helper"
SERVER_VERSION = "0.1.0"
SUPPORTED_PROTOCOLS = {"2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"}
DEFAULT_PROTOCOL = "2025-03-26"
RPC_TIMEOUT_SEC = 600.0
# The host's per-launch helper RPC token: set only in this MCP server's own environment (session/new mcpServers),
# never in the agent's or its shells' environment; the host rejects a helper_call without it.
TOKEN_ENV = "HANSA_HELPER_RPC_TOKEN"
MAX_CONCURRENT_CALLS = 16  # tools/call requests running at once; further ones queue in the executor
_STDOUT_LOCK = threading.Lock()  # one response frame at a time: frames never interleave on stdout

TOOLS: list[dict[str, Any]] = [
    {
        "name": "hansa_helper",
        "description": (
            "Run one of Hansa's three isolated pseudo-subagent helpers backed by a separate "
            "Antigravity ACP session with role-specific model, thinking level, max_turns, and permissions:\n"
            "- scout: fast read-only codebase/desk reconnaissance (strictly read-only)\n"
            "- reviewer: independent read-only code/diff/report review (strictly read-only)\n"
            "- operator: host/workspace troubleshooting & setup commands (governed by auto-approval classifier)\n"
            "Helpers run in the background by default: the call returns a run_id at once and Hansa delivers the "
            "helper's final summary later as an untrusted [hansa] notification, so finish your turn instead of "
            "waiting. Pass background=false only when you need to wait for the output inline.\n"
            "The read-only scout and reviewer shells (HANSA_HELPER_BASH) allow hansa show/diff/git/status/explain "
            "and grep/find/ls/cat/head/wc, but NOT raw git commands (use hansa git or hansa diff instead); pass cwd "
            "as the desk root when the helper runs hansa diff."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "role": {
                    "type": "string",
                    "enum": ["scout", "reviewer", "operator"],
                    "description": "Which Hansa helper role to invoke.",
                },
                "prompt": {
                    "type": "string",
                    "description": "Self-contained task brief with file paths, questions, or commands to investigate.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Optional working directory (must be inside the desk or a configured lane repo).",
                },
                "model": {
                    "type": "string",
                    "description": "Optional Antigravity model override (e.g. gemini-4-hydrogen, gemini-4-neon).",
                },
                "thought_level": {
                    "type": "string",
                    "enum": ["low", "medium", "high", "xhigh"],
                    "description": "Optional thinking depth override for this helper run.",
                },
                "max_turns": {
                    "type": "integer",
                    "description": "Optional hard limit on tool calls for this helper run (1-200).",
                },
                "background": {
                    "type": "boolean",
                    "default": True,
                    "description": (
                        "Optional, default true: helpers run in the background by default and the call returns a "
                        "run_id at once; Hansa delivers the helper's final summary to this session as an untrusted "
                        "[hansa] notification when it finishes and you are idle. Finish your turn instead of "
                        "waiting. Pass background=false only when an explicit inline wait is required: the call "
                        "then blocks until the helper finishes and returns its output inline."
                    ),
                },
            },
            "required": ["role", "prompt"],
        },
    }
]


def _read_message() -> tuple[dict[str, Any] | None, str]:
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
            while True:
                hdr = stdin.readline()
                if not hdr or hdr.strip() == b"":
                    break
            body = stdin.read(length)
            return json.loads(body.decode("utf-8")), "lsp"


def _write_message(msg: dict[str, Any], mode: str = "ndjson") -> None:
    payload = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    frame = f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload if mode == "lsp" else payload + b"\n"
    with _STDOUT_LOCK:
        stdout = sys.stdout.buffer
        stdout.write(frame)
        stdout.flush()


def _call_broker(arguments: dict[str, Any]) -> dict[str, Any]:
    sock_path = (os.environ.get("HANSA_HOOK_RPC_SOCKET") or "").strip()
    if not sock_path:
        return {
            "content": [{"type": "text", "text": "Error: HANSA_HOOK_RPC_SOCKET is not set."}],
            "isError": True,
        }
    token = (os.environ.get(TOKEN_ENV) or "").strip()
    if not token:
        return {
            "content": [{"type": "text", "text": f"Error: {TOKEN_ENV} is not set."}],
            "isError": True,
        }
    req = {"event": "helper_call", "arguments": arguments, "token": token}
    raw = (json.dumps(req, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(RPC_TIMEOUT_SEC)
            s.connect(sock_path)
            s.sendall(raw)
            s.shutdown(socket.SHUT_WR)
            chunks: list[bytes] = []
            while True:
                buf = s.recv(65536)
                if not buf:
                    break
                chunks.append(buf)
        resp = json.loads(b"".join(chunks).decode("utf-8", errors="replace").strip() or "{}")
    except Exception as exc:  # noqa: BLE001
        return {
            "content": [{"type": "text", "text": f"Helper broker RPC error: {type(exc).__name__}: {exc}"}],
            "isError": True,
        }

    if not resp.get("ok"):
        return {
            "content": [{"type": "text", "text": str(resp.get("error") or "Helper call failed.")}],
            "isError": True,
        }
    if resp.get("background") is True:
        role = resp.get("role")
        text = (
            f"[hansa_helper:{role} | background | run_id={resp.get('run_id')} | model={resp.get('model')} "
            f"| thought={resp.get('thought_level') or 'default'}]\n\n"
            f"The {role} helper is running in the background (run_id={resp.get('run_id')}). Hansa will deliver its "
            "final summary to this session as an untrusted [hansa] notification when it finishes; finish your "
            "turn instead of waiting or polling for it."
        )
        return {"content": [{"type": "text", "text": text}], "isError": False}
    header = (
        f"[hansa_helper:{resp.get('role')} | model={resp.get('model')} "
        f"| thought={resp.get('thought_level') or 'default'} | calls={resp.get('tool_calls')} "
        f"| {resp.get('duration_ms')}ms]\n\n"
    )
    return {
        "content": [{"type": "text", "text": header + str(resp.get("output") or "")}],
        "isError": False,
    }


def _handle_request(req: dict[str, Any]) -> dict[str, Any] | None:
    req_id = req.get("id")
    if req_id is None:
        return None
    method = req.get("method")
    params = req.get("params") if isinstance(req.get("params"), dict) else {}

    if method == "initialize":
        cver = str(params.get("protocolVersion") or DEFAULT_PROTOCOL)
        proto = cver if cver in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if name != "hansa_helper":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True},
            }
        return {"jsonrpc": "2.0", "id": req_id, "result": _call_broker(args)}
    if method in ("resources/list", "prompts/list"):
        key = "resources" if method == "resources/list" else "prompts"
        return {"jsonrpc": "2.0", "id": req_id, "result": {key: []}}
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def _run_tool_call(req: dict[str, Any], mode: str) -> None:
    """One tools/call in a worker thread: always answers its own id, never raises."""
    try:
        resp = _handle_request(req)
    except Exception as exc:  # noqa: BLE001 - an internal error answers the call instead of dropping it
        resp = {
            "jsonrpc": "2.0",
            "id": req.get("id"),
            "error": {"code": -32603, "message": f"Internal error: {type(exc).__name__}"},
        }
    if resp is None:
        return
    try:
        _write_message(resp, mode=mode)
    except (OSError, ValueError):  # the client went away
        pass


def main() -> int:
    """Read requests until EOF; tools/call runs concurrently, the rest is answered inline. At EOF the calls still
    running finish and answer before the process exits."""
    executor = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_CALLS, thread_name_prefix="hansa-helper-call")
    try:
        while True:
            try:
                req, mode = _read_message()
            except Exception:
                break
            if req is None:
                break
            if not isinstance(req, dict):
                continue
            if req.get("method") == "tools/call" and req.get("id") is not None:
                executor.submit(_run_tool_call, req, mode)
                continue
            resp = _handle_request(req)
            if resp is not None:
                try:
                    _write_message(resp, mode=mode)
                except (OSError, ValueError):
                    break
    finally:
        executor.shutdown(wait=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
