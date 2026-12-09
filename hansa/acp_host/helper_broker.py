"""Pseudo-Subagent Helper Broker driving isolated `agy acp --process-per-session` sessions.

Replaces native Antigravity subagents for Hansa's three roles (`scout`, `reviewer`, `operator`):
- Independently sets per-role `model`, `thought_level`, `max_turns`, and role systemPrompt
  (via `_meta.antigravity.systemPrompt.append` from `hansa/agents/<role>.md`).
- Maintains a warm standby `agy acp --process-per-session` process so helper dispatch avoids
  the ~5.1s cold-start penalty measured in Phase 0.
- Isolates helpers with `PROJECT_MEMORY_MODE=readonly` (no Stop-hook hijacking), `mcp_servers=[]`
  (no recursive subagent spawning), and routes every tool call through the ACP Host's
  `AutoApprovalService` (`scout`/`reviewer` hard read-only via `helper_bash.py`; `operator`
  governed by the 3-tier classifier; its ACP permission prompts resolve autonomously through the
  host's AutoApprovalService handler, never an interactive TUI prompt).
- Records per-run token usage (with provider and model) to `<desk>/.hansa/helper-usage.jsonl` for exact
  `hansa cost` attribution.
- Seeds a helper's principal requests only from the coordinator's genuine principal requests; the
  coordinator's own brief is model-authored delegation context (`delegation_untrusted`), never authorization.
- Opens every helper session in the desk (cwd = desk root, lane repos as additional directories) so the
  desk's workspace hooks always load; a requested work folder is passed in the prompt.
- Bounds each run by a hard wall-clock deadline (`helpers.max_wall_sec`) and cancels it cleanly when hit.
- Runs either in the foreground (the coordinator's tool call waits for it) or in the background (the host launches it
  as a tracked task, at most MAX_BACKGROUND_HELPERS at once); a background run keeps the coordinator turn origin it was
  launched under, and its driver events carry its run id.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..coord_antigravity import HELPER_ROLES, map_effort, split_antigravity_model_spec
from ..desk import Desk
from .asyncio_compat import LoopLock
from .session_driver import (
    ACPProcessDriver,
    ACPStallTimeoutError,
    EventCallback,
    PermissionHandler,
    PermissionPromptEvent,
    TranscriptBuffer,
)

AGENTS_DIR = Path(__file__).resolve().parent.parent / "agents"
FRONTMATTER_RE = re.compile(r"^---\s*\n([\s\S]*?)\n---\s*\n?", re.MULTILINE)
HELPER_USAGE_FILE = "helper-usage.jsonl"
# Hard wall-clock limit of one helper run (seconds), kept under helper_mcp.RPC_TIMEOUT_SEC (600s) so the
# coordinator always gets the broker's answer, not a socket timeout.
DEFAULT_HELPER_MAX_WALL_SEC = 540.0
MAX_DELEGATION_CHARS = 8_000
DELEGATION_ORIGIN = "coordinator_delegation"  # a helper turn's origin: model-authored, not the principal's
MAX_BACKGROUND_HELPERS = 8  # background helper runs one host keeps at once; a further launch is refused at once


@dataclass
class HelperSessionContext:
    run_id: str
    role: str
    session_id: str
    cwd: Path
    transcript: TranscriptBuffer
    started_at: float = field(default_factory=time.time)
    # a warm standby claimed for this run: its process was started with HANSA_HELPER_RUN_ID=standby, so its hook
    # calls carry that run id (with this run's own session id)
    from_standby: bool = False
    # launched with background=true: the coordinator did not wait for it (its turn may have ended)
    background: bool = False
    # the coordinator turn origin a background run was launched under; its tool calls keep it, so a later turn of
    # another origin never changes what the run may do ("" for a foreground run, which follows the live turn)
    launch_origin: str = ""


def load_helper_definition(role: str) -> tuple[dict[str, str], str]:
    """Read `hansa/agents/<role>.md`, returning (frontmatter_kv, markdown_body)."""
    if role not in HELPER_ROLES:
        raise ValueError(f"Unknown Hansa helper role: {role!r}; expected one of {', '.join(HELPER_ROLES)}")
    path = AGENTS_DIR / f"{role}.md"
    raw = path.read_text(encoding="utf-8")
    meta: dict[str, str] = {}
    body = raw
    m = FRONTMATTER_RE.match(raw)
    if m:
        for line in m.group(1).splitlines():
            if ":" in line and not line.startswith(" ") and not line.startswith("\t"):
                k, _, v = line.partition(":")
                meta[k.strip().lower()] = v.strip().strip("'\"")
        body = raw[m.end() :].lstrip("\n")
    return meta, body


def resolve_helper_spec(
    role: str,
    *,
    coordinator_model: str,
    desk_settings: dict[str, Any],
    policy: dict[str, Any],
    call_model: str = "",
    call_thought_level: str = "",
    call_max_turns: int | None = None,
) -> tuple[str, str, int, str]:
    """Resolve (model, thought_level, max_turns, system_prompt_append) for a helper call."""
    meta, body = load_helper_definition(role)
    helpers_cfg = policy.get("helpers") if isinstance(policy.get("helpers"), dict) else {}
    role_cfg = helpers_cfg.get(role) if isinstance(helpers_cfg.get(role), dict) else {}

    raw_model = (
        (call_model or "").strip()
        or str(role_cfg.get("model") or "").strip()
        or str(desk_settings.get("helpers_model") or "").strip()
        or coordinator_model
    )
    web_effort = str(desk_settings.get("helpers_effort") or "").strip()
    raw_effort = (
        web_effort
        or (call_thought_level or "").strip()
        or str(role_cfg.get("thought_level") or "").strip()
        or meta.get("effort", "")
    )
    model, thought = split_antigravity_model_spec(raw_model, raw_effort)
    if not thought:
        thought = map_effort(raw_effort)

    default_max = int(helpers_cfg.get("default_max_turns") or 24)
    role_max = int(role_cfg.get("max_turns") or default_max)
    max_turns = int(call_max_turns) if call_max_turns is not None else role_max
    max_turns = max(1, min(max_turns, 200))

    role_banner = (
        f"[Hansa Helper Role: {role}]\n"
        f"You are running inside an isolated Hansa pseudo-subagent session.\n"
        f"Do NOT attempt to spawn further subagents or modify `.hansa/` or `.agents/`.\n"
        f"Return a concise, factual report to the coordinator.\n\n"
    )
    return model, thought, max_turns, role_banner + body


STANDBY_RUN_ID = "standby"  # the role and run id a warm standby process is started with
_INT_TEXT_RE = re.compile(r"([+-]?)([0-9]+)")
_MAX_TURNS_LIMIT = 200


def _shown(value: Any) -> str:
    """A bounded repr of a refused helper call argument, for its error message."""
    shown = repr(value)
    return shown[:37] + "..." if len(shown) > 40 else shown


def parse_max_turns(value: Any) -> tuple[int | None, str]:
    """(max_turns, error) for a helper call's max_turns: None, an int (never a bool) or an exact base-10 integer
    string, in 1..200. Fractional numbers ("1.5", 200.5), floats, bools and anything else are refused, not rounded.

    Integer text is checked by its significant digits before any conversion (leading zeros after an optional "+"
    dropped), so a very long string is refused with this error, never Python's digit-limit ValueError."""
    if value is None:
        return None, ""
    shown = repr(value)
    if len(shown) > 40:
        shown = shown[:37] + "..."
    error = f"Invalid max_turns {shown}; it must be an integer between 1 and {_MAX_TURNS_LIMIT}."
    if isinstance(value, bool):
        return None, error
    if isinstance(value, int):
        turns = value
    elif isinstance(value, str) and (m := _INT_TEXT_RE.fullmatch(value.strip())):
        sign, digits = m.group(1), m.group(2).lstrip("0")
        # all zeros, a negative value, or more significant digits than the limit has: out of range, unconverted
        if not digits or sign == "-" or len(digits) > len(str(_MAX_TURNS_LIMIT)):
            return None, error
        turns = int(digits, 10)
    else:
        return None, error
    if not 1 <= turns <= _MAX_TURNS_LIMIT:
        return None, error
    return turns, ""


def _calls_so_far(drv: Any) -> int:
    """Tool calls the helper's current turn had started (0 without a driver), for a failed run's report."""
    try:
        return max(0, int(getattr(drv, "_tool_calls_this_turn", 0) or 0)) if drv is not None else 0
    except (TypeError, ValueError):
        return 0


class HelperDeadlineExceeded(Exception):
    """A helper run used up its wall-clock budget (RT-8)."""


async def _within(aw: Awaitable[Any], deadline: float) -> Any:
    """Await aw with what is left of the run's monotonic deadline; HelperDeadlineExceeded once it is spent.

    A TimeoutError raised by aw itself (a stall, an inner ACP timeout) propagates as it is."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        close = getattr(aw, "close", None)
        if close is not None:
            close()
        raise HelperDeadlineExceeded
    try:
        return await asyncio.wait_for(aw, timeout=remaining)
    except ACPStallTimeoutError:
        raise
    except asyncio.TimeoutError:
        if time.monotonic() >= deadline - 0.005:
            raise HelperDeadlineExceeded from None
        raise


class HelperBroker:
    """Manages warm standby `agy acp --process-per-session` helpers and active helper runs."""

    def __init__(
        self,
        *,
        desk: Desk,
        command_factory: Callable[[str], list[str]],
        base_env: dict[str, str],
        hook_rpc_socket: str,
        authorized_repos: list[Path],
        policy: dict[str, Any],
        coordinator_model: str,
        on_event: EventCallback | None = None,
        on_permission: PermissionHandler | None = None,
        on_active_count: Callable[[int], None] | None = None,
        warm_pool: bool = True,
        provider_name: str = "",
        arm_transcript: Callable[[TranscriptBuffer, Path], None] | None = None,
    ) -> None:
        self.desk = desk
        self.command_factory = command_factory
        self.base_env = dict(base_env)
        self.hook_rpc_socket = hook_rpc_socket
        self.authorized_repos = [Path(r).resolve() for r in authorized_repos]
        self.policy = policy
        self.coordinator_model = coordinator_model
        self._on_event = on_event
        self._on_permission = on_permission
        self._on_active_count = on_active_count
        self.warm_pool = warm_pool
        self.provider_name = provider_name
        # sets up read hashing on each helper session's transcript as it is created (the approval service's)
        self._arm_transcript = arm_transcript

        self.active_runs: dict[str, HelperSessionContext] = {}  # keyed by session_id
        self._by_run_id: dict[str, HelperSessionContext] = {}
        self._active_drivers: dict[str, ACPProcessDriver] = {}
        self._standby: ACPProcessDriver | None = None
        self._standby_lock = LoopLock()
        self._warm_task: asyncio.Task[None] | None = None
        self._closed = False

    def lookup_session(self, session_id: str, run_id: str = "") -> HelperSessionContext | None:
        """The helper run a tool call belongs to, placed only by its exact ACP session id (registered before any
        prompt). A run id never places a call on its own:
        (a) an empty session id, or one no active run has, is unknown: None (the host gives the restricted role),
            even while a run with that run id is active;
        (b) an active run and no run id: that run;
        (c) an active run and its own run id: that run;
        (d) an active run claimed from the warm standby and the run id "standby" (the id its process started
            with): that run;
        (e) an active run and any other run id ("standby" too, for a run that was spawned for itself): None."""
        if not session_id:
            return None
        ctx = self.active_runs.get(session_id)
        if ctx is None:
            return None
        if not run_id or run_id == ctx.run_id:
            return ctx
        if ctx.from_standby and run_id == STANDBY_RUN_ID:
            return ctx
        return None

    def _max_wall_sec(self) -> float:
        helpers_cfg = self.policy.get("helpers") if isinstance(self.policy.get("helpers"), dict) else {}
        try:
            val = float(helpers_cfg.get("max_wall_sec") or DEFAULT_HELPER_MAX_WALL_SEC)
        except (TypeError, ValueError):
            val = DEFAULT_HELPER_MAX_WALL_SEC
        return max(0.1, min(val, DEFAULT_HELPER_MAX_WALL_SEC)) if val > 0 else DEFAULT_HELPER_MAX_WALL_SEC

    def _helper_env(self, role: str, run_id: str) -> dict[str, str]:
        env = dict(self.base_env)
        env.pop("HANSA_HELPER_RPC_TOKEN", None)  # helpers never get the helper RPC token
        env["PROJECT_MEMORY_MODE"] = "readonly"
        env["HANSA_HELPER_ROLE"] = role
        env["HANSA_HELPER_RUN_ID"] = run_id
        env["HANSA_ROLE"] = f"helper:{role}"
        env["HANSA_HOOK_RPC_SOCKET"] = self.hook_rpc_socket
        return env

    def _event_callback(self, run_id: str) -> EventCallback | None:
        """The host's event callback with run_id added to each event, so two runs of one role stay apart."""
        on_event = self._on_event
        if on_event is None or not run_id or run_id == STANDBY_RUN_ID:
            return on_event

        def _tagged(event: dict[str, Any]) -> Any:
            if isinstance(event, dict) and "run_id" not in event:
                event = {**event, "run_id": run_id}
            return on_event(event)

        return _tagged

    async def _spawn_driver(self, role: str, run_id: str, cwd: Path) -> ACPProcessDriver:
        home_dir = Path(self.base_env.get("HOME") or os.path.expanduser("~"))
        drv = ACPProcessDriver(
            command=self.command_factory(role),
            cwd=cwd,
            env=self._helper_env(role, run_id),
            role=f"helper:{role}",
            client_name=f"hansa-helper-{role}",
            on_event=self._event_callback(run_id),
            on_permission=self._wrap_permission(role),
            transcript_home=home_dir,
            arm_transcript=self._arm_transcript,
        )
        await drv.start()
        return drv

    def _wrap_permission(self, role: str) -> PermissionHandler:
        async def _handle(ev: PermissionPromptEvent) -> bool:
            # Read-only helpers are hard-denied: anything Tier 0 did not approve is rejected.
            if role in ("scout", "reviewer") or role not in HELPER_ROLES:
                return False
            if self._on_permission is None:
                return False
            try:
                # The host's handler is the autonomous AutoApprovalService route (non-blocking).
                return (await self._on_permission(ev)) is True
            except Exception:  # noqa: BLE001 - fail-closed
                return False

        return _handle

    async def cancel_session(self, session_id: str) -> bool:
        """Cancel the active turn of the helper running in session_id (lockdown turn-cancel signal)."""
        ctx = self.active_runs.get(session_id)
        if ctx is None:
            return False
        drv = self._active_drivers.get(ctx.run_id)
        if drv is None:
            return False
        await drv.cancel()
        return True

    async def warm_up(self) -> None:
        """Pre-start one warm standby `agy acp --process-per-session` process in the background."""
        if not self.warm_pool or self._closed:
            return
        async with self._standby_lock:
            if self._standby is not None and self._standby.is_running:
                return
            try:
                # a standby's own hook calls (if any) resolve to the restricted role: "standby" is no helper role
                drv = await self._spawn_driver(STANDBY_RUN_ID, STANDBY_RUN_ID, self.desk.root)
                if self._closed:
                    await drv.close()
                else:
                    self._standby = drv
            except Exception:
                self._standby = None

    def schedule_warm_up(self) -> None:
        if not self.warm_pool or self._closed:
            return
        if self._warm_task is None or self._warm_task.done():
            try:
                self._warm_task = asyncio.get_running_loop().create_task(self.warm_up())
            except RuntimeError:
                pass

    async def reset_warm_pool(self, *, base_env: dict[str, str] | None = None) -> None:
        """Replace the idle warm standby (after an account switch) so the next helper runs on refreshed credentials.

        Takes base_env (when given) for every later spawn, stops an in-flight warm-up, closes the idle standby and
        warms a new one. Active helper runs are never touched: each keeps its own process until it ends."""
        if base_env is not None:
            self.base_env = dict(base_env)
        task, self._warm_task = self._warm_task, None
        if task is not None:
            if not task.done():
                task.cancel()
            # A failed or cancelled warm-up leaves no standby. Cancellation of the reset still propagates.
            await asyncio.gather(task, return_exceptions=True)
        async with self._standby_lock:
            standby, self._standby = self._standby, None
            if standby is not None:
                try:
                    await standby.close(terminate_timeout=1.5)
                except Exception:  # noqa: BLE001 - a failing close never stops the reset
                    pass
        if not self._closed:
            self.schedule_warm_up()

    def _validate_cwd(self, requested_cwd: str | None) -> Path:
        if requested_cwd is not None and not isinstance(requested_cwd, str):
            raise ValueError(f"Invalid helper cwd {requested_cwd!r}; it must be a folder path (a string).")
        if not requested_cwd:
            return self.desk.root
        cand = Path(requested_cwd).expanduser()
        if not cand.is_absolute():
            cand = self.desk.root / cand
        cand_real = Path(os.path.realpath(str(cand)))
        allowed_roots = [self.desk.root, *self.authorized_repos]
        for root in allowed_roots:
            root_real = Path(os.path.realpath(str(root)))
            if cand_real == root_real or root_real in cand_real.parents:
                return cand_real if cand_real.is_dir() else root_real
        raise ValueError(
            f"Helper cwd {requested_cwd!r} is outside the desk and configured lane repositories."
        )

    def _record_usage(
        self,
        *,
        run_id: str,
        role: str,
        session_id: str,
        model: str,
        thought_level: str,
        usage: dict[str, Any],
        turns: int,
        duration_ms: int,
    ) -> None:
        try:
            self.desk.state_dir.mkdir(mode=0o700, exist_ok=True)
            path = self.desk.state_dir / HELPER_USAGE_FILE
            rec = {
                "ts": time.time(),
                "run_id": run_id,
                "seat": f"helper:{role}",
                "role": role,
                "session_id": session_id,
                "provider": self.provider_name,
                "model": model,
                "thought_level": thought_level,
                "turns": turns,
                "duration_ms": duration_ms,
                "usage": {
                    "in": int(usage.get("inputTokens") or 0),
                    "out": int(usage.get("outputTokens") or 0) + int(usage.get("thoughtTokens") or 0),
                    "cache_read": int(usage.get("cachedReadTokens") or 0),
                    "cache_write": int(usage.get("cachedWriteTokens") or 0),
                },
            }
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        except OSError:
            pass

    def prepare_call(
        self,
        *,
        role: Any,
        prompt: Any,
        cwd: str | None = None,
        model: Any = "",
        thought_level: Any = "",
        max_turns: int | None = None,
    ) -> dict[str, Any]:
        """Check a helper call and resolve its spec without starting anything.

        {"ok": False, "error": ...} for a role or prompt that is no string, an unknown role, an empty prompt, a model or
        thought_level that is neither None nor a string, an invalid max_turns (parse_max_turns), or a cwd that is no
        string or lies outside the desk and lane repos; else {"ok": True, "role", "cwd", "model", "thought_level",
        "max_turns", "system_prompt_append"}."""
        if not isinstance(role, str) or (norm_role := role.strip().lower()) not in HELPER_ROLES:
            return {
                "ok": False,
                "error": f"Invalid helper role {_shown(role)}; must be one of {', '.join(HELPER_ROLES)}.",
            }
        if not isinstance(prompt, str):
            return {"ok": False, "error": f"Invalid helper prompt {_shown(prompt)}; it must be a string."}
        if not prompt.strip():
            return {"ok": False, "error": "Helper prompt must not be empty."}
        for name, value in (("model", model), ("thought_level", thought_level)):
            if value is not None and not isinstance(value, str):
                return {"ok": False, "error": f"Invalid {name} {_shown(value)}; it must be a string."}
        model, thought_level = model or "", thought_level or ""
        max_turns, turns_error = parse_max_turns(max_turns)
        if turns_error:
            return {"ok": False, "error": turns_error}

        try:
            run_cwd = self._validate_cwd(cwd)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        desk_settings = self.desk.settings()
        res_model, res_thought, res_max_turns, sys_append = resolve_helper_spec(
            norm_role,
            coordinator_model=self.coordinator_model,
            desk_settings=desk_settings,
            policy=self.policy,
            call_model=model,
            call_thought_level=thought_level,
            call_max_turns=max_turns,
        )
        return {
            "ok": True,
            "role": norm_role,
            "cwd": run_cwd,
            "model": res_model,
            "thought_level": res_thought,
            "max_turns": res_max_turns,
            "system_prompt_append": sys_append,
        }

    async def run_helper(
        self,
        *,
        role: Any,
        prompt: Any,
        cwd: str | None = None,
        model: Any = "",
        thought_level: Any = "",
        max_turns: int | None = None,
        parent_requests: list[str] | None = None,
        run_id: str | None = None,
        background: bool = False,
        launch_origin: str = "",
    ) -> dict[str, Any]:
        """Dispatch one isolated helper run and return its final text + usage summary.

        run_id: the id the host already gave a background launch (else a new one). background / launch_origin: set
        on the run's HelperSessionContext (see there)."""
        spec = self.prepare_call(
            role=role, prompt=prompt, cwd=cwd, model=model, thought_level=thought_level, max_turns=max_turns
        )
        if not spec["ok"]:
            return spec
        norm_role: str = spec["role"]
        run_cwd: Path = spec["cwd"]
        res_model, res_thought = spec["model"], spec["thought_level"]
        res_max_turns, sys_append = spec["max_turns"], spec["system_prompt_append"]

        run_id = run_id or uuid.uuid4().hex[:12]
        started = time.time()
        drv: ACPProcessDriver | None = None
        # RT-8: one monotonic deadline for the whole run: standby acquisition, spawn, session/new and the prompt
        max_wall = self._max_wall_sec()
        deadline = time.monotonic() + max_wall
        ctx: HelperSessionContext | None = None
        timed_out = False
        from_standby = False
        try:
            # Use the warm standby when one runs (it was started in the desk, as every helper session is)
            # Note: hook_shim reads sessionId -> HelperBroker.lookup_session(session_id) for exact role!
            if self.warm_pool:
                await _within(self._standby_lock.acquire(), deadline)
                try:
                    if self._standby is not None and self._standby.is_running:
                        drv = self._standby
                        self._standby = None
                        from_standby = True
                        drv.role = f"helper:{norm_role}"
                        drv._on_permission = self._wrap_permission(norm_role)
                        drv._on_event = self._event_callback(run_id)
                finally:
                    self._standby_lock.release()

            if drv is None:
                # spawned in the desk so its workspace hooks load; run_cwd travels in the prompt
                drv = await _within(self._spawn_driver(norm_role, run_id, self.desk.root), deadline)

            self._active_drivers[run_id] = drv
            # F-19: always the desk as cwd (its .agents hooks and rules load reliably), every authorized lane
            # repo as an additional directory; a requested work folder is named in the prompt instead.
            extra_dirs = [str(r) for r in self.authorized_repos if str(r) != str(self.desk.root)]
            await _within(
                drv.new_session(
                    cwd=self.desk.root,
                    additional_directories=extra_dirs or None,
                    mcp_servers=[],  # Helpers never receive hansa_helper (no recursive spawning)
                    system_prompt_append=sys_append,
                    model=res_model,
                    thought_level=res_thought,
                    lock_mode="default",
                ),
                deadline,
            )
            # F-08: principal requests come only from the coordinator's genuine principal requests; the
            # coordinator's brief is model-authored delegation context, kept apart and never authorization.
            for req_text in (parent_requests or [])[-4:]:
                drv.transcript.record_principal_request(req_text)
            drv.transcript.delegation_untrusted = [
                f"[Coordinator -> {norm_role}] {prompt.strip()}"[:MAX_DELEGATION_CHARS]
            ]

            # F-13: the session is registered (exact role) before any prompt can make a tool call
            ctx = HelperSessionContext(
                run_id=run_id,
                role=norm_role,
                session_id=drv.session_id,
                cwd=run_cwd,
                transcript=drv.transcript,
                started_at=started,
                from_standby=from_standby,
                background=bool(background),
                launch_origin=(launch_origin or "") if background else "",
            )
            self.active_runs[drv.session_id] = ctx
            self._by_run_id[run_id] = ctx
            if self._on_active_count is not None:
                self._on_active_count(len(self.active_runs))

            prompt_text = prompt.strip()
            if run_cwd != self.desk.root:
                prompt_text = f"[hansa_helper: work in {run_cwd}]\n\n{prompt_text}"
            wd = self.policy.get("watchdog") if isinstance(self.policy.get("watchdog"), dict) else {}
            # on expiry the prompt is cancelled (the driver sends session/cancel) and the helper closed in finally
            result = await _within(
                drv.prompt(
                    prompt_text,
                    # never "principal": the brief is the coordinator's, so it must not enter principal_requests
                    origin=DELEGATION_ORIGIN,
                    max_tool_calls=res_max_turns,
                    stall_warn_sec=float(wd.get("stall_warn_sec", 90) or 0),
                    stall_repeat_sec=float(wd.get("stall_repeat_sec", 30) or 30),
                    stall_abort_sec=float(wd.get("helper_stall_abort_sec", 150) or 0),
                    inspect_transcript_errors=bool(wd.get("inspect_transcript_errors", True)),
                ),
                deadline,
            )
            dur_ms = int((time.time() - started) * 1000)
            self._record_usage(
                run_id=run_id,
                role=norm_role,
                session_id=drv.session_id,
                model=result.get("model") or res_model,
                thought_level=result.get("thought_level") or res_thought,
                usage=result.get("usage") or {},
                turns=int(result.get("tool_calls_count") or 0),
                duration_ms=dur_ms,
            )
            text = result.get("text") or ""
            if result.get("hit_max_turns"):
                text = (text + f"\n\n[hansa_helper: {norm_role} reached max_turns={res_max_turns} and was stopped.]").strip()
            return {
                "ok": True,
                "run_id": run_id,
                "role": norm_role,
                **({"background": True} if background else {}),
                "model": result.get("model") or res_model,
                "thought_level": result.get("thought_level") or res_thought,
                "tool_calls": int(result.get("tool_calls_count") or 0),
                "hit_max_turns": bool(result.get("hit_max_turns")),
                "duration_ms": dur_ms,
                "usage": result.get("usage") or {},
                "output": text,
            }
        except HelperDeadlineExceeded:
            timed_out = True
            return {
                "ok": False,
                "run_id": run_id,
                "role": norm_role,
                "timed_out": True,
                "tool_calls": _calls_so_far(drv),
                "error": f"Helper {norm_role} exceeded its wall-clock limit ({max_wall:.1f}s) and was stopped.",
            }
        except ACPStallTimeoutError as exc:
            return {
                "ok": False,
                "run_id": run_id,
                "role": norm_role,
                "stalled": True,
                "tool_calls": _calls_so_far(drv),
                "error": str(exc),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "run_id": run_id,
                "role": norm_role,
                "tool_calls": _calls_so_far(drv),
                "error": f"Helper {norm_role} failed ({type(exc).__name__}): {exc}",
            }
        finally:
            self._active_drivers.pop(run_id, None)
            if ctx is not None:
                self.active_runs.pop(ctx.session_id, None)
                self._by_run_id.pop(ctx.run_id, None)
                if self._on_active_count is not None:
                    self._on_active_count(len(self.active_runs))
            if drv is not None:
                try:
                    if timed_out:
                        # a runaway helper: no polite session/close, end its process (group) quickly
                        await drv.close(terminate_timeout=0.5, skip_close_session=True)
                    else:
                        await drv.close()
                except BaseException:
                    pass
            if not self._closed:
                self.schedule_warm_up()

    async def close(self) -> None:
        self._closed = True
        if self._warm_task is not None:
            if not self._warm_task.done():
                self._warm_task.cancel()
            try:
                await self._warm_task
            except BaseException:
                pass
            self._warm_task = None
        for drv in list(self._active_drivers.values()):
            try:
                await drv.close(terminate_timeout=1.5, skip_close_session=True)
            except BaseException:
                pass
        self._active_drivers.clear()
        async with self._standby_lock:
            if self._standby is not None:
                await self._standby.close()
                self._standby = None
