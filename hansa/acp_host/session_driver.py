"""Official agentclientprotocol/python-sdk (`acp`) driver for Antigravity (`agy acp`).

Provides a reusable, strongly-typed `ACPProcessDriver` that works identically for:
- The main Hansa Coordinator session (`mode="default"`, `mcp_servers`, `additional_directories`)
- Isolated Pseudo-Subagent Helper sessions (`--process-per-session`, role systemPrompt append)
- Zero-Key internal Auto-Approval Classifier sessions (tool-less, `HANSA_CLASSIFIER_BYPASS=1`)

Maintains a live, reasoning-blind transcript ring buffer per session (principal requests,
structured tool calls, complete Read results, and verification command outcomes — dropping
assistant prose and thinking blocks) ready for AutoKimi-style approval evidence packaging.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional, Union

from .. import __version__ as HANSA_VERSION
from .agy_transcript import ERROR_KIND, is_error_record, known_record

try:
    from acp import (
        PROTOCOL_VERSION,
        Client,
        RequestError,
        connect_to_agent,
    )
    from acp.schema import (
        AgentMessageChunk,
        AgentThoughtChunk,
        AllowedOutcome,
        AvailableCommandsUpdate,
        ClientCapabilities,
        ConfigOptionUpdate,
        CreateElicitationResponse,
        CurrentModeUpdate,
        DeclineElicitationResponse,
        DeniedOutcome,
        EnvVariable,
        Implementation,
        McpServerStdio,
        PermissionOption,
        RequestPermissionResponse,
        SessionInfoUpdate,
        TextContentBlock,
        ToolCallProgress,
        ToolCallStart,
        UsageUpdate,
    )

    _ACP_IMPORT_ERROR: Exception | None = None
except Exception as _exc:  # noqa: BLE001
    _ACP_IMPORT_ERROR = _exc
    Client = object  # type: ignore[misc,assignment]

try:
    from acp.schema import UserMessageChunk
except Exception:  # noqa: BLE001 - older SDKs: match replayed user chunks by sessionUpdate kind only
    class UserMessageChunk:  # type: ignore[no-redef]
        pass

# Replayed history (session/load) kept for the UI recap: last N messages, each body capped.
REPLAY_MAX_MESSAGES = 24
REPLAY_MAX_CHARS = 4000
DEFAULT_CONTEXT_SIZE = 1_048_576  # context capacity until the session's own usage_update reports it
# Host-originated prompts that are not the principal's words (filtered from replay & transcript).
KEEPALIVE_MARKER = "[hansa cache-keepalive]"
HANSA_SYSTEM_PREFIX = "[hansa]"
# project-memory's checkpoint prompt (project_memory.prompts) and agy's stop-hook continuation: host-made
MEMORY_CHECKPOINT_PREFIXES = ("[Memory Checkpoint |", "Stop hook blocked termination:")
MEMORY_CHECKPOINT_MARK = "[Memory Checkpoint | project="
# the brief confirmations a checkpoint asks for (project_memory.prompts.CHECKPOINT_ACKS, compared in lower case),
# and the Chinese ones it asked for before: dropped from the recap with it (any other reply is kept)
MEMORY_ACKS = frozenset({"memory saved", "no new memory", "已记录项目记忆", "无新增记忆", "已整理并记录项目记忆",
                         "已更新项目记忆", "skipped", "skip"})
# A driver's turn origin before any prompt of its session set one, and again once a turn has ended (or was
# cancelled): not "principal", so the policy judges a tool call arriving then as untrusted.
UNSET_TURN_ORIGIN = "unset"
# JSON-RPC codes agy acp answers session/load & session/resume with.
METHOD_NOT_FOUND = -32601
SESSION_NOT_FOUND = -32002


def _clip(text: str, limit: int = REPLAY_MAX_CHARS) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _is_memory_checkpoint(text: str) -> bool:
    t = (text or "").strip()
    return t.startswith(MEMORY_CHECKPOINT_PREFIXES) or MEMORY_CHECKPOINT_MARK in t


def _is_memory_ack(text: str) -> bool:
    t = (text or "").strip().strip("`").rstrip("。.!！").strip()
    return t in MEMORY_ACKS or t.lower() in MEMORY_ACKS


class _ReplayRecap:
    """The recap of a replayed session, built one closed message at a time: keepalive pings (and their '.' reply)
    and project-memory checkpoints (and their exact confirmation) are dropped as they close, so however many of
    them follow, they never push the real exchanges out of the last REPLAY_MAX_MESSAGES kept."""

    def __init__(self) -> None:
        self.messages: list[dict[str, str]] = []
        self._skip_ack = ""  # "keepalive" | "memory" while the reply to a dropped host prompt may follow

    def add(self, role: str, text: str) -> None:
        text = (text or "").strip()
        if role == "user":
            self._skip_ack = ""
            if text.startswith(KEEPALIVE_MARKER):
                self._skip_ack = "keepalive"
                return
            if _is_memory_checkpoint(text):
                self._skip_ack = "memory"
                return
        elif role == "assistant" and self._skip_ack:
            kind, self._skip_ack = self._skip_ack, ""
            if text in (".", "") if kind == "keepalive" else (not text or _is_memory_ack(text)):
                return
        if not text:
            return
        self.messages.append({"role": str(role), "text": _clip(text)})
        if len(self.messages) > REPLAY_MAX_MESSAGES:
            del self.messages[: len(self.messages) - REPLAY_MAX_MESSAGES]


def _filter_replayed_messages(raw: list[dict[str, str]]) -> list[dict[str, str]]:
    """Drop keepalive pings (and their '.' reply) and project-memory checkpoints (and their exact confirmation),
    keep the last REPLAY_MAX_MESSAGES, clip each body."""
    recap = _ReplayRecap()
    for msg in raw:
        recap.add(str(msg.get("role") or ""), str(msg.get("text") or ""))
    return recap.messages


def _is_host_prompt(text: str) -> bool:
    """A user message hansa itself sent (a keepalive ping, a [hansa] post, recap or status, a memory checkpoint or
    /compact), never one the principal typed. Each is a turn of its own, so in a replay it starts a new message."""
    t = (text or "").lstrip()
    return (t.startswith((KEEPALIVE_MARKER, HANSA_SYSTEM_PREFIX)) or t.strip() == "/compact"
            or _is_memory_checkpoint(t))


def _error_code(exc: BaseException) -> int | None:
    code = getattr(exc, "code", None)
    return code if isinstance(code, int) else None


@dataclass
class PermissionPromptEvent:
    session_id: str
    role: str
    tool_call_id: str
    tool_name: str
    args: dict[str, Any]
    title: str
    kind: str
    options: list[dict[str, str]]
    created_at: float = field(default_factory=time.time)


READ_TOOL_NAMES = ("read_file", "view_file", "read")
MAX_TOOL_OUTPUT_CHARS = 16_000


@dataclass
class ToolCallRecord:
    tool_call_id: str
    name: str
    args: dict[str, Any]
    status: str = "in_progress"
    output_text: str = ""
    is_error: bool = False
    complete_read: bool = False
    timestamp: float = field(default_factory=time.time)
    # For a read tool: SHA-256 of the named file's content, taken when the read's result was recorded. "" when it
    # was not taken: no snapshot function, a file that may not or cannot be read again, or content that differed
    # between the start of the read and its result. A review compares it with the file as it is then.
    read_sha256: str = ""
    read_sha256_before: Optional[str] = field(default=None, repr=False)


@dataclass
class TranscriptBuffer:
    """Reasoning-blind session evidence buffer (never stores assistant prose or <thinking>)."""

    principal_requests: list[str] = field(default_factory=list)
    # model-authored delegation context (a coordinator's helper brief): evidence for review, never authorization
    delegation_untrusted: list[str] = field(default_factory=list)
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    _by_id: dict[str, ToolCallRecord] = field(default_factory=dict)
    prefix_revision: int = 0
    max_requests: int = 32
    max_tool_calls: int = 64
    # (a read tool's arguments) -> SHA-256 hex of the file they name, or "" when it may not or cannot be read.
    # Installed by the approval service (which knows the protected paths); without it no read is ever vouched for.
    read_snapshot: Optional[Callable[[dict[str, Any]], str]] = field(default=None, repr=False, compare=False)

    def _snapshot_read(self, args: dict[str, Any]) -> str:
        if self.read_snapshot is None:
            return ""
        try:
            digest = self.read_snapshot(args)
        except Exception:  # noqa: BLE001 - a failed snapshot only means the read is not vouched for
            return ""
        return digest if isinstance(digest, str) else ""

    def record_principal_request(self, text: str) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        self.principal_requests.append(cleaned)
        if len(self.principal_requests) > self.max_requests:
            self.principal_requests = self.principal_requests[-self.max_requests :]

    def bump_revision(self) -> int:
        self.prefix_revision += 1
        return self.prefix_revision

    def record_tool_start(self, tool_call_id: str, name: str, args: dict[str, Any]) -> None:
        if not tool_call_id:
            return
        low = (name or "").lower()
        complete_read = (
            low in READ_TOOL_NAMES
            and "StartLine" not in args
            and "EndLine" not in args
            and "start_line" not in args
            and "end_line" not in args
            and "ByteOffset" not in args
        )
        rec = ToolCallRecord(
            tool_call_id=tool_call_id,
            name=name,
            args=dict(args) if isinstance(args, dict) else {},
            complete_read=complete_read,
        )
        if low in READ_TOOL_NAMES and self.read_snapshot is not None:
            rec.read_sha256_before = self._snapshot_read(rec.args)
        self._by_id[tool_call_id] = rec
        self.tool_calls.append(rec)
        if len(self.tool_calls) > self.max_tool_calls:
            dropped = self.tool_calls.pop(0)
            self._by_id.pop(dropped.tool_call_id, None)

    def record_tool_update(
        self,
        tool_call_id: str,
        *,
        status: str = "",
        output_text: str = "",
        is_error: bool = False,
    ) -> None:
        rec = self._by_id.get(tool_call_id)
        if rec is None:
            return
        if status:
            rec.status = status
        if output_text:
            rec.output_text = output_text[-MAX_TOOL_OUTPUT_CHARS:]
            if len(output_text) > MAX_TOOL_OUTPUT_CHARS:
                rec.complete_read = False  # only the tail is kept: never the whole file
            if rec.name.lower() in READ_TOOL_NAMES:
                # The file as it is now that its content has been returned; kept only when a hash was also taken
                # before the read started and the two agree, so the hash is the hash of what was read. A read
                # whose start was not hashed (recorded before hashing was set up) is never vouched for.
                after = self._snapshot_read(rec.args)
                before = rec.read_sha256_before
                rec.read_sha256 = after if (before is not None and before == after) else ""
        if is_error or status == "failed":
            rec.is_error = True
            rec.read_sha256 = ""


def _extract_tool_output_text(raw_output: Any, content: Any) -> str:
    if isinstance(raw_output, str):
        return raw_output
    if isinstance(raw_output, dict):
        out = raw_output.get("output") or raw_output.get("text")
        if isinstance(out, str):
            return out
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                inner = item.get("content")
                if isinstance(inner, dict) and isinstance(inner.get("text"), str):
                    parts.append(inner["text"])
                elif isinstance(item.get("text"), str):
                    parts.append(item["text"])
            else:
                inner = getattr(item, "content", None)
                txt = getattr(inner, "text", None) if inner is not None else getattr(item, "text", None)
                if isinstance(txt, str):
                    parts.append(txt)
        if parts:
            return "\n".join(parts)
    return ""


def _to_plain_dict(obj: Any) -> dict[str, Any]:
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "model_dump"):
        return obj.model_dump(by_alias=True, exclude_none=True)
    return {}


# A permission handler resolves autonomously: True allows once, False / None rejects once. A str
# (legacy option id) is honoured only for its allow/reject intent: pick_option() still chooses the
# exact *_once option, so a handler can never grant `allow_always` or answer `reject_always`.
PermissionHandler = Callable[[PermissionPromptEvent], Awaitable[Optional[Union[bool, str]]]]
EventCallback = Callable[[dict[str, Any]], Optional[Awaitable[None]]]

PERMISSION_HANDLER_TIMEOUT_SEC = 30.0
# RT-7: seconds an in-flight tool call without a toolCallId may pause the stall watchdog at most (its end
# cannot be matched to an update reliably)
ANON_TOOL_PAUSE_MAX_SEC = 300.0


def pick_option(options: list[dict[str, str]], allow: bool) -> str | None:
    """Return the optionId to answer an ACP permission request with, or None for DeniedOutcome.

    allow=True picks the exact `allow_once` option (kind or id) and NEVER `allow_always`; if only
    `allow_always` is offered the caller must reject instead of whitelisting permanently.
    allow=False picks the exact `reject_once` option (kind or id, or optionId "deny") and NEVER
    `reject_always`; with none advertised the caller answers DeniedOutcome().
    """
    opts = [o for o in (options or []) if isinstance(o, dict) and str(o.get("optionId") or "")]
    if allow:
        wanted_kind, wanted_ids, never = "allow_once", ("allow_once",), "allow_always"
    else:
        wanted_kind, wanted_ids, never = "reject_once", ("reject_once", "deny"), "reject_always"
    for o in opts:
        if str(o.get("kind") or "") == wanted_kind:
            return str(o["optionId"])
    for o in opts:
        if str(o["optionId"]) in wanted_ids and str(o.get("kind") or "") != never:
            return str(o["optionId"])
    return None


def _verdict_allows(verdict: Any, options: list[dict[str, str]]) -> bool:
    """Read a handler's verdict as allow (True) or reject (False); anything unclear rejects."""
    if verdict is True:
        return True
    if isinstance(verdict, str) and verdict:
        for o in options:
            if o.get("optionId") == verdict:
                return str(o.get("kind") or "").startswith("allow")
    return False


class ACPStallTimeoutError(TimeoutError):
    """Raised when an ACP session stays silent waiting for the model past stall_abort_sec."""

    def __init__(
        self,
        message: str,
        *,
        elapsed_sec: float,
        tool_calls_started: int,
        context_used: int,
        wedged: bool = False,
        last_upstream_error: str = "",
    ) -> None:
        super().__init__(message)
        self.elapsed_sec = elapsed_sec
        self.tool_calls_started = tool_calls_started
        self.context_used = context_used
        self.wedged = wedged
        self.last_upstream_error = last_upstream_error


class ACPTurnEndedError(ACPStallTimeoutError):
    """A prompt hansa ended itself, whatever was in flight. Always `wedged`: agy is restarted before another prompt.

    reason: "exited" (the agy process exited or closed its connection), "deadline" (the turn deadline passed),
    "cancel_unconfirmed" (agy gave no stop reason within the cancel grace period), or "ended" (the host ended the
    turn to restart agy itself, as /reconnect does)."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        elapsed_sec: float,
        tool_calls_started: int,
        context_used: int,
        returncode: int | None = None,
        deadline_sec: float = 0.0,
        grace_sec: float = 0.0,
        last_upstream_error: str = "",
    ) -> None:
        super().__init__(message, elapsed_sec=elapsed_sec, tool_calls_started=tool_calls_started,
                         context_used=context_used, wedged=True, last_upstream_error=last_upstream_error)
        self.reason = reason
        self.returncode = returncode
        self.deadline_sec = deadline_sec
        self.grace_sec = grace_sec


class _TranscriptErrorTailer:
    """Read-only incremental tailer surfacing hidden `agy acp` ERROR_MESSAGE entries.

    It also notices when agy's private transcript layout seems to have changed: `layout_unrecognised_after_turn`
    reads what the session appended (from where the tailer started) until it finds one record of a kind Hansa
    knows (agy_transcript.known_record), and reports lines without any such record."""

    def __init__(self, home_dir: Path, session_id: str) -> None:
        self.path = (
            Path(home_dir)
            / ".gemini"
            / "antigravity-cli"
            / "brain"
            / session_id
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )
        self._offset: int = 0
        self._skipping_oversized_line: bool = False
        try:
            if self.path.is_file():
                self._offset = self.path.stat().st_size
        except OSError:
            self._offset = 0
        # the layout check: where its own read stands, whether a known record was found, whether lines were read
        self._layout_offset: int = self._offset
        self.layout_known: bool = False
        self._layout_lines: int = 0
        self.layout_warned: bool = False

    def layout_unrecognised_after_turn(self, max_scan: int = 4 * 1024 * 1024) -> bool:
        """After a finished turn: True when the session's transcript has gained complete lines since the tailer
        started and none of them is a record of a kind Hansa knows. Once one is found the check stops reading."""
        if self.layout_known:
            return False
        try:
            if not self.path.is_file():
                return False
            size = self.path.stat().st_size
            if size < self._layout_offset:
                self._layout_offset = 0
            if size > self._layout_offset:
                with open(self.path, "rb") as fh:
                    fh.seek(self._layout_offset)
                    data = fh.read(max_scan)
                end = data.rfind(b"\n")
                if end < 0 and len(data) >= max_scan:
                    end = len(data) - 1  # one line longer than the scan: skip past what was read
                if end >= 0:
                    self._layout_offset += end + 1
                    for raw in data[: end + 1].splitlines():
                        if not raw.strip():
                            continue
                        self._layout_lines += 1
                        try:
                            record = json.loads(raw)
                        except (ValueError, RecursionError):
                            continue
                        if known_record(record):
                            self.layout_known = True
                            return False
        except OSError:
            return False
        return self._layout_lines > 0

    def poll_new_errors(self, max_bytes: int = 65_536) -> list[str]:
        try:
            if not self.path.is_file():
                return []
            size = self.path.stat().st_size
            if size < self._offset:
                self._offset = 0
                self._skipping_oversized_line = False
            if size <= self._offset:
                return []
            errors: list[str] = []
            max_scan = max(max_bytes, 4 * 1024 * 1024)
            scanned = 0
            with open(self.path, "rb") as fh:
                fh.seek(self._offset)
                while scanned < max_scan:
                    chunk = fh.read(max_bytes)
                    if not chunk:
                        break
                    scanned += len(chunk)
                    if self._skipping_oversized_line:
                        nl = chunk.find(b"\n")
                        if nl < 0:
                            self._offset += len(chunk)
                            continue
                        self._offset += nl + 1
                        self._skipping_oversized_line = False
                        chunk = chunk[nl + 1 :]
                        if not chunk:
                            continue
                    last_nl = chunk.rfind(b"\n")
                    if last_nl < 0:
                        if len(chunk) >= max_bytes:
                            # Single JSONL line exceeded max_bytes; advance and skip remainder until '\n'
                            # so the tailer never wedges on large tool outputs.
                            self._offset += len(chunk)
                            self._skipping_oversized_line = True
                            continue
                        break
                    complete = chunk[: last_nl + 1]
                    self._offset += len(complete)
                    for raw_line in complete.decode("utf-8", errors="replace").splitlines():
                        line = raw_line.strip()
                        if not line or ERROR_KIND not in line:
                            continue
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not is_error_record(rec):
                            continue
                        self.layout_known = True
                        msg = (
                            rec.get("error")
                            or rec.get("message")
                            or rec.get("text")
                            or rec.get("content")
                            or ""
                        )
                        if isinstance(msg, dict):
                            msg = msg.get("message") or msg.get("text") or json.dumps(msg, ensure_ascii=False)
                        text = str(msg).strip()
                        if text:
                            errors.append(text[:300])
                    if len(chunk) < max_bytes:
                        break
                    fh.seek(self._offset)
            return errors
        except OSError:
            return []


class _HansaACPClient:
    """ACP Client protocol implementation bridging SDK callbacks to ACPProcessDriver."""

    def __init__(self, driver: "ACPProcessDriver") -> None:
        self._driver = driver

    async def request_permission(
        self,
        options: list[Any],
        session_id: str,
        tool_call: Any,
        **kwargs: Any,
    ) -> Any:
        """Answer autonomously and at once: allow_once or reject_once / DeniedOutcome, never *_always."""
        try:
            return await self._request_permission(options, session_id, tool_call)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - malformed request: reject, never block
            return RequestPermissionResponse(outcome=DeniedOutcome())

    async def _request_permission(self, options: list[Any], session_id: str, tool_call: Any) -> Any:
        tc = _to_plain_dict(tool_call)
        opts_plain: list[dict[str, str]] = []
        for opt in options or []:
            d = _to_plain_dict(opt)
            opts_plain.append(
                {
                    "optionId": str(d.get("optionId") or d.get("option_id") or ""),
                    "name": str(d.get("name") or ""),
                    "kind": str(d.get("kind") or ""),
                }
            )
        raw_input = tc.get("rawInput") or tc.get("args") or {}
        if not isinstance(raw_input, dict):
            raw_input = {}
        tool_name = str(tc.get("name") or tc.get("title") or "")
        # Also pull tool name from live buffer if tool_call update omitted it
        tc_id = str(tc.get("toolCallId") or tc.get("tool_call_id") or "")
        if not tool_name and tc_id in self._driver.transcript._by_id:
            tool_name = self._driver.transcript._by_id[tc_id].name

        ev = PermissionPromptEvent(
            session_id=session_id,
            role=self._driver.role,
            tool_call_id=tc_id,
            tool_name=tool_name,
            args=raw_input,
            title=str(tc.get("title") or tool_name),
            kind=str(tc.get("kind") or "other"),
            options=opts_plain,
        )
        try:
            verdict = await self._driver._handle_permission_request(ev)
        except Exception:  # noqa: BLE001 - a failing handler rejects, it never blocks
            verdict = False
        allow = _verdict_allows(verdict, opts_plain)
        chosen = pick_option(opts_plain, allow)
        if chosen is None and allow:
            # Only `allow_always` was offered: reject rather than whitelist the tool permanently.
            chosen = pick_option(opts_plain, False)
        if chosen:
            return RequestPermissionResponse(outcome=AllowedOutcome(option_id=chosen))
        return RequestPermissionResponse(outcome=DeniedOutcome())

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        await self._driver._handle_session_update(session_id, update)

    async def create_elicitation(self, message: str, mode: Any, **kwargs: Any) -> Any:
        return DeclineElicitationResponse(action="decline")

    async def complete_elicitation(self, elicitation_id: str, **kwargs: Any) -> None:
        return None

    async def read_text_file(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("fs/read_text_file")

    async def write_text_file(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("fs/write_text_file")

    async def create_terminal(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("terminal/create")

    async def terminal_output(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("terminal/output")

    async def release_terminal(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("terminal/release")

    async def wait_for_terminal_exit(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("terminal/wait_for_exit")

    async def kill_terminal(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("terminal/kill")


class ACPProcessDriver:
    """Manages one `agy acp` subprocess + ACP connection + active session state."""

    def __init__(
        self,
        *,
        command: list[str],
        cwd: Path,
        env: dict[str, str] | None = None,
        role: str = "coordinator",
        client_name: str = "hansa-acp-host",
        on_event: EventCallback | None = None,
        on_permission: PermissionHandler | None = None,
        transcript_home: Path | None = None,
        pause_watchdog_fn: Callable[[], bool] | None = None,
        arm_transcript: Callable[[TranscriptBuffer, Path], None] | None = None,
    ) -> None:
        if _ACP_IMPORT_ERROR is not None:
            raise RuntimeError(
                f"agent-client-protocol package is required for Antigravity ACP coordinator ({_ACP_IMPORT_ERROR}); "
                "install with: pip install agent-client-protocol"
            )
        self.command = list(command)
        self.cwd = Path(cwd)
        self.env = env
        self.role = role
        self.client_name = client_name
        self._on_event = on_event
        self._on_permission = on_permission
        self._transcript_home = Path(transcript_home) if transcript_home is not None else None
        self._pause_watchdog_fn = pause_watchdog_fn
        # (a live transcript, its session's working folder): sets up read hashing (the approval service's
        # `arm_transcript`) as soon as the transcript exists, so the start of its first read is hashed too.
        self._arm_transcript_fn = arm_transcript

        self._proc: asyncio.subprocess.Process | None = None
        # RT-10: the agent's own process group (it starts a new session), recorded at spawn
        self._proc_pgid: int | None = None
        self._conn: Any = None
        self._stderr_task: asyncio.Task[None] | None = None
        self.stderr_tail: list[str] = []

        self.initialized: bool = False
        self.agent_info: dict[str, Any] = {}
        self.agent_capabilities: dict[str, Any] = {}
        self.session_id: str = ""
        self.config_options: list[dict[str, Any]] = []
        self.available_commands: list[dict[str, Any]] = []
        self.current_model: str = ""
        self.current_thought_level: str = ""
        self.current_mode: str = "default"
        self.context_used: int = 0
        self.context_size: int = DEFAULT_CONTEXT_SIZE
        self.context_used_stale: bool = False
        self._in_compact = False
        self._compact_context_before = 0
        # the origin of the session's running prompt: untrusted (UNSET_TURN_ORIGIN) until a prompt of this session
        # sets it, and again once that prompt's turn has ended
        self.turn_origin: str = UNSET_TURN_ORIGIN
        self.transcript = self._armed(TranscriptBuffer(), self.cwd)

        self._text_chunks: list[str] = []
        self._tool_calls_this_turn: int = 0
        self._max_tool_calls_turn: int | None = None
        self._cancelled_for_max_turns: bool = False
        self._in_flight_tool_calls: set[str] = set()
        # RT-7: in-flight calls the agent gave no toolCallId; one anonymous update may close the oldest
        self._anon_in_flight: list[str] = []
        self._anon_seq: int = 0
        # RT-12: strong references to fire-and-forget tasks so they are never garbage-collected mid-run
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        # RT-14: the session a session/load replay streams (frames of any other session are ignored)
        self._replay_session_id: str = ""
        # permission requests in flight: the stall watchdog stays paused until every one of them is answered
        self._waiting_permissions: int = 0
        self._model_wait_since_mono: float | None = None
        # agy must be restarted before another prompt: it exited, a turn passed its deadline, or it gave no stop reason
        # within the grace period after a session/cancel
        self.needs_restart: bool = False
        self.restart_reason: str = ""  # why needs_restart was first set (an ACPTurnEndedError reason, "abandoned", ...)
        # set once the host ended this driver's turns to restart agy itself (end_turn): every prompt then refuses
        self.ended_reason: str = ""
        self._closing = False  # close() has begun: an ended connection is then not an agy exit
        self.last_cancel_error: str = ""  # why the last session/cancel could not be sent ("" when it was)
        # the running prompt (only while one runs): its cancel grace period, deadline and why it is being ended
        self._prompt_running = False
        self._turn_grace_sec = 10.0
        self._turn_deadline_sec = 0.0
        self._turn_end_reason = ""
        self._cancel_sent_mono: float | None = None
        self._turn_wake: asyncio.Event | None = None
        # an abandoned prompt agy may still be running: given the rest of its grace period to stop (settle())
        self._settle_task: asyncio.Task[None] | None = None
        self._error_tailer: _TranscriptErrorTailer | None = None
        self.is_stalled: bool = False
        self.stall_elapsed_sec: float = 0.0
        self.last_upstream_error: str = ""

        # session/load history replay: no live events, no watchdog/turn accounting while set.
        self._replaying_history: bool = False
        self._replay_recap: _ReplayRecap = _ReplayRecap()
        self._replay_open_text: str = ""
        # role of the message whose chunks are still arriving; "" once a turn boundary sealed it
        self._replay_open_role: str = ""
        # ACP messageId of that message ("" when the agent gives none)
        self._replay_open_id: str = ""
        self._replay_updates: int = 0
        self._replay_transcript: TranscriptBuffer = TranscriptBuffer()
        self._replay_context_size: int | None = None
        self._replay_context_used: int | None = None

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def restart_pending(self) -> bool:
        """agy is to be restarted, or an abandoned prompt is still settling (it may be soon)."""
        return self.needs_restart or (self._settle_task is not None and not self._settle_task.done())

    def _mark_restart(self, reason: str) -> None:
        """agy is to be restarted before another prompt; the first reason is kept."""
        if not self.needs_restart:
            self.restart_reason = reason
        self.needs_restart = True

    def _proc_gone(self, proc: Any) -> bool:
        """The agy process this prompt runs on has exited (and not because close() ended it)."""
        return proc is not None and getattr(proc, "returncode", None) is not None and not self._closing

    def _armed(self, transcript: TranscriptBuffer, cwd: Path) -> TranscriptBuffer:
        """`transcript` with read hashing set up (when this driver was given the function for it)."""
        if self._arm_transcript_fn is not None:
            try:
                self._arm_transcript_fn(transcript, Path(cwd))
            except Exception:  # noqa: BLE001 - not set up: its reads are then not vouched for until a review arms it
                pass
        return transcript

    async def _spawn_process(self) -> None:
        self._proc = await asyncio.create_subprocess_exec(
            *self.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.cwd),
            env=self.env,
            limit=50 * 1024 * 1024,
            # RT-10: its own process group, so close() ends the agent and every child it started
            start_new_session=True,
        )
        self._proc_pgid = None
        try:
            pgid = os.getpgid(self._proc.pid)
            if pgid == self._proc.pid and pgid != os.getpgrp():
                self._proc_pgid = pgid
        except OSError:
            pass

    async def start(self) -> dict[str, Any]:
        """Spawn the `agy acp` subprocess and perform ACP `initialize` handshake."""
        self._closing = False
        # Cancellation during pipe setup must leave close() the process handle and its group.
        spawn = asyncio.create_task(self._spawn_process())
        try:
            await asyncio.shield(spawn)
            assert self._proc is not None
            assert self._proc.stdin is not None and self._proc.stdout is not None and self._proc.stderr is not None
            self._stderr_task = asyncio.create_task(self._drain_stderr(self._proc.stderr))
            client = _HansaACPClient(self)
            self._conn = connect_to_agent(client, self._proc.stdin, self._proc.stdout)
            init_resp = await asyncio.wait_for(
                self._conn.initialize(
                    protocol_version=PROTOCOL_VERSION,
                    client_capabilities=ClientCapabilities(),
                    client_info=Implementation(name=self.client_name, version=HANSA_VERSION),
                ),
                timeout=30.0,
            )
            self.initialized = True
        except BaseException:
            await asyncio.gather(spawn, return_exceptions=True)
            # never initialized (failed, cancelled or past a deadline): no session to close politely, and the
            # process may ignore SIGTERM, so it is ended quickly instead of after the default 5s grace
            await self.close(terminate_timeout=0.3, skip_close_session=True)
            raise
        dumped = _to_plain_dict(init_resp)
        self.agent_info = dumped.get("agentInfo") or {}
        self.agent_capabilities = dumped.get("agentCapabilities") or {}
        return dumped

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        try:
            while True:
                line = await stream.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    self.stderr_tail.append(text)
                    if len(self.stderr_tail) > 50:
                        self.stderr_tail = self.stderr_tail[-50:]
        except asyncio.CancelledError:
            return
        except Exception:
            return

    async def new_session(
        self,
        *,
        cwd: Path | None = None,
        additional_directories: list[str] | None = None,
        mcp_servers: list[dict[str, Any]] | None = None,
        system_prompt_append: str = "",
        model: str = "",
        thought_level: str = "",
        lock_mode: str = "default",
    ) -> dict[str, Any]:
        """Create a fresh ACP session, lock mode='default', and set model/thought_level."""
        assert self._conn is not None
        mcp_objs, extra_meta = self._session_params(mcp_servers, system_prompt_append)
        resp = await asyncio.wait_for(
            self._conn.new_session(
                cwd=str(cwd or self.cwd),
                additional_directories=additional_directories or None,
                mcp_servers=mcp_objs,
                **extra_meta,
            ),
            timeout=30.0,
        )
        dumped = _to_plain_dict(resp)
        self.transcript = self._armed(TranscriptBuffer(), Path(cwd or self.cwd))
        self.context_used = 0
        self.context_size = DEFAULT_CONTEXT_SIZE  # a new session: never the previous one's capacity
        self._adopt_session(str(dumped.get("sessionId") or ""))
        await self._apply_session_config(dumped.get("configOptions") or [],
                                         lock_mode=lock_mode, model=model, thought_level=thought_level)
        return dumped

    @staticmethod
    def _session_params(
        mcp_servers: list[dict[str, Any]] | None, system_prompt_append: str
    ) -> tuple[list[Any], dict[str, Any]]:
        """MCP server objects and `_meta` extras shared by session/new, session/load and session/resume."""
        mcp_objs: list[Any] = []
        for srv in mcp_servers or []:
            env_vars = [
                EnvVariable(name=str(k), value=str(v))
                for k, v in (srv.get("env") or {}).items()
            ] if isinstance(srv.get("env"), dict) else []
            mcp_objs.append(
                McpServerStdio(
                    name=str(srv["name"]),
                    command=str(srv["command"]),
                    args=[str(a) for a in (srv.get("args") or [])],
                    env=env_vars,
                )
            )
        extra_meta: dict[str, Any] = {}
        if system_prompt_append:
            extra_meta["antigravity"] = {"systemPrompt": {"append": system_prompt_append}}
        return mcp_objs, extra_meta

    def _adopt_session(self, session_id: str) -> None:
        """Make session_id the active session: reset stall state, the turn origin (untrusted until this session's
        first prompt sets it) and the hidden-error tailer."""
        self.session_id = session_id
        self.turn_origin = UNSET_TURN_ORIGIN
        self.context_used_stale = False
        self.is_stalled = False
        self.stall_elapsed_sec = 0.0
        self.last_upstream_error = ""
        self._model_wait_since_mono = None
        self._in_flight_tool_calls.clear()
        self._anon_in_flight.clear()
        self._error_tailer = (
            _TranscriptErrorTailer(self._transcript_home, self.session_id)
            if self._transcript_home is not None and self.session_id
            else None
        )

    async def _apply_session_config(
        self, advertised: object, *, lock_mode: str, model: str, thought_level: str,
    ) -> None:
        options = self._ingest_config_options(advertised)
        for key, value in (("mode", lock_mode), ("model", model), ("thought_level", thought_level)):
            if not value:
                continue
            option = next((o for o in options if key in (o.get("id"), o.get("category"))), {})
            if option.get("currentValue") == value:
                continue
            before = self.config_options
            await self.set_config_if_supported(key, value)
            # A model switch can change effort too. Only skip based on the latest RPC's advertised values.
            options = self.config_options if self.config_options is not before else []

    async def list_sessions(
        self, cwd: Path | str | None = None, *, archived: str = "exclude", timeout: float = 15.0
    ) -> list[dict[str, Any]]:
        """Sessions agy acp knows (session/list), normalized; [] when unsupported, failing or slow.

        agy acp does not strictly filter by cwd and also lists its classifier/helper sessions, so
        callers must treat the result as enrichment only, never as an allowlist.
        """
        if self._conn is None:
            return []
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        deadline = time.monotonic() + max(0.1, timeout)
        try:
            while True:  # every page while time is left; a cursor seen before ends it as a failure
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []  # out of time with pages left: no partial list
                kwargs: dict[str, Any] = {"cwd": str(cwd) if cwd is not None else None, "archived": archived or None}
                if cursor:
                    kwargs["cursor"] = cursor
                resp = await asyncio.wait_for(self._conn.list_sessions(**kwargs), timeout=remaining)
                dumped = _to_plain_dict(resp)
                for item in dumped.get("sessions") or []:
                    d = _to_plain_dict(item)
                    sid = str(d.get("sessionId") or d.get("session_id") or "")
                    if not sid:
                        continue
                    out.append(
                        {
                            "session_id": sid,
                            "cwd": str(d.get("cwd") or ""),
                            "title": str(d.get("title") or ""),
                            "updated_at": str(d.get("updatedAt") or d.get("updated_at") or ""),
                            "archived": bool(d.get("archived") or False),
                        }
                    )
                cursor = str(dumped.get("nextCursor") or "") or None
                if not cursor:
                    return out
                if cursor in seen_cursors:
                    return []  # the agent loops on its cursors: no partial list
                seen_cursors.add(cursor)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - -32601 unsupported, RequestError, timeout on any page: enrichment only
            return []

    async def resume_session(
        self,
        session_id: str,
        *,
        cwd: Path | None = None,
        additional_directories: list[str] | None = None,
        mcp_servers: list[dict[str, Any]] | None = None,
        system_prompt_append: str = "",
        model: str = "",
        thought_level: str = "",
        lock_mode: str = "default",
        replay_history: bool = True,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Reattach to an existing agy acp session (session/load with replay, else session/resume).

        With replay_history, prior history streamed by session/load rebuilds the reasoning-blind
        transcript's tool calls and a short recap (replayed_messages) without emitting live UI events or touching
        turn accounting. A replayed user message is never a principal request: after a resume, authorization comes
        only from prompts the principal sends after it. model / thought_level are applied only when non-empty so
        the resumed session keeps its own (agy's prompt cache is keyed by session, model and thought level).
        Raises the agent's RequestError when the session cannot be reattached.
        """
        assert self._conn is not None
        sid = (session_id or "").strip()
        if not sid:
            raise ValueError("resume_session needs a session id")
        mcp_objs, extra_meta = self._session_params(mcp_servers, system_prompt_append)
        common = {
            "cwd": str(cwd or self.cwd),
            "session_id": sid,
            "mcp_servers": mcp_objs,
            "additional_directories": additional_directories or None,
            **extra_meta,
        }
        replay_transcript = TranscriptBuffer()
        replayed: list[dict[str, str]] = []
        # usage carries over only when reattaching the very session already active, without replay;
        # any other id (also after close_session cleared the active one) starts from 0 and the default size
        same_session = not replay_history and sid == self.session_id
        context_before = self.context_used
        if replay_history:
            self._replay_recap = _ReplayRecap()
            self._replay_open_text = ""
            self._replay_open_role = ""
            self._replay_open_id = ""
            self._replay_context_size = None
            self._replay_updates = 0
            self._replay_transcript = replay_transcript
            self._replay_context_used = None
            self._replay_session_id = sid
            self._replaying_history = True
            try:
                try:
                    resp = await asyncio.wait_for(self._conn.load_session(**common), timeout=timeout)
                except RequestError as exc:
                    if _error_code(exc) != METHOD_NOT_FOUND:
                        raise
                    resp = await asyncio.wait_for(self._conn.resume_session(**common), timeout=timeout)
                await self._settle_replay()
            finally:
                self._replaying_history = False
                self._replay_session_id = ""
                self._seal_replay_message()
            replayed = list(self._replay_recap.messages)
            ctx = self._replay_context_used
            ctx_size = self._replay_context_size
            self._replay_recap = _ReplayRecap()
        else:
            resp = await asyncio.wait_for(self._conn.resume_session(**common), timeout=timeout)
            ctx = None
            ctx_size = None
        dumped = _to_plain_dict(resp)
        # armed only now: a read replayed from history was not hashed when it was made, so it is never vouched for
        self.transcript = self._armed(replay_transcript, Path(cwd or self.cwd))
        self.context_used = int(ctx) if ctx is not None else (context_before if same_session else 0)
        if not same_session:
            # this session's capacity as its own usage reported it, else the default: never another session's
            self.context_size = int(ctx_size) if ctx_size else DEFAULT_CONTEXT_SIZE
        self._text_chunks = []
        self._tool_calls_this_turn = 0
        self._max_tool_calls_turn = None
        self._cancelled_for_max_turns = False
        self._adopt_session(sid)
        await self._apply_session_config(dumped.get("configOptions") or [],
                                         lock_mode=lock_mode, model=model, thought_level=thought_level)
        return {
            "session_id": sid,
            "configOptions": dumped.get("configOptions") or [],
            "replayed_messages": replayed,
            "resumed": True,
        }

    async def _settle_replay(self, *, quiet_sec: float = 0.05, max_sec: float = 1.0) -> None:
        """Let replay notifications already read off the wire finish (the SDK runs each as its own task)."""
        for _ in range(20):
            await asyncio.sleep(0)
        end = time.monotonic() + max_sec
        seen = self._replay_updates
        while time.monotonic() < end:
            await asyncio.sleep(quiet_sec)
            if self._replay_updates == seen:
                return
            seen = self._replay_updates

    def _seal_replay_message(self) -> None:
        """Close the replayed message still receiving chunks into the recap. It never enters the transcript's
        principal requests: an old prompt is history, not the principal's current authorization."""
        role, self._replay_open_role = self._replay_open_role, ""
        self._replay_open_id = ""
        text, self._replay_open_text = self._replay_open_text.strip(), ""
        if not role:
            return
        self._replay_recap.add(role, text)

    def _starts_replay_message(self, role: str, message_id: str, text: str) -> bool:
        """Whether a replayed chunk begins a new message rather than continuing the open one: another role, another
        ACP messageId, or (with no id) a user chunk that is one of hansa's own prompts, which always opens a turn of
        its own. Back-to-back user messages (a prompt that got no reply, then a [hansa] post) so stay apart."""
        if self._replay_open_role != role:
            return True
        if message_id != self._replay_open_id:
            return True
        return role == "user" and bool(self._replay_open_text.strip()) and _is_host_prompt(text)

    def _handle_replay_update(self, dumped: dict[str, Any], kind: str, update: Any) -> None:
        """One session/load history frame: recap + transcript only, never a live event."""
        self._replay_updates += 1
        role = ""
        if kind == "user_message_chunk" or isinstance(update, UserMessageChunk):
            role = "user"
        elif kind == "agent_message_chunk" or isinstance(update, AgentMessageChunk):
            role = "assistant"
        if role:
            content = dumped.get("content") or {}
            txt = str(content.get("text") or "") if isinstance(content, dict) else ""
            if not txt:
                return
            message_id = str(dumped.get("messageId") or dumped.get("message_id") or "")
            if self._starts_replay_message(role, message_id, txt):
                self._seal_replay_message()
                self._replay_open_role = role
                self._replay_open_id = message_id
            if len(self._replay_open_text) < 4 * REPLAY_MAX_CHARS:  # bounded memory per message
                self._replay_open_text = (self._replay_open_text + txt)[: 4 * REPLAY_MAX_CHARS]
            return
        if kind in ("tool_call", "tool_call_update", "agent_thought_chunk", "usage_update") or isinstance(
            update, (ToolCallStart, ToolCallProgress, AgentThoughtChunk, UsageUpdate)
        ):
            self._seal_replay_message()  # a turn boundary: the next text chunk starts a new message
        tb: TranscriptBuffer = self._replay_transcript
        if kind == "tool_call" or isinstance(update, ToolCallStart):
            args = dumped.get("rawInput") or dumped.get("args") or {}
            tb.record_tool_start(
                str(dumped.get("toolCallId") or ""),
                str(dumped.get("name") or dumped.get("title") or ""),
                args if isinstance(args, dict) else {},
            )
            status = str(dumped.get("status") or "")
            if status:
                tb.record_tool_update(str(dumped.get("toolCallId") or ""), status=status, is_error=(status == "failed"))
            return
        if kind == "tool_call_update" or isinstance(update, ToolCallProgress):
            status = str(dumped.get("status") or "")
            tb.record_tool_update(
                str(dumped.get("toolCallId") or ""),
                status=status,
                output_text=_extract_tool_output_text(dumped.get("rawOutput"), dumped.get("content")),
                is_error=(status == "failed"),
            )
            return
        if kind == "usage_update" or isinstance(update, UsageUpdate):
            self._replay_context_used = int(dumped.get("used") or 0)
            size = int(dumped.get("size") or 0)
            if size > 0:
                self._replay_context_size = size
            return
        if kind == "config_option_update" or isinstance(update, ConfigOptionUpdate):
            self._ingest_config_options(dumped.get("configOptions") or [])
            return
        if kind == "available_commands_update" or isinstance(update, AvailableCommandsUpdate):
            self.available_commands = list(dumped.get("availableCommands") or [])
            return
        # agent_thought_chunk, plans, session info: nothing to keep from history

    def _ingest_config_options(self, advertised: object) -> list[dict[str, Any]]:
        """Cache valid options and return only those advertised by this response."""
        if not isinstance(advertised, list):
            return []
        options = [opt for opt in advertised if isinstance(opt, dict)]
        if not options:
            return []
        self.config_options = options
        for opt in options:
            oid = str(opt.get("id") or "")
            val = str(opt.get("currentValue") or "")
            if oid == "model" and val:
                self.current_model = val
            elif oid in ("thought_level", "thinking_level") and val:
                self.current_thought_level = val
            elif oid == "mode" and val:
                self.current_mode = val
        return options

    def _allowed_values(self, config_id: str) -> list[str]:
        for opt in self.config_options:
            if str(opt.get("id") or "") == config_id or str(opt.get("category") or "") == config_id:
                return [str(o.get("value") or "") for o in (opt.get("options") or []) if o.get("value")]
        return []

    async def set_config_if_supported(self, config_id: str, value: str) -> bool:
        """Set an ACP config option if advertised; gracefully resolves exact option ID."""
        if not self._conn or not self.session_id or not value:
            return False
        resolved_id = config_id
        for opt in self.config_options:
            oid = str(opt.get("id") or "")
            cat = str(opt.get("category") or "")
            if oid == config_id or cat == config_id:
                resolved_id = oid
                allowed = [str(o.get("value") or "") for o in (opt.get("options") or [])]
                if allowed and value not in allowed:
                    return False
                break
        try:
            resp = await asyncio.wait_for(
                self._conn.set_config_option(
                    config_id=resolved_id,
                    session_id=self.session_id,
                    value=value,
                ),
                timeout=10.0,
            )
            dumped = _to_plain_dict(resp)
            self._ingest_config_options(dumped.get("configOptions") or [])
            return True
        except Exception:
            return False

    def _touch_model_activity(self) -> None:
        self.is_stalled = False
        self.stall_elapsed_sec = 0.0
        if not self._in_flight_tool_calls and not self._waiting_permissions:
            self._model_wait_since_mono = time.monotonic()

    def _spawn_bg(self, coro: Awaitable[Any]) -> asyncio.Task[Any] | None:
        """RT-12: run coro in the background, keeping a strong reference until it ends."""
        try:
            task = asyncio.get_running_loop().create_task(coro)  # type: ignore[arg-type]
        except RuntimeError:
            close = getattr(coro, "close", None)
            if close is not None:
                close()
            return None
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _expire_anon_tool_calls(self) -> None:
        """RT-7: drop anonymous in-flight entries older than ANON_TOOL_PAUSE_MAX_SEC so they cannot pause the
        stall watchdog for ever."""
        if not self._anon_in_flight:
            return
        now = time.monotonic()
        keep: list[str] = []
        for key in self._anon_in_flight:
            try:
                started = float(key.rsplit("@", 1)[1])
            except (IndexError, ValueError):
                started = 0.0
            if now - started >= ANON_TOOL_PAUSE_MAX_SEC:
                self._in_flight_tool_calls.discard(key)
            else:
                keep.append(key)
        self._anon_in_flight = keep

    def _close_anon_tool_call(self) -> None:
        """RT-7: a terminal update without a toolCallId ends the oldest anonymous in-flight call."""
        if self._anon_in_flight:
            self._in_flight_tool_calls.discard(self._anon_in_flight.pop(0))

    def _is_watchdog_paused(self) -> bool:
        self._expire_anon_tool_calls()
        if self._waiting_permissions or self._in_flight_tool_calls:
            return True
        if self._pause_watchdog_fn is not None:
            try:
                return bool(self._pause_watchdog_fn())
            except Exception:
                return False
        return False

    async def prompt(
        self,
        text: str,
        *,
        origin: str,
        max_tool_calls: int | None = None,
        stall_warn_sec: float = 0.0,
        stall_repeat_sec: float = 30.0,
        stall_abort_sec: float = 0.0,
        inspect_transcript_errors: bool = False,
        cancel_grace_sec: float = 10.0,
        turn_deadline_sec: float = 0.0,
        watchdog_poll_sec: float | None = None,
    ) -> dict[str, Any]:
        """Send one prompt turn and collect streamed reply text + usage summary.

        `origin` has no default: every caller names who the prompt is from, and only "principal" records the text
        as a principal request.
        When `stall_warn_sec` / `stall_abort_sec` / `inspect_transcript_errors` are enabled,
        a background model-wait watchdog monitors silent gaps ONLY while waiting for the model
        (pausing during active tool calls, helper runs, or human permission prompts).

        A turn guard runs whatever is in flight. It raises ACPTurnEndedError, after which agy is to be restarted,
        when the agy process exits, when `turn_deadline_sec` (counted from the prompt's start; 0 for none) passes, or
        when agy gives no stop reason within `cancel_grace_sec` of a session/cancel (cancel(), end_turn() or the
        deadline). A prompt its caller abandons gets the same grace period in the background (settle()).
        """
        assert self._conn is not None and self.session_id
        if self.ended_reason:
            raise self._turn_ended("ended", time.monotonic(), None, tool_calls=0)
        self.turn_origin = origin
        if origin == "principal":
            self.transcript.record_principal_request(text)
        self._text_chunks = []
        self._tool_calls_this_turn = 0
        self._max_tool_calls_turn = max_tool_calls
        self._cancelled_for_max_turns = False
        self._in_flight_tool_calls.clear()
        self._anon_in_flight.clear()
        self.is_stalled = False
        self.stall_elapsed_sec = 0.0
        self.last_upstream_error = ""
        self._model_wait_since_mono = time.monotonic()
        cancel_sent = False
        started = time.monotonic()
        proc = self._proc
        self._turn_grace_sec = max(0.1, float(cancel_grace_sec))
        self._turn_deadline_sec = max(0.0, float(turn_deadline_sec or 0.0))
        self._turn_end_reason = ""
        self._cancel_sent_mono = None
        self._turn_wake = asyncio.Event()
        self._prompt_running = True

        prompt_task: asyncio.Task[Any] = asyncio.create_task(
            self._conn.prompt(
                session_id=self.session_id,
                prompt=[TextContentBlock(text=text)],
            )
        )
        # its outcome is always retrieved, also when it fails after this prompt stopped waiting (agy closed meanwhile)
        prompt_task.add_done_callback(lambda t: None if t.cancelled() else t.exception())

        use_watchdog = (
            stall_warn_sec > 0.0
            or stall_abort_sec > 0.0
            or (inspect_transcript_errors and self._error_tailer is not None)
        )
        watchdog_task: asyncio.Task[dict[str, Any] | None] | None = None
        watchdog_abort_info: dict[str, Any] | None = None
        if use_watchdog:
            positive_bounds = [x for x in (stall_warn_sec, stall_abort_sec) if x > 0.0]
            if watchdog_poll_sec is not None:
                poll_interval = max(0.02, float(watchdog_poll_sec))
            elif positive_bounds:
                poll_interval = min(5.0, max(0.05, min(positive_bounds) / 4.0))
            else:
                poll_interval = 5.0
            err_tail_delay = min(15.0, stall_warn_sec if stall_warn_sec > 0.0 else 15.0)
            repeat_sec = max(0.1, float(stall_repeat_sec))

            async def _run_watchdog() -> dict[str, Any] | None:
                nonlocal watchdog_abort_info
                last_warn_mono = 0.0
                while not prompt_task.done():
                    await asyncio.sleep(poll_interval)
                    if prompt_task.done():
                        return None
                    if self._is_watchdog_paused():
                        self._model_wait_since_mono = None
                        self.is_stalled = False
                        self.stall_elapsed_sec = 0.0
                        continue
                    now = time.monotonic()
                    if self._model_wait_since_mono is None:
                        self._model_wait_since_mono = now
                        continue
                    elapsed = now - self._model_wait_since_mono
                    if inspect_transcript_errors and self._error_tailer is not None and elapsed >= err_tail_delay:
                        for err_msg in self._error_tailer.poll_new_errors():
                            self.last_upstream_error = err_msg
                            await self._emit(
                                {
                                    "type": "upstream_error",
                                    "role": self.role,
                                    "session_id": self.session_id,
                                    "message": err_msg,
                                    "elapsed_sec": round(elapsed, 1),
                                    "context_used": self.context_used,
                                }
                            )
                    if stall_abort_sec > 0.0 and elapsed >= stall_abort_sec:
                        self.is_stalled = True
                        self.stall_elapsed_sec = elapsed
                        info = {
                            "elapsed_sec": elapsed,
                            "tool_calls_started": self._tool_calls_this_turn,
                            "context_used": self.context_used,
                            "last_upstream_error": self.last_upstream_error,
                        }
                        watchdog_abort_info = info
                        await self._emit(
                            {
                                "type": "stall_timeout",
                                "role": self.role,
                                "session_id": self.session_id,
                                "elapsed_sec": round(elapsed, 1),
                                "context_used": self.context_used,
                                "tool_calls_started": self._tool_calls_this_turn,
                                "last_upstream_error": self.last_upstream_error,
                            }
                        )
                        return info
                    if stall_warn_sec > 0.0 and elapsed >= stall_warn_sec:
                        self.is_stalled = True
                        self.stall_elapsed_sec = elapsed
                        if last_warn_mono <= 0.0 or (now - last_warn_mono) >= repeat_sec:
                            last_warn_mono = now
                            await self._emit(
                                {
                                    "type": "stall_warning",
                                    "role": self.role,
                                    "session_id": self.session_id,
                                    "elapsed_sec": round(elapsed, 1),
                                    "context_used": self.context_used,
                                    "phase": "waiting_for_model",
                                    "last_upstream_error": self.last_upstream_error,
                                }
                            )
                return None

            watchdog_task = asyncio.create_task(_run_watchdog())

        guard_poll = 1.0 if watchdog_poll_sec is None else min(1.0, max(0.02, float(watchdog_poll_sec)))
        guard_task: asyncio.Task[str] = asyncio.create_task(self._guard_turn(proc, started, guard_poll))

        try:
            # prompt_task is only waited on, never awaited directly: a cancelled caller leaves it running, so finally
            # can send session/cancel and give agy its grace period
            while True:
                waiting: set[asyncio.Task[Any]] = {prompt_task, guard_task}
                if watchdog_task is not None and not watchdog_task.done():
                    waiting.add(watchdog_task)
                done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                abort_info = watchdog_abort_info
                if abort_info is None and watchdog_task in done and not watchdog_task.cancelled():
                    abort_info = watchdog_task.result()
                if abort_info is not None and not self._turn_end_reason:
                    if not prompt_task.done():
                        cancel_sent = True
                        await self.cancel()
                    wedged = False
                    try:
                        await asyncio.wait_for(asyncio.shield(prompt_task), timeout=max(0.1, cancel_grace_sec))
                    except asyncio.TimeoutError:
                        wedged = True
                        prompt_task.cancel()
                        try:
                            await prompt_task
                        except BaseException:
                            pass
                    except BaseException:
                        pass
                    # an agy that exited meanwhile is restarted too, not left behind for the next turn to find
                    wedged = wedged or self._proc_gone(proc)
                    if wedged:
                        self._mark_restart("wedged")
                    elapsed = float(abort_info["elapsed_sec"])
                    tc_n = int(abort_info["tool_calls_started"])
                    ctx_u = int(abort_info["context_used"])
                    last_err = str(abort_info.get("last_upstream_error") or "")
                    detail = f" (upstream: {last_err})" if last_err else ""
                    raise ACPStallTimeoutError(
                        f"Antigravity ACP {self.role} stalled waiting for model after {elapsed:.1f}s "
                        f"(context={ctx_u:,} tokens, tool_calls={tc_n}){detail}",
                        elapsed_sec=elapsed,
                        tool_calls_started=tc_n,
                        context_used=ctx_u,
                        wedged=wedged,
                        last_upstream_error=last_err,
                    )
                if prompt_task.done() or guard_task.done():
                    break
            if not prompt_task.done():
                # the guard ended the turn: agy exited, or gave no stop reason within the grace period
                raise self._turn_ended(guard_task.result(), started, proc)
            failure = prompt_task.exception()
            if failure is not None:
                if await self._exited_after(proc, failure):
                    raise self._turn_ended("exited", started, proc) from failure
                if self._turn_end_reason:
                    raise self._turn_ended(self._turn_end_reason, started, proc) from failure
                raise failure
            resp = prompt_task.result()
            if self._turn_end_reason in ("deadline", "ended"):
                # agy stopped the turn as asked, but it passed its deadline or the host ended it: agy is restarted
                raise self._turn_ended(self._turn_end_reason, started, proc)
        finally:
            self._prompt_running = False
            self._turn_wake = None
            for side_task in (guard_task, watchdog_task):
                if side_task is not None:
                    if not side_task.done():
                        side_task.cancel()
                    try:
                        await side_task
                    except BaseException:
                        pass
            if not prompt_task.done():
                if self._closing or self._proc_gone(proc) or self.needs_restart:
                    # nothing left to settle: agy exited, is being closed, or is to be restarted (the turn was ended),
                    # which stops what it still runs
                    if self._proc_gone(proc):
                        self._mark_restart("exited")
                    prompt_task.cancel()
                    try:
                        await prompt_task
                    except BaseException:
                        pass
                else:
                    # RT-4: this turn is being abandoned (cancelled caller, deadline, error) while the agent still
                    # runs it: tell the agent (session/cancel) before dropping our side, so it does not keep working
                    # in the background. Shielded, so a second cancellation cannot skip it.
                    if not cancel_sent and self._cancel_sent_mono is None:
                        self._cancel_sent_mono = time.monotonic()
                        try:
                            await asyncio.shield(self._spawn_bg(self.cancel()) or asyncio.sleep(0))
                        except BaseException:  # noqa: BLE001 - the original exception propagates after finally
                            pass
                    # agy has the rest of its grace period to give the stop reason; settle() waits for that
                    sent = self._cancel_sent_mono if self._cancel_sent_mono is not None else time.monotonic()
                    remaining = sent + self._turn_grace_sec - time.monotonic()
                    self._settle_task = self._spawn_bg(self._settle_abandoned(prompt_task, proc, remaining))
                    if self._settle_task is None:
                        prompt_task.cancel()
            self._in_flight_tool_calls.clear()
            self._anon_in_flight.clear()
            self._model_wait_since_mono = None
            self.is_stalled = False
            self.stall_elapsed_sec = 0.0
            # the turn is over (answered, failed or cancelled): a tool call that still arrives is not this turn's,
            # so it is judged as untrusted until the next prompt names its origin
            self.turn_origin = UNSET_TURN_ORIGIN

        dumped = _to_plain_dict(resp)
        if inspect_transcript_errors:
            self._check_transcript_layout()  # never awaits: the finished turn's result is handed back first
        return {
            "text": "".join(self._text_chunks),
            "stop_reason": str(dumped.get("stopReason") or ""),
            "usage": dumped.get("usage") or {},
            "tool_calls_count": self._tool_calls_this_turn,
            "hit_max_turns": self._cancelled_for_max_turns,
            "session_id": self.session_id,
            "model": self.current_model,
            "thought_level": self.current_thought_level,
        }

    def _check_transcript_layout(self) -> None:
        """After a finished turn: report once per session (event `transcript_unrecognised`) that the error tailer
        found no record of a kind it knows in what the session appended, so quota errors would go unnoticed.
        Synchronous: the read is in place (bounded, and only until one known record turns up) and the event is
        scheduled, not awaited, so nothing between the finished turn and its result can be cancelled."""
        tailer = self._error_tailer
        if tailer is None or getattr(tailer, "layout_warned", False):
            return
        try:
            if not tailer.layout_unrecognised_after_turn():
                return
        except Exception:  # noqa: BLE001 - the check never fails a finished turn
            return
        tailer.layout_warned = True
        self._spawn_bg(self._emit_quietly({"type": "transcript_unrecognised", "source": "error_tailer",
                                           "role": self.role, "session_id": self.session_id}))

    async def _emit_quietly(self, event: dict[str, Any]) -> None:
        """_emit for a scheduled event: a failing observer is ignored."""
        try:
            await self._emit(event)
        except Exception:  # noqa: BLE001
            pass

    async def _guard_turn(self, proc: Any, started: float, poll: float) -> str:
        """Why the running prompt must end now, whatever is in flight: "exited" once the agy process has exited, or,
        when a session/cancel got no stop reason within the grace period, why it was sent ("deadline" when the turn
        passed its deadline, "ended" when the host ended it, else "cancel_unconfirmed"). Runs until one of these
        holds; the prompt cancels it when it ends first."""
        try:
            while True:
                if self._proc_gone(proc):
                    return "exited"
                now = time.monotonic()
                deadline = self._turn_deadline_sec
                if deadline > 0.0 and not self._turn_end_reason and now - started >= deadline:
                    self._turn_end_reason = "deadline"
                    await self.cancel()  # as after any cancel, agy now has the grace period to stop the turn
                    continue
                waits = [poll]
                sent = self._cancel_sent_mono
                if sent is not None:
                    left = sent + self._turn_grace_sec - now
                    if left <= 0.0:
                        return self._turn_end_reason or "cancel_unconfirmed"
                    waits.append(left)
                if deadline > 0.0 and not self._turn_end_reason:
                    waits.append(started + deadline - now)
                wake = self._turn_wake
                if wake is None:
                    await asyncio.sleep(max(0.0, min(waits)))
                    continue
                wake.clear()  # cancel() sets it: the grace period is then counted at once
                try:
                    await asyncio.wait_for(wake.wait(), timeout=max(0.0, min(waits)))
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a fault here never ends a turn: the prompt runs on as without the guard
            await asyncio.Event().wait()
            return ""

    async def _exited_after(self, proc: Any, failure: BaseException) -> bool:
        """The prompt failed with `failure`: whether agy exited or closed its connection (the SDK fails a pending
        request with ConnectionError once agy's output ends), so it must be restarted. Its exit is waited for
        briefly, so the exit code can be named. agy's own error answers are not an exit."""
        if self._closing or proc is None:
            return False
        if getattr(proc, "returncode", None) is not None:
            return True
        if not isinstance(failure, (ConnectionError, EOFError)):
            return False
        end = time.monotonic() + 2.0
        while getattr(proc, "returncode", None) is None and time.monotonic() < end:
            await asyncio.sleep(0.05)
        return True

    def _turn_ended(self, reason: str, started: float, proc: Any, *, tool_calls: int | None = None) -> ACPTurnEndedError:
        """The error that ends the running prompt for `reason` (see ACPTurnEndedError); agy is to be restarted."""
        self._mark_restart(reason)
        returncode = getattr(proc, "returncode", None) if proc is not None else None
        who = f"Antigravity ACP {self.role}"
        if reason == "exited":
            how = f"exited (exit code {returncode})" if returncode is not None else "closed its connection"
            message = f"{who}: agy {how} during the prompt"
        elif reason == "deadline":
            message = f"{who} turn passed its deadline (watchdog.turn_deadline_sec) and was ended"
        elif reason == "ended":
            message = f"{who} turn was ended to restart agy ({self.ended_reason or 'by the host'})"
        else:
            message = f"{who}: agy gave no stop reason within the cancel grace period, so the turn was ended"
        return ACPTurnEndedError(
            message,
            reason=reason,
            elapsed_sec=max(0.0, time.monotonic() - started),
            tool_calls_started=self._tool_calls_this_turn if tool_calls is None else tool_calls,
            context_used=self.context_used,
            returncode=returncode,
            deadline_sec=self._turn_deadline_sec,
            grace_sec=self._turn_grace_sec,
            last_upstream_error=self.last_upstream_error,
        )

    async def _settle_abandoned(self, prompt_task: asyncio.Task[Any], proc: Any, remaining: float) -> None:
        """An abandoned prompt agy may still be running gets the rest of its grace period to give its stop reason.
        Without one agy is to be restarted (needs_restart), and its process group is stopped now, so nothing of the
        old turn keeps running until the restart."""
        try:
            if remaining > 0.0 and not prompt_task.done():
                await asyncio.wait({prompt_task}, timeout=remaining)
            if prompt_task.done():
                if not prompt_task.cancelled():
                    prompt_task.exception()  # agy answered: nothing of the turn is left running
                return
            self._mark_restart("abandoned")
            if proc is None or proc is not self._proc or self._closing or self._proc_gone(proc):
                return
            self._signal_proc(signal.SIGTERM)
            end = time.monotonic() + 2.0
            while getattr(proc, "returncode", None) is None and time.monotonic() < end:
                await asyncio.sleep(0.05)
            if getattr(proc, "returncode", None) is None and proc is self._proc:
                self._signal_proc(signal.SIGKILL)
        finally:
            if not prompt_task.done():
                prompt_task.cancel()

    async def settle(self) -> bool:
        """Before a new prompt: wait for an abandoned prompt to settle (at most the rest of its grace period). True
        when agy must be restarted first: it gave no stop reason in time, a turn was ended (also by end_turn()), or
        it exited since."""
        task = self._settle_task
        if task is not None and not task.done():
            await asyncio.wait({task})
        proc = self._proc
        if proc is not None and getattr(proc, "returncode", None) is not None and not self._closing:
            self._mark_restart("exited")
        return self.needs_restart

    async def end_turn(self, why: str = "") -> None:
        """The host ends this driver's turns to restart agy itself (/reconnect). The running prompt, if any, gets a
        session/cancel and agy the grace period to stop it; it then raises ACPTurnEndedError("ended") either way, and
        so does every later prompt of this driver, at once."""
        self.ended_reason = why or "ended"
        self._mark_restart("ended")
        if self._prompt_running:
            self._turn_end_reason = "ended"
            await self.cancel()

    async def compact(
        self,
        *,
        stall_warn_sec: float = 0.0,
        stall_repeat_sec: float = 30.0,
        stall_abort_sec: float = 0.0,
        inspect_transcript_errors: bool = False,
        cancel_grace_sec: float = 10.0,
        turn_deadline_sec: float = 0.0,
    ) -> dict[str, Any]:
        """Trigger Antigravity's native /compact over ACP and bump transcript prefix revision."""
        before = self.context_used
        self._compact_context_before = before
        self._in_compact = True
        try:
            res = await self.prompt(
                "/compact",
                origin="system",
                stall_warn_sec=stall_warn_sec,
                stall_repeat_sec=stall_repeat_sec,
                stall_abort_sec=stall_abort_sec,
                inspect_transcript_errors=inspect_transcript_errors,
                cancel_grace_sec=cancel_grace_sec,
                turn_deadline_sec=turn_deadline_sec,
            )
        finally:
            self._in_compact = False
        self.context_used_stale = self.context_used >= before
        self.transcript.bump_revision()
        return res

    async def cancel(self) -> None:
        """session/cancel for the active session. While a prompt runs, agy then has the prompt's cancel grace period
        to give its stop reason; past it the prompt raises ACPTurnEndedError and agy is to be restarted. A failure to
        send it is reported as a system_log event, never dropped silently."""
        if self._prompt_running and self._cancel_sent_mono is None:
            self._cancel_sent_mono = time.monotonic()
            if self._turn_wake is not None:
                self._turn_wake.set()
        if self._conn and self.session_id:
            try:
                await asyncio.wait_for(self._conn.cancel(session_id=self.session_id), timeout=3.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reported; the grace period runs all the same
                detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                self.last_cancel_error = detail
                try:
                    await self._emit({"type": "system_log", "level": "warn", "role": self.role,
                                      "session_id": self.session_id,
                                      "text": f"hansa: session/cancel to agy ({self.role}) failed: {detail}"})
                except Exception:  # noqa: BLE001 - an observer failure never turns a cancel into an error
                    pass

    async def close_session(self, *, timeout: float = 1.5) -> None:
        self.context_used_stale = False
        if self._conn and self.session_id:
            sid = self.session_id
            self.session_id = ""
            try:
                await asyncio.wait_for(self._conn.close_session(session_id=sid), timeout=max(0.1, timeout))
            except Exception:
                pass

    async def close(self, *, terminate_timeout: float = 5.0, skip_close_session: bool = False) -> None:
        self._closing = True  # a prompt failing from here on failed because of this close, not an agy exit
        if not skip_close_session:
            await self.close_session(timeout=min(1.5, max(0.2, terminate_timeout)))
        else:
            self.session_id = ""
            self.context_used_stale = False
        if self._conn is not None:
            try:
                await asyncio.wait_for(self._conn.close(), timeout=min(1.5, max(0.2, terminate_timeout)))
            except Exception:
                pass
            self._conn = None
        if self._proc is not None:
            if self._proc.stdin is not None and not self._proc.stdin.is_closing():
                try:
                    self._proc.stdin.close()
                except Exception:
                    pass
            if self._proc.returncode is None:
                # RT-10: end the agent's whole process group (it was started in its own session), tolerating a
                # process that is already gone
                self._signal_proc(signal.SIGTERM)
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=max(0.2, terminate_timeout))
                except asyncio.TimeoutError:
                    self._signal_proc(signal.SIGKILL)
                    try:
                        await asyncio.wait_for(self._proc.wait(), timeout=5.0)
                    except asyncio.TimeoutError:
                        pass
            # RT-10: always end the recorded process group too, also when the agent itself already exited
            # (session/close, stdin EOF): descendants it started never outlive the driver
            await self._terminate_group(max(0.2, terminate_timeout))
            transport = getattr(self._proc, "_transport", None)
            if transport is not None:
                try:
                    transport.close()
                except Exception:
                    pass
            self._proc = None
        if self._stderr_task is not None:
            if not self._stderr_task.done():
                self._stderr_task.cancel()
            try:
                await self._stderr_task
            except BaseException:
                pass
            self._stderr_task = None

        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()

    def _signal_group(self, sig: int) -> bool:
        """Signal the agent's recorded process group (never this process's own). False once the group is gone."""
        pgid = self._proc_pgid
        if pgid is None or pgid == os.getpgrp():
            return False
        try:
            os.killpg(pgid, sig)
            return True
        except ProcessLookupError:
            return False
        except (PermissionError, OSError):
            return False

    async def _terminate_group(self, timeout: float) -> None:
        """SIGTERM the recorded process group, wait up to timeout for it to empty, then SIGKILL what is left."""
        if self._proc_pgid is None:
            return
        try:
            if not self._signal_group(signal.SIGTERM):
                return
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                await asyncio.sleep(0.05)
                if not self._signal_group(0):
                    return
            self._signal_group(signal.SIGKILL)
        finally:
            self._proc_pgid = None

    def _signal_proc(self, sig: int) -> None:
        """Signal the agent and its process group; a process that already ended is not an error."""
        proc = self._proc
        if proc is None:
            return
        self._signal_group(sig)
        try:
            proc.send_signal(sig)
        except (ProcessLookupError, OSError):
            pass

    async def _emit(self, event: dict[str, Any]) -> None:
        if self._on_event is None:
            return
        res = self._on_event(event)
        if asyncio.iscoroutine(res):
            await res

    async def _handle_permission_request(self, ev: PermissionPromptEvent) -> bool | str | None:
        """Resolve a permission request through the autonomous handler; reject on none, error or timeout.

        Requests are counted: with several in flight the stall watchdog restarts only once the last is answered."""
        self._waiting_permissions += 1
        self._model_wait_since_mono = None
        self.is_stalled = False
        self.stall_elapsed_sec = 0.0
        try:
            if self._on_permission is None:
                return False  # fail-closed: no handler registered
            try:
                return await asyncio.wait_for(self._on_permission(ev), timeout=PERMISSION_HANDLER_TIMEOUT_SEC)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - timeout or handler failure rejects
                return False
        finally:
            self._waiting_permissions = max(0, self._waiting_permissions - 1)
            if not self._waiting_permissions and not self._in_flight_tool_calls:
                self._model_wait_since_mono = time.monotonic()

    async def _handle_session_update(self, session_id: str, update: Any) -> None:
        dumped = _to_plain_dict(update)
        kind = str(dumped.get("sessionUpdate") or "")
        if self._replaying_history:
            # RT-14: only the session being replayed rebuilds the transcript
            if self._replay_session_id and session_id != self._replay_session_id:
                return
            self._handle_replay_update(dumped, kind, update)
            return
        # RT-14: a late frame of a closed or other session never touches the active one's state
        if not self.session_id or session_id != self.session_id:
            return
        if kind == "user_message_chunk" or isinstance(update, UserMessageChunk):
            return  # echoes of our own prompts: nothing to stream
        if kind == "agent_message_chunk" or isinstance(update, AgentMessageChunk):
            self._touch_model_activity()
            content = dumped.get("content") or {}
            txt = str(content.get("text") or "")
            if txt:
                self._text_chunks.append(txt)
                await self._emit({"type": "text_chunk", "session_id": session_id, "role": self.role, "text": txt})
            return

        if kind == "agent_thought_chunk" or isinstance(update, AgentThoughtChunk):
            self._touch_model_activity()
            content = dumped.get("content") or {}
            txt = str(content.get("text") or "")
            if txt:
                await self._emit({"type": "thought_chunk", "session_id": session_id, "role": self.role, "text": txt})
            return

        if kind == "usage_update" or isinstance(update, UsageUpdate):
            self._touch_model_activity()
            used = int(dumped.get("used") or 0)
            size = int(dumped.get("size") or self.context_size)
            if size > 0:
                self.context_size = size
            # agy can report the summarization call's billing count during /compact.
            if self._in_compact and not 0 < used < self._compact_context_before:
                return
            self.context_used = used
            self.context_used_stale = False
            await self._emit(
                {"type": "usage_update", "session_id": session_id, "role": self.role, "used": used, "size": size}
            )
            return

        if kind == "config_option_update" or isinstance(update, ConfigOptionUpdate):
            self._ingest_config_options(dumped.get("configOptions") or [])
            await self._emit(
                {
                    "type": "config_update",
                    "session_id": session_id,
                    "role": self.role,
                    "model": self.current_model,
                    "thought_level": self.current_thought_level,
                    "mode": self.current_mode,
                }
            )
            return

        if kind == "available_commands_update" or isinstance(update, AvailableCommandsUpdate):
            self.available_commands = list(dumped.get("availableCommands") or [])
            return

        if kind == "tool_call" or isinstance(update, ToolCallStart):
            tc_id = str(dumped.get("toolCallId") or "")
            name = str(dumped.get("name") or dumped.get("title") or "")
            args = dumped.get("rawInput") or dumped.get("args") or {}
            if not isinstance(args, dict):
                args = {}
            status = str(dumped.get("status") or "in_progress")
            self.transcript.record_tool_start(tc_id, name, args)
            self._tool_calls_this_turn += 1
            if status not in ("completed", "failed", "cancelled"):
                if tc_id:
                    self._in_flight_tool_calls.add(tc_id)
                else:
                    # RT-7: anonymous: tracked separately (oldest-first, time-bounded) so it cannot pin the pause
                    self._anon_seq += 1
                    key = f"anon-{self._anon_seq}@{time.monotonic()}"
                    self._anon_in_flight.append(key)
                    self._in_flight_tool_calls.add(key)
                self._model_wait_since_mono = None
                self.is_stalled = False
                self.stall_elapsed_sec = 0.0
            await self._emit(
                {
                    "type": "tool_call",
                    "session_id": session_id,
                    "role": self.role,
                    "tool_call_id": tc_id,
                    "name": name,
                    "title": str(dumped.get("title") or name),
                    "args": args,
                    "status": status,
                }
            )
            if (
                self._max_tool_calls_turn is not None
                and self._tool_calls_this_turn > self._max_tool_calls_turn
                and not self._cancelled_for_max_turns
            ):
                self._cancelled_for_max_turns = True
                self._spawn_bg(self.cancel())
            return

        if kind == "tool_call_update" or isinstance(update, ToolCallProgress):
            tc_id = str(dumped.get("toolCallId") or "")
            status = str(dumped.get("status") or "")
            out_text = _extract_tool_output_text(dumped.get("rawOutput"), dumped.get("content"))
            self.transcript.record_tool_update(
                tc_id,
                status=status,
                output_text=out_text,
                is_error=(status == "failed"),
            )
            if status in ("completed", "failed", "cancelled"):
                if tc_id:
                    self._in_flight_tool_calls.discard(tc_id)
                else:
                    self._close_anon_tool_call()
                if not self._in_flight_tool_calls and not self._waiting_permissions:
                    self._model_wait_since_mono = time.monotonic()
            await self._emit(
                {
                    "type": "tool_call_update",
                    "session_id": session_id,
                    "role": self.role,
                    "tool_call_id": tc_id,
                    "name": str(dumped.get("name") or ""),
                    "title": str(dumped.get("title") or ""),
                    "status": status,
                    "output_preview": out_text[:4000],
                }
            )
            return

        if kind == "session_info_update" or isinstance(update, SessionInfoUpdate):
            await self._emit(
                {
                    "type": "session_info",
                    "session_id": session_id,
                    "role": self.role,
                    "title": str(dumped.get("title") or ""),
                }
            )
