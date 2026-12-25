from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .project import (
    DEFAULT_CONFIG,
    ProjectContext,
    coerce_number,
    get_data_root,
    load_config,
    prompt_cwd_for,
    readonly_mode,
)
from .store import ORIGIN_CHECKPOINT, ORIGIN_MEMORY_FLUSH, ORIGIN_PRINCIPAL, ORIGIN_UNKNOWN

HIGH_SIGNAL_TOOLS = (
    "edit_file",
    "write_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "apply_edits",
    "notebook_edit",
)

DELEGATION_TOOLS = (
    "invoke_subagent",
    "run_workflow",
    "hansa_helper",
)

COMMAND_TOOLS = (
    "run_command",
    "run_checks",
)

LOW_SIGNAL_TOOLS = (
    "read_file",
    "view_file",
    "batch_search",
    "quick_outline",
    "read_slices",
    "grep_search",
    "find_by_name",
    "list_dir",
    "search_web",
)

ZERO_SIGNAL_TOOLS = (
    "update_steps",
    "ask_question",
    "manage_task",
    "manage_subagents",
    "send_message",
    "schedule",
    "list_resources",
    "read_resource",
    "mcp_paseo_list_",
    "mcp_paseo_get_",
)

MEMORY_SAVE_MARKERS = ("memory_save",)
MEMORY_TOOL_MARKERS = ("memory_save", "memory_search")


def _safe_conv_id(conversation_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", conversation_id or "default")[:96]


def _state_dir(data_root: Optional[Path] = None) -> Path:
    d = get_data_root(data_root) / "runtime"
    if not readonly_mode():  # readonly/off sessions never create files or directories
        d.mkdir(parents=True, exist_ok=True)
    return d


def _state_path(conversation_id: str, data_root: Optional[Path] = None) -> Path:
    return _state_dir(data_root) / f"{_safe_conv_id(conversation_id)}.json"


def _default_state(conversation_id: str) -> Dict[str, Any]:
    return {
        "conversation_id": conversation_id,
        "score": 0.0,
        "read_score": 0.0,
        "has_write_signal": False,
        "delegated_subagent": False,
        "sent_agent_message": False,
        "turns_since_checkpoint": 0,
        "tool_calls_since_checkpoint": 0,
        "had_command_error": False,
        "touched_files": [],
        "last_checkpoint_ts": 0.0,
        "checkpoints_count": 0,
        "awaiting_checkpoint_reply": False,
        "updated_at": time.time(),
    }


# Poll interval while waiting for a contended runtime lock with a timeout.
_LOCK_POLL_SEC = 0.02


def _acquire_flock(fd: int, timeout: Optional[float]) -> None:
    """Take an exclusive flock on fd: block (timeout None), or poll a non-blocking attempt until timeout seconds
    have passed and raise TimeoutError while another process still holds it."""
    if timeout is None:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                raise
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("project-memory runtime lock is held by another process")
        time.sleep(min(_LOCK_POLL_SEC, left))


@contextlib.contextmanager
def _runtime_lock(name: str, data_root: Optional[Path] = None, timeout: Optional[float] = None) -> Iterator[None]:
    """Cross-process advisory lock around runtime state read-modify-write updates.

    timeout None (every existing caller) blocks until the lock is free; a number waits at most that many seconds
    and raises TimeoutError (an OSError) when the lock is still held."""
    if readonly_mode():
        yield  # nothing is written in readonly mode, so there is nothing to serialize
        return
    lock_path = _state_dir(data_root) / f".{_safe_conv_id(name)}.lock"
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        with lock_path.open("a") as fh:
            _acquire_flock(fh.fileno(), None if deadline is None else deadline - time.monotonic())
            # A pruner may have unlinked this inode while we waited for its flock.
            if os.fstat(fh.fileno()).st_nlink:
                os.utime(fh.fileno(), None)
                yield
                return
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("project-memory runtime lock timed out during cleanup")


def record_active_conversation(
    project_key: str,
    conversation_id: str,
    *,
    data_root: Optional[Path] = None,
) -> None:
    if not project_key or not conversation_id or conversation_id == "default" or readonly_mode():
        return
    p = _state_dir(data_root) / "_active_projects.json"
    with _runtime_lock("_active_projects", data_root):
        mapping: Dict[str, Any] = {}
        if p.is_file():
            try:
                loaded = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    mapping = loaded
            except Exception:
                pass
        mapping[project_key] = {
            "conversation_id": conversation_id,
            "updated_at": time.time(),
        }
        tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(mapping, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, p)


def get_active_conversation(
    project_key: str,
    *,
    max_age_sec: float = 14400.0,
    data_root: Optional[Path] = None,
) -> str:
    if not project_key:
        return ""
    p = _state_dir(data_root) / "_active_projects.json"
    if not p.is_file():
        return ""
    try:
        loaded = json.loads(p.read_text(encoding="utf-8"))
        entry = loaded.get(project_key) if isinstance(loaded, dict) else None
        if isinstance(entry, dict):
            ts = float(entry.get("updated_at") or 0.0)
            if time.time() - ts <= max_age_sec:
                return str(entry.get("conversation_id") or "")
    except Exception:
        pass
    return ""


def _sanitize_state(state: Dict[str, Any], conversation_id: str) -> Dict[str, Any]:
    """Reset hand-edited/corrupt runtime fields to defaults so hooks never crash on them."""
    defaults = _default_state(conversation_id)
    for key, default in defaults.items():
        val = state.get(key)
        if isinstance(default, bool):
            if not isinstance(val, bool):
                state[key] = default
        elif isinstance(default, (int, float)):
            # Rejects NaN, inf (JSON 1e309) and integers too big for a float; ints stay ints.
            kind = int if isinstance(default, int) else float
            state[key] = coerce_number(val, kind, 0, 1e15, default) if isinstance(val, (int, float)) else default
        elif isinstance(default, list):
            if not isinstance(val, list):
                state[key] = default
            else:
                state[key] = [str(v) for v in val if isinstance(v, str)][-20:]
    if "turn_origin" in state and not isinstance(state.get("turn_origin"), str):
        state.pop("turn_origin", None)
    return state


def load_runtime_state(conversation_id: str, data_root: Optional[Path] = None) -> Dict[str, Any]:
    p = _state_path(conversation_id, data_root)
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                merged = _default_state(conversation_id)
                merged.update(data)
                return _sanitize_state(merged, conversation_id)
        except Exception:
            pass
    return _default_state(conversation_id)


def save_runtime_state(state: Dict[str, Any], data_root: Optional[Path] = None) -> None:
    if readonly_mode():
        return
    state["updated_at"] = time.time()
    p = _state_path(str(state.get("conversation_id", "default")), data_root)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def prune_stale_runtime(max_age_days: int = 7, data_root: Optional[Path] = None) -> int:
    if readonly_mode():
        return 0
    now = time.time()
    cutoff = now - max_age_days * 86400
    removed = 0
    runtime = _state_dir(data_root)
    for p in runtime.glob("*.json"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                removed += 1
        except OSError:
            pass
    lock_cutoff = now - 86400
    for path in runtime.glob(".*.lock"):
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_mtime >= lock_cutoff:
                continue
            with path.open("rb") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = os.fstat(fh.fileno())
                if locked.st_mtime < lock_cutoff and os.path.samestat(locked, path.lstat()):
                    path.unlink()
                    removed += 1
        except OSError:
            pass  # Held or already removed by another hook.
    return removed


def _extract_touched_files(tool_name: str, args: Any) -> List[str]:
    if not isinstance(args, dict):
        return []
    out: List[str] = []
    for key in ("Path", "path", "TargetFile", "target_file", "file_path"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            out.append(val.strip())
    edits = args.get("edits")
    if isinstance(edits, list):
        for item in edits:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                out.append(item["path"].strip())
    return out


def _matches_any(tool_name: str, patterns: Tuple[str, ...]) -> bool:
    low = tool_name.lower()
    return any(p in low for p in patterns)


def _effective_tool_name(tool_name: str, args: Any) -> str:
    """Score lazy calls by the same exact pairs as Tier 0. Keep ordinary hooks lightweight."""
    if tool_name != "call_mcp_tool" or not isinstance(args, dict):
        return tool_name
    from ..auto_approve.policy import canonical_hansa_mcp_tool

    return canonical_hansa_mcp_tool(tool_name, args)


def record_tool_use(
    conversation_id: str,
    tool_name: str,
    args: Any = None,
    error: Optional[str] = None,
    *,
    data_root: Optional[Path] = None,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if readonly_mode():
        return load_runtime_state(conversation_id, data_root)  # readonly: score nothing, write nothing
    cfg = config if config is not None else load_config(data_root)
    low = _effective_tool_name(tool_name or "", args).lower()
    with _runtime_lock(conversation_id, data_root):
        state = load_runtime_state(conversation_id, data_root)

        # If the agent just called memory_save (either during checkpoint or manually),
        # clear accumulated counters so we don't trigger a redundant checkpoint.
        if _matches_any(low, MEMORY_SAVE_MARKERS):
            if not error:
                state["score"] = 0.0
                state["read_score"] = 0.0
                state["has_write_signal"] = False
                state["turns_since_checkpoint"] = 0
                state["tool_calls_since_checkpoint"] = 0
                state["had_command_error"] = False
                state["touched_files"] = []
                state["last_checkpoint_ts"] = time.time()
            save_runtime_state(state, data_root)
            return state

        if _matches_any(low, MEMORY_TOOL_MARKERS):
            save_runtime_state(state, data_root)
            return state

        if "send_message" in low:
            state["sent_agent_message"] = True

        if _matches_any(low, ZERO_SIGNAL_TOOLS):
            save_runtime_state(state, data_root)
            return state

        state["tool_calls_since_checkpoint"] = int(state.get("tool_calls_since_checkpoint", 0)) + 1
        read_cap = float(cfg.get("read_score_cap", 1.5))

        if _matches_any(low, HIGH_SIGNAL_TOOLS):
            state["score"] = float(state.get("score", 0.0)) + 2.5
            state["has_write_signal"] = True
            existing = list(state.get("touched_files", []))
            for f in _extract_touched_files(tool_name, args):
                if f not in existing:
                    existing.append(f)
            state["touched_files"] = existing[-20:]
        elif _matches_any(low, DELEGATION_TOOLS):
            state["score"] = float(state.get("score", 0.0)) + 1.5
            state["delegated_subagent"] = True
        elif _matches_any(low, COMMAND_TOOLS):
            if error:
                state["had_command_error"] = True
                state["score"] = float(state.get("score", 0.0)) + 0.5
            else:
                bonus = 2.0 if state.get("had_command_error") else 0.0
                state["had_command_error"] = False
                state["score"] = float(state.get("score", 0.0)) + 1.0 + bonus
        elif _matches_any(low, LOW_SIGNAL_TOOLS):
            cur_read = float(state.get("read_score", 0.0))
            if cur_read < read_cap:
                add = min(0.2, read_cap - cur_read)
                state["read_score"] = round(cur_read + add, 4)
                state["score"] = round(float(state.get("score", 0.0)) + add, 4)
        else:
            state["score"] = float(state.get("score", 0.0)) + 0.5

        save_runtime_state(state, data_root)
        return state


def _last_assistant_text_len(transcript_path: Optional[str]) -> int:
    if not transcript_path:
        return 0
    p = Path(transcript_path).expanduser()
    if not p.is_file():
        return 0
    try:
        # Read tail efficiently (last 64 KB)
        size = p.stat().st_size
        with open(p, "rb") as fh:
            if size > 65536:
                fh.seek(size - 65536)
            raw = fh.read().decode("utf-8", errors="replace")
        for line in reversed(raw.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            # Support common Antigravity / generic JSONL transcript shapes
            step_type = str(obj.get("type") or obj.get("role") or "").upper()
            if step_type in ("PLANNER_RESPONSE", "ASSISTANT", "MODEL"):
                text = obj.get("text") or obj.get("content") or obj.get("response") or ""
                if isinstance(text, str):
                    return len(text.strip())
    except Exception:
        pass
    return 0


def set_turn_origin(
    conversation_id: str,
    origin: str,
    *,
    data_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Record whether the active turn came from 'principal' or 'hansa_untrusted'."""
    if readonly_mode():
        return load_runtime_state(conversation_id, data_root)
    with _runtime_lock(conversation_id, data_root):
        state = load_runtime_state(conversation_id, data_root)
        state["turn_origin"] = origin or "principal"
        save_runtime_state(state, data_root)
        return state


# The ACP host's turn origin for its own memory-flush prompt (hansa.auto_approve.policy.MEMORY_FLUSH_ORIGIN): the
# host records each prompt's origin here with set_turn_origin.
MEMORY_FLUSH_TURN_ORIGIN = "hansa_memory_flush"


def save_origin_for(conversation_id: str, *, data_root: Optional[Path] = None) -> str:
    """The kind of turn a memory_save in conversation_id runs on, as far as the runtime state the host and the
    Stop hook keep can tell (read only): the memory flush, a checkpoint the Stop hook asked for during a principal
    turn, a principal turn, else store.ORIGIN_UNKNOWN (no conversation, no state, any other origin)."""
    if not conversation_id or not _state_path(conversation_id, data_root).is_file():
        return ORIGIN_UNKNOWN
    state = load_runtime_state(conversation_id, data_root)
    origin = str(state.get("turn_origin") or "").strip().lower()
    if origin == MEMORY_FLUSH_TURN_ORIGIN:
        return ORIGIN_MEMORY_FLUSH
    if origin == "principal":
        return ORIGIN_CHECKPOINT if state.get("awaiting_checkpoint_reply") is True else ORIGIN_PRINCIPAL
    return ORIGIN_UNKNOWN


def is_awaiting_checkpoint(
    conversation_id: str,
    *,
    data_root: Optional[Path] = None,
    lock_timeout: Optional[float] = 0.25,
) -> bool:
    """True while a Stop-hook Memory Checkpoint is pending for this conversation (awaiting_checkpoint_reply).

    The ACP Host defers mid-turn principal steering while this holds, so steering is never injected into the
    checkpoint continuation; the steers stay queued and turn_end resends them as the next prompt. When another
    process holds the runtime lock past lock_timeout seconds the answer is True (fail-safe: defer, never block
    the caller's hook past its own deadline)."""
    if not conversation_id:
        return False
    try:
        with _runtime_lock(conversation_id, data_root, timeout=lock_timeout):
            if not _state_path(conversation_id, data_root).is_file():
                return False
            return bool(load_runtime_state(conversation_id, data_root).get("awaiting_checkpoint_reply"))
    except TimeoutError:
        return True


def clear_awaiting_checkpoint(
    conversation_id: str,
    *,
    data_root: Optional[Path] = None,
    lock_timeout: Optional[float] = 0.5,
) -> None:
    """Drop a stale awaiting_checkpoint_reply flag (a no-op in readonly mode or when nothing is pending).

    Raises TimeoutError (an OSError) when another process holds the runtime lock past lock_timeout seconds."""
    if not conversation_id or readonly_mode():
        return
    with _runtime_lock(conversation_id, data_root, timeout=lock_timeout):
        if not _state_path(conversation_id, data_root).is_file():
            return
        state = load_runtime_state(conversation_id, data_root)
        if state.get("awaiting_checkpoint_reply"):
            state["awaiting_checkpoint_reply"] = False
            save_runtime_state(state, data_root)


def mark_pre_compact_flushed(
    conversation_id: str,
    *,
    data_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Reset accumulated checkpoint score after a pre-compact memory flush prompt succeeds."""
    if readonly_mode():
        return load_runtime_state(conversation_id, data_root)
    with _runtime_lock(conversation_id, data_root):
        state = load_runtime_state(conversation_id, data_root)
        state["score"] = 0.0
        state["read_score"] = 0.0
        state["has_write_signal"] = False
        state["turns_since_checkpoint"] = 0
        state["tool_calls_since_checkpoint"] = 0
        state["had_command_error"] = False
        state["touched_files"] = []
        state["awaiting_checkpoint_reply"] = False
        state["checkpoints_count"] = int(state.get("checkpoints_count", 0)) + 1
        state["last_checkpoint_ts"] = time.time()
        save_runtime_state(state, data_root)
        return state


def build_pre_compact_prompt(
    cwd: str,
    conversation_id: str,
    *,
    min_score: float = 1.0,
    reset_state: bool = True,
    data_root: Optional[Path] = None,
    config: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Return a hot-cache memory checkpoint prompt before /compact or --clear-daily when warranted.

    Pass reset_state=False (paired with mark_pre_compact_flushed after prompt completion) so
    a failed or timed-out flush prompt does not prematurely discard accumulated memory score.
    Readonly sessions cannot save memory, so they get no prompt.
    """
    if readonly_mode():
        return None
    from .project import resolve_project
    from .prompts import build_checkpoint_reason
    from .store import index_stats

    cfg = config if config is not None else load_config(data_root)
    project = resolve_project(cwd, data_root=data_root, config=cfg)
    if project.excluded:
        return None
    with _runtime_lock(conversation_id, data_root):
        state = load_runtime_state(conversation_id, data_root)
        score = float(state.get("score", 0.0))
        if score < min_score and not state.get("has_write_signal"):
            return None
        touched = list(state.get("touched_files", []))
        stats = index_stats(project, cfg)
        if reset_state:
            state["score"] = 0.0
            state["read_score"] = 0.0
            state["has_write_signal"] = False
            state["turns_since_checkpoint"] = 0
            state["tool_calls_since_checkpoint"] = 0
            state["had_command_error"] = False
            state["touched_files"] = []
            state["awaiting_checkpoint_reply"] = True
            state["checkpoints_count"] = int(state.get("checkpoints_count", 0)) + 1
            state["last_checkpoint_ts"] = time.time()
            save_runtime_state(state, data_root)
    return build_checkpoint_reason(
        project,
        touched_files=touched,
        stats=stats,
        conversation_id=conversation_id,
        is_fork=False,
        prompt_cwd=prompt_cwd_for(project, cwd),
    )


def evaluate_stop(
    project: ProjectContext,
    *,
    conversation_id: str,
    termination_reason: str = "NO_TOOL_CALL",
    fully_idle: bool = True,
    continuation_active: bool = False,
    transcript_path: Optional[str] = None,
    turn_origin: Optional[str] = None,
    data_root: Optional[Path] = None,
    config: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    cfg = config if config is not None else load_config(data_root)
    if project.excluded:
        return False, "excluded_project", load_runtime_state(conversation_id, data_root)
    if readonly_mode():
        # Readonly sessions cannot run a checkpoint and must not touch runtime state.
        return False, "readonly_mode", load_runtime_state(conversation_id, data_root)
    # Same cross-process lock as record_tool_use / set_turn_origin so a concurrent PostToolUse
    # update can never be lost between this read and the save below.
    with _runtime_lock(conversation_id, data_root):
        return _evaluate_stop_locked(
            conversation_id=conversation_id,
            termination_reason=termination_reason,
            fully_idle=fully_idle,
            continuation_active=continuation_active,
            transcript_path=transcript_path,
            turn_origin=turn_origin,
            data_root=data_root,
            cfg=cfg,
        )


def _evaluate_stop_locked(
    *,
    conversation_id: str,
    termination_reason: str,
    fully_idle: bool,
    continuation_active: bool,
    transcript_path: Optional[str],
    turn_origin: Optional[str],
    data_root: Optional[Path],
    cfg: Dict[str, Any],
) -> Tuple[bool, str, Dict[str, Any]]:
    state = load_runtime_state(conversation_id, data_root)

    effective_origin = (turn_origin or state.get("turn_origin") or "principal").strip().lower()
    if effective_origin == "hansa_keepalive":
        return False, "keepalive_turn", state
    if effective_origin == "hansa_untrusted":
        if state.get("awaiting_checkpoint_reply"):
            state["awaiting_checkpoint_reply"] = False
            save_runtime_state(state, data_root)
        return False, "untrusted_turn", state
    if effective_origin != "principal":
        # every other non-principal turn (system, coordinator_delegation, ...) never asks for a checkpoint
        if state.get("awaiting_checkpoint_reply"):
            state["awaiting_checkpoint_reply"] = False
            save_runtime_state(state, data_root)
        return False, "non_principal_turn", state

    if continuation_active:
        state["awaiting_checkpoint_reply"] = False
        save_runtime_state(state, data_root)
        return False, "continuation_active", state

    norm_reason = (termination_reason or "").strip()
    if norm_reason and norm_reason not in ("NO_TOOL_CALL", "model_stop"):
        state["awaiting_checkpoint_reply"] = False
        save_runtime_state(state, data_root)
        return False, f"termination:{norm_reason}", state

    if not fully_idle:
        return False, "not_fully_idle", state

    # Read-only leaf subagents that report back to a parent agent via send_message should
    # let the parent decide what is durable rather than running their own checkpoint.
    if (
        state.get("sent_agent_message")
        and not state.get("has_write_signal")
        and not state.get("delegated_subagent")
    ):
        state["score"] = 0.0
        state["read_score"] = 0.0
        save_runtime_state(state, data_root)
        return False, "readonly_subagent", state

    if state.get("awaiting_checkpoint_reply"):
        state["awaiting_checkpoint_reply"] = False
        save_runtime_state(state, data_root)
        return False, "safety_valve_clear", state

    state["turns_since_checkpoint"] = int(state.get("turns_since_checkpoint", 0)) + 1
    score = float(state.get("score", 0.0))
    turns = int(state["turns_since_checkpoint"])

    score_threshold = float(cfg.get("score_threshold", 5.0))
    min_turns = int(cfg.get("min_turns_fallback", 0))
    min_chars = int(cfg.get("min_substantive_chars", 400))

    should_trigger = False
    trigger_why = "below_threshold"

    if score >= score_threshold:
        should_trigger = True
        trigger_why = f"score:{score:.1f}>={score_threshold:.1f}"
    elif min_turns > 0 and turns >= min_turns:
        resp_len = _last_assistant_text_len(transcript_path)
        if resp_len >= min_chars or score >= 1.0:
            should_trigger = True
            trigger_why = f"turns:{turns}>={min_turns}"

    if not should_trigger:
        save_runtime_state(state, data_root)
        return False, trigger_why, state

    # each checkpoint costs model calls over the whole context: none sooner than min_checkpoint_interval_sec after
    # the last checkpoint, flush or memory_save. The score is kept, so the first Stop after the interval asks.
    # A last time in the future (a clock set back) does not hold checkpoints off.
    min_gap = float(cfg.get("min_checkpoint_interval_sec", DEFAULT_CONFIG["min_checkpoint_interval_sec"]))
    since = time.time() - float(state.get("last_checkpoint_ts") or 0.0)
    if min_gap > 0 and 0 <= since < min_gap:
        save_runtime_state(state, data_root)
        return False, f"min_interval:{since:.0f}<{min_gap:.0f}", state

    snapshot_for_prompt = {
        "touched_files": list(state.get("touched_files", [])),
        "score": score,
        "turns": turns,
        "trigger_why": trigger_why,
        # what the checkpoint resets, so abandon_checkpoint can put it back when the checkpoint does not run
        "read_score": float(state.get("read_score", 0.0)),
        "has_write_signal": bool(state.get("has_write_signal")),
        "tool_calls": int(state.get("tool_calls_since_checkpoint", 0)),
        "had_command_error": bool(state.get("had_command_error")),
        "last_checkpoint_ts": float(state.get("last_checkpoint_ts") or 0.0),
    }

    state["score"] = 0.0
    state["read_score"] = 0.0
    state["has_write_signal"] = False
    state["turns_since_checkpoint"] = 0
    state["tool_calls_since_checkpoint"] = 0
    state["had_command_error"] = False
    state["touched_files"] = []
    state["awaiting_checkpoint_reply"] = True
    state["checkpoints_count"] = int(state.get("checkpoints_count", 0)) + 1
    state["last_checkpoint_ts"] = time.time()
    save_runtime_state(state, data_root)

    return True, trigger_why, snapshot_for_prompt


def abandon_checkpoint(
    conversation_id: str,
    snapshot: Dict[str, Any],
    *,
    data_root: Optional[Path] = None,
) -> None:
    """A checkpoint evaluate_stop asked for does not run (the host did not confirm it): drop the awaiting flag and
    put back what evaluate_stop reset (from its returned snapshot), so a later Stop or flush still sees the score."""
    if not conversation_id or readonly_mode():
        return
    with _runtime_lock(conversation_id, data_root):
        state = load_runtime_state(conversation_id, data_root)
        state["awaiting_checkpoint_reply"] = False
        state["score"] = float(state.get("score", 0.0)) + float(snapshot.get("score") or 0.0)
        state["read_score"] = float(state.get("read_score", 0.0)) + float(snapshot.get("read_score") or 0.0)
        state["has_write_signal"] = bool(state.get("has_write_signal")) or bool(snapshot.get("has_write_signal"))
        state["had_command_error"] = bool(state.get("had_command_error")) or bool(snapshot.get("had_command_error"))
        state["turns_since_checkpoint"] = int(state.get("turns_since_checkpoint", 0)) + int(snapshot.get("turns") or 0)
        state["tool_calls_since_checkpoint"] = (int(state.get("tool_calls_since_checkpoint", 0))
                                                + int(snapshot.get("tool_calls") or 0))
        files = [f for f in snapshot.get("touched_files") or [] if isinstance(f, str)]
        state["touched_files"] = list(dict.fromkeys(files + list(state.get("touched_files", []))))[-20:]
        state["checkpoints_count"] = max(0, int(state.get("checkpoints_count", 0)) - 1)
        state["last_checkpoint_ts"] = float(snapshot.get("last_checkpoint_ts") or 0.0)
        save_runtime_state(state, data_root)
