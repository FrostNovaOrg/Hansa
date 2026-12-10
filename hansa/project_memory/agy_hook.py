#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any, Dict, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hansa import session_value
from hansa.acp_host.hook_shim import confirm_memory_checkpoint
from hansa.project_memory.project import load_config, prompt_cwd_for, resolve_project
from hansa.project_memory.prompts import build_checkpoint_reason, build_session_start_context, escape_memory_text
from hansa.project_memory.store import (
    IndexReadError,
    append_log,
    index_stats,
    item_origins,
    read_index,
    truncate_utf8,
)
from hansa.project_memory.trigger import (
    abandon_checkpoint,
    evaluate_stop,
    prune_stale_runtime,
    record_active_conversation,
    record_tool_use,
)


def _memory_mode() -> str:
    """Return 'full', 'readonly', or 'off' from PROJECT_MEMORY_MODE."""
    raw = (os.environ.get("PROJECT_MEMORY_MODE") or "full").strip().lower()
    if raw in ("off", "0", "false", "disabled"):
        return "off"
    if raw in ("readonly", "read-only", "ro", "helper"):
        return "readonly"
    return "full"


def _log_error(event: str, exc: BaseException) -> None:
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    append_log("hook.log", f"event={event} error={exc}\n{tb}")


def _read_stdin_json() -> Dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def _extract_cwd(payload: Dict[str, Any]) -> Optional[str]:
    ws = payload.get("workspacePaths")
    if isinstance(ws, list) and ws and isinstance(ws[0], str) and ws[0].strip():
        return ws[0].strip()
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return cwd.strip()
    for env_key in ("GEMINI_CWD", "GEMINI_PROJECT_DIR", "CLAUDE_PROJECT_DIR"):
        val = os.environ.get(env_key)
        if val and val.strip():
            return val.strip()
    return None


def _extract_conv_id(payload: Dict[str, Any]) -> str:
    for key in ("conversationId", "session_id", "sessionId"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    # hansa takes agy's session variables out of os.environ as it is imported (hansa/__init__.py) and keeps them
    return session_value("ANTIGRAVITY_CONVERSATION_ID") or "default"


def handle_session_start(payload: Dict[str, Any]) -> Dict[str, Any]:
    mode = _memory_mode()
    if mode == "off":
        return {}
    # Readonly (helper) sessions only read: never prune or record runtime state (PM: readonly).
    if mode == "full":
        prune_stale_runtime()
    cfg = load_config()
    project = resolve_project(_extract_cwd(payload), config=cfg)
    if project.excluded:
        return {}
    conv_id = _extract_conv_id(payload)
    if mode == "full":
        record_active_conversation(project.key, conv_id)
    max_bytes = int(cfg["max_session_start_bytes"])
    try:
        index_text = read_index(project)
    except IndexReadError as exc:
        msg, _ = truncate_utf8(escape_memory_text(exc.strerror), max_bytes)
    else:
        msg = build_session_start_context(
            project,
            index_text,
            index_stats(project, cfg, index_text=index_text),
            max_bytes=max_bytes,
            prompt_cwd=prompt_cwd_for(project, _extract_cwd(payload)),
            origins=item_origins(project),
        )
    # agy's SessionStart hook gives text to a session only as injectSteps; of those, a system message is the
    # channel that never reads as the principal's own words. What makes the memory data is its wording above.
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": msg,
                }
            }
        ]
    }


def handle_post_tool_use(payload: Dict[str, Any]) -> Dict[str, Any]:
    if _memory_mode() != "full":
        return {}
    cfg = load_config()
    conv_id = _extract_conv_id(payload)
    cwd = _extract_cwd(payload)
    if cwd:
        project = resolve_project(cwd, config=cfg)
        if not project.excluded:
            record_active_conversation(project.key, conv_id)
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(tool_call.get("name") or payload.get("tool_name") or "")
    tool_args = tool_call.get("args") if "args" in tool_call else payload.get("tool_input")
    error = payload.get("error")
    err_str = str(error) if error else None
    if tool_name:
        record_tool_use(conv_id, tool_name, tool_args, err_str, config=cfg)
    return {}


def handle_stop(payload: Dict[str, Any]) -> Dict[str, Any]:
    if _memory_mode() != "full":
        return {}
    cfg = load_config()
    project = resolve_project(_extract_cwd(payload), config=cfg)
    conv_id = _extract_conv_id(payload)
    if not project.excluded:
        record_active_conversation(project.key, conv_id)

    termination_reason = str(payload.get("terminationReason") or "NO_TOOL_CALL")
    fully_idle = bool(payload.get("fullyIdle", True))
    continuation_active = bool(payload.get("continuationActive", False))
    transcript_path = payload.get("transcriptPath") or payload.get("transcript_path")
    turn_origin = os.environ.get("HANSA_TURN_ORIGIN") or None

    should_trigger, _why, info = evaluate_stop(
        project,
        conversation_id=conv_id,
        termination_reason=termination_reason,
        fully_idle=fully_idle,
        continuation_active=continuation_active,
        transcript_path=str(transcript_path) if transcript_path else None,
        turn_origin=turn_origin,
        config=cfg,
    )
    if not should_trigger:
        return {}
    # The checkpoint continues the principal's turn, so the host must know before it starts: it then judges the
    # rest of the turn as the memory flush (the project-memory tools only). Without the host's confirmation (no
    # host, another session, no principal turn running, no answer in time) there is no checkpoint.
    if not confirm_memory_checkpoint(conv_id):
        abandon_checkpoint(conv_id, info)
        append_log("hook.log", f"event=stop conversation={conv_id} checkpoint not confirmed by the host; skipped")
        return {}

    stats = index_stats(project, cfg)
    reason = build_checkpoint_reason(
        project,
        touched_files=info.get("touched_files"),
        stats=stats,
        conversation_id=conv_id,
        is_fork=False,
        prompt_cwd=prompt_cwd_for(project, _extract_cwd(payload)),
    )
    return {
        "decision": "continue",
        "reason": reason,
    }


def main(argv: Optional[list] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    event = args[0] if args else ""
    try:
        payload = _read_stdin_json()
        if event == "session-start":
            result = handle_session_start(payload)
        elif event == "post-tool-use":
            result = handle_post_tool_use(payload)
        elif event == "stop":
            result = handle_stop(payload)
        else:
            result = {}
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    except Exception as exc:
        _log_error(event, exc)
        sys.stdout.write("{}\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
