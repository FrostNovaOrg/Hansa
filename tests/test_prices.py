"""The account price table, independent of a desk's own settings."""
import fcntl
import json
import os
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from hansa import account, prices, up
from hansa.desk import Desk, desks_file, validate, write_json
from tests.desk_case import DeskCase
from tests.kit import setUpModule  # noqa: F401 - unittest runs this for the module

ONE = {"in": 1, "out": 5}
TWO = {"in": 0, "out": 2.5, "cache_read": 0.1, "cache_write": 2, "cache_write_1h": 3}


def edit(model, now, was=None):
    return {"model": model, "was": was, "now": now}


class PricesTest(DeskCase):
    def setUp(self):
        super().setUp()
        self.path = desks_file().with_name("prices.json")
        self.lock = self.path.with_suffix(".lock")

    def put(self, entries, **extra):
        write_json(self.path, {"version": 1, "prices": entries, **extra})

    def refused(self, why):
        good, problem, skipped = prices.read(self.desk)
        self.assertEqual((good, skipped), ({}, []))
        self.assertIn(why, problem)
        result = prices.change(self.desk, [edit("new", ONE)])
        self.assertFalse(result["ok"])
        self.assertIn(why, result["problem"])

    def test_missing_uses_recorded_state_and_creates_private_folders_only_on_write(self):
        state = self.tmp / "server-state"
        write_json(self.desk.state_dir / "serve-start.json", {"env": {"XDG_STATE_HOME": str(state)}})
        path = state / "hansa" / "prices.json"
        self.assertEqual(prices.read(self.desk), ({}, "", []))
        self.assertFalse(state.exists())
        self.assertEqual(prices.change(self.desk, [edit("example/model", TWO)]),
                         {"ok": True, "applied": {"example/model": TWO}})
        self.assertEqual(json.loads(path.read_text()), {"version": 1, "prices": {"example/model": TWO}})
        self.assertEqual(prices.read(self.desk), ({"example/model": TWO}, "", []))
        self.assertFalse(self.path.exists())
        for item in (state, path.parent, path, path.with_suffix(".lock")):
            self.assertEqual(stat.S_IMODE(item.stat().st_mode), 0o700 if item.is_dir() else 0o600)

    def test_unusable_documents_are_explained_and_untouched(self):
        # Leave the nested array unfinished even where the decoder can reach that depth.
        for raw, why in [(b"oops", "JSON"), (b"\xff", "UTF-8"), (b"[" * 3000, "JSON"),
                         (b'{"version":1,"prices":{},"extra":NaN}', "JSON"),
                         (b"[]", "object"), (b'{"prices":{}}', "version"),
                         (b'{"version":true,"prices":{}}', "version"), (b'{"version":2,"prices":{}}', "version"),
                         (b'{"version":1}', "prices must"), (b'{"version":1,"prices":[]}', "prices must")]:
            with self.subTest(raw=raw[:50]):
                self.path.write_bytes(raw)
                self.refused(why)
                self.assertEqual(self.path.read_bytes(), raw)

    def test_links_non_regular_files_and_other_owners_are_left_alone(self):
        target = self.tmp / "target"
        self.path.symlink_to(target)
        self.refused("link")
        self.assertTrue(self.path.is_symlink())
        self.assertFalse(target.exists())
        write_json(target, {"version": 1, "prices": {"a": ONE}})
        original = target.read_bytes()
        self.refused("link")
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(target.read_bytes(), original)
        self.path.unlink()
        os.mkfifo(self.path)
        self.refused("regular")
        self.assertTrue(stat.S_ISFIFO(self.path.lstat().st_mode))
        self.path.unlink()
        target.rename(self.path)
        with patch.object(account, "uid", return_value=os.getuid() + 1):
            self.refused("another account")
        self.assertEqual(self.path.read_bytes(), original)

    def test_unsafe_lock_does_not_change_the_table_or_link_target(self):
        target = self.tmp / "other"
        target.touch()
        target.chmod(0o644)
        self.lock.symlink_to(target)
        result = prices.change(self.desk, [edit("x", ONE)])
        self.assertFalse(result["ok"])
        self.assertIn("prices.lock", result["problem"])
        self.assertFalse(self.path.exists())
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)

    def test_size_limit_is_inclusive_and_cannot_be_crossed_by_a_write(self):
        limit = 1024 * 1024
        raw = b'{"version":1,"prices":{}}'.ljust(limit)
        self.path.write_bytes(raw)
        self.assertEqual(prices.read(self.desk), ({}, "", []))
        self.path.write_bytes(raw + b" ")
        self.refused("1 MiB")
        self.assertEqual(self.path.read_bytes(), raw + b" ")
        self.path.write_bytes(raw)
        result = prices.change(self.desk, [edit("x", ONE), edit("钱" * (limit // 2), ONE)])
        self.assertFalse(result["ok"])
        self.assertIn("1 MiB", result["problem"])
        self.assertEqual(self.path.read_bytes(), raw)

    def test_open_permissions_are_tightened_by_writing(self):
        self.put({"x": ONE})
        self.path.chmod(0o666)
        self.assertEqual(prices.read(self.desk), ({"x": ONE}, "", []))
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o666)
        self.assertTrue(prices.change(self.desk, [edit("x", TWO, ONE)])["ok"])
        self.assertEqual(prices.read(self.desk), ({"x": TWO}, "", []))
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_bad_entries_survive_other_edits_and_can_be_repaired_or_removed(self):
        bad = {"bad": {**ONE, "extra": 0}, "null": None, "bool": {**ONE, "in": True}}
        self.put({"a": ONE, **bad})
        self.assertEqual(prices.read(self.desk), ({"a": ONE}, "", list(bad)))
        self.assertTrue(prices.change(self.desk, [edit("a", TWO, ONE)])["ok"])
        self.assertEqual(json.loads(self.path.read_text())["prices"], {"a": TWO, **bad})
        result = prices.change(self.desk, [edit("bad", ONE), edit("null", None), edit("bool", None)])
        self.assertTrue(result["ok"])
        self.assertEqual(prices.read(self.desk), ({"a": TWO, "bad": ONE}, "", []))

    def test_unknown_top_level_keys_are_kept_and_a_batch_writes_once(self):
        extra = {"future": {"text": ["other", 3]}, "note": "coffee"}
        self.put({"a": ONE}, **extra)
        self.assertEqual(prices.read(self.desk), ({"a": ONE}, "", []))
        with patch.object(prices, "write_text", wraps=prices.write_text) as write:
            result = prices.change(self.desk, [edit("a", None, ONE), edit("b", TWO)])
        self.assertEqual(result, {"ok": True, "applied": {"a": None, "b": TWO}})
        write.assert_called_once()
        self.assertEqual(write.call_args.kwargs, {"mode": 0o600, "follow_symlinks": False})
        self.assertEqual(json.loads(self.path.read_text()), {"version": 1, "prices": {"b": TWO}, **extra})

    def test_unedited_numbers_keep_their_precision_and_json_syntax(self):
        self.path.write_text(' \n {"version":1, "future": [1.1234567890123456789, "},:"],'
                             ' "prices": {"bad":{"in":1e309,"out":2}, "old":{"in":1,"out":5}}} \n')
        self.assertEqual(prices.read(self.desk), ({"old": ONE}, "", ["bad"]))
        name = 'new",:模型'
        result = prices.change(self.desk, [edit("old", None, ONE), edit(name, TWO)])
        self.assertTrue(result["ok"])
        saved = json.loads(self.path.read_text(), parse_float=str)
        self.assertEqual(saved["future"], ["1.1234567890123456789", "},:"])
        self.assertEqual(saved["prices"]["bad"]["in"], "1e309")
        self.assertEqual(prices.read(self.desk), ({name: TWO}, "", ["bad"]))

    def test_failed_replacement_keeps_the_previous_prices(self):
        self.put({"a": ONE})
        before = self.path.read_bytes()
        with patch("hansa.desk.os.replace", side_effect=OSError("disk full")):
            result = prices.change(self.desk, [edit("a", None, ONE), edit("b", TWO)])
        self.assertFalse(result["ok"])
        self.assertIn("disk full", result["problem"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_settings_keep_all_price_problems_and_their_details(self):
        bad = {"a": {}, "b": {"in": False, "out": -2, "other": 1}}
        missing, first, second, unknown = validate({**self.desk.settings(), "prices": bad})
        self.assertEqual(missing.detail, {"code": "price_required", "values": {"model": "a"}})
        self.assertIn("needs at least in and out", missing)
        for issue, key in ((first, "in"), (second, "out")):
            self.assertEqual(issue.detail, {"code": "price_number", "values": {"model": "b", "field": key, "min": 0}})
            self.assertIn(f"price b: {key} must be a finite number", issue)
        self.assertIn("unknown field other", unknown)
        self.assertIs(type(unknown), str)

    def test_validation_matches_settings_and_refuses_the_whole_batch(self):
        self.put({"a": ONE})
        before = self.path.read_bytes()
        for entry in [{}, [], {**ONE, "other": 1}, *({**ONE, "cache_read": v}
                      for v in (True, "3", -1, float("inf"), float("nan"), 10 ** 400))]:
            with self.subTest(entry=entry):
                [issue] = validate({**self.desk.settings(), "prices": {"x": entry}})
                result = prices.change(self.desk, [edit("a", None, ONE), edit("x", entry)])
                self.assertFalse(result["ok"])
                self.assertIn(str(issue), result["problem"])
                self.assertEqual(self.path.read_bytes(), before)

    def test_malformed_or_duplicate_edits_never_remove_a_price(self):
        self.put({"a": ONE})
        for batch in (None, [None], [edit([], ONE)], [{"model": "a", "was": ONE}],
                      [edit("a", None, {**ONE, "in": True})], [edit("a", TWO, ONE), edit("a", None, ONE)]):
            with self.subTest(batch=batch):
                self.assertFalse(prices.change(self.desk, batch)["ok"])
                self.assertEqual(prices.read(self.desk), ({"a": ONE}, "", []))

    def test_all_conflicts_include_current_prices_and_missing_models(self):
        self.put({"a": ONE, "b": TWO})
        before = self.path.read_bytes()
        result = prices.change(self.desk, [edit("a", TWO, ONE), edit("b", None, ONE), edit("gone", ONE, TWO)])
        self.assertFalse(result["ok"])
        self.assertEqual(result["conflicts"], {"b": TWO, "gone": None})
        self.assertEqual(self.path.read_bytes(), before)

    def concurrent_changes(self, first, second):
        # Both writers open the same lock before either proceeds. Probe it from a separate
        # descriptor during each read and write so even serial scheduling proves exclusion.
        ready = threading.Barrier(2, timeout=15)
        open_lock = up._private_lock

        def together(path):
            held = open_lock(path)
            ready.wait()
            return held

        def while_locked(fn):
            def check(*args, **kwargs):
                with self.lock.open("a") as probe, self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fn(*args, **kwargs)
            return check

        other = Desk(self.tmp / "other")
        other.root.mkdir()
        with patch.object(up, "_private_lock", side_effect=together) as locks, \
                patch.object(prices, "_load", while_locked(prices._load)), \
                patch.object(prices, "write_text", while_locked(prices.write_text)), \
                ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(prices.change, desk, [item]) for desk, item in ((self.desk, first), (other, second))]
            results = [job.result(timeout=20) for job in jobs]
            self.assertEqual(locks.call_count, 2)
        return results

    def test_concurrent_edits_to_different_models_both_survive(self):
        results = self.concurrent_changes(edit("a", ONE), edit("b", TWO))
        self.assertTrue(all(r["ok"] for r in results), results)
        self.assertEqual(prices.read(self.desk), ({"a": ONE, "b": TWO}, "", []))

    def test_concurrent_edits_to_one_model_report_the_winner(self):
        results = self.concurrent_changes(edit("a", ONE), edit("a", TWO))
        self.assertCountEqual([r["ok"] for r in results], [True, False])
        winner = 0 if results[0]["ok"] else 1
        expected = {"a": (ONE, TWO)[winner]}
        self.assertEqual(results[1 - winner]["conflicts"], expected)
        self.assertEqual(prices.read(self.desk), (expected, "", []))

    def test_write_list_cannot_open_prices_or_lock_in_either_state_folder(self):
        state = self.tmp / "server"
        write_json(self.desk.state_dir / "serve-start.json", {"env": {"XDG_STATE_HOME": str(state)}})
        for parent in (self.path.parent, state / "hansa"):
            for name in ("prices.json", "prices.lock"):
                with self.subTest(parent=parent, name=name):
                    settings = self.desk.settings()
                    settings["lanes"]["a"]["write"] = [str(parent / name)]
                    [issue] = self.desk.save_settings(settings)
                    self.assertIn("account's prices", issue)
