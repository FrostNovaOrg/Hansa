"""Tests for the ACP host timers (no sockets): CacheKeepaliveManager ping/timer lifecycle and
ContextLifecycleManager's iterative idle loop and daily-clear phase boundary."""
from __future__ import annotations

import asyncio
import datetime as dt
import sys
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from hansa.acp_host import lifecycle  # noqa: E402
from hansa.acp_host.keepalive import MAX_IDLE_MINUTES, CacheKeepaliveManager  # noqa: E402

WAIT_LIMIT_SEC = 5.0


async def wait_for(cond, limit: float = WAIT_LIMIT_SEC) -> None:
    """Yield to the loop until cond() holds (real state, not a fixed sleep)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    while not cond():
        if loop.time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.005)


async def settle(rounds: int = 20) -> None:
    """Let any immediately runnable callbacks/tasks run (used to prove nothing else fires)."""
    for _ in range(rounds):
        await asyncio.sleep(0)


class FakePing:
    """Async ping stand-in that really awaits, records calls, completions and cancellations."""

    def __init__(self, result: dict[str, Any] | None = None, *, gate: asyncio.Event | None = None) -> None:
        self.result = result if result is not None else {"ok": True, "cached_read_tokens": 1234}
        self.gate = gate
        self.calls = 0
        self.completed = 0
        self.cancelled = 0

    async def __call__(self, _prompt: str) -> dict[str, Any]:
        self.calls += 1
        try:
            await asyncio.sleep(0.01)
            if self.gate is not None:
                await self.gate.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        self.completed += 1
        return dict(self.result)


class KeepaliveTimerTest(unittest.TestCase):
    def make(self, ping: FakePing, **policy: Any) -> tuple[CacheKeepaliveManager, list[float]]:
        now = [10_000.0]
        cfg = {"min_context_tokens": 1000, **policy}
        mgr = CacheKeepaliveManager(policy=cfg, on_ping=ping, clock=lambda: now[0])
        return mgr, now

    @staticmethod
    def make_due(mgr: CacheKeepaliveManager, now: list[float]) -> None:
        """Put the manager in the state right after a real turn whose cache touch is now due."""
        mgr.context_used = 50_000
        mgr.last_real_activity_ts = now[0] - 10.0
        mgr.last_cache_touch_ts = now[0] - mgr.interval_sec - 1.0

    def test_timer_fired_ping_completes_and_rearms(self) -> None:
        async def run() -> None:
            ping = FakePing()
            mgr, now = self.make(ping)
            self.make_due(mgr, now)
            mgr.reschedule()
            self.assertIsNotNone(mgr._timer_task)
            await wait_for(lambda: mgr.pings_sent == 1)
            await settle()
            # The ping ran to completion and was not cancelled by its own timer.
            self.assertEqual((ping.calls, ping.completed, ping.cancelled), (1, 1, 0))
            self.assertFalse(mgr.pinging)
            self.assertEqual(mgr.cache_hits, 1)
            self.assertEqual(mgr.last_cache_touch_ts, now[0])
            # Next timer is re-armed at interval_sec and no rapid second ping happened.
            timer = mgr._timer_task
            self.assertIsNotNone(timer)
            self.assertFalse(timer.done())
            self.assertEqual(mgr.status_dict()["next_ping_in_sec"], float(int(mgr.interval_sec)))
            self.assertEqual(ping.calls, 1)
            # Advancing the clock past the interval and re-checking fires exactly one more ping.
            now[0] += mgr.interval_sec + 1.0
            mgr.reschedule()
            # The timer catches CancelledError and exits. Wait for it without cancelling it ourselves.
            done, _ = await asyncio.wait({timer}, timeout=WAIT_LIMIT_SEC)
            self.assertIn(timer, done)
            await wait_for(lambda: mgr.pings_sent == 2)
            await settle()
            self.assertEqual((ping.calls, ping.cancelled), (2, 0))
            self.assertIsNotNone(mgr._timer_task)
            self.assertIsNot(mgr._timer_task, timer)
            await mgr.aclose()

        asyncio.run(run())

    def test_next_timer_sleeps_interval_and_ping_task_is_released(self) -> None:
        """After a timer-fired ping the re-armed timer really sleeps interval_sec (not 0, not the
        10s retry), and the finished ping task is not kept around."""
        real_sleep = asyncio.sleep
        long_sleeps: list[float] = []

        async def recording_sleep(delay: float, *args: Any, **kwargs: Any) -> Any:
            if delay >= 1.0:  # a keepalive timer: record it and park until cancelled
                long_sleeps.append(delay)
                await asyncio.Event().wait()
            return await real_sleep(delay, *args, **kwargs)

        async def run() -> None:
            ping = FakePing()
            mgr, now = self.make(ping)
            self.make_due(mgr, now)
            with mock.patch("hansa.acp_host.keepalive.asyncio.sleep", recording_sleep):
                mgr.reschedule()
                await wait_for(lambda: mgr.pings_sent == 1 and bool(long_sleeps))
                await settle()
            self.assertEqual(long_sleeps, [mgr.interval_sec])
            self.assertEqual(mgr.interval_sec, 240.0)
            self.assertIsNone(mgr._ping_task)
            self.assertEqual(ping.calls, 1)
            await mgr.aclose()

        asyncio.run(run())

    def test_cancel_timer_never_cancels_current_task(self) -> None:
        async def run() -> None:
            mgr, _ = self.make(FakePing())
            survived = asyncio.Event()

            async def body() -> None:
                mgr._timer_task = asyncio.current_task()
                mgr._cancel_timer()
                await asyncio.sleep(0)
                survived.set()

            task = asyncio.create_task(body())
            await task
            self.assertTrue(survived.is_set())
            self.assertFalse(task.cancelled())
            self.assertIsNone(mgr._timer_task)

        asyncio.run(run())

    def test_manual_ping_during_timer_ping_is_skipped(self) -> None:
        async def run() -> None:
            gate = asyncio.Event()
            ping = FakePing(gate=gate)
            mgr, now = self.make(ping)
            self.make_due(mgr, now)
            mgr.reschedule()
            await wait_for(lambda: mgr.pinging)
            res = await mgr.ping_now(force=True)
            self.assertTrue(res.get("skipped"))
            self.assertIn("busy", res.get("error", ""))
            gate.set()
            await wait_for(lambda: mgr.pings_sent == 1)
            self.assertEqual((ping.calls, ping.completed, ping.cancelled), (1, 1, 0))
            await mgr.aclose()

        asyncio.run(run())

    def test_manual_ping_cancels_pending_timer_and_rearms(self) -> None:
        async def run() -> None:
            ping = FakePing()
            mgr, now = self.make(ping)
            mgr.context_used = 50_000
            mgr.last_real_activity_ts = now[0]
            mgr.last_cache_touch_ts = now[0]
            mgr.reschedule()
            pending = mgr._timer_task
            self.assertIsNotNone(pending)
            res = await mgr.ping_now(force=False)
            self.assertTrue(res["ok"])
            await settle()
            self.assertTrue(pending.cancelled())
            self.assertEqual(mgr.pings_sent, 1)
            self.assertIsNotNone(mgr._timer_task)
            self.assertIsNot(mgr._timer_task, pending)
            await mgr.aclose()

        asyncio.run(run())

    def test_aclose_cancels_inflight_ping_cleanly(self) -> None:
        async def run() -> None:
            gate = asyncio.Event()
            ping = FakePing(gate=gate)
            mgr, now = self.make(ping)
            self.make_due(mgr, now)
            mgr.reschedule()
            await wait_for(lambda: ping.calls == 1 and mgr._ping_task is not None)
            await mgr.aclose()
            self.assertEqual(ping.cancelled, 1)
            self.assertEqual(mgr.pings_sent, 0)
            self.assertFalse(mgr.pinging)
            self.assertIsNone(mgr._timer_task)
            self.assertEqual(mgr.status_dict()["state"], "active")
            self.assertEqual(await mgr.ping_now(force=True), {"ok": False, "error": "keepalive manager closed"})

        asyncio.run(run())

    def test_real_turn_interrupts_pending_timer_and_rearms_after(self) -> None:
        async def run() -> None:
            ping = FakePing()
            mgr, now = self.make(ping)
            mgr.context_used = 50_000
            mgr.on_real_turn_end(50_000)
            pending = mgr._timer_task
            self.assertIsNotNone(pending)
            mgr.on_real_turn_start()
            await settle()
            self.assertTrue(pending.cancelled())
            self.assertIsNone(mgr._timer_task)
            now[0] += 5.0
            mgr.on_real_turn_end(60_000)
            self.assertIsNotNone(mgr._timer_task)
            self.assertEqual(mgr.context_used, 60_000)
            self.assertEqual(ping.calls, 0)
            await mgr.aclose()

        asyncio.run(run())

    def test_real_turn_during_inflight_ping_defers_rearm(self) -> None:
        async def run() -> None:
            gate = asyncio.Event()
            ping = FakePing(gate=gate)
            mgr, now = self.make(ping)
            self.make_due(mgr, now)
            mgr.reschedule()
            await wait_for(lambda: mgr.pinging)
            mgr.on_real_turn_start()
            gate.set()
            await wait_for(lambda: mgr.pings_sent == 1)
            await settle()
            self.assertEqual(ping.cancelled, 0)
            self.assertIsNone(mgr._timer_task)  # busy: no timer while the real turn runs
            mgr.on_real_turn_end(70_000)
            self.assertIsNotNone(mgr._timer_task)
            await mgr.aclose()

        asyncio.run(run())

    def test_skipped_ping_backs_off_instead_of_spinning(self) -> None:
        async def run() -> None:
            ping = FakePing({"ok": False, "skipped": True, "error": "coordinator busy"})
            mgr, now = self.make(ping)
            self.make_due(mgr, now)
            mgr.reschedule()
            await wait_for(lambda: ping.calls == 1 and not mgr.pinging)
            await asyncio.sleep(0.05)
            self.assertEqual(ping.calls, 1)
            self.assertIsNotNone(mgr._timer_task)
            self.assertEqual(mgr.pings_sent, 0)
            await mgr.aclose()

        asyncio.run(run())

    def test_rate_limited_pause_clears_on_real_turn(self) -> None:
        async def run() -> None:
            # 120-minute idle window: 7000s idle + ~3590s until the hourly slot frees overruns it,
            # so the manager pauses as rate_limited; a fresh real turn restarts the idle window.
            mgr, now = self.make(FakePing(), max_pings_per_hour=1, max_idle_minutes=120)
            mgr._ping_timestamps = [now[0] - 10.0]
            self.make_due(mgr, now)
            mgr.last_real_activity_ts = now[0] - 7000.0
            mgr.reschedule()
            self.assertEqual(mgr.paused_reason, "rate_limited")
            mgr.on_real_turn_start()
            mgr.on_real_turn_end(50_000)
            self.assertEqual(mgr.paused_reason, "")
            self.assertEqual(mgr.status_dict()["state"], "active")
            self.assertIsNotNone(mgr._timer_task)
            await mgr.aclose()

        asyncio.run(run())

    def test_rate_limited_pause_clears_on_session_reset(self) -> None:
        async def run() -> None:
            mgr, now = self.make(FakePing(), max_pings_per_hour=1, max_idle_minutes=1)
            mgr._ping_timestamps = [now[0] - 10.0]
            self.make_due(mgr, now)
            mgr.reschedule()
            self.assertEqual(mgr.paused_reason, "rate_limited")
            mgr.on_session_reset()
            self.assertEqual(mgr.paused_reason, "")
            self.assertEqual(mgr.context_used, 0)
            await mgr.aclose()

        asyncio.run(run())


class KeepaliveCompactionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.now = 10_000.0
        self.ping = mock.AsyncMock()
        self.compact = mock.AsyncMock()
        self.logs = []
        self.mgr = CacheKeepaliveManager(
            on_ping=self.ping, on_pre_sleep_compact=self.compact,
            clock=lambda: self.now, on_log=self.logs.append,
        )
        self.addAsyncCleanup(self.mgr.aclose)
        self.mgr.on_real_turn_end(200_000)
        self.now += 50 * 60
        self.mgr.last_cache_touch_ts = self.now - 120  # the 48-minute ping

    async def fire_timer(self) -> None:
        self.mgr.reschedule()
        self.assertIsNotNone(self.mgr._timer_task)
        await asyncio.wait_for(self.mgr._timer_task, WAIT_LIMIT_SEC)

    async def test_worker_extension_pauses_at_idle_ceiling(self) -> None:
        mgr = self.mgr
        self.ping.return_value = {"ok": True, "cached_read_tokens": 1234}

        async def advance(delay):
            self.now += delay

        with mock.patch.object(mgr, "_workers_active", return_value=True):
            mgr.on_real_turn_end(200_000)
            ceiling = self.now + MAX_IDLE_MINUTES * 60
            self.now = ceiling - 17
            await self.fire_timer()
            self.assertEqual(mgr.last_cache_touch_ts, ceiling - 17)
            with mock.patch("hansa.acp_host.keepalive.asyncio.sleep", advance):
                await self.fire_timer()
            status = mgr.status_dict()
            self.assertEqual((status["state"], status["paused_reason"]), ("paused", "idle_ceiling"))
            self.assertFalse(status["workers_extending"])
            self.assertEqual(self.now, ceiling)
            self.assertIn("reason=idle_ceiling", mgr.summary_text())
            self.assertTrue(any("8 小时空闲上限" in line for line in self.logs))
            self.compact.assert_awaited_once()
            self.ping.assert_awaited_once()
            self.assertIsNone(mgr._timer_task)

            self.now += mgr.interval_sec
            mgr.on_real_turn_end(200_000)
            self.assertEqual(mgr.status_dict()["state"], "active")
            self.assertEqual(mgr.paused_reason, "")
            self.assertIsNotNone(mgr._timer_task)

    async def test_worker_extension_continues_until_workers_finish_below_ceiling(self) -> None:
        mgr = self.mgr
        self.ping.return_value = {"ok": True, "cached_read_tokens": 1234}

        with mock.patch.object(mgr, "_workers_active", return_value=True):
            mgr.on_real_turn_end(200_000)
            self.now += mgr.max_idle_minutes * 60 + mgr.interval_sec
            await self.fire_timer()
            status = mgr.status_dict()
            self.assertEqual(status["state"], "active")
            self.assertTrue(status["workers_extending"])
            self.assertEqual(status["next_ping_in_sec"], mgr.interval_sec)
            self.compact.assert_not_awaited()

        await self.fire_timer()
        self.assertEqual((mgr.status_dict()["state"], mgr.paused_reason), ("paused", "idle_expired"))
        self.compact.assert_awaited_once()
        self.ping.assert_awaited_once()

    async def test_wait_ends_at_idle_deadline_then_compacts_once(self) -> None:
        mgr = self.mgr
        self.assertEqual(mgr.status_dict()["max_idle_minutes"], 50)
        self.assertEqual(mgr.status_dict()["pre_sleep_compact_tokens"], 200_000)
        self.now -= 17
        waits = []

        async def advance(delay):
            waits.append(delay)
            self.now += delay

        def complete():
            self.assertTrue(mgr.pinging)
            mgr.on_compaction_complete(12_000)
            self.assertIsNone(mgr._timer_task)

        self.compact.side_effect = complete
        with mock.patch("hansa.acp_host.keepalive.asyncio.sleep", advance):
            await self.fire_timer()
        self.assertEqual(waits, [17])  # next ping was still 137 seconds away
        self.compact.assert_awaited_once_with()
        self.assertTrue(any("/compact" in line and "200,000" in line for line in self.logs))
        self.assertEqual((mgr.status_dict()["state"], mgr.paused_reason), ("paused", "idle_expired"))
        self.assertFalse(mgr.pinging)
        self.assertIsNone(mgr._ping_task)
        self.now += 400
        mgr.on_compaction_complete(250_000)
        mgr.reschedule()
        self.assertEqual(mgr.paused_reason, "idle_expired")
        self.assertIsNone(mgr._timer_task)
        self.ping.assert_not_awaited()

    async def test_pre_sleep_eligibility_boundaries(self) -> None:
        for tokens, age, workers, paused, expected in (
            (199_999, 120, False, "", "pause:idle_expired"),
            (200_001, 299, False, "", "pre_sleep_compact:idle_expired"),
            (200_001, 300, False, "", "pause:idle_expired"),
            (200_001, 3600, False, "", "pause:idle_expired"),
            (200_001, self.now, False, "", "pause:idle_expired"),  # never touched
            (200_001, 240, True, "", "ping"),
            (200_001, 120, False, "rate_limited", "pause:rate_limited"),
            (200_001, 120, False, "cache_misses", "pause:cache_misses"),
        ):
            with self.subTest(tokens=tokens, age=age, workers=workers, paused=paused):
                self.mgr.context_used = tokens
                self.mgr.last_cache_touch_ts = self.now - age
                self.mgr.paused_reason = paused
                with mock.patch.object(self.mgr, "_workers_active", return_value=workers):
                    self.assertEqual(self.mgr._evaluate(self.now), (expected, None))

    async def test_zero_threshold_disables_pre_sleep_compaction(self) -> None:
        mgr = CacheKeepaliveManager(policy={"pre_sleep_compact_tokens": 0}, on_ping=self.ping,
                                    on_pre_sleep_compact=self.compact, clock=lambda: self.now)
        self.addAsyncCleanup(mgr.aclose)
        mgr.on_real_turn_end(400_000)
        self.now += 50 * 60
        mgr.last_cache_touch_ts = self.now - 1
        mgr.reschedule()
        self.assertEqual(mgr.status_dict()["pre_sleep_compact_tokens"], 0)
        self.assertEqual(mgr.paused_reason, "idle_expired")
        self.assertIsNone(mgr._timer_task)
        self.compact.assert_not_awaited()

    async def test_deferred_compaction_skips_cache_that_went_cold(self) -> None:
        self.mgr.last_cache_touch_ts = self.now - 290
        with mock.patch.object(self.mgr, "_can_ping", return_value=False), \
                mock.patch.object(self.mgr, "_arm_retry") as retry:
            await self.fire_timer()
            retry.assert_called_once_with(10.0)
        self.now += 10
        await self.mgr._wait_and_fire(0)
        self.assertEqual(self.mgr.paused_reason, "idle_expired")
        self.compact.assert_not_awaited()
        self.ping.assert_not_awaited()

    async def test_failed_compaction_still_pauses(self) -> None:
        self.compact.side_effect = RuntimeError("flush failed")
        await self.fire_timer()
        self.assertTrue(any("flush failed" in line for line in self.logs))
        self.assertEqual(self.mgr.paused_reason, "idle_expired")
        self.assertIsNone(self.mgr._timer_task)
        self.assertIsNone(self.mgr._ping_task)
        self.assertFalse(self.mgr.pinging)
        self.ping.assert_not_awaited()

    async def test_failed_ping_cannot_make_a_cold_cache_eligible(self) -> None:
        self.now -= 5
        last_touch = self.now - 400
        self.mgr.last_cache_touch_ts = last_touch
        self.ping.return_value = {"ok": False, "error": "unavailable"}
        await self.fire_timer()
        self.assertEqual(self.mgr.last_cache_touch_ts, last_touch)
        self.assertEqual(self.mgr._evaluate(self.now), ("wait", 5))
        self.assertEqual(self.mgr.status_dict()["next_ping_in_sec"], 60)
        self.now += 5
        self.mgr.reschedule()
        self.assertEqual(self.mgr.paused_reason, "idle_expired")
        self.assertIsNone(self.mgr._timer_task)
        self.compact.assert_not_awaited()

    async def test_pause_guard_resets_for_each_new_idle_cycle(self) -> None:
        for reset in (self.mgr.on_real_turn_start, self.mgr.on_real_turn_end,
                      self.mgr.on_session_reset, lambda: self.mgr.set_enabled(True)):
            with self.subTest(reset=reset):
                self.mgr._pre_sleep_compacted = True
                reset()
                self.assertFalse(self.mgr._pre_sleep_compacted)

    async def test_new_turn_during_compaction_owns_next_idle_window(self) -> None:
        started, finish = asyncio.Event(), asyncio.Event()

        async def compact():
            started.set()
            await finish.wait()

        self.compact.side_effect = compact
        self.mgr.reschedule()
        timer = self.mgr._timer_task
        await asyncio.wait_for(started.wait(), WAIT_LIMIT_SEC)
        self.mgr.on_real_turn_start()
        self.assertFalse(self.mgr._pre_sleep_compacted)
        self.mgr.on_real_turn_end(210_000)
        finish.set()
        await asyncio.wait_for(timer, WAIT_LIMIT_SEC)
        self.assertEqual(self.mgr.paused_reason, "")
        self.assertIsNotNone(self.mgr._timer_task)
        self.assertEqual(self.mgr._evaluate(self.now), ("wait", 240))

    async def test_aclose_waits_for_compaction_cleanup(self) -> None:
        started, stopped = asyncio.Event(), asyncio.Event()

        async def compact():
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                stopped.set()

        self.compact.side_effect = compact
        self.mgr.reschedule()
        await asyncio.wait_for(started.wait(), WAIT_LIMIT_SEC)
        await asyncio.wait_for(self.mgr.aclose(), WAIT_LIMIT_SEC)
        self.assertTrue(stopped.is_set())
        self.assertFalse(self.mgr.pinging)
        self.assertIsNone(self.mgr._ping_task)
        self.assertEqual(self.mgr.paused_reason, "")

    async def test_compaction_refreshes_cache_and_recovers_from_misses(self) -> None:
        mgr = self.mgr
        activity = mgr.last_real_activity_ts
        self.now = activity + 90
        mgr.paused_reason = "cache_misses"
        mgr.consecutive_misses = mgr.consecutive_errors = 2
        mgr.on_compaction_complete(30_000)
        self.assertEqual((mgr.consecutive_misses, mgr.consecutive_errors), (0, 0))
        self.assertEqual((mgr.context_used, mgr.paused_reason), (30_000, ""))
        self.assertEqual(mgr.last_cache_touch_ts, self.now)
        self.assertIsNotNone(mgr._timer_task)
        self.now += 10
        mgr.on_compaction_complete(-1, touch_cache=False)
        self.assertEqual(mgr.context_used, 0)
        self.assertEqual(mgr.last_cache_touch_ts, self.now - 10)
        self.assertEqual(mgr.last_real_activity_ts, activity)
        self.assertEqual(mgr.status_dict()["state"], "standby")
        self.assertIsNone(mgr._timer_task)


class LifecycleTimerTest(unittest.TestCase):
    """ContextLifecycleManager idle loop (RT-13) and daily-clear phase boundary (RT-11)."""

    @staticmethod
    def make(clock: list[float], *, on_clear=None, on_compact=None, clear_daily: str = "", policy=None):
        async def noop() -> None:
            return None

        return lifecycle.ContextLifecycleManager(
            types.SimpleNamespace(),  # desk.settings() missing -> no explicit desk override
            clear_daily=clear_daily,
            context_policy=policy or {"idle_compact_tokens": 0},
            on_compact=on_compact or noop,
            on_clear=on_clear or noop,
            clock=lambda: clock[0],
        )

    def test_long_idle_wait_loop_is_iterative(self) -> None:
        """Thousands of idle re-checks must not nest coroutine frames (no RecursionError)."""
        real_sleep = asyncio.sleep
        checks = [0]

        async def run() -> None:
            now = [1_000_000.0]
            compacted = asyncio.Event()

            async def on_compact() -> None:
                compacted.set()

            lc = self.make(now, on_compact=on_compact, policy={"idle_compact_tokens": 100_000})
            lc.context_used = 150_000
            lc.idle_since = now[0]

            async def tiny_sleep(_delay: float, *args: Any, **kwargs: Any) -> None:
                checks[0] += 1
                now[0] += 0.02  # 60s idle threshold / 0.02s per check = ~3000 iterations
                await real_sleep(0)

            with mock.patch.object(lifecycle.asyncio, "sleep", tiny_sleep):
                lc.schedule_check()
                await asyncio.wait_for(compacted.wait(), timeout=30)
            self.assertTrue(lc.tried_compact)
            self.assertGreater(checks[0], sys.getrecursionlimit())
            await lc.aclose()

        asyncio.run(run())

    def _daily_setup(self) -> tuple[list[float], float]:
        opened = dt.datetime(2026, 12, 5, 3, 0).timestamp()
        return [opened + 30 * 60.0], opened

    def test_daily_clear_failure_after_rotation_keeps_window_cleared(self) -> None:
        async def run() -> None:
            now, opened = self._daily_setup()
            calls = [0]
            done = asyncio.Event()

            async def on_clear() -> None:
                calls[0] += 1
                # What the host does once session/new succeeded (rotation boundary) ...
                lc.context_used = 0
                lc.tried_compact = False
                done.set()
                # ... then the post-clear status prompt stalls out.
                raise RuntimeError("status prompt stalled")

            lc = self.make(now, on_clear=on_clear, clear_daily="03-05")
            lc.made_ts = opened - 86_400.0
            lc.context_used = 200_000
            lc.idle_since = now[0] - 600.0
            lc.schedule_check()
            await asyncio.wait_for(done.wait(), timeout=WAIT_LIMIT_SEC)
            await wait_for(lambda: not lc._running_action)
            self.assertEqual(lc.cleared_opened_ts, opened)
            self.assertFalse(lc.clear_failed)
            self.assertEqual(lc.context_used, 0)
            # Another idle stretch inside the same window must not rotate again.
            now[0] += 15 * 60.0
            lc.on_turn_start()
            lc.on_turn_end()
            lc.idle_since = now[0] - 600.0
            lc.schedule_check()
            await settle()
            self.assertEqual(calls[0], 1)
            self.assertIsNone(
                lifecycle.daily_status(lc._window, now[0], made_ts=lc.made_ts, cleared_opened_ts=lc.cleared_opened_ts).opened_ts
            )
            await lc.aclose()

        asyncio.run(run())

    def test_daily_clear_failure_before_rotation_reverts_window(self) -> None:
        async def run() -> None:
            now, opened = self._daily_setup()
            failed = asyncio.Event()

            async def on_clear() -> None:
                failed.set()
                raise RuntimeError("memory flush / session close failed")

            lc = self.make(now, on_clear=on_clear, clear_daily="03-05")
            lc.made_ts = opened - 86_400.0
            lc.context_used = 200_000
            lc.idle_since = now[0] - 600.0
            lc.schedule_check()
            await asyncio.wait_for(failed.wait(), timeout=WAIT_LIMIT_SEC)
            await wait_for(lambda: not lc._running_action)
            self.assertIsNone(lc.cleared_opened_ts)
            self.assertTrue(lc.clear_failed)
            self.assertEqual(lc.context_used, 200_000)
            await lc.aclose()

        asyncio.run(run())

    def test_usage_update_zero_outside_clear_is_not_a_rotation(self) -> None:
        now = [1_000.0]
        lc = self.make(now)
        lc.on_usage_update(0, 1_000_000)
        lc.context_used = 0
        self.assertFalse(lc._clear_rotated)

    def _run_clear_then_cancel(self, rotate: bool) -> tuple[Any, float]:
        """Start a daily clear whose on_clear hangs (optionally after rotating), then cancel it."""
        result: dict[str, Any] = {}

        async def run() -> None:
            now, opened = self._daily_setup()
            entered = asyncio.Event()

            async def on_clear() -> None:
                if rotate:
                    lc.context_used = 0  # session/new succeeded
                entered.set()
                await asyncio.Event().wait()  # status prompt stalls until cancelled

            lc = self.make(now, on_clear=on_clear, clear_daily="03-05")
            lc.made_ts = opened - 86_400.0
            lc.context_used = 200_000
            lc.idle_since = now[0] - 600.0
            lc.schedule_check()
            await asyncio.wait_for(entered.wait(), timeout=WAIT_LIMIT_SEC)
            action = lc._action_task
            self.assertIsNotNone(action)
            await lc.aclose()
            self.assertTrue(action.cancelled())
            result["lc"], result["opened"] = lc, opened

        asyncio.run(run())
        return result["lc"], result["opened"]

    def test_daily_clear_cancelled_after_rotation_keeps_window_cleared(self) -> None:
        lc, opened = self._run_clear_then_cancel(rotate=True)
        self.assertEqual(lc.cleared_opened_ts, opened)
        self.assertFalse(lc._clear_in_flight)

    def test_daily_clear_cancelled_before_rotation_reverts_window(self) -> None:
        lc, _ = self._run_clear_then_cancel(rotate=False)
        self.assertIsNone(lc.cleared_opened_ts)

    def test_cancel_during_session_config_after_new_session_keeps_window(self) -> None:
        """RT-11: the host installs fresh-1 (session/new) and is then cancelled while configuring it
        (before context_used is reset). The window must stay cleared: no second rotation today."""

        class FakeDriver:
            def __init__(self) -> None:
                self.session_id = "old-0"
                self.new_sessions = 0

        class FakeHost:
            def __init__(self) -> None:
                self.driver = FakeDriver()
                self.configuring = asyncio.Event()

            async def clear_session_with_memory_flush(self) -> None:
                self.driver.new_sessions += 1
                self.driver.session_id = f"fresh-{self.driver.new_sessions}"
                self.configuring.set()
                await asyncio.Event().wait()  # set_config_option(model/thought_level) stalls

        for use_fn in (False, True):
            with self.subTest(session_id_fn=use_fn):
                async def run() -> None:
                    now, opened = self._daily_setup()
                    host = FakeHost()
                    lc = lifecycle.ContextLifecycleManager(
                        types.SimpleNamespace(),
                        clear_daily="03-05",
                        context_policy={"idle_compact_tokens": 0},
                        on_compact=host.clear_session_with_memory_flush,
                        on_clear=host.clear_session_with_memory_flush,
                        clock=lambda: now[0],
                        session_id_fn=(lambda: host.driver.session_id) if use_fn else None,
                    )
                    lc.made_ts = opened - 86_400.0
                    lc.context_used = 200_000
                    lc.idle_since = now[0] - 600.0
                    lc.schedule_check()
                    await asyncio.wait_for(host.configuring.wait(), timeout=WAIT_LIMIT_SEC)
                    self.assertEqual(host.driver.session_id, "fresh-1")
                    action = lc._action_task
                    action.cancel()
                    await wait_for(lambda: action.done())
                    self.assertEqual(lc.cleared_opened_ts, opened)
                    # A later idle stretch in the same window must not rotate again.
                    lc._running_action = False
                    now[0] += 10 * 60.0
                    lc.on_turn_start()
                    lc.on_turn_end()
                    lc.idle_since = now[0] - 600.0
                    lc.schedule_check()
                    await settle()
                    self.assertEqual(host.driver.new_sessions, 1)
                    await lc.aclose()

                asyncio.run(run())

    def test_live_usage_during_clear_is_not_a_rotation_signal(self) -> None:
        """Only the host's reset of context_used to 0 marks rotation: a live usage_update of 0 or a
        non-zero assignment during the clear must not, so a pre-rotation failure still reverts."""
        for label, signal in (
            ("usage_update(0)", lambda lc: lc.on_usage_update(0, 1_000_000)),
            ("context_used=5", lambda lc: setattr(lc, "context_used", 5)),
            ("usage_update(7)", lambda lc: lc.on_usage_update(7, 1_000_000)),
        ):
            with self.subTest(label):
                async def run() -> Any:
                    now, opened = self._daily_setup()
                    failed = asyncio.Event()

                    async def on_clear() -> None:
                        signal(lc)
                        failed.set()
                        raise RuntimeError("session/new failed")

                    lc = self.make(now, on_clear=on_clear, clear_daily="03-05")
                    lc.made_ts = opened - 86_400.0
                    lc.context_used = 200_000
                    lc.idle_since = now[0] - 600.0
                    lc.schedule_check()
                    await asyncio.wait_for(failed.wait(), timeout=WAIT_LIMIT_SEC)
                    await wait_for(lambda: not lc._running_action)
                    await lc.aclose()
                    return lc

                lc = asyncio.run(run())
                self.assertIsNone(lc.cleared_opened_ts)
                self.assertTrue(lc.clear_failed)


if __name__ == "__main__":
    unittest.main()
