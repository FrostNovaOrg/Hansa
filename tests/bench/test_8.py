"""Broker requests use real channel/archive code, pipes and a fake VM; no network."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
from itertools import chain
import json
import os
import select
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from hansa.bench import archive, channel, broker
from hansa.bench.guest import _header
from tests.bench import test_3, test_8


class BenchBrokerTest(unittest.TestCase):
    def setUp(self):
        test_3.BenchArchiveTest.setUp(self)
        self.now, self.workers = 0, {}
        (self.out / "evidence.txt").write_text("evidence")
        self.release, self.entered = threading.Event(), threading.Event()
        self.release.set()
        self.bad, self.output = False, b"hello" * 14000
        self.vm = Mock(port=None, clean=False, connect=self.connect)
        self.vm.stop.side_effect = lambda deadline: setattr(self.vm, "port", None)
        self.vm.reset.side_effect = lambda deadline: setattr(self.vm, "clean", True)
        self.vm.start.side_effect = lambda deadline: setattr(self.vm, "port", 2200)
        self.b = broker.Broker(SimpleNamespace(state_dir=self.root), self.vm, clock=lambda: self.now)
        self.addCleanup(lambda: [w.close() for w in self.workers])
        self.addCleanup(self.b.revoke)
        self.addCleanup(self.release.set)
        fake = patch.object(broker.snapshot, "export", side_effect=lambda *args: io.BytesIO(b"source"))
        self.export = fake.start()
        self.addCleanup(fake.stop)

    def add_worker(self, epoch=None, deadline=1000):
        folder = self.root / str(len(self.workers))
        folder.mkdir()
        worker = channel.Channel(folder, folder.name, self.root, epoch or self.b.epoch)
        self.workers[worker] = deadline
        return worker

    def complete(self, worker, *, timeout=300):
        rid = channel.submit(worker.directory, worker.epoch, "true", timeout=timeout)
        self.b.poll(self.workers, enabled=True)
        self.b.active.thread.join(60)
        self.assertFalse(self.b.active.thread.is_alive())
        return self.result(worker, rid)

    def result(self, worker, rid):
        return channel._read(worker.directory, rid + ".reply")["result"]

    def connect(self, source, target, deadline):
        request = _header(source)
        self.assertEqual(request["timeout"], int(deadline - self.now - broker.RETURN_ALLOWANCE))
        self.assertEqual(source.read(request["length"]), b"source")
        self.assertFalse(select.select([source], [], [], 0)[0])  # EOF would cancel the guest.
        self.entered.set()
        self.assertTrue(self.release.wait(60))
        with archive.collect(self.fd, dict(id=request["id"], status="failed", exit=7), self.output) as tar:
            data = tar.read()
        header = json.dumps(dict(version=1, id=request["id"], length=len(data))).encode()
        target.write(len(header).to_bytes(4, "big") + header + (data[:-1] if self.bad else data))

    def test_fifth_waiter_busy(self):
        self.release.clear()
        workers = [self.add_worker() for _ in range(6)]
        channel.submit(workers[0].directory, workers[0].epoch, "true")
        self.b.poll(self.workers, enabled=True)
        self.assertTrue(self.entered.wait(10))
        ids = [channel.submit(w.directory, w.epoch, "true") for w in workers]
        self.b.poll(self.workers, enabled=True)
        self.assertEqual(len(self.b.waiting), 4)
        for worker, rid in ((workers[0], ids[0]), (workers[-1], ids[-1])):
            self.assertEqual(self.result(worker, rid)["status"], "busy")
        self.release.set()
        self.b.revoke()

    def test_restart_discards_work(self):
        stale = self.add_worker(epoch="0" * 32)
        for _ in range(2):
            rid = channel.submit(stale.directory, stale.epoch, "true")
        channel.claim(stale, rid)  # An earlier active request as well as pending work.
        stale.epoch, stale.claimed = self.b.epoch, set()
        self.complete(self.add_worker())
        self.assertEqual(self.export.call_count, 1)
        self.assertEqual([c[0] for c in self.vm.mock_calls][:3], ["stop", "reset", "start"])
        self.assertEqual(len(stale.claimed), 2)  # Stale requests are refused and consumed too.

    def test_idle_stops(self):
        worker = self.add_worker(deadline=50)
        rid = channel.submit(worker.directory, worker.epoch, "true")
        self.b.poll(self.workers)  # Off is the default, without VM calls.
        self.assertEqual(self.vm.mock_calls, [])
        self.b.poll(self.workers, enabled=True, held=True)
        self.assertEqual(self.export.call_count, 0)
        self.now = 50
        self.b.poll(self.workers, enabled=True)
        self.assertEqual(self.result(worker, rid)["status"], "timeout")
        self.workers[worker] = 1000
        self.complete(worker)
        for self.now, port in ((109, 2200), (110, None)):
            self.b.poll(self.workers, enabled=True)
            self.assertEqual(self.vm.port, port)

    def test_request_after_switch_off_gets_reply(self):
        self.b.poll(self.workers, enabled=True, held=True)
        worker = self.add_worker()
        self.b.poll(self.workers, enabled=False)
        self.vm.reset_mock()
        for _ in range(2):
            rid = channel.submit(worker.directory, worker.epoch, "true")
            self.b.poll(self.workers, enabled=False)
            result = self.result(worker, rid)
            self.assertEqual(result["status"], "timeout")
            self.assertIn("bench is off", result["error"])
        self.assertEqual(self.vm.mock_calls, [])
        self.export.assert_not_called()

    def test_poll_claims_four_requests_per_worker_and_resumes(self):
        workers = [self.add_worker() for _ in range(2)]
        for worker in workers:
            for _ in range(9):
                channel.submit(worker.directory, worker.epoch, "true")
        for count in (4, 8, 9):
            self.b.poll(self.workers)
            for worker in workers:
                self.assertEqual(len(worker.claimed), count)
                self.assertEqual(worker.replied, worker.claimed)
                for rid in worker.claimed:
                    self.assertEqual(self.result(worker, rid), {"status": "timeout", "error": "bench is off"})

    def test_poll_finds_a_request_after_plain_files(self):
        for plain_files, polls in ((1_000, 1), (5_000, 2)):
            with self.subTest(plain_files=plain_files):
                worker = self.add_worker()
                rid = channel.submit(worker.directory, worker.epoch, "true")
                names = chain((f"file-{i}" for i in range(plain_files)), [rid + ".request"])
                entries = (SimpleNamespace(name=name) for name in names)
                with patch.object(os, "scandir", return_value=entries):
                    for _ in range(polls):
                        self.b.poll({worker: self.workers[worker]})
                self.assertEqual(worker.claimed, {rid})

    def test_poll_bounds_directory_entries_and_junk_requests(self):
        worker = self.add_worker()
        names = chain((f"file-{i}" for i in range(4096)), (f"junk-{i}.request" for i in range(20_000)))
        entries = MagicMock()
        entries.__enter__.return_value = entries
        entries.__iter__.side_effect = lambda: entries
        entries.__next__.side_effect = lambda: SimpleNamespace(name=next(names))
        with patch.object(os, "scandir", return_value=entries) as scan:
            for read, claimed in ((4096, 0), (4100, 4), (4104, 8)):
                self.b.poll(self.workers)
                self.assertEqual(entries.__next__.call_count, read)
                self.assertEqual(worker.claimed, {f"junk-{i}" for i in range(claimed)})
                self.assertEqual(worker.replied, worker.claimed)
            scan.assert_called_once()

    def test_epoch_limit_stops_reading_only_that_worker(self):
        worker = self.add_worker()
        folder = worker.directories[0][0]
        for _ in range(3):
            channel.submit(worker.directory, worker.epoch, "true")
        self.b.poll(self.workers)
        for i in range(65):
            (folder / f"junk-{i}.request").touch()
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            for _ in range(32):
                self.b.poll(self.workers)
            self.assertEqual(len(worker.claimed), 64)
            self.assertEqual(worker.replied, worker.claimed)
            fresh = channel.submit(worker.directory, worker.epoch, "true")
            with patch.object(os, "scandir", side_effect=AssertionError("read a full worker folder")), \
                    patch.object(channel, "claim") as claim:
                self.b.poll(self.workers)
                claim.assert_not_called()
            self.assertIn("report", self.complete(self.add_worker()))
        self.assertFalse((folder / (fresh + ".reply")).exists())
        self.assertEqual(len(worker.claimed), 64)
        self.assertEqual(errors.getvalue().count("64 requests"), 1)
        self.assertIn(worker.run, errors.getvalue())

    def test_worker_already_at_its_limit_is_reported_once_without_a_scan(self):
        worker = self.add_worker()
        worker.claimed.update(f"{i:032x}" for i in range(64))
        with patch.object(os, "scandir") as scan, contextlib.redirect_stderr(io.StringIO()) as errors:
            for _ in range(2):
                self.b.poll(self.workers)
            scan.assert_not_called()
        self.assertEqual(errors.getvalue().count("64 requests"), 1)

    def test_revoke_can_reply_while_poll_prepares_a_queue_timeout(self):
        worker = self.add_worker()
        rid = channel.submit(worker.directory, worker.epoch, "true", wait=1)
        self.b.poll(self.workers, enabled=True, held=True)
        self.now = 2
        prepared, release = threading.Event(), threading.Event()
        message = channel._message
        @contextlib.contextmanager
        def prepare(directory, value):
            with message(directory, value) as temporary:
                if value["result"]["status"] == "timeout":
                    prepared.set()
                    self.assertTrue(release.wait(30))
                yield temporary
        with patch.object(channel, "_message", prepare), ThreadPoolExecutor(max_workers=1) as pool:
            poll = pool.submit(self.b.poll, self.workers, enabled=True)
            try:
                self.assertTrue(prepared.wait(10))
                self.assertTrue(self.b.revoke(worker, wait=False))
                self.assertEqual(self.result(worker, rid), {"status": "cancelled"})
                reply = worker.directories[0][0] / (rid + ".reply")
                reply.unlink()
                worker.close()
                self.assertFalse(poll.done())
            finally:
                release.set()
            poll.result(timeout=10)
        self.assertFalse(reply.exists())
        self.assertEqual(self.b.waiting, [])

    def test_revoke_keeps_the_guest_started_after_its_join(self):
        first = self.add_worker()
        self.complete(first)
        thread = self.b.active.thread
        second = self.add_worker()
        channel.submit(second.directory, second.epoch, "true")
        joined, release = threading.Event(), threading.Event()
        join = thread.join
        def finish_join(*args):
            join(*args)
            if not joined.is_set():
                joined.set()
                self.assertTrue(release.wait(30))
        with patch.object(thread, "join", side_effect=finish_join), ThreadPoolExecutor(max_workers=1) as pool:
            revoke = pool.submit(self.b.revoke, first)
            try:
                self.assertTrue(joined.wait(10))
                self.b.poll(self.workers, enabled=True)
                self.assertIs(self.b.active.channel, second)
            finally:
                release.set()
            revoke.result(timeout=10)
        self.assertIs(self.b.active.channel, second)

    def test_malformed_requests_are_refused_once_without_blocking_workers(self):
        for data in (b"[" * 4000 + b"]" * 4000, b"\xff", b"{}", b'{"id":0,"id":1}'):
            with self.subTest(data=data[:8]):
                worker = self.add_worker()
                rid = "a" * 32
                (worker.directories[0][0] / (rid + ".request")).write_bytes(data)
                other = self.add_worker()
                fresh = channel.submit(other.directory, other.epoch, "true")
                workers = {worker: 1000, other: 1000}
                self.b.poll(workers, enabled=True)
                self.b.active.thread.join(10)
                self.assertFalse(self.b.active.thread.is_alive())
                self.assertIn("report", self.result(other, fresh))
                self.assertEqual(self.result(worker, rid)["status"], "refused")
                with patch.object(channel, "claim", wraps=channel.claim) as claim, \
                        patch.object(channel, "reply", wraps=channel.reply) as reply:
                    self.b.poll(workers, enabled=True)
                    claim.assert_not_called()
                    reply.assert_not_called()

    def test_unreadable_request_is_refused_and_consumed(self):
        worker = self.add_worker()
        rid = channel.submit(worker.directory, worker.epoch, "true")
        with patch.object(channel, "_read", side_effect=OSError("unreadable")) as read:
            for _ in range(2):
                self.b.poll(self.workers, enabled=True)
            read.assert_called_once()
        self.assertEqual(self.result(worker, rid)["status"], "refused")
        self.assertIn("report", self.complete(self.add_worker()))

    def test_management_lock_only_defers_broker(self):
        from hansa.bench.manage import exclusive
        worker = self.add_worker()
        rid = channel.submit(worker.directory, worker.epoch, "true")
        with exclusive(self.b.desk):
            self.b.poll(self.workers, enabled=True)
            self.assertFalse(self.b.closed)
            self.assertIsNone(self.b.active)
        self.b.poll(self.workers, enabled=True)
        self.b.active.thread.join(10)
        self.assertFalse(self.b.active.thread.is_alive())
        self.assertIn("report", self.result(worker, rid))
        with exclusive(self.b.desk):
            self.b.poll({}, enabled=False)
        self.b.poll({}, enabled=False)
        self.assertIsNone(self.vm.port)

    def test_off_during_hand_in_cancels_and_stops(self):
        from tests.bench.test_7 import BenchManagementTest, desk_at
        from hansa.bench.vm import INSTANCE
        self.desk = desk_at(self.root)
        (self.desk.state_dir / "bench/lima" / INSTANCE).mkdir(parents=True)
        self.b.desk = self.desk
        settings = self.desk.settings()
        settings["bench"]["enabled"] = True
        self.assertEqual(self.desk.save_settings(settings), [])
        def connect(source, target, deadline):
            self.entered.set()
            while source.read(archive.HEADER_BYTES):
                pass
        worker = self.add_worker()
        rid = channel.submit(worker.directory, worker.epoch, "true")
        with patch.object(self.vm, "connect", side_effect=connect):
            self.b.poll(self.workers, enabled=True)
            self.assertTrue(self.entered.wait(10))
            self.assertIn("bench: off", BenchManagementTest.command(self, "off"))
            self.assertFalse(self.desk.settings()["bench"]["enabled"])
            self.b.poll(self.workers, enabled=False)
        self.assertIsNone(self.b.active)
        self.assertEqual(self.result(worker, rid)["status"], "cancelled")
        self.vm.stop.assert_called()
        self.assertIsNone(self.vm.port)

    def test_deadline_during_delivery_keeps_report_and_bench_ready(self):
        deliver = archive.deliver
        def delivered(*args):
            result = deliver(*args)
            self.now = 301
            return result
        worker = self.add_worker()
        with patch.object(archive, "deliver", side_effect=delivered):
            result = self.complete(worker)
        self.assertEqual(result["status"], "failed")
        report = json.loads((worker.directories[0][0] / result["report"]).read_text())
        self.assertEqual(report["stdout"], self.output.decode())
        self.assertTrue(self.b.ready and self.vm.clean)
        self.assertFalse(self.b.closed)
        self.assertIsNotNone(self.vm.port)

    def test_results_arrive_automatically(self):
        worker = self.add_worker()
        result = self.complete(worker)
        report = json.loads((worker.directories[0][0] / result["report"]).read_text())
        self.assertEqual((result["status"], report["result"]["exit"], report["stdout"]),
                         ("failed", 7, self.output.decode()))
        name = report["artifacts"]["evidence.txt"]
        self.assertRegex(name, r"\Abench-[0-9a-f]{32}\.txt\Z")
        self.assertEqual((worker.directories[0][0] / name).read_text(), "evidence")
        self.assertEqual(self.b.used[worker.run], 8)
        self.bad = True
        self.assertEqual(self.complete(worker)["status"], "infrastructure")
        self.assertFalse(self.b.closed)
        self.assertIsNone(self.vm.port)

    def cancel_active(self):
        worker = self.add_worker()
        rid = channel.submit(worker.directory, worker.epoch, "true")
        self.release.clear()
        stopped = threading.Event()
        stop = self.vm.stop.side_effect
        def stop_vm(deadline):
            stop(deadline)
            if self.entered.is_set():
                stopped.set()
        def connect(source, target, deadline):
            # A real SSH child owns its stdin descriptor. The broker can close
            # its file object before this thread gets another turn to read.
            with os.fdopen(os.dup(source.fileno()), "rb", buffering=0) as incoming:
                request = _header(incoming)
                self.assertEqual(incoming.read(request["length"]), b"source")
                self.entered.set()
                # Force that ordering: stop runs after the broker unwinds its
                # pipe stack. Only EOF on our descriptor proves cancellation.
                self.assertTrue(stopped.wait(60))
                self.assertTrue(source.closed)
                self.assertEqual(incoming.read(1), b"")
            self.release.set()
        with patch.object(self.vm, "connect", side_effect=connect), \
                patch.object(self.vm.stop, "side_effect", stop_vm):
            self.b.poll(self.workers, enabled=True)
            job = self.b.active
            self.addCleanup(job.thread.join, 60)
            self.addCleanup(job.cancel.set)
            self.assertTrue(self.entered.wait(60))
            self.b.revoke(worker)
        self.assertFalse(job.thread.is_alive())
        self.assertTrue(self.release.is_set())
        self.assertEqual(self.result(worker, rid)["status"], "cancelled")
        return worker

    def test_cancelled_run_recovers(self):
        worker = self.cancel_active()
        folder = worker.directories[0][0]
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        self.vm.reset_mock()
        self.vm.connect = Mock(side_effect=self.connect)
        self.assertEqual(self.complete(self.add_worker())["status"], "failed")
        self.assertEqual([c[0] for c in self.vm.mock_calls], ["stop", "reset", "start", "connect"])
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)
        self.assertFalse(self.b.closed)

    def test_cancel_reset_failure_replies_closed(self):
        self.cancel_active()
        self.vm.reset.side_effect = RuntimeError("reset failed")
        self.assertEqual(self.complete(self.add_worker())["status"], "infrastructure")
        for _ in range(2):
            worker = self.add_worker()
            rid = channel.submit(worker.directory, worker.epoch, "true")
            self.b.poll(self.workers, enabled=True)
            result = self.result(worker, rid)
            self.assertEqual(result["status"], "infrastructure")
            self.assertIn("closed", result["error"])
            self.assertIn("reset failed", result["error"])
        self.b = broker.Broker(self.b.desk, self.vm, clock=lambda: self.now)
        self.vm.stop.side_effect = RuntimeError("stop failed")
        worker = self.add_worker()
        rid = channel.submit(worker.directory, worker.epoch, "true")
        self.b.poll(self.workers, enabled=True)
        self.assertIn("stop failed", self.result(worker, rid)["error"])

    def test_stale_epoch_worker_is_not_read(self):
        stale = self.add_worker(epoch="0" * 32)
        rid = channel.submit(stale.directory, stale.epoch, "true")
        self.b.poll(self.workers, enabled=True)
        self.assertIsNone(self.b.active)
        self.assertEqual((self.b.waiting, stale.claimed), ([], set()))
        self.assertFalse((stale.directories[0][0] / (rid + ".reply")).exists())
        self.export.assert_not_called()
        (stale.directories[0][0] / (rid + ".request")).unlink()
        stale.epoch = self.b.epoch  # the same worker, once its run holds this broker's epoch
        fresh = channel.submit(stale.directory, stale.epoch, "true")
        self.b.poll(self.workers, enabled=True)
        self.b.active.thread.join(10)
        self.assertFalse(self.b.active.thread.is_alive())
        self.assertIn("report", self.result(stale, fresh))

    def test_queue_deadline_is_checked_again_when_execution_starts(self):
        worker = self.add_worker()
        rid = channel.submit(worker.directory, worker.epoch, "true")
        def stop(deadline):
            self.vm.port = None
            self.now = 100  # the poll's own stop outlasts the request's 60 s queue wait
        self.vm.stop.side_effect = stop  # ready stays False: this poll stops before it starts the job
        self.b.poll(self.workers, enabled=True)
        job = self.b.active
        self.assertIsNotNone(job)
        job.thread.join(10)
        self.assertFalse(job.thread.is_alive())
        result = self.result(worker, rid)
        self.assertEqual(result["status"], "timeout")
        self.assertIn("queue deadline", result["error"])
        self.export.assert_not_called()
        self.vm.start.assert_not_called()

    def test_return_header_length_must_match_the_bytes_that_follow(self):
        worker = self.add_worker()
        request_id = []
        def connect(source, target, deadline):
            request = _header(source)
            request_id.append(request["id"])
            self.assertEqual(source.read(request["length"]), b"source")
            with archive.collect(self.fd, dict(id=request["id"], status="failed", exit=7), b"") as tar:
                data = tar.read()
            header = json.dumps(dict(version=1, id=request["id"], length=len(data) + 1)).encode()
            target.write(len(header).to_bytes(4, "big") + header + data)
        self.vm.connect = Mock(side_effect=connect)
        def deliver(returned, length, worker, used):
            return {"used": 0, "result": dict(id=request_id[0], status="failed", exit=7, truncated=False,
                                              rejected=False), "stdout": b"", "stderr": b""}
        delivered = Mock(side_effect=deliver)
        with patch.object(archive, "deliver", delivered):
            result = self.complete(worker)
        self.assertEqual(result["status"], "infrastructure")
        self.assertIn("return identity or length", result["error"])
        delivered.assert_not_called()

    def test_guest_timeout_uses_the_deadline_that_remains(self):
        seen = []
        def connect(source, target, deadline):
            request = _header(source)
            seen.append((request["timeout"], deadline))
            self.assertEqual(source.read(request["length"]), b"source")
            with archive.collect(self.fd, dict(id=request["id"], status="failed", exit=7), b"") as tar:
                data = tar.read()
            header = json.dumps(dict(version=1, id=request["id"], length=len(data))).encode()
            target.write(len(header).to_bytes(4, "big") + header + data)
        self.vm.connect = Mock(side_effect=connect)
        worker = self.add_worker(deadline=200)  # shorter than the request's own 300 s timeout
        self.assertEqual(self.complete(worker)["status"], "failed")
        self.assertEqual(seen, [(170, 200)])

    def test_request_expires_during_reset_and_the_next_worker_runs(self):
        self.now = 10
        def reset(deadline):
            finish = self.now + 40
            self.now = min(finish, deadline)
            if self.now < finish:
                raise TimeoutError("reset timed out")
            self.vm.clean = True
        self.vm.reset.side_effect = reset
        result = self.complete(self.add_worker(), timeout=35)
        self.assertEqual(result["status"], "timeout")
        self.assertFalse(self.b.closed)
        self.vm.reset.assert_called_once_with(10 + 120)
        self.vm.start.assert_not_called()

        worker = self.add_worker()
        result = self.complete(worker)
        report = json.loads((worker.directories[0][0] / result["report"]).read_text())
        self.assertEqual(report["result"]["exit"], 7)

    def test_cancel_while_the_reset_fails_keeps_the_bench_closed(self):
        worker = self.add_worker()
        rid = channel.submit(worker.directory, worker.epoch, "true")
        def reset(deadline):
            self.b.active.cancel.set()
            raise RuntimeError("reset failed")
        self.vm.reset.side_effect = reset
        self.b.poll(self.workers, enabled=True)
        job = self.b.active
        job.thread.join(10)
        self.assertFalse(job.thread.is_alive())
        result = self.result(worker, rid)
        self.assertEqual(result["status"], "infrastructure")  # not cancelled: the guest slots are uncertain
        self.assertIn("reset failed", result["error"])
        self.assertTrue(self.b.closed)

    def test_worker_allowance_rejects_without_closing(self):
        worker = self.add_worker()
        self.b.used[worker.run] = archive.RUN_BYTES
        result = self.complete(worker)
        self.assertEqual(result["status"], "failed")
        folder = worker.directories[0][0]
        report = json.loads((folder / result["report"]).read_text())
        self.assertTrue(report["result"]["rejected"])
        self.assertEqual(report["artifacts"], {})
        self.assertEqual(list(folder.glob("bench-*")), [folder / result["report"]])
        self.assertEqual(self.b.used[worker.run], archive.RUN_BYTES)
        self.assertFalse(self.b.closed)
        self.assertEqual(self.complete(self.add_worker())["status"], "failed")


class BenchRecoveryTest(unittest.TestCase):
    setUp = test_8.BenchBrokerTest.setUp
    add_worker = test_8.BenchBrokerTest.add_worker
    result = test_8.BenchBrokerTest.result

    def complete(self, worker):
        rid = channel.submit(worker.directory, worker.epoch, "true")
        self.b.poll(self.workers, enabled=True)
        if self.b.active:
            self.b.active.thread.join(10)
            self.assertFalse(self.b.active.thread.is_alive())
        return self.result(worker, rid)

    def connect(self, source, target, deadline):
        request = _header(source)
        self.assertEqual(source.read(request["length"]), b"source")
        self.now += request["timeout"] + 15  # Script limit, teardown and return.
        with archive.collect(self.fd, dict(id=request["id"], status="timeout", exit=-9), self.output) as tar:
            data = tar.read()
        header = json.dumps(dict(version=1, id=request["id"], length=len(data))).encode()
        target.write(len(header).to_bytes(4, "big") + header + data)

    def test_script_timeout_returns_output_and_file(self):
        worker = self.add_worker()
        result = self.complete(worker)
        self.assertEqual(result["status"], "timeout")
        self.assertIn("report", result)
        folder = worker.directories[0][0]
        report = json.loads((folder / result["report"]).read_text())
        self.assertEqual(report["stdout"], self.output.decode())
        self.assertEqual(set(report["artifacts"]), {"evidence.txt"})
        self.assertEqual((folder / report["artifacts"]["evidence.txt"]).read_text(), "evidence")
        self.assertEqual(self.now, 285)  # 300 s total, less 30 s allowance, plus 15 s return.
        self.assertFalse(self.b.closed)

    def test_short_limit_refuses_without_vm_calls(self):
        self.b.ready, self.vm.clean, self.vm.port = True, True, 2200
        export = self.export.side_effect
        def snapshot(*args):
            self.now += elapsed
            return export(*args)
        self.export.side_effect = snapshot
        for limit, elapsed in ((30, 0), (30.9, 0), (300, 269.1)):
            with self.subTest(limit=limit):
                result = self.complete(self.add_worker(deadline=limit))
                self.assertEqual(result["status"], "timeout")
                self.assertIn("too short", result["error"])
                self.assertFalse(self.b.closed)
                self.assertEqual(self.vm.mock_calls, [])

    def test_transport_failure_resets_before_another_worker(self):
        self.vm.connect = Mock(side_effect=RuntimeError("transport failed"))
        result = self.complete(self.add_worker())
        self.assertEqual(result["status"], "infrastructure")
        self.assertTrue(result["error"])
        self.vm.reset_mock()
        self.vm.connect = Mock(side_effect=self.connect)
        result = self.complete(self.add_worker())
        self.assertIn("report", result)
        self.assertEqual([c[0] for c in self.vm.mock_calls], ["stop", "reset", "start", "connect"])

    def test_off_on_clears_stop_failure_and_runs_barrier(self):
        self.vm.stop.side_effect = RuntimeError("stop failed")
        self.assertIn("stop failed", self.complete(self.add_worker())["error"])
        self.assertTrue(self.b.closed)
        self.b.poll(self.workers, enabled=False)
        self.vm.stop.side_effect = lambda deadline: setattr(self.vm, "port", None)
        self.vm.reset_mock()
        self.vm.connect = Mock(side_effect=self.connect)
        self.assertIn("report", self.complete(self.add_worker()))
        self.assertEqual([c[0] for c in self.vm.mock_calls], ["stop", "reset", "start", "connect"])

    def test_unconfirmed_stop_after_start_timeout_closes_the_bench(self):
        self.b.ready = True
        self.vm.start.side_effect = TimeoutError("start timed out")
        self.vm.stop.side_effect = RuntimeError("stop unconfirmed")
        result = self.complete(self.add_worker())
        self.vm.reset.assert_called_once_with(120)
        self.vm.start.assert_called_once_with(300)
        self.assertTrue(self.b.closed)
        self.assertEqual(result, {"status": "infrastructure", "error": "bench closed: stop unconfirmed"})
        self.assertEqual(self.complete(self.add_worker()), result)
