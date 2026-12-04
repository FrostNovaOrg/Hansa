#!/usr/bin/env python3
"""Ultra-thin stdlib-only Antigravity PreToolUse hook shim (<15ms).

Executed by `agy acp` from `<desk>/.agents/hooks.json` on every tool call.
Forwards the tool call payload over the local 0600 Unix domain socket RPC to the
running Hansa ACP Host Policy & Auto-Approval Engine.

Security invariants:
- If HANSA_CLASSIFIER_BYPASS=1 is set (reserved exclusively for Zero-Key `agy acp`
  internal classifier sessions), hard-DENY every tool call so a classifier session
  can never execute tools even under adversarial input.
- Fail-safe: if the RPC socket is missing, times out, or returns malformed JSON,
  never fail-open — always return `force_ask` so the Principal decides manually.
"""
from __future__ import annotations

import json
import os
import socket
import sys
from typing import Any


RPC_TIMEOUT_SEC = 22.0


def _fail_safe(reason: str) -> dict[str, Any]:
    return {"decision": "force_ask", "reason": reason}


def _rpc_timeout(env: dict[str, str] | None = None) -> float:
    e = env if env is not None else os.environ
    raw = (e.get("HANSA_HOOK_RPC_TIMEOUT") or "").strip()
    if raw:
        try:
            return max(5.0, float(raw))
        except ValueError:
            pass
    return RPC_TIMEOUT_SEC


def _call_rpc(sock_path: str, request: dict[str, Any], *, timeout_sec: float = RPC_TIMEOUT_SEC) -> dict[str, Any]:
    raw = (json.dumps(request, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout_sec)
        sock.connect(sock_path)
        sock.sendall(raw)
        sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        while True:
            buf = sock.recv(65536)
            if not buf:
                break
            chunks.append(buf)
    text = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not text:
        return _fail_safe("Hansa policy RPC returned an empty response.")
    data = json.loads(text)
    if not isinstance(data, dict) or "decision" not in data:
        return _fail_safe("Hansa policy RPC returned an invalid decision object.")
    return data


def handle_pre_tool_use(payload: dict[str, Any], env: dict[str, str] | None = None) -> dict[str, Any]:
    e = env if env is not None else os.environ
    # Classifier sessions must never execute any tools.
    if e.get("HANSA_CLASSIFIER_BYPASS") == "1":
        return {
            "decision": "deny",
            "reason": "Classifier session is strictly tool-less; all tool calls are denied.",
        }
    sock_path = (e.get("HANSA_HOOK_RPC_SOCKET") or "").strip()
    if not sock_path:
        return _fail_safe("HANSA_HOOK_RPC_SOCKET is not set; manual approval required.")
    req = {
        "event": "pre_tool_use",
        "payload": payload,
        "meta": {
            "role": (e.get("HANSA_HELPER_ROLE") or e.get("HANSA_ROLE") or "coordinator").strip().lower(),
            "helper_run_id": (e.get("HANSA_HELPER_RUN_ID") or "").strip(),
            "desk": (e.get("HANSA_DESK") or "").strip(),
            "pid": os.getpid(),
        },
    }
    try:
        return _call_rpc(sock_path, req, timeout_sec=_rpc_timeout(e))
    except Exception as exc:  # noqa: BLE001
        return _fail_safe(f"Hansa policy RPC error ({type(exc).__name__}); manual approval required.")


def main() -> int:
    event = sys.argv[1] if len(sys.argv) > 1 else "pre-tool-use"
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    if event == "pre-tool-use":
        result = handle_pre_tool_use(payload)
    else:
        result = {}
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
