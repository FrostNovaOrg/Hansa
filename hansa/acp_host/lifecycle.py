"""Context lifecycle manager for the Antigravity ACP coordinator.

Replaces Hansa's Claude-only JS mod (`hansa/mod/hooks/register.js`) with native Python
lifecycle automation driven by live ACP `usage_update` events:
- Idle compaction: when idle for >= 60s (no turn running, no active helpers, no pending
  permissions) and `context_used >= idle_at`, flushes vendored `project-memory` first
  (bridging Antigravity's missing PreCompact hook) then runs `/compact`.
- Daily clear (`--clear-daily HH-HH`): once per local time window after >= 5 min idle
  (never clearing in the window the session started in), flushes `project-memory`, rotates
  to a fresh `session/new`, injects `hansa status`, and records `.hansa/coordinator-mod/cleared.json`.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .. import plugin
from ..desk import Desk, compact_settings


IDLE_COMPACT_SEC = 60.0
CLEAR_IDLE_SEC = 5 * 60.0


@dataclass
class WindowStatus:
    opened_ts: float | None = None
    ends_in_sec: float | None = None
    opens_in_sec: float | None = None


def where_window(window: tuple[int, int], now_ts: float) -> tuple[bool, float, float]:
    """Return (in_window, opened_ts_or_opens_ts, ends_ts) in local time, matching register.js."""
    a, b = window
    local = dt.datetime.fromtimestamp(now_ts)
    base = dt.datetime(local.year, local.month, local.day)

    def at(day_offset: int, hour: int) -> float:
        target = base + dt.timedelta(days=day_offset, hours=hour)
        return target.timestamp()

    for day in (-1, 0):
        opened = at(day, a)
        ends = at(day + (1 if b <= a else 0), b)
        if opened <= now_ts < ends:
            return True, opened, ends
    opens = at(0, a) if at(0, a) > now_ts else at(1, a)
    return False, opens, 0.0


def daily_status(
    window: tuple[int, int] | None,
    now_ts: float,
    *,
    made_ts: float,
    cleared_opened_ts: float | None,
) -> WindowStatus | None:
    if window is None:
        return None
    in_win, t1, ends = where_window(window, now_ts)
    if not in_win:
        return WindowStatus(opens_in_sec=max(0.0, t1 - now_ts))
    opened = t1
    if cleared_opened_ts != opened and made_ts < opened:
        return WindowStatus(opened_ts=opened, ends_in_sec=max(0.0, ends - now_ts))
    _, next_opens, _ = where_window(window, ends + 1.0)
    return WindowStatus(opens_in_sec=max(0.0, next_opens - now_ts))


def decide_action(
    *,
    tokens_used: int,
    idle_sec: float,
    idle_at: int | None,
    tried_compact: bool,
    clear_status: WindowStatus | None,
) -> tuple[str | None, float | None]:
    """Pure decision function mirroring hansa/mod/hooks/register.js::decide.

    Returns (action, wait_sec):
    - ("clear", None) -> run daily clear now
    - ("compact", None) -> run idle compaction now
    - (None, wait_sec) -> re-check after wait_sec seconds
    - (None, None) -> nothing scheduled
    """
    if clear_status is not None and clear_status.ends_in_sec is not None:
        if idle_sec >= CLEAR_IDLE_SEC:
            return "clear", None
        return None, max(0.5, min(CLEAR_IDLE_SEC - idle_sec, clear_status.ends_in_sec))

    waits: list[float] = []
    if not tried_compact and idle_at is not None and tokens_used >= idle_at:
        if idle_sec >= IDLE_COMPACT_SEC:
            return "compact", None
        waits.append(max(0.5, IDLE_COMPACT_SEC - idle_sec))
    if clear_status is not None and clear_status.opens_in_sec is not None:
        waits.append(max(0.5, clear_status.opens_in_sec))
    return (None, min(waits)) if waits else (None, None)


class ContextLifecycleManager:
    """Async timer manager coordinating idle compaction, daily clear, and Pre-Compact memory flush."""

    def __init__(
        self,
        desk: Desk,
        *,
        clear_daily: str = "",
        context_policy: dict[str, Any] | None = None,
        on_compact: Callable[[], Awaitable[None]],
        on_clear: Callable[[], Awaitable[None]],
        on_log: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.time,
        session_id_fn: Callable[[], str] | None = None,
        compact_hold_fn: Callable[[], bool] | None = None,
    ) -> None:
        self.desk = desk
        # true while idle compaction must not start (the host's session was reattached after a wedge and the
        # principal has not yet finished a turn in it); never raises into the timer
        self._compact_hold_fn = compact_hold_fn
        # RT-11: reads the live ACP session id, so a daily clear counts as committed once a new
        # session is installed (even if a later config/status step is cancelled or fails).
        self._session_id_fn = session_id_fn
        self.clear_daily = clear_daily.strip()
        self.context_policy: dict[str, Any] = dict(context_policy) if isinstance(context_policy, dict) else {}
        self._window = plugin.parse_window(self.clear_daily) if self.clear_daily else None
        self._on_compact = on_compact
        self._on_clear = on_clear
        self._on_log = on_log or (lambda _msg: None)
        self._clock = clock

        self.made_ts: float = self._clock()
        self.busy: bool = False
        self.active_helpers: int = 0
        self.pending_permissions: int = 0
        self._context_used: int = 0
        self.context_size: int = 1_048_576
        self.idle_since: float | None = None
        self.tried_compact: bool = False
        self.cleared_opened_ts: float | None = None
        self.clear_failed: bool = False
        self._running_action: bool = False
        self._timer_task: asyncio.Task[None] | None = None
        self._action_task: asyncio.Task[None] | None = None
        # RT-11: phase boundary inside a daily clear. Once the ACP session rotation itself has
        # succeeded, the window counts as cleared even if a later step (status prompt) fails.
        self._clear_in_flight: bool = False
        self._clear_rotated: bool = False

    @property
    def context_used(self) -> int:
        return self._context_used

    @context_used.setter
    def context_used(self, value: int) -> None:
        self._context_used = value
        # The host resets context_used to 0 right after a fresh session/new succeeds; during a
        # daily clear that is the rotation phase boundary.
        if value == 0 and self._clear_in_flight:
            self.mark_session_rotated()

    def _current_session_id(self) -> str:
        """The live ACP session id ('' when unknown); never raises."""
        try:
            if self._session_id_fn is not None:
                sid = self._session_id_fn()
            else:
                owner = getattr(self._on_clear, "__self__", None)
                sid = getattr(getattr(owner, "driver", None), "session_id", "")
        except Exception:  # noqa: BLE001
            return ""
        return sid if isinstance(sid, str) else ""

    def _rotation_committed(self, sid_before: str) -> bool:
        if self._clear_rotated:
            return True
        sid_after = self._current_session_id()
        return bool(sid_after) and sid_after != sid_before

    def mark_session_rotated(self) -> None:
        """Record that the in-flight daily clear has rotated to a fresh ACP session."""
        if self._clear_in_flight:
            self._clear_rotated = True

    def is_idle(self) -> bool:
        return (
            not self.busy
            and not self._running_action
            and self.active_helpers == 0
            and self.pending_permissions == 0
            and self.idle_since is not None
        )

    def idle_compact_held(self) -> bool:
        """Whether the host holds idle compaction back for now (see compact_hold_fn)."""
        if self._compact_hold_fn is None:
            return False
        try:
            return bool(self._compact_hold_fn())
        except Exception:  # noqa: BLE001 - a failing check holds nothing back
            return False

    def idle_compact_pending(self) -> bool:
        return (
            self.is_idle()
            and not self.tried_compact
            and not self.idle_compact_held()
            and (idle_at := self.current_idle_at()) is not None
            and self.context_used >= idle_at
        )

    def on_turn_start(self) -> None:
        self.busy = True
        self.idle_since = None
        self.tried_compact = False
        self.clear_failed = False
        self._cancel_timer()

    def on_turn_end(self) -> None:
        self.busy = False
        if self.active_helpers == 0 and self.pending_permissions == 0:
            self.idle_since = self._clock()
            self.schedule_check()

    def set_active_helpers(self, count: int) -> None:
        self.active_helpers = max(0, count)
        if self.active_helpers > 0:
            self.idle_since = None
            self._cancel_timer()
        elif not self.busy and self.pending_permissions == 0:
            self.idle_since = self._clock()
            self.schedule_check()

    def set_pending_permissions(self, count: int) -> None:
        self.pending_permissions = max(0, count)
        if self.pending_permissions > 0:
            self.idle_since = None
            self._cancel_timer()
        elif not self.busy and self.active_helpers == 0:
            self.idle_since = self._clock()
            self.schedule_check()

    def on_usage_update(self, used: int, size: int) -> None:
        previous = self._context_used
        if used >= 0:
            self._context_used = used  # live usage is not a rotation signal
        if size > 0:
            self.context_size = size
        # A keepalive ping can cross the threshold after the idle timer has finished.
        if used > previous and self.idle_compact_pending():
            self.schedule_check()

    def _policy_int(self, key: str, default: int) -> int:
        raw = self.context_policy.get(key)
        if raw is None or isinstance(raw, bool):
            return default
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return default

    def _explicit_desk_compact(self, key: str) -> int | None:
        try:
            s = self.desk.settings()
            raw = s.get("coordinator_compact")
            if isinstance(raw, dict) and key in raw:
                return int(compact_settings(s)[key])
        except Exception:
            pass
        return None

    def current_idle_at(self) -> int | None:
        ag_idle = self._policy_int("idle_compact_tokens", 320_000)
        if ag_idle <= 0:
            return None
        desk_explicit = self._explicit_desk_compact("idle_at")
        if desk_explicit is not None:
            return min(desk_explicit, ag_idle)
        return ag_idle

    def current_working_at(self) -> int:
        ag_work = self._policy_int("working_compact_tokens", 380_000)
        if ag_work <= 0:
            return 0
        desk_explicit = self._explicit_desk_compact("working_at")
        if desk_explicit is not None:
            return min(desk_explicit, ag_work)
        return ag_work

    def hard_rotate_tokens(self) -> int:
        return self._policy_int("hard_rotate_tokens", 440_000)

    def warn_tokens(self) -> int:
        return self._policy_int("warn_tokens", 340_000)

    def needs_working_compact(self, tokens_used: int) -> bool:
        wt = self.current_working_at()
        return wt > 0 and tokens_used >= wt

    def limits_dict(self) -> dict[str, int]:
        return {
            "idle_compact_tokens": self.current_idle_at() or 0,
            "working_compact_tokens": self.current_working_at(),
            "hard_rotate_tokens": self.hard_rotate_tokens(),
            "warn_tokens": self.warn_tokens(),
        }

    def _cancel_timer(self) -> None:
        # Only cancel pending idle sleep timers, never an in-flight compact/clear action task.
        if self._timer_task is not None and not self._timer_task.done():
            if self._timer_task is not asyncio.current_task():
                self._timer_task.cancel()
        self._timer_task = None

    def close(self) -> None:
        self._cancel_timer()
        if self._action_task is not None and not self._action_task.done():
            self._action_task.cancel()
        self._action_task = None

    async def aclose(self) -> None:
        tasks = [t for t in (self._timer_task, self._action_task) if t is not None]
        self._timer_task = None
        self._action_task = None
        for t in tasks:
            if not t.done():
                t.cancel()
        for t in tasks:
            try:
                await t
            except BaseException:
                pass

    def schedule_check(self) -> None:
        self._cancel_timer()
        if not self.is_idle():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._timer_task = loop.create_task(self._check_now())

    async def _run_clear_action(self, opened_ts: float) -> None:
        prev = self.cleared_opened_ts
        self.cleared_opened_ts = opened_ts
        self._clear_in_flight = True
        self._clear_rotated = False
        sid_before = self._current_session_id()
        try:
            self._on_log("hansa: running daily clear (flushing memory and rotating ACP session)")
            await self._on_clear()
            self.idle_since = self._clock()
            self._context_used = 0
            self.tried_compact = False
        except asyncio.CancelledError:
            if not self._rotation_committed(sid_before):
                self.cleared_opened_ts = prev
            raise
        except Exception as exc:  # noqa: BLE001
            if self._rotation_committed(sid_before):
                # The session already rotated: this window is done; only a post-rotation step
                # (e.g. the status prompt) failed, so never rotate a second time today.
                self.idle_since = self._clock()
                self._context_used = 0
                self.tried_compact = False
                self._on_log(f"hansa: daily clear rotated the session but a follow-up step failed: {exc}")
            else:
                self.cleared_opened_ts = prev
                self.clear_failed = True
                self._on_log(f"hansa: daily clear failed: {exc}")
        finally:
            self._clear_in_flight = False
            self._clear_rotated = False
            self._running_action = False
            if self._action_task is asyncio.current_task():
                self._action_task = None
        self.schedule_check()

    async def _run_compact_action(self, idle_at: int) -> None:
        self.tried_compact = True
        try:
            self._on_log(f"hansa: idle compacting context ({self.context_used:,} tokens >= {idle_at:,})")
            await self._on_compact()
            self.idle_since = self._clock()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._on_log(f"hansa: idle compact failed: {exc}")
        finally:
            self._running_action = False
            if self._action_task is asyncio.current_task():
                self._action_task = None
        self.schedule_check()

    async def _check_now(self) -> None:
        # RT-13: iterate instead of recursing (`await self._check_now()` after each sleep) so a
        # multi-day idle window of hourly re-checks never grows the coroutine stack.
        while True:
            if not self.is_idle():
                return
            now_ts = self._clock()
            idle_sec = max(0.0, now_ts - (self.idle_since or now_ts))
            win = None if self.clear_failed else self._window
            clear_st = daily_status(win, now_ts, made_ts=self.made_ts, cleared_opened_ts=self.cleared_opened_ts)
            idle_at = self.current_idle_at()
            action, wait_sec = decide_action(
                tokens_used=self.context_used,
                idle_sec=idle_sec,
                idle_at=idle_at,
                tried_compact=self.tried_compact or self.idle_compact_held(),
                clear_status=clear_st,
            )
            if action == "clear" and clear_st is not None and clear_st.opened_ts is not None:
                self._running_action = True
                self._timer_task = None
                task = asyncio.get_running_loop().create_task(self._run_clear_action(clear_st.opened_ts))
                self._action_task = task
                await asyncio.shield(task)
                return

            if action == "compact":
                self._running_action = True
                self._timer_task = None
                task = asyncio.get_running_loop().create_task(self._run_compact_action(idle_at or 0))
                self._action_task = task
                await asyncio.shield(task)
                return

            if wait_sec is None:
                return
            await asyncio.sleep(min(wait_sec, 3600.0))
