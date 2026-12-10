#!/usr/bin/env python3
"""Ultra-thin stdlib-only Antigravity PreToolUse / PreInvocation hook shim (<15ms).

Executed by `agy acp` from `<desk>/.agents/hooks.json` on every tool call.
Forwards the tool call payload over the local 0600 Unix domain socket RPC to the
running Hansa ACP Host Policy & Auto-Approval Engine.

Security invariants:
- If HANSA_CLASSIFIER_BYPASS=1 is set (reserved exclusively for Zero-Key `agy acp`
  internal classifier sessions), hard-DENY every tool call so a classifier session
  can never execute tools even under adversarial input.
- Fail-closed and never blocking: if the RPC socket is missing, the connection fails, the
  call times out, or the reply is empty, malformed, an `{"error": ...}` object, or carries any
  decision other than `auto_approve` / `deny`, return `deny` with the reason. Hansa coordinator
  mode never falls back to an interactive manual-approval prompt (`force_ask`).
- The hook socket serves policy decisions only (`pre_tool_use`); the shim never carries the helper RPC
  token, and principal-only controls are not reachable over this socket at all.
- The socket timeout (RPC_TIMEOUT_SEC, 55s) stays strictly above the Auto-Approval service's
  total per-call deadline (`timeout_ms`, 45s by default), so the service always answers first.

PreInvocation (`pre-invocation`, mid-turn principal steering before each model call):
- Antigravity's PostToolUse honours only `overwriteResult` (never `injectSteps`); PreInvocation fires before
  every model call and does honour `injectSteps`, so steering rides PreInvocation.
- Fail-open and never blocking: a classifier session, a missing socket, a connect/timeout/JSON/RPC error,
  a reply that is not valid UTF-8, or any reply that is not a well-formed `injectSteps` list returns `{}`
  (no injection). The RPC has one wall-clock deadline (PRE_INVOCATION_TIMEOUT_SEC) across connect, send and
  every read, so a slow or dribbling host never stalls a model call past it.
- Only `{"injectSteps": [{"systemMessage": {"systemMessage": str}}, ...]}` is ever forwarded, rebuilt
  field by field; any other key (terminationBehavior, userMessage, errorMessage, ...) is dropped.
- The retired `post-tool-use` argument is no longer handled and returns `{}`.

Project-memory checkpoint (`confirm_memory_checkpoint`, called by project_memory/agy_hook.py's Stop hook in agy's
environment, not a hooks.json entry of its own):
- Before the Stop hook continues a principal turn with a checkpoint, it tells the host (`memory_checkpoint`). Only a
  reply of exactly `{"ok": true}` confirms; the host then judges the rest of that turn as the memory flush (the
  project-memory tools only). Anything else (no socket, a classifier session, an error, a refusal, a reply after
  MEMORY_CHECKPOINT_TIMEOUT_SEC) is no confirmation, and the hook asks for no checkpoint. The notice can only narrow
  what the turn may do, never widen it.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
from typing import Any


RPC_TIMEOUT_SEC = 55.0
VALID_DECISIONS = ("auto_approve", "deny")
# PreInvocation steering RPC: total deadline (the hooks.json entry's own timeout is 5s too); fail-open on expiry
PRE_INVOCATION_TIMEOUT_SEC = 5.0
# A reply larger than this is refused (the largest steering reply is 16 texts of 16,000 characters)
MAX_REPLY_BYTES = 4 * 1024 * 1024
# Project-memory checkpoint notice: total deadline (the Stop hook's own hooks.json timeout is 10s)
MEMORY_CHECKPOINT_TIMEOUT_SEC = 3.0


def _fail_safe(reason: str) -> dict[str, Any]:
    """Fail-closed decision: deny the tool call and tell the model why (never an interactive ask)."""
    return {
        "decision": "deny",
        "reason": f"{reason} The tool call was denied (fail-closed); retry shortly or continue other safe work.",
    }


def _rpc_timeout(env: dict[str, str] | None = None) -> float:
    e = env if env is not None else os.environ
    raw = (e.get("HANSA_HOOK_RPC_TIMEOUT") or "").strip()
    if raw:
        try:
            return max(RPC_TIMEOUT_SEC, float(raw))
        except ValueError:
            pass
    return RPC_TIMEOUT_SEC


def _remaining(deadline: float) -> float:
    """Seconds left before deadline (time.monotonic); raises socket.timeout once it has passed."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise socket.timeout("Hansa hook RPC deadline passed")
    return left


def _roundtrip(sock_path: str, request: dict[str, Any], *, timeout_sec: float, errors: str = "replace") -> str:
    """Send one JSON line over the Unix socket and return the stripped reply text (raises on any socket error).

    timeout_sec bounds the whole round trip (one monotonic deadline set before connect), not each socket call:
    every connect, send and read gets only the time still left, so a chunked or slow reply cannot outlast it.
    Reading stops at the reply's newline (or at EOF), so a host that is slow to close never holds the hook.
    errors="strict" makes a reply that is not valid UTF-8 raise UnicodeDecodeError instead of being patched."""
    deadline = time.monotonic() + timeout_sec
    raw = (json.dumps(request, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(_remaining(deadline))
        sock.connect(sock_path)
        sock.settimeout(_remaining(deadline))
        sock.sendall(raw)
        sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        total = 0
        while True:
            sock.settimeout(_remaining(deadline))
            buf = sock.recv(65536)
            if not buf:
                break
            total += len(buf)
            if total > MAX_REPLY_BYTES:
                raise ValueError("Hansa hook RPC reply is too large")
            chunks.append(buf)
            if b"\n" in buf:
                break  # the reply is one JSON line: done at its newline, without waiting for the host's EOF
    return b"".join(chunks).decode("utf-8", errors=errors).strip()


def _call_rpc(sock_path: str, request: dict[str, Any], *, timeout_sec: float = RPC_TIMEOUT_SEC) -> dict[str, Any]:
    text = _roundtrip(sock_path, request, timeout_sec=timeout_sec)
    if not text:
        return _fail_safe("Hansa policy RPC returned an empty response.")
    data = json.loads(text)
    if not isinstance(data, dict):
        return _fail_safe("Hansa policy RPC returned an invalid decision object.")
    if data.get("error"):
        return _fail_safe(f"Hansa policy RPC reported an error ({str(data.get('error'))[:200]}).")
    if data.get("decision") not in VALID_DECISIONS:
        return _fail_safe("Hansa policy RPC returned an invalid decision object.")
    return {"decision": data["decision"], "reason": str(data.get("reason") or "")}


def _meta(e: Any) -> dict[str, Any]:
    return {
        # advisory only: the host resolves the role from the session id it knows, and never grants
        # "coordinator" to a call it cannot place (claimed roles are never trusted)
        "role": (e.get("HANSA_HELPER_ROLE") or e.get("HANSA_ROLE") or "unknown").strip().lower(),
        "helper_run_id": (e.get("HANSA_HELPER_RUN_ID") or "").strip(),
        "desk": (e.get("HANSA_DESK") or "").strip(),
        "pid": os.getpid(),
    }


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
        return _fail_safe("HANSA_HOOK_RPC_SOCKET is not set, so the Hansa policy engine cannot be reached.")
    req = {"event": "pre_tool_use", "payload": payload, "meta": _meta(e)}
    try:
        return _call_rpc(sock_path, req, timeout_sec=_rpc_timeout(e))
    except Exception as exc:  # noqa: BLE001
        return _fail_safe(f"Hansa policy RPC error ({type(exc).__name__}).")


def _sanitize_inject_steps(data: Any) -> dict[str, Any]:
    """Rebuild a host reply as exactly {"injectSteps": [{"systemMessage": {"systemMessage": str}}]}, else {}."""
    if not isinstance(data, dict) or data.get("error"):
        return {}
    steps = data.get("injectSteps")
    if not isinstance(steps, list) or not steps:
        return {}
    out: list[dict[str, Any]] = []
    for step in steps:
        outer = step.get("systemMessage") if isinstance(step, dict) else None
        msg = outer.get("systemMessage") if isinstance(outer, dict) else None
        if not isinstance(msg, str) or not msg.strip():
            return {}
        out.append({"systemMessage": {"systemMessage": msg}})
    return {"injectSteps": out}


def handle_pre_invocation(payload: dict[str, Any], env: dict[str, str] | None = None) -> dict[str, Any]:
    """PreInvocation: fetch pending principal steering from the host; fail-open to {} on any problem."""
    try:
        e = env if env is not None else os.environ
        if e.get("HANSA_CLASSIFIER_BYPASS") == "1":
            return {}
        sock_path = (e.get("HANSA_HOOK_RPC_SOCKET") or "").strip()
        if not sock_path:
            return {}
        req = {"event": "pre_invocation", "payload": payload, "meta": _meta(e)}
        # strict decoding: a reply that is not valid UTF-8 fails open instead of injecting U+FFFD-patched text
        text = _roundtrip(sock_path, req, timeout_sec=PRE_INVOCATION_TIMEOUT_SEC, errors="strict")
        if not text:
            return {}
        return _sanitize_inject_steps(json.loads(text))
    except Exception:  # noqa: BLE001 - fail-open: PreInvocation never blocks or breaks the model call
        return {}


def confirm_memory_checkpoint(conversation_id: str, env: dict[str, str] | None = None) -> bool:
    """Tell the host a project-memory checkpoint is about to continue conversation_id's turn; True only when the
    host answered exactly {"ok": true} in time (it then judges the rest of the turn as the memory flush)."""
    try:
        e = env if env is not None else os.environ
        if e.get("HANSA_CLASSIFIER_BYPASS") == "1" or not (conversation_id or "").strip():
            return False
        sock_path = (e.get("HANSA_HOOK_RPC_SOCKET") or "").strip()
        if not sock_path:
            return False
        req = {"event": "memory_checkpoint", "payload": {"conversationId": conversation_id.strip()}, "meta": _meta(e)}
        text = _roundtrip(sock_path, req, timeout_sec=MEMORY_CHECKPOINT_TIMEOUT_SEC, errors="strict")
        data = json.loads(text) if text else None
        return isinstance(data, dict) and data.get("ok") is True and not data.get("error")
    except Exception:  # noqa: BLE001 - no confirmation: the Stop hook asks for no checkpoint
        return False


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    event = args[0] if args else "pre-tool-use"
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    if event == "pre-tool-use":
        result = handle_pre_tool_use(payload)
    elif event == "pre-invocation":
        result = handle_pre_invocation(payload)
    else:
        result = {}
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


def launch(argv: list[str]) -> int:
    """`hansa agy-hook KIND EVENT`, the commands in <desk>/.agents/hooks.json (coord_antigravity.render_hooks_json),
    which hansa/__main__.py runs before the CLI's imports: `policy pre-tool-use|pre-invocation` here, and
    `memory session-start|post-tool-use|stop` in hansa.project_memory.agy_hook, imported only for those (its Stop
    hook sends the checkpoint notice, confirm_memory_checkpoint). What each hook does is as before: with no socket
    or no answer, pre-tool-use denies. Any other KIND answers `{}`."""
    kind, rest = (argv[0], argv[1:]) if argv else ("", [])
    if kind == "policy":
        return main(rest)
    if kind == "memory":
        from hansa.project_memory import agy_hook

        return agy_hook.main(rest)
    sys.stdout.write("{}\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
