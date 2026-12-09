"""Prompt-cache keepalive manager for Hansa's Antigravity ACP coordinator.

The keepalive uses a design informed by `noppu-labs/opencode-cache-manager` and
`luongnv89/pi-extensions` (both MIT-licensed), tailored for Antigravity (`agy acp`)
and Hansa's long-running worker orchestration. See THIRD_PARTY_NOTICES.md.

- Antigravity's implicit prompt cache expires after ~5 minutes of idle time and is partitioned by
  both session ID and `(model, thought_level)` (verified empirically on `agy 1.5.24`: forked
  sessions and altered thought levels miss cache with `cachedReadTokens=0`, whereas minimal
  same-session pings hit `cachedReadTokens` cleanly).
- Fires a silent, zero-tool, same-session keepalive ping at `interval_sec` (default 240s, 60s
  before the 5-minute TTL boundary) whenever `context_used >= min_context_tokens`.
- Automatically stops after `max_idle_minutes` (default 50 min) of user/inbox inactivity. Active
  Hansa workers (`statusline.json` `running > 0`) or helpers can extend that window up to 8 hours
  of inactivity so the coordinator can receive worker completions on a warm cache.
- Enforces a rolling hourly rate limit (`max_pings_per_hour`), consecutive cache-miss stop
  (`stop_on_consecutive_misses`), consecutive error backoff, and hard tool denial during pings.
"""
from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Awaitable, Callable

DEFAULT_KEEPALIVE_PROMPT = (
    '[hansa cache-keepalive] Reply "." only. Do not call any tools or change any state.'
)
MIN_IDLE_MINUTES = 1.0
MAX_IDLE_MINUTES = 480.0  # hard 8-hour ceiling against runaway unattended sessions
# Auto-pauses that a real principal/inbox turn or a session reset clears (KA-2).
_AUTO_RESUME_REASONS = ("idle_expired", "idle_ceiling", "cache_misses", "errors", "rate_limited")


def parse_duration_minutes(spec: str) -> float | None:
    """Parse human durations like '30m', '1h', '1.5h', '45min', '90' into bounded minutes."""
    raw = (spec or "").strip().lower()
    if not raw:
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours)?", raw)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2) or "m"
    minutes = val * 60.0 if unit.startswith("h") else val
    if minutes < MIN_IDLE_MINUTES or minutes > MAX_IDLE_MINUTES:
        return None
    return round(minutes, 1)


class CacheKeepaliveManager:
    """Async timer manager that keeps the Antigravity coordinator's ~5-minute prompt cache warm."""

    def __init__(
        self,
        *,
        policy: dict[str, Any] | None = None,
        on_ping: Callable[[str], Awaitable[dict[str, Any]]],
        on_pre_sleep_compact: Callable[[], Awaitable[Any]] | None = None,
        can_ping: Callable[[], bool] | None = None,
        workers_active: Callable[[], bool] | None = None,
        on_log: Callable[[str], None] | None = None,
        on_state_change: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        cfg = policy if isinstance(policy, dict) else {}
        self.enabled: bool = bool(cfg.get("enabled", True))
        self.ttl_sec: float = max(60.0, float(cfg.get("ttl_sec", 300) or 300))
        self.interval_sec: float = max(30.0, float(cfg.get("interval_sec", 240) or 240))
        if self.interval_sec >= self.ttl_sec:
            self.interval_sec = max(30.0, self.ttl_sec - 30.0)
        self.max_idle_minutes: float = max(
            MIN_IDLE_MINUTES,
            min(MAX_IDLE_MINUTES, float(cfg.get("max_idle_minutes", 50) or 50)),
        )
        self.pre_sleep_compact_tokens = max(0, int(cfg.get("pre_sleep_compact_tokens", 200_000)))
        self.extend_while_workers_active: bool = bool(cfg.get("extend_while_workers_active", True))
        self.max_pings_per_hour: int = max(1, int(cfg.get("max_pings_per_hour", 15) or 15))
        self.min_context_tokens: int = max(0, int(cfg.get("min_context_tokens", 16_000) or 0))
        self.stop_on_consecutive_misses: int = max(0, int(cfg.get("stop_on_consecutive_misses", 2) or 0))
        self.prompt_text: str = str(cfg.get("prompt") or DEFAULT_KEEPALIVE_PROMPT)

        self._on_ping = on_ping
        self._on_pre_sleep_compact = on_pre_sleep_compact
        self._pre_sleep_compacted = False
        self._can_ping = can_ping or (lambda: True)
        self._workers_active = workers_active or (lambda: False)
        self._on_log = on_log or (lambda _msg: None)
        self._on_state_change = on_state_change or (lambda: None)
        self._clock = clock

        self.busy: bool = False
        self.pinging: bool = False
        self.context_used: int = 0
        self.paused_reason: str = ""
        self.last_real_activity_ts: float = 0.0
        self.last_cache_touch_ts: float = 0.0

        self.pings_sent: int = 0
        self.cache_hits: int = 0
        self.cache_misses: int = 0
        self.consecutive_misses: int = 0
        self.consecutive_errors: int = 0
        self.total_cached_read_tokens: int = 0
        self.last_ping_ts: float = 0.0
        self.last_ping_cached_tokens: int = 0
        self.last_error: str = ""

        self._ping_timestamps: list[float] = []
        self._ping_retry_at: float = 0.0
        self._timer_task: asyncio.Task[None] | None = None
        self._ping_task: asyncio.Task[None] | None = None
        self._closed: bool = False

    def _prune_hourly(self, now_ts: float) -> None:
        cutoff = now_ts - 3600.0
        if self._ping_timestamps and self._ping_timestamps[0] < cutoff:
            self._ping_timestamps = [t for t in self._ping_timestamps if t >= cutoff]

    def _cancel_timer(self) -> None:
        # Never cancel the task we are running in (matches lifecycle.py): a timer task that
        # re-arms itself or awaits a ping must not cancel its own in-flight work (KA-1).
        task = self._timer_task
        self._timer_task = None
        if task is not None and not task.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if task is not current:
                task.cancel()

    def _notify_change(self) -> None:
        try:
            self._on_state_change()
        except Exception:  # noqa: BLE001
            pass

    def on_real_turn_start(self) -> None:
        """Called when a real principal or inbox turn starts."""
        self.busy = True
        self._pre_sleep_compacted = False
        self._cancel_timer()

    def on_real_turn_end(self, context_used: int | None = None) -> None:
        """Called when a real principal or inbox turn finishes."""
        now_ts = self._clock()
        self.busy = False
        self._pre_sleep_compacted = False
        self.last_real_activity_ts = now_ts
        self.last_cache_touch_ts = now_ts
        self._ping_retry_at = 0.0
        if context_used is not None:
            self.context_used = max(0, int(context_used))
        # A real user/inbox turn re-arms idle/miss/error/rate-limit pauses automatically
        if self.paused_reason in _AUTO_RESUME_REASONS:
            self.paused_reason = ""
            self.consecutive_misses = 0
            self.consecutive_errors = 0
        self.reschedule()
        self._notify_change()

    def on_usage_update(self, context_used: int) -> None:
        self.context_used = max(0, int(context_used))
        if not self.busy and not self.pinging and self.last_cache_touch_ts > 0:
            self.reschedule()

    def on_compaction_complete(self, context_used: int, *, touch_cache: bool = True) -> None:
        self.context_used = max(0, int(context_used))
        self.consecutive_misses = self.consecutive_errors = 0
        if self.paused_reason == "cache_misses":
            self.paused_reason = ""
        if touch_cache:
            self.last_cache_touch_ts = self._clock()
        if not self.busy and not self.pinging and not self.paused_reason:
            self.reschedule()
        self._notify_change()

    def on_session_reset(self) -> None:
        """Called after /clear or session respawn."""
        self._cancel_timer()
        self._pre_sleep_compacted = False
        self.context_used = 0
        self.last_cache_touch_ts = 0.0
        self.consecutive_misses = 0
        self.consecutive_errors = 0
        if self.paused_reason in _AUTO_RESUME_REASONS:
            self.paused_reason = ""
        self._notify_change()

    def set_enabled(self, enabled: bool, *, max_idle_minutes: float | None = None) -> None:
        """Toggle keepalive live (and optionally update idle window)."""
        now_ts = self._clock()
        if max_idle_minutes is not None:
            self.max_idle_minutes = max(MIN_IDLE_MINUTES, min(MAX_IDLE_MINUTES, float(max_idle_minutes)))
        self.enabled = bool(enabled)
        if self.enabled:
            self._pre_sleep_compacted = False
            self.paused_reason = ""
            self.consecutive_misses = 0
            self.consecutive_errors = 0
            self.last_error = ""
            # Turning on or extending duration refreshes the idle window from now
            self.last_real_activity_ts = now_ts
            if self.last_cache_touch_ts <= 0 and self.context_used >= self.min_context_tokens:
                self.last_cache_touch_ts = now_ts
            self.reschedule()
        else:
            self._cancel_timer()
            self.paused_reason = ""
        self._notify_change()

    def _workers_extending(self) -> bool:
        if not self.extend_while_workers_active:
            return False
        try:
            return bool(self._workers_active())
        except Exception:  # noqa: BLE001
            return False

    def _wait_for_ping(self, now_ts: float) -> float:
        if self.consecutive_errors and self._ping_retry_at:
            return max(0.0, self._ping_retry_at - now_ts)
        since_touch = max(0.0, now_ts - self.last_cache_touch_ts)
        return max(0.0, self.interval_sec - since_touch)

    def _idle_seconds(self, now_ts: float) -> float:
        return max(0.0, now_ts - self.last_real_activity_ts) if self.last_real_activity_ts > 0 else 0.0

    def _evaluate(self, now_ts: float) -> tuple[str, float | None]:
        """Determine current eligibility.

        Returns (decision, wait_sec):
        - ("ping", None): eligible to fire a keepalive ping right now
        - ("pre_sleep_compact:<reason>", None): idle window expired with a large, warm context
        - ("wait", sec): sleep `sec` seconds before re-checking
        - ("standby", None): enabled, waiting for real turn / min_context_tokens
        - ("pause:<reason>", None): auto-pause with reason
        - ("off", None): disabled or closed
        """
        if self._closed or not self.enabled:
            return "off", None
        if self.paused_reason:
            return f"pause:{self.paused_reason}", None
        if self.busy or self.pinging:
            return "standby", None
        if self.context_used < self.min_context_tokens:
            return "standby", None

        idle_sec = self._idle_seconds(now_ts)
        ceiling_remaining = MAX_IDLE_MINUTES * 60.0 - idle_sec
        extending = self._workers_extending()
        remaining = ceiling_remaining if extending else self.max_idle_minutes * 60.0 - idle_sec
        if remaining <= 0:
            reason = "idle_ceiling" if extending else "idle_expired"
            if (
                self._on_pre_sleep_compact is not None
                and 0 < self.pre_sleep_compact_tokens <= self.context_used
                and not self._pre_sleep_compacted
                and self.last_cache_touch_ts > 0
                and now_ts - self.last_cache_touch_ts < self.ttl_sec
            ):
                return f"pre_sleep_compact:{reason}", None
            return f"pause:{reason}", None
        if self.last_cache_touch_ts <= 0:
            return "standby", None

        self._prune_hourly(now_ts)
        if len(self._ping_timestamps) >= self.max_pings_per_hour:
            oldest = self._ping_timestamps[0]
            wait = max(5.0, (oldest + 3600.0) - now_ts)
            if wait >= remaining and not extending:
                return "pause:rate_limited", None
            return "wait", min(wait, 60.0, remaining)

        wait_for_ping = self._wait_for_ping(now_ts)
        if wait_for_ping == 0:
            return "ping", None
        wait_for_ping = min(wait_for_ping, remaining)
        return "wait", min(max(0.5, wait_for_ping), ceiling_remaining)

    def reschedule(self) -> None:
        self._cancel_timer()
        if self._closed or not self.enabled or self.busy or self.pinging:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return

        now_ts = self._clock()
        decision, wait_sec = self._evaluate(now_ts)
        if decision.startswith("pause:"):
            reason = decision.split(":", 1)[1]
            self._enter_pause(reason)
            return
        if decision == "ping" or decision.startswith("pre_sleep_compact:"):
            self._timer_task = asyncio.create_task(self._wait_and_fire(0.0))
        elif decision == "wait" and wait_sec is not None:
            self._timer_task = asyncio.create_task(self._wait_and_fire(wait_sec))

    def _enter_pause(self, reason: str) -> None:
        if self.paused_reason == reason:
            return
        self.paused_reason = reason
        self._cancel_timer()
        if reason == "idle_expired":
            self._on_log(
                f"cache-keepalive: 已空闲超过 {int(self.max_idle_minutes)} 分钟，自动暂停保活"
                "（下次对话自动恢复，或用 /keepalive 60m 延长）。"
            )
        elif reason == "idle_ceiling":
            self._on_log(
                f"cache-keepalive: 已达到 {MAX_IDLE_MINUTES / 60:g} 小时空闲上限，自动暂停保活"
                "（下次对话自动恢复，或用 /keepalive on 手动重启）。"
            )
        elif reason == "cache_misses":
            self._on_log(
                f"cache-keepalive: 连续 {self.consecutive_misses} 次保活未命中缓存（该轮读到的缓存 token 为 0），"
                "已自动暂停以避免无效消耗（下次对话自动重置）。"
            )
        elif reason == "errors":
            self._on_log(
                f"cache-keepalive: 连续失败（{self.last_error}），已暂停保活（/keepalive on 可手动重启）。"
            )
        elif reason == "rate_limited":
            self._on_log(
                f"cache-keepalive: 达到每小时上限（{self.max_pings_per_hour} 次/小时），已暂停保活。"
            )
        self._notify_change()

    def _arm_retry(self, delay: float) -> None:
        """Re-arm a deferred check after `delay` seconds (used for busy/skip backoff)."""
        self._cancel_timer()
        if self._closed or not self.enabled:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        ceiling_remaining = MAX_IDLE_MINUTES * 60.0 - self._idle_seconds(self._clock())
        if 0 < ceiling_remaining < delay:
            delay = ceiling_remaining
        self._timer_task = asyncio.create_task(self._wait_and_fire(delay))

    async def _wait_and_fire(self, delay: float) -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            # KA-1: the sleep is over, so this task is no longer a cancellable pending timer.
            # Detach it before doing anything that may call _cancel_timer()/reschedule()
            # (ping_now does both) so the in-flight ping can never cancel itself.
            if self._timer_task is asyncio.current_task():
                self._timer_task = None
            if self._closed or not self.enabled or self.busy or self.pinging:
                return
            decision, wait_sec = self._evaluate(self._clock())
            action, _, reason = decision.partition(":")
            if action == "pause":
                self._enter_pause(reason)
                return
            if action == "wait" and wait_sec is not None:
                self.reschedule()
                return
            if action not in ("ping", "pre_sleep_compact"):
                return
            if not self._can_ping():
                # Defer briefly while permissions/inbox/turn are in flight
                self._arm_retry(10.0)
                return
            if action == "pre_sleep_compact":
                await self._compact_before_pause(reason)
                return
            ping = asyncio.create_task(self.ping_now(force=False))
            self._ping_task = ping
            try:
                await ping
            finally:
                if self._ping_task is ping:
                    self._ping_task = None
        except asyncio.CancelledError:
            return

    async def _compact_before_pause(self, reason: str) -> None:
        assert self._on_pre_sleep_compact is not None
        self._pre_sleep_compacted = True
        self.pinging = True
        task = asyncio.current_task()
        self._ping_task = task
        try:
            self._on_log(f"cache-keepalive: 空闲期已满，暂停前趁缓存仍热尝试 /compact（{self.context_used:,} tokens）。")
            self._notify_change()
            await self._on_pre_sleep_compact()
        except Exception as exc:
            self._on_log(f"cache-keepalive: 暂停前 /compact 失败：{exc}")
        finally:
            self.pinging = False
            if self._ping_task is task:
                self._ping_task = None
        if self._closed or not self.enabled or self.busy:
            return
        if self._pre_sleep_compacted:
            self._enter_pause(reason)
        else:
            # A new idle cycle may have started while the callback held the old timer.
            self.reschedule()
            self._notify_change()

    async def ping_now(self, *, force: bool = False) -> dict[str, Any]:
        """Execute one silent cache-keepalive ping now. Returns outcome dict."""
        if self._closed:
            return {"ok": False, "error": "keepalive manager closed"}
        if self.busy or self.pinging:
            return {"ok": False, "skipped": True, "error": "coordinator busy"}
        if not force:
            if not self.enabled or self.paused_reason:
                return {"ok": False, "skipped": True, "error": "keepalive not active"}
            if self.context_used < self.min_context_tokens:
                return {"ok": False, "skipped": True, "error": "below min_context_tokens"}
            if not self._can_ping():
                return {"ok": False, "skipped": True, "error": "coordinator not idle"}

        now_ts = self._clock()
        if not force and self._idle_seconds(now_ts) >= MAX_IDLE_MINUTES * 60.0:
            self.reschedule()
            return {"ok": False, "skipped": True, "error": "keepalive idle ceiling reached"}
        self._prune_hourly(now_ts)
        if not force and len(self._ping_timestamps) >= self.max_pings_per_hour:
            return {"ok": False, "skipped": True, "error": "hourly rate limit reached"}

        self._cancel_timer()
        self.pinging = True
        self._notify_change()
        try:
            res = await self._on_ping(self.prompt_text)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "error": str(exc)}
        finally:
            self.pinging = False

        done_ts = self._clock()
        if not isinstance(res, dict):
            res = {"ok": False, "error": "keepalive ping returned no result"}
        if res.get("skipped"):
            # Back off instead of re-arming an immediate ping: last_cache_touch_ts did not move,
            # so reschedule() would fire again at once and spin while the coordinator is busy.
            if self.busy:
                self._cancel_timer()
            else:
                self._arm_retry(10.0)
            self._notify_change()
            return res

        if not res.get("ok"):
            self.consecutive_errors += 1
            self.last_error = str(res.get("error") or "keepalive ping failed")
            if self.consecutive_errors >= 2:
                self._enter_pause("errors")
            else:
                # A failed ping sets the retry time but provides no evidence of a warm cache.
                self._ping_retry_at = done_ts + min(60.0, self.interval_sec)
                self.reschedule()
            self._notify_change()
            return res

        self.consecutive_errors = 0
        self.last_error = ""
        self.pings_sent += 1
        self.last_ping_ts = done_ts
        self.last_cache_touch_ts = done_ts
        self._ping_timestamps.append(done_ts)
        self._prune_hourly(done_ts)

        cached = max(0, int(res.get("cached_read_tokens") or 0))
        self.last_ping_cached_tokens = cached
        if cached > 0:
            self.cache_hits += 1
            self.consecutive_misses = 0
            self.total_cached_read_tokens += cached
        else:
            self.cache_misses += 1
            self.consecutive_misses += 1
            if (
                not force
                and self.stop_on_consecutive_misses > 0
                and self.consecutive_misses >= self.stop_on_consecutive_misses
            ):
                self._enter_pause("cache_misses")
                return res

        self.reschedule()
        self._notify_change()
        return res

    def status_dict(self) -> dict[str, Any]:
        now_ts = self._clock()
        self._prune_hourly(now_ts)
        idle_sec = self._idle_seconds(now_ts)
        workers_ext = idle_sec < MAX_IDLE_MINUTES * 60.0 and self._workers_extending()
        if not self.enabled:
            state = "off"
        elif self.pinging:
            state = "pinging"
        elif self.paused_reason:
            state = "paused"
        elif self.last_cache_touch_ts > 0 and self.context_used >= self.min_context_tokens:
            state = "active"
        else:
            state = "standby"

        next_ping_in: float | None = None
        if state == "active" and not self.busy:
            next_ping_in = round(self._wait_for_ping(now_ts), 1)

        idle_remaining: float | None = None
        if self.enabled and self.last_real_activity_ts > 0:
            rem = self.max_idle_minutes * 60.0 - idle_sec
            idle_remaining = max(0.0, round(rem, 1))

        return {
            "enabled": self.enabled,
            "state": state,
            "paused_reason": self.paused_reason,
            "ttl_sec": int(self.ttl_sec),
            "interval_sec": int(self.interval_sec),
            "max_idle_minutes": self.max_idle_minutes,
            "pre_sleep_compact_tokens": self.pre_sleep_compact_tokens,
            "extend_while_workers_active": self.extend_while_workers_active,
            "workers_extending": workers_ext,
            "min_context_tokens": self.min_context_tokens,
            "next_ping_in_sec": next_ping_in,
            "idle_remaining_sec": idle_remaining,
            "pings_sent": self.pings_sent,
            "pings_last_hour": len(self._ping_timestamps),
            "max_pings_per_hour": self.max_pings_per_hour,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "total_cached_read_tokens": self.total_cached_read_tokens,
            "last_ping_cached_tokens": self.last_ping_cached_tokens,
            "last_ping_ts": self.last_ping_ts,
            "last_error": self.last_error,
        }

    def summary_text(self) -> str:
        s = self.status_dict()
        state = s["state"]
        parts = [f"state={state}"]
        if s["paused_reason"]:
            parts.append(f"reason={s['paused_reason']}")
        if s["next_ping_in_sec"] is not None:
            sec = int(s["next_ping_in_sec"])
            parts.append(f"next_ping={sec // 60}m{sec % 60:02d}s")
        if s["idle_remaining_sec"] is not None:
            rem_m = int(s["idle_remaining_sec"] // 60)
            parts.append(f"idle_left={rem_m}/{int(self.max_idle_minutes)}m")
        if s["workers_extending"]:
            parts.append("workers_extending=yes")
        parts.append(f"pings={s['pings_sent']} ({s['pings_last_hour']}/{s['max_pings_per_hour']}/hr)")
        parts.append(f"hits={s['cache_hits']}/{s['cache_hits'] + s['cache_misses']}")
        if s["total_cached_read_tokens"] > 0:
            parts.append(f"cached_read={s['total_cached_read_tokens']:,} tok")
        if s["last_error"]:
            parts.append(f"last_err={s['last_error']}")
        return " | ".join(parts)

    async def aclose(self) -> None:
        self._closed = True
        self._cancel_timer()
        pt = self._ping_task
        self._ping_task = None
        if pt is not None and not pt.done():
            pt.cancel()
            try:
                await pt
            except BaseException:
                pass
