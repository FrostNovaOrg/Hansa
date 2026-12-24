"""The tests of cost, prices and the work calendar (hansa cost, usage rests, the page's cost tab), moved out of tests/test_hansa.py's DeskTest."""
import contextlib
import csv
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import types
import unittest
import unittest.mock
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.git_env as git_env  # noqa: E402 - as hansa is imported: every git in a test reads it
git_env.apply()

from hansa import account, cost, goals, notify, plugin, prices, views  # noqa: E402
from hansa.cli import init_desk, main  # noqa: E402
from hansa.desk import Desk, public_settings, validate, write_json  # noqa: E402
from hansa.run import Dispatcher, provider_problem  # noqa: E402
from hansa.web import start_web  # noqa: E402
from tests.kit import setUpModule, NEED_UNIX_SOCKETS, skip_in_sandbox, skip_unless_ports, unix_sockets_refused  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase, probe_minutes  # noqa: E402


class CostTest(DeskCase):
    # -- the page's route to one kept picture (web.py, /api/picture; pictures.kept_bytes) --------------------------
    def test_page_token_and_release_key_are_replaced_in_output_and_events(self):
        from hansa import release
        token, code_key = self.desk.web_token(), release._code_key(self.desk).decode()
        self.commit_in_repo("fixture.txt", f"page {token}\nrelease {code_key}\n")
        code, out, err = self.hansa_git("a", "show", "HEAD:fixture.txt")
        self.assertEqual((code, err), (0, ""))
        self.desk.event("fixture", detail=f"page {token}, release {code_key}")
        [event] = self.events("fixture")
        for shown in (out, event["detail"]):
            self.assertNotIn(token, shown)
            self.assertNotIn(code_key, shown)
            self.assertIn("page [key of ", shown)
            self.assertIn("release [key of ", shown)
        exit_code, out, err = self.hansa_git("a", "blame", f"--contents={token}-{code_key}", "README.md")
        self.assertEqual((exit_code, out), (1, ""))
        self.assertNotIn(token, err)
        self.assertNotIn(code_key, err)
        self.assertIn("--contents=[key of the page]-[key of release codes] is refused", err)

    def test_coordinator_cost_keeps_a_provider_the_principal_removed(self):
        proj = self.desk.state_dir / "claude-old" / "projects" / cost.slug(self.desk.root)
        proj.mkdir(parents=True)
        (proj / "s.jsonl").write_text(json.dumps({"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
            "message": {"id": "m9", "model": "claude-x", "usage": {"input_tokens": 7, "output_tokens": 1}}}) + "\n")
        self.assertIn(("old", 7), [(r["provider"], r["in"]) for r in cost.transcript_rows(self.desk, 0)])

    # -- a Claude Code session's identity stays out of what hansa starts (hansa/__init__.py) -------------------
    def test_a_usage_limit_costs_no_try_and_the_task_starts_again_after_the_rest(self):
        from hansa import run
        seen = self.tmp / "limit-starts.jsonl"
        count = self.net_lane("limit", 1, FAKE_NET_SEE=str(seen))
        s = self.desk.settings()
        s["lanes"]["a"]["env"]["FAKE_LIMIT_TEXT"] = "You've hit your session limit · resets 3pm (Europe/Berlin)"
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        d = Dispatcher(self.desk)
        end = time.time() + 20
        while time.time() < end and not self.desk.meta(tid).get("attempts"):
            d.tick()
            time.sleep(0.1)
        m = self.desk.meta(tid)
        self.assertEqual(m["state"], "queued", m)
        self.assertEqual([(a["kind"], a["counted"]) for a in m["attempts"]], [("limit", False)])
        self.assertEqual(run.tries_used(m["attempts"]), 0)
        self.assertIn("queued again without using a try", m["error"])
        st = self.desk.provider_state()["claude"]
        self.assertEqual(st["rest_how"], "reset")
        reset = run.reset_time(s["lanes"]["a"]["env"]["FAKE_LIMIT_TEXT"])
        self.assertAlmostEqual(st["cool_until"], max(reset, time.time()) + 60, delta=30)
        when = time.strftime("%m-%d %H:%M", time.localtime(st["cool_until"]))
        shown = views.show_text(self.desk, tid)
        self.assertIn(f"waits for the rest of claude after its usage limit, until {when} (the reset time its error "
                      "gave, and a minute)", shown)
        self.assertIn("That return used no try.", shown)
        self.assertIn("earlier run on claude: out of quota (HTTP 429) (its usage limit; no try used)", shown)
        out = views.status_text(views.status(self.desk))  # until when, and why
        self.assertIn(f"resting until {when} (out of quota (HTTP 429)): the reset time its error gave, and a minute", out)
        d.tick()
        self.assertEqual(self.desk.meta(tid)["state"], "queued")  # not while its only provider rests
        self.assertEqual(count.read_text(), "1")
        self.desk.set_provider_state("claude", cool_until=time.time() - 1)  # the rest ran out
        m = self.settle(d, tid)
        self.assertEqual((m["state"], m["error"]), ("done", ""), m)
        self.assertEqual(count.read_text(), "2")
        first, second = map(json.loads, seen.read_text().splitlines())
        kept = self.git_out("rev-parse", f"task/{tid}-try1")
        self.assertEqual((first["head"], second["head"]), (m["base"], kept))
        self.assertNotEqual(kept, m["base"])
        self.assertEqual(second["partial"], f"half done for {tid}\n")
        self.assertEqual(m["files"], ["hello.txt", "partial.txt"])
        self.assertIn("You carry on an interrupted run of this same task, from that run's commits "
                      f"({kept[:12]}).", second["system"])
        shown = views.show_text(self.desk, tid)
        self.assertIn(f"  started from: base {m['base'][:12]}", shown)
        self.assertIn(f"run started from: earlier run's commit {kept[:12]}", shown)
        self.assertNotIn("waits for the rest", views.show_text(self.desk, tid))

    def test_shared_usage_rest_holds_another_desk_and_explains_show_and_status(self):
        from hansa import rests, run
        other = self.shared_rest_desks()
        tid = other.new_task("Wait for the shared login")
        reset = int(time.time()) + 3600
        until = run.rest_provider(self.desk, self.desk.settings(), "claude", "quota", "out of quota",
                                  f"usage limit reached|{reset}")
        self.assertEqual(until, reset + 60)
        self.assertEqual(other.provider_state()["claude"]["cool_until"], until)
        self.assertIn("another desk", provider_problem(other, other.settings(), "claude"))
        self.assertIn("another desk", views.show_text(other, tid))
        self.assertIn("another desk", views.status_text(views.status(other)))
        with unittest.mock.patch("hansa.run.start") as start:
            Dispatcher(other).tick()
            start.assert_not_called()
        self.assertEqual(other.meta(tid)["state"], "queued")
        self.assertFalse((other.state_dir / "providers.json").exists())  # shared rests stay in the account file
        other.set_provider_state("claude", check={"ok": True})
        self.assertNotIn("cool_until", json.loads((other.state_dir / "providers.json").read_text())["claude"])
        self.assertEqual(other.provider_state()["claude"]["cool_until"], until)
        # A different folder is a different subscription, even with the same provider name.
        s = other.settings()
        s["providers"]["claude"]["config_dir"] = str(self.tmp / "another-login")
        self.assertEqual(other.save_settings(s), [])
        self.assertEqual(provider_problem(other, s, "claude"), "")
        s["providers"]["claude"]["config_dir"] = str(self.tmp / "shared-login")
        self.assertEqual(other.save_settings(s), [])
        with unittest.mock.patch.object(rests.time, "time", return_value=until + 1):
            self.assertEqual(provider_problem(other, s, "claude"), "")

    def test_shared_usage_ping_on_source_clears_both_desks(self):
        from hansa import run
        other = self.shared_rest_desks()
        run.rest_provider(self.desk, self.desk.settings(), "claude", "quota", "usage limit")
        self.assertIn("another desk", provider_problem(other, other.settings(), "claude"))
        self.assertIn("claude: ok", self.hansa("ping", "claude"))
        for desk in (self.desk, Desk(other.root)):
            self.assertEqual(provider_problem(desk, desk.settings(), "claude"), "")

    def test_shared_usage_ping_on_peer_clears_source_local_rest(self):
        from hansa import run
        for compatible in (False, True):
            with self.subTest(compatible=compatible):
                other = self.shared_rest_desks(compatible)
                run.rest_provider(self.desk, self.desk.settings(), "claude", "quota", "usage limit")
                run.rest_provider(other, other.settings(), "claude", "quota", "usage limit")
                self.assertIn("claude: ok", self.hansa("ping", "claude"))
                for desk in (self.desk, Desk(other.root)):
                    self.assertEqual(provider_problem(desk, desk.settings(), "claude"), "")

    def test_shared_usage_other_model_ping_stays_ready_until_new_limit(self):
        from hansa import rests, run
        other = self.shared_rest_desks()
        s = self.desk.settings()
        s["providers"]["claude"]["model"] = "sonnet"
        self.assertEqual(self.desk.save_settings(s), [])
        reset = f"usage limit reached|{int(time.time()) + 3600}"
        until = run.rest_provider(other, other.settings(), "claude", "quota", "usage limit", reset)
        before = rests.rests_file().read_bytes()
        self.assertIn("claude: ok", self.hansa("ping", "claude"))
        self.assertEqual(rests.rests_file().read_bytes(), before)
        for _ in range(2):
            fresh = Desk(self.desk.root)
            self.assertEqual(provider_problem(fresh, fresh.settings(), "claude"), "")
            self.assertEqual(other.provider_state()["claude"]["cool_until"], until)
        # Even an identical reset deadline is a new limit, not the one this check answered.
        self.assertEqual(run.rest_provider(other, other.settings(), "claude", "quota", "usage limit", reset), until)
        for desk in (self.desk, other):
            self.assertIn("resting", provider_problem(desk, desk.settings(), "claude"))

    def test_shared_usage_page_check_clears_source_local_rest(self):
        why = unix_sockets_refused()
        if why:
            skip_in_sandbox(self, why, *NEED_UNIX_SOCKETS)
        from hansa import run
        other = self.shared_rest_desks()
        run.rest_provider(other, other.settings(), "claude", "quota", "usage limit")
        self.assertTrue(self.page_post("/api/check", {"provider": "claude"})["ok"])
        for desk in (self.desk, other):
            self.assertEqual(provider_problem(desk, desk.settings(), "claude"), "")

    def test_shared_usage_failed_check_preserves_both_rests(self):
        from hansa import rests, run
        other = self.shared_rest_desks()
        run.rest_provider(other, other.settings(), "claude", "quota", "usage limit")
        before = rests.rests_file().read_bytes()
        states = [d.provider_state()["claude"] for d in (self.desk, other)]
        with unittest.mock.patch.object(run.subprocess, "run", side_effect=subprocess.TimeoutExpired("claude", 90)):
            self.assertFalse(run.check_provider(self.desk, "claude")["ok"])
        self.assertEqual(rests.rests_file().read_bytes(), before)
        for desk, state in zip((self.desk, other), states):
            after = desk.provider_state()["claude"]
            after.pop("check", None)
            self.assertEqual(after, state)

    def test_shared_usage_two_providers_on_one_desk(self):
        from hansa import run
        self.shared_rest_desks()
        s = self.desk.settings()
        s["providers"]["peer"] = dict(s["providers"]["claude"])
        self.assertEqual(self.desk.save_settings(s), [])
        for model in ("opus", "sonnet"):
            with self.subTest(model=model):
                s["providers"]["peer"]["model"] = model
                self.assertEqual(self.desk.save_settings(s), [])
                run.rest_provider(self.desk, s, "claude", "quota", "usage limit")
                self.assertIn("resting", provider_problem(self.desk, s, "peer"))
                self.assertTrue(run.check_provider(self.desk, "peer")["ok"])
                self.assertEqual(provider_problem(self.desk, s, "peer"), "")
                self.assertEqual(bool(provider_problem(self.desk, s, "claude")), model != "opus")

    def test_shared_usage_legacy_record_without_model_clears_both_desks(self):
        from hansa import rests, run
        other = self.shared_rest_desks()
        s = self.desk.settings()
        s["providers"]["claude"]["model"] = "sonnet"
        self.assertEqual(self.desk.save_settings(s), [])
        until = time.time() + 3600
        other.set_provider_state("claude", cool_until=until, reason="usage limit", rest_how="fixed")
        key = rests.login(other, "claude", other.settings()["providers"]["claude"])
        rests.rests_file().parent.mkdir(parents=True, exist_ok=True)
        write_json(rests.rests_file(), {key: {"source": rests.fingerprint(str(other.root)), "cool_until": until}})
        self.assertTrue(run.check_provider(self.desk, "claude")["ok"])
        for desk in (self.desk, Desk(other.root)):
            self.assertEqual(provider_problem(desk, desk.settings(), "claude"), "")

    def test_shared_usage_new_limit_after_clear_rests_every_desk_again(self):
        from hansa import run
        other = self.shared_rest_desks()
        reset = f"usage limit reached|{int(time.time()) + 3600}"
        until = run.rest_provider(other, other.settings(), "claude", "quota", "usage limit", reset)
        self.assertTrue(run.check_provider(self.desk, "claude")["ok"])
        self.assertEqual(provider_problem(other, other.settings(), "claude"), "")
        self.assertEqual(run.rest_provider(other, other.settings(), "claude", "quota", "usage limit", reset), until)
        for desk in (self.desk, other):
            self.assertEqual(desk.provider_state()["claude"]["cool_until"], until)
            self.assertIn("resting", provider_problem(desk, desk.settings(), "claude"))

    def test_shared_usage_clear_preserves_credit_key_and_login_rests(self):
        from hansa import run
        other = self.shared_rest_desks()
        for kind in ("key", "login"):
            with self.subTest(kind=kind):
                run.rest_provider(other, other.settings(), "claude", "quota", "usage limit")
                until = run.rest_provider(other, other.settings(), "claude", kind, "fix credentials")
                self.assertTrue(run.check_provider(self.desk, "claude")["ok"])
                self.assertEqual(other.provider_state()["claude"]["cool_until"], until)
                self.assertTrue(run.check_provider(other, "claude")["ok"])
                self.assertEqual(provider_problem(other, other.settings(), "claude"), "")
        run.rest_provider(other, other.settings(), "claude", "credit", "credit too low")
        self.assertTrue(run.check_provider(self.desk, "claude")["ok"])
        for desk in (self.desk, other):
            self.assertIn("topped up", provider_problem(desk, desk.settings(), "claude"))

    def test_shared_rests_exclude_login_errors_and_top_up_preserves_usage_limits(self):
        from hansa import run
        from hansa.web import _top_up_provider
        other = self.shared_rest_desks()
        run.rest_provider(self.desk, self.desk.settings(), "claude", "login", "not logged in")
        self.assertEqual(provider_problem(other, other.settings(), "claude"), "")
        run.rest_provider(self.desk, self.desk.settings(), "claude", "quota", "usage limit")
        self.assertEqual(_top_up_provider(other, "claude"), {"ok": True})
        self.assertIn("another desk", provider_problem(other, other.settings(), "claude"))

    def test_429_and_usage_limits_keep_their_timed_rests(self):
        from hansa import run
        for text in ("API Error: 429", "usage limit reached", "rate_limit_error", "You've hit your session limit",
                     "quota exceeded", "too many requests", "额度不足", "额度已用"):
            with self.subTest(text=text):
                self.assertEqual(run.unusable_reason({"is_error": True, "result": text}, "")[0], "quota")
                t = time.time()
                until = run.rest_provider(self.desk, self.desk.settings(), "claude", "quota", text, text)
                self.assertAlmostEqual(until, t + 30 * 60, delta=5)
                self.assertEqual(self.desk.provider_state()["claude"]["rest_how"], "fixed")
                until = run.rest_provider(self.desk, self.desk.settings(), "claude", "quota", text,
                                          text + "; resets in 10 minutes")
                self.assertAlmostEqual(until, t + 11 * 60, delta=5)
                self.assertEqual(self.desk.provider_state()["claude"]["rest_how"], "reset")

    def test_an_old_usage_limit_does_not_rest_a_replacement_key(self):
        tid = self.provider_result_run(env={"FAKE_QUOTA_ON_COMPAT": "1"})
        self.desk.write_key("kimi", "sk-kimi-replacement")
        m = self.assert_stale_provider_result(tid, "kimi", "out of quota", attempt_kind="limit", tries=0)
        self.assertIsNone(m["attempts"][0]["rest_until"])

    def test_entries_on_one_connection_keep_their_own_model_usage_and_outage_rests(self):
        from hansa import rests, run
        s = self.one_connection()
        # the provider does not know this entry's model: only this entry rests
        run.rest_provider(self.desk, s, "kimi-two", "model", "", model="k3")
        said = self.resting("kimi", "kimi-two", "kimi-old")
        self.assertIn("k3", said["kimi-two"])
        self.assertEqual((said["kimi"], said["kimi-old"]), ("", ""))
        self.desk.set_provider_state("kimi-two", model_since=0, model_unknown="", reason="", rest_how="")
        # a usage limit: shared on the login, as before
        run.rest_provider(self.desk, s, "kimi", "quota", "usage limit reached")
        for n in ("kimi-two", "kimi-old"):
            self.assertIn("resting", self.resting(n)[n])
        self.assertEqual(self.resting("apart")["apart"], "")
        rests.record(self.desk, "kimi", checked=True)  # its end, for the rows below
        self.desk.set_provider_state("kimi", cool_until=0, reason="", rest_how="")
        # an unreachable endpoint: this entry alone, as before
        self.desk.set_provider_state("kimi-old", unreachable_since=time.time(), unreachable_reason="ECONNRESET")
        self.assertIn("unreachable", self.resting("kimi-old")["kimi-old"])
        self.assertNotIn("unreachable", self.resting("kimi")["kimi"])
        # a task waiting for a resting entry starts on the lane's next ready provider, using no try
        self.desk.set_provider_state("kimi-old", unreachable_since=0, unreachable_reason="")
        run.rest_provider(self.desk, s, "kimi", "credit", run.CREDIT_LOW)
        ready = [n for n in s["lanes"]["a"]["providers"] if not provider_problem(self.desk, s, n)]
        self.assertEqual(ready, ["apart"])

    # -- the status line's summary, which hansa serve writes at each round (plugin.summary) --------------------------
    def test_the_status_lines_summary_holds_no_code_key_token_address_or_title(self):
        self.summary_desk()
        plugin.write_summary(self.desk)
        path = self.desk.root / "statusline.json"
        self.assertEqual(plugin.summary_path(self.desk), path)
        text = path.read_text()
        for secret in ("493817", "sk-provider-key-123456", "fixture-push-key-7788", "api.day.app",
                       self.desk.web_token(), "?t=", "#t=", "Title", "Ask text"):
            self.assertNotIn(secret, text)
        self.assertEqual(json.loads(text)["page"], "http://127.0.0.1:8790/")

    # -- a Linux server: the desk belongs to an account, the coordinator is root ---------------------
    def test_cost_says_the_coordinators_usage_is_not_counted_when_it_runs_as_another_user(self):
        echo = self.tmp / "echo-claude"
        echo.write_text("#!/bin/sh\necho \"$@\"\n")
        echo.chmod(0o755)
        start = [str(Path(__file__).resolve().parent.parent / "bin" / "hansa"), "--desk", str(self.desk.root), "coordinator"]
        r = subprocess.run(start, capture_output=True, text=True, env={**os.environ, "HANSA_CLAUDE": str(echo)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(cost.report(self.desk)["coordinator_uncounted"], "")  # the same user: counted
        # now root starts it on the account's Linux desk: the account's hansa (through runuser) does the desk's part
        self.stand_in_runuser()
        me = os.getuid()
        with unittest.mock.patch.object(account, "LINUX", True), unittest.mock.patch.object(account, "uid", lambda: 0), \
                unittest.mock.patch.object(account, "owner", lambda path: me):
            self.coordinator_as_root({})
        rep = cost.report(self.desk)
        self.assertIn("not counted", rep["coordinator_uncounted"])
        self.assertIn("runs as root", rep["coordinator_uncounted"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["--desk", str(self.desk.root), "cost"])
        self.assertIn("coordinator's own usage and its helpers' are not counted", out.getvalue())

    def test_ping_says_it_ended_the_usage_limit_rest(self):
        self.ping_ends_rest("quota", "out of quota (HTTP 429)", "usage limit")

    def test_ping_reports_an_imported_usage_rest(self):
        from hansa import run
        other = self.shared_rest_desks()
        run.rest_provider(other, other.settings(), "claude", "quota", "usage limit")
        self.assertTrue(self.desk.provider_state()["claude"]["shared_rest"])
        out = self.hansa("ping", "claude")
        for part in ("claude: ok", "ended", "rest", "usage limit"):
            self.assertIn(part, out)
        self.assertEqual(self.desk.provider_state()["claude"]["check"]["rest_ended"], "quota")
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "claude"), "")

    # -- hansa hide: the coordinator adds to what workers may not read; only the principal removes ----------------
    def test_a_report_that_holds_the_token_is_quoted_with_another(self):
        from hansa import cli
        taken, fresh = "aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb"
        report = f"It printed BEGIN REPORT {taken} once."
        drawn = iter([taken, fresh])
        with unittest.mock.patch.object(cli, "secrets", types.SimpleNamespace(token_hex=lambda n: next(drawn))):
            _, text = self.verification_text(report)
        self.assertIn(f"\nBEGIN REPORT {fresh}\n{report}\nEND REPORT {fresh}\n", text)
        self.assertNotIn(f"END REPORT {taken}", text)
        self.assertEqual(text.count(taken), 1)  # only within the report
        self.assertEqual(cli.quoted_report("x", "w").count("BEGIN REPORT "), 2)  # the real module again

    @probe_minutes(0)
    def test_cost_counts_a_resumed_run_whose_answer_covers_the_whole_conversation_once(self):
        # RESUME_FACTS 2: a resumed call's modelUsage covers the run before it too; its own part is counted once
        m = self.resumed_tries(FAKE_RESUME_WHOLE="1")
        self.assertTrue(m["resumed"])
        self.assertEqual((m["usage"]["mimo-x"]["in"], m["usage"]["mimo-x"]["out"]), (300 + 10, 60 + 5))
        self.assertEqual(self.counted(m), (310, 310))

    def test_prices_require_finite_numbers_in_every_field(self):
        from hansa.desk import PRICE_FIELDS
        saved = self.desk.settings_path.read_bytes()
        for field in PRICE_FIELDS:
            for value in (float("nan"), float("inf"), -float("inf"), 10 ** 400, -1, True, "1"):
                with self.subTest(field=field, value=str(value)):
                    s = self.desk.settings()
                    s["prices"]["example/model"] = {"in": 0, "out": 0.25, field: value}
                    self.assertTrue(any("finite" in p and field in p for p in validate(s)))
                    self.assertTrue(self.desk.save_settings(s))
                    self.assertEqual(self.desk.settings_path.read_bytes(), saved)

    def test_page_refuses_nonfinite_prices_and_keeps_zero_and_decimals(self):
        saved, data = self.desk.settings(), self.desk.settings_path.read_bytes()
        headers = {"Authorization": "Bearer " + self.desk.web_token(), "X-Hansa": "1"}
        for token in ("NaN", "Infinity", "-Infinity", "1e309"):
            body = json.dumps({"settings": saved}).replace('"in": 1', '"in": ' + token, 1).encode()
            code, reply, _ = self.web_request("/api/settings", method="POST", headers=headers, data=body)
            self.assertEqual(code, 200)
            self.assertFalse(reply["ok"], token)
            self.assertIn("finite", " ".join(reply["problems"]))
            self.assertEqual(self.desk.settings_path.read_bytes(), data)
        saved["prices"]["example/model"] = {"in": 0, "out": 0.25, "cache_read": 0.125}
        self.assertEqual(self.desk.save_settings(saved), [])
        self.assertEqual(self.desk.settings()["prices"], saved["prices"])
        json.dumps(public_settings(self.desk), allow_nan=False)

    def test_saved_prices_must_be_finite_before_they_are_used(self):
        from hansa.desk import PRICE_FIELDS
        saved = self.desk.settings()
        for field in PRICE_FIELDS:
            for token in ("NaN", "Infinity", "1e309"):
                with self.subTest(field=field, token=token):
                    s = {**saved, "prices": {"example/model": {"in": 0, "out": 0.25, field: "PRICE"}}}
                    self.desk.settings_path.write_text(json.dumps(s).replace('"PRICE"', token))
                    with self.assertRaisesRegex(ValueError, "finite"):
                        self.desk.settings()

    def test_work_history_run_hours_include_retries_without_usage_or_double_counting(self):
        boundary = time.time() - 3600
        tid = self.desk.new_task("Retry the work")
        prior = {"ran_from": boundary - 7200, "ended": boundary - 3600}
        attempt = {"ran_from": boundary - 3600, "ended": boundary + 1, "usage": {}}
        self.desk.update(tid, state="queued", started=attempt["ran_from"], finished=attempt["ended"],
                         attempts=[prior, attempt], earlier_runs=[{"ran_from": boundary - 7200, "ended": boundary}])
        # The current timestamps remain on a queued retry, but the run has moved to its attempt record.
        work = cost.report(self.desk, since=boundary)["work"]
        self.assertAlmostEqual(work["worker_hours"], 3 + 1 / 3600)
        self.assertEqual((work["finished"], work["failed"]), (0, 0))
        self.desk.update(tid, state="done", started=boundary + 2, finished=boundary + 362)
        vid = self.desk.new_task("Verify the work", kind="verify")
        self.desk.update(vid, state="done", started=boundary - 1800, finished=boundary + 1800, verdict="holds")
        running = self.desk.new_task("Still running")
        self.desk.update(running, state="running", started=boundary, finished=None)
        work = cost.report(self.desk, since=boundary)["work"]
        self.assertAlmostEqual(work["worker_hours"], 4.1 + 1 / 3600)
        self.assertAlmostEqual(cost.report(self.desk, None)["work"]["worker_hours"], 5.1 + 1 / 3600)

    def test_work_history_all_keeps_usage_and_export_rows(self):
        tid = self.desk.new_task("Old work")
        self.desk.update(tid, state="done", started=1, finished=3601, provider="claude",
                         usage={"unpriced-engine": {"in": 10, "out": 5}})
        with unittest.mock.patch("hansa.run.git", side_effect=AssertionError("must not read git history")) as git, \
                unittest.mock.patch("hansa.run_checks.git", git), \
                unittest.mock.patch("hansa.run_worktrees.git", git):
            rep = cost.report(self.desk, None)
        self.assertNotIn("transcripts_omitted", rep)  # the coordinator's records are read since the desk began too
        self.assertEqual((rep["work"]["finished"], rep["work"]["worker_hours"]), (1, 1))
        self.assertEqual(rep["total"]["tokens"], 15)
        self.assertEqual(rep["unpriced_models"], ["unpriced-engine"])
        self.assertEqual(rep["rows"][0]["task"], tid)
        self.assertEqual(rep["by"]["task"][tid]["tokens"], 15)

    def test_missing_account_prices(self):
        self.assertFalse(prices.prices_file(self.desk).exists())
        self.assertNotIn("prices.json", self.hansa("explain"))
        tid = self.desk.new_task("Worked")
        self.desk.update(tid, finished=1704100000, provider="claude", usage={"claude-opus-5": {"in": 1000000}})
        # Pin the CLI byte for byte, including field order and the absence of account notices.
        note = ("Dollars use the principal's price table. Without an entry, Claude models use the figure Claude Code "
                "recorded for a worker's run, regardless of the provider's current settings; runs without a recorded "
                "figure and other models have no price. The coordinator's own usage and its helpers need an entry in "
                "the table. Subscriptions are paid by the month: this is what the tokens are worth, not a bill.")
        text = ("last 1 day(s), by day: 1,000,000 tokens, worth $5.00\n"
                "  2024-01-01                  1,000,000  $5.00\n" + note + "\n")
        row = {"day": "2024-01-01", "seat": "worker", "lane": "", "task": tid, "provider": "claude",
               "model": "claude-opus-5", "goal": "", "in": 1000000, "out": 0, "cache_read": 0,
               "cache_write": 0, "usd": 5.0, "priced_by": "price table", "turns": 0, "runs": 1}
        group = {"tokens": 1000000, "usd": 5.0, "unpriced_tokens": 0, "turns": 0, "runs": 1}
        work = dict.fromkeys(("finished", "merged", "merged_first_try", "failed", "verifications", "held",
                              "did_not_hold", "unsure", "verdicts", "releases_asked", "releases_out", "lines_added",
                              "lines_removed", "lines_omitted"), 0)
        work.update(worker_hours=0.0, coordinator_turns=0, coordinator_hours=0.0, usd_per_merged=None)
        bucket = {"start": 1704067200, "end": 1704153600, "label": "2024-01-02",
                  "range": "2024-01-01 00:00 — 2024-01-02 00:00", "finished": 0, "merged": 0}
        expected = {"days": 1, "since": bucket["start"], "window": "last 1 day(s)", "rows": [row],
                    "by": {k: {v: group} for k, v in dict(day=row["day"], seat="worker", lane="(none)", task=tid,
                                                           goal="(no goal)", model=row["model"], provider="claude").items()},
                    "work": work, "work_chart": {"interval": "day", "buckets": [bucket]},
                    "total": {"tokens": 1000000, "usd": 5.0, "turns": 0, "runs": 1}, "unpriced_models": [],
                    "coordinator_uncounted": "", "coordinator_uncounted_kind": "", "coordinator_uncounted_where": "",
                    "coordinator_user": "", "note": note}
        with unittest.mock.patch("hansa.cost.time.time", return_value=bucket["end"]), \
                unittest.mock.patch("hansa.cost.time.localtime", time.gmtime):
            self.assertEqual(self.hansa("cost", "--days", "1"), text)
            for flags in (("--rows",), ()):
                if not flags:
                    del expected["rows"]
                self.assertEqual(self.hansa("cost", "--days", "1", "--json", *flags),
                                 json.dumps(expected, ensure_ascii=False, indent=1) + "\n")

    def account_prices(self, entries):
        write_json(prices.prices_file(self.desk), {"version": 1, "prices": entries})

    def test_price_order(self):
        models = ["same", "local-20260101", "local-20260102", "shared-20260101", "shared-20260102",
                  "claude-x", "unknown"]
        tid = self.desk.new_task("Earlier work")
        self.desk.update(tid, finished=time.time() - 86400,
                         usage={m: {"in": 1000000, "claude_code_usd": 42} for m in models})
        settings = self.desk.settings()
        settings["prices"] = {"same": {"in": 0, "out": 0}, "local": {"in": 1, "out": 3},
                              "local-20260101": {"in": 2, "out": 4}}
        self.assertEqual(self.desk.save_settings(settings), [])
        self.account_prices({"same": {"in": 9, "out": 9}, "local-20260102": {"in": 9, "out": 9},
                             "shared": {"in": 3, "out": 6}, "shared-20260101": {"in": 4, "out": 8}})
        rep = json.loads(self.hansa("cost", "--json", "--rows"))
        self.assertEqual({r["model"]: (r["usd"], r["priced_by"]) for r in rep["rows"]}, {
            "same": (0, "price table"), "local-20260101": (2, "price table"), "local-20260102": (1, "price table"),
            "shared-20260101": (4, "account price table"), "shared-20260102": (3, "account price table"),
            "claude-x": (42, "Claude Code list price"), "unknown": (None, "no price")})
        self.assertEqual(rep["account_priced_models"], models[3:5])
        self.assertIn("account price table: shared-20260101, shared-20260102", self.hansa("cost").splitlines())
        self.account_prices({"shared": {"in": 6, "out": 7}})
        self.assertEqual(cost.report(self.desk)["by"]["model"]["shared-20260101"]["usd"], 6)

    def test_shared_report(self):
        for name in ("First", "Second"):
            self.hansa("goal", "add", name)
        tid = self.desk.new_task("Earlier work", goal="g1")
        self.desk.update(tid, state="done", finished=time.time(), usage={"worker": {"in": 1000000}})
        proj = self.tmp / "conf" / "projects" / cost.slug(self.desk.root)
        proj.mkdir(parents=True)
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.tmp / "conf")
        with (proj / "s.jsonl").open("w") as f:
            for i in range(3):
                print(json.dumps({"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
                                  "type": "assistant", "isSidechain": i == 2, "message": {
                                      "id": str(i), "model": "session", "usage": {"input_tokens": 1000000}}}), file=f)
        self.account_prices({"worker": {"in": 2, "out": 10}, "session": {"in": 3, "out": 20}})
        with unittest.mock.patch.object(prices, "_load", wraps=prices._load) as load:
            rep = cost.report(self.desk)
            load.assert_called_once_with(prices.prices_file(self.desk))
        self.assertEqual(rep["total"]["usd"], 11)
        self.assertEqual(rep["account_priced_models"], ["session", "worker"])
        self.assertEqual({r["priced_by"] for r in rep["rows"]}, {"account price table"})
        with unittest.mock.patch.object(prices, "_load", wraps=prices._load) as load:
            turns = json.loads(self.hansa("cost", "--turns", "--json"))
            load.assert_called_once()
        self.assertEqual(turns["total"]["usd"], 6)
        self.assertEqual(turns["helpers"]["helper"]["usd"], 3)
        self.assertIn("account price table: session", self.hansa("cost", "--turns").splitlines())
        self.assertIn("worth $2.00", self.hansa("status"))
        self.assertEqual(plugin.summary(self.desk)["usd_24h"], 2)
        self.assertEqual(json.loads(self.hansa("goal", "show", "g1", "--json"))["cost"]["usd"], 2)
        with unittest.mock.patch.object(prices, "_load", wraps=prices._load) as load:
            page = goals.page_list(self.desk)
            load.assert_called_once()
        self.assertEqual({g["id"]: g["cost"]["usd"] for g in page}, {"g1": 2, "g2": 0})

    def test_price_warnings(self):
        tid = self.desk.new_task("Worked")
        self.desk.update(tid, finished=time.time(), usage={"claude-opus-5": {"in": 1000000}, "good": {"in": 1000000}})
        path = prices.prices_file(self.desk)
        path.write_text("{")
        rep = json.loads(self.hansa("cost", "--json"))
        self.assertEqual(rep["total"]["usd"], 5)
        self.assertNotIn("account_priced_models", rep)
        self.assertIn("JSON", rep["account_price_problem"])
        self.assertIn(rep["account_price_problem"], self.hansa("cost").splitlines())
        self.account_prices({"bad": {"in": -1, "out": 3}, "missing\n\ud800": {}, "good": {"in": 1, "out": 5}})
        rep = cost.report(self.desk)
        self.assertEqual(rep["total"]["usd"], 6)
        code, body, _ = self.web_request("/api/cost", headers={"Authorization": "Bearer " + self.desk.web_token()})
        self.assertEqual((code, body["total"]), (200, rep["total"]))
        [line] = [line for line in self.hansa("cost").splitlines() if "Skipped" in line]
        for part in ("account", "bad", "finite number", "missing", "in and out"):
            self.assertIn(part, line)
        self.assertIn(line, self.hansa("cost", "--turns").splitlines())
        [line] = [line for line in self.hansa("explain").splitlines() if str(path) in line]
        for part in ("desk 2", "account 1", "Desk prices win"):
            self.assertIn(part, line)

    def test_builtin_prices(self):
        self.account_prices({"claude-opus-5": {"in": 7, "out": 9}, "claude-haiku-4-5": {}})
        new = init_desk(self.tmp / "new")
        self.assertEqual(new._saved_settings()["prices"], {"claude-haiku-4-5": {"in": 1, "out": 5}})
        settings = self.desk.settings()
        del settings["prices"]
        write_json(self.desk.settings_path, settings)
        tid = self.desk.new_task("Worked")
        self.desk.update(tid, finished=time.time(), usage={"claude-opus-5": {"in": 1000000},
                                                           "claude-haiku-4-5": {"in": 1000000}})
        self.assertEqual(cost.report(self.desk)["total"]["usd"], 8)
        write_json(self.desk.settings_path, {**settings, "prices": {}})
        self.assertEqual(cost.report(self.desk)["total"]["usd"], 7)

    def test_cache_price_defaults_and_explicit_one_hour_prices(self):
        for model, entry, write5m, write1h in (
                ("claude-opus-5-5", {"in": 4, "out": 20, "cache_read": 0.2, "cache_write": 5}, 5, 8),
                ("claude-opus-5-5", {"in": 4, "out": 20, "cache_write": 5, "cache_write_1h": 9}, 5, 9),
                ("claude-opus-5-5", {"in": 4, "out": 20, "cache_write_1h": 0}, 5, 0),
                ("claude-opus-5-5", {"in": 4, "out": 20}, 5, 8),
                ("other-model", {"in": 4, "out": 20, "cache_write": 3}, 3, 3),
                ("other-model", {"in": 4, "out": 20}, 5, 8)):
            with self.subTest(model=model, entry=entry):
                for name in (model, model + "-20261001"):
                    pr = cost.price_for(name, {model: entry})
                    self.assertEqual(pr["cache_write"], write5m)
                    self.assertEqual(pr["cache_write_1h"], write1h)
                    self.assertEqual(pr["cache_read"], entry.get("cache_read", 0.4))

    def test_cost_split_cache_writes_use_each_durations_price(self):
        prices = {"claude-opus-5-5": {"in": 4, "out": 20, "cache_read": 0.2, "cache_write": 5}}
        usage = {"in": 1000000, "out": 1000000, "cache_read": 1000000,
                 "cache_write": 3000000, "cache_write_5m": 1000000, "cache_write_1h": 2000000}
        self.assertEqual(cost.parts("claude-opus-5-5", usage, prices),
                         {"in": 4, "out": 20, "cache_read": 0.2, "cache_write": 21})
        self.assertAlmostEqual(cost.value("claude-opus-5-5", usage, prices), 45.2)

    def test_cost_unsplit_cache_writes_keep_using_one_hour_price(self):
        for model, entry, expected in (
                ("claude-opus-5-5", {"in": 4, "out": 20, "cache_write": 5}, 8),
                ("claude-opus-5-5", {"in": 4, "out": 20, "cache_write_1h": 9}, 9),
                ("claude-opus-5-5", {"in": 4, "out": 20}, 8),
                ("other-model", {"in": 4, "out": 20, "cache_write": 3}, 3)):
            with self.subTest(model=model, entry=entry):
                self.assertEqual(cost.value(model, {"cache_write": 1000000}, {model: entry}), expected)

    def test_cost_worker_claude_fallback_preserves_recorded_value_and_table_priority(self):
        tid = self.desk.new_task("Price the worker")
        self.desk.update(tid, finished=time.time(), provider="claude", usage={
            "claude-opus-5": {"in": 5000, "claude_code_usd": .37},
            "claude-new": {"in": 5000, "claude_code_usd": .38},
            "mimo-x": {"in": 5000, "claude_code_usd": .99}})
        s = self.desk.settings()
        s["prices"] = {}
        self.assertEqual(self.desk.save_settings(s), [])
        rows = {r["model"]: r for r in cost.worker_rows(self.desk, 0)}
        for model, expected in (("claude-opus-5", .37), ("claude-new", .38)):
            self.assertEqual((rows[model]["usd"], rows[model]["priced_by"]),
                             (expected, "Claude Code list price"))
        self.assertEqual((rows["mimo-x"]["usd"], rows["mimo-x"]["priced_by"]), (None, "no price"))
        s["prices"]["claude-opus-5"] = {"in": 0, "out": 0}
        self.assertEqual(self.desk.save_settings(s), [])
        row = cost.worker_rows(self.desk, 0)[0]
        self.assertEqual((row["usd"], row["priced_by"]), (0, "price table"))

    def test_cost_worker_claude_without_recorded_figure_has_no_price(self):
        tid = self.desk.new_task("Worker without a recorded cost")
        self.desk.update(tid, finished=time.time(), provider="claude", usage={
            "claude-opus-5": {"in": 5000, "cache_read": 10000, "cache_write": 5000}})
        s = self.desk.settings()
        s["prices"] = {}
        self.assertEqual(self.desk.save_settings(s), [])
        rep = json.loads(self.hansa("cost", "--json", "--rows"))
        row = rep["rows"][0]
        self.assertEqual((row["usd"], row["priced_by"]), (None, "no price"))
        self.assertEqual(rep["unpriced_models"], ["claude-opus-5"])
        shown = self.hansa("cost", "--by", "model")
        row = next(line for line in shown.splitlines() if line.lstrip().startswith("claude-opus-5"))
        self.assertEqual(row.split(), ["claude-opus-5", "20,000", "no", "price"])

    def test_cost_worker_claude_fallback_survives_provider_rename_or_removal(self):
        tid = self.desk.new_task("Price earlier runs")
        self.desk.update(tid, finished=time.time(), provider="old", usage={
            "claude-opus-5": {"in": 5000, "claude_code_usd": .37},
            "claude-haiku-4-5-20251001": {"in": 5000},
            "mimo-x": {"in": 5000, "claude_code_usd": .99}},
            attempts=[{"ended": time.time() - 60, "provider": "old",
                       "usage": {"claude-new": {"in": 5000, "claude_code_usd": .38}}}])
        for remaining in ("renamed", None, "old"):
            with self.subTest(provider_now=remaining):
                s = self.desk.settings()
                s["prices"] = {}
                if remaining:
                    s["providers"][remaining] = {"kind": "compatible", "model": "mimo-x", "effort": "",
                                                  "base_url": "https://example.invalid"}
                self.assertEqual(self.desk.save_settings(s), [])
                rows = {r["model"]: r for r in cost.worker_rows(self.desk, 0)}
                self.assertEqual((rows["claude-opus-5"]["usd"], rows["claude-opus-5"]["priced_by"]),
                                 (.37, "Claude Code list price"))
                self.assertEqual((rows["claude-new"]["usd"], rows["claude-new"]["priced_by"]),
                                 (.38, "Claude Code list price"))
                self.assertEqual((rows["claude-haiku-4-5-20251001"]["usd"],
                                  rows["claude-haiku-4-5-20251001"]["priced_by"]),
                                 (None, "no price"))
                self.assertEqual((rows["mimo-x"]["usd"], rows["mimo-x"]["priced_by"]), (None, "no price"))

    def test_cost_coordinator_claude_without_table_entry_has_no_price(self):
        conf = self.tmp / "conf"
        proj = conf / "projects" / cost.slug(self.desk.root)
        proj.mkdir(parents=True)
        line = {"type": "assistant", "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
                "message": {"id": "main", "model": "claude-opus-5-20261001", "usage": {
                    "input_tokens": 1000000, "output_tokens": 1000000, "cache_read_input_tokens": 1000000,
                    "cache_creation_input_tokens": 3000000,
                    "cache_creation": {"ephemeral_5m_input_tokens": 1000000,
                                       "ephemeral_1h_input_tokens": 2000000}}}}
        (proj / "s.jsonl").write_text((json.dumps(line) + "\n") * 2)
        helper = proj / "s" / "subagents"
        helper.mkdir(parents=True)
        (helper / "agent-1.jsonl").write_text(json.dumps({
            **line, "message": {**line["message"], "id": "helper"}}) + "\n")
        s = self.desk.settings()
        s["providers"]["claude"]["config_dir"] = str(conf)
        s["prices"] = {}
        self.assertEqual(self.desk.save_settings(s), [])
        rep = json.loads(self.hansa("cost", "--json", "--rows"))
        self.assertEqual({r["seat"] for r in rep["rows"]}, {"coordinator", "helper"})
        for row in rep["rows"]:
            self.assertEqual((row["usd"], row["priced_by"]), (None, "no price"))
        self.assertEqual(rep["total"]["tokens"], 12000000)
        self.assertEqual(rep["unpriced_models"], ["claude-opus-5-20261001"])
        shown = self.hansa("cost", "--by", "model")
        row = next(line for line in shown.splitlines() if line.lstrip().startswith("claude-opus-5"))
        self.assertEqual(row.split(), ["claude-opus-5-20261001", "12,000,000", "no", "price"])
        self.assertIn("no price yet for: claude-opus-5-20261001", shown)
        self.assertIn("the principal sets prices on the page", shown)
        self.assertIn("figure Claude Code recorded for a worker's run", rep["note"])
        self.assertIn("regardless of the provider's current settings", rep["note"])
        self.assertIn("The coordinator's own usage and its helpers need an entry in the table", rep["note"])
        turns = cost.turns(self.desk)
        self.assertEqual(turns["total"]["usd"], 0)
        self.assertEqual(turns["helpers"]["helper"]["usd"], 0)
        self.assertEqual(turns["unpriced_models"], ["claude-opus-5-20261001"])
        self.assertTrue(all(share == 0 for share in turns["token_shares"].values()))
        # The principal's prices still win, including free tokens.
        s["prices"]["claude-opus-5"] = {"in": 0, "out": 0}
        self.assertEqual(self.desk.save_settings(s), [])
        for row in cost.transcript_rows(self.desk, 0):
            self.assertEqual((row["usd"], row["priced_by"]), (0, "price table"))

    def test_cost_coordinator_unknown_models_keep_no_price_in_json(self):
        proj = self.desk.state_dir / "claude-removed" / "projects" / cost.slug(self.desk.root)
        proj.mkdir(parents=True)
        (proj / "s.jsonl").write_text("".join(json.dumps({
            "type": "assistant", "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
            "message": {"id": model, "model": model, "usage": {"input_tokens": 5000}}}) + "\n"
            for model in ("mimo-x", "claude-unknown", "claude-sonnet-4-6")))
        rep = json.loads(self.hansa("cost", "--json", "--rows"))
        rows = {r["model"]: r for r in rep["rows"]}
        for model in ("mimo-x", "claude-unknown", "claude-sonnet-4-6"):
            self.assertEqual((rows[model]["usd"], rows[model]["priced_by"]), (None, "no price"))
        self.assertEqual(rep["unpriced_models"], ["claude-sonnet-4-6", "claude-unknown", "mimo-x"])

    def test_status_unpriced_tokens_have_no_dollar_value(self):
        tid = self.desk.new_task("Unpriced work")
        self.desk.update(tid, state="done", finished=time.time(), provider="missing",
                         usage={"mimo-x": {"in": 5000}})
        line = self.hansa("status").splitlines()[-1]
        self.assertIn("workers used 5,000 tokens", line)
        self.assertIn("5,000 tokens have no price yet", line)
        self.assertIn("the principal sets prices on the page", line)
        self.assertNotIn("$", line)

    def test_status_partly_priced_tokens_show_worth_and_missing_count(self):
        tid = self.desk.new_task("Partly priced work")
        self.desk.update(tid, state="done", finished=time.time(), provider="claude",
                         usage={"claude-opus-5": {"in": 10000}, "mimo-x": {"in": 5000}})
        line = self.hansa("status").splitlines()[-1]
        self.assertIn("workers used 15,000 tokens", line)
        self.assertIn("worth $0.05", line)
        self.assertIn("5,000 tokens have no price yet", line)
        self.assertIn("the principal sets prices on the page", line)

    def test_cost_unpriced_model_prints_tokens_once_and_json_keeps_no_price(self):
        tid = self.desk.new_task("Unpriced work")
        self.desk.update(tid, finished=time.time(), provider="missing", usage={"mimo-x": {"in": 5000}})
        text = self.hansa("cost", "--by", "model")
        row = next(line for line in text.splitlines() if line.lstrip().startswith("mimo-x"))
        self.assertEqual(row.split(), ["mimo-x", "5,000", "no", "price"])
        self.assertNotIn("$0.00", text)
        rep = json.loads(self.hansa("cost", "--json", "--rows"))
        self.assertEqual((rep["rows"][0]["usd"], rep["rows"][0]["priced_by"]), (None, "no price"))

    def test_cost_partly_priced_row_counts_missing_tokens_as_part_of_total(self):
        tid = self.desk.new_task("Partly priced work")
        self.desk.update(tid, finished=time.time(), provider="claude",
                         usage={"claude-new": {"in": 10000, "claude_code_usd": .05}},
                         earlier_runs=[{"ended": time.time() - 60, "provider": "removed",
                                        "usage": {"claude-new": {"in": 5000}}}])
        text = self.hansa("cost", "--by", "model")
        row = next(line for line in text.splitlines() if line.lstrip().startswith("claude"))
        self.assertIn("15,000", row)
        self.assertIn("$0.05", row)
        self.assertIn("5,000 tokens with no price", row)
        self.assertNotIn("+5,000", row)

    def test_cost_zero_priced_tokens_and_empty_status_keep_zero_dollars(self):
        self.assertIn("worth $0.00", self.hansa("status").splitlines()[-1])
        tid = self.desk.new_task("Free work")
        self.desk.update(tid, finished=time.time(), provider="claude", usage={"free-model": {"in": 5000}})
        s = self.desk.settings()
        s["prices"]["free-model"] = {"in": 0, "out": 0}
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertIn("worth $0.00", self.hansa("status").splitlines()[-1])
        row = next(line for line in self.hansa("cost", "--by", "model").splitlines()
                   if line.lstrip().startswith("free-model"))
        self.assertEqual(row.split(), ["free-model", "5,000", "$0.00"])

    def test_cost_counts_workers_and_coordinator_once(self):
        tid = self.desk.new_task("Add hello.txt")
        self.settle(Dispatcher(self.desk), tid)
        conf = self.tmp / "conf"
        proj = conf / "projects" / cost.slug(self.desk.root)
        proj.mkdir(parents=True)
        line = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()), "message": {
            "id": "msg_1", "model": "claude-opus-5", "usage": {"input_tokens": 100, "output_tokens": 10,
                                                               "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}}
        (proj / "s.jsonl").write_text((json.dumps(line) + "\n") * 3)  # one message, logged three times
        helper = proj / "s" / "subagents"
        helper.mkdir(parents=True)
        (helper / "agent-1.jsonl").write_text(json.dumps({**line, "message": {**line["message"], "id": "msg_2"}}) + "\n")
        (helper / "agent-1.meta.json").write_text(json.dumps({"agentType": "scout"}))
        s = self.desk.settings()
        s["providers"]["claude"]["config_dir"] = str(conf)
        self.desk.save_settings(s)
        rep = cost.report(self.desk, 1)
        self.assertEqual(rep["by"]["seat"]["coordinator"]["tokens"], 110)
        self.assertEqual(rep["by"]["seat"]["helper:scout"]["tokens"], 110)
        later = cost.report(self.desk, 1, since=time.time() + 60)  # hansa cost --since: nothing after "now"
        self.assertEqual((later["total"]["tokens"], later["window"][:6]), (0, "since "))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["--desk", str(self.desk.root), "cost", "--since", time.strftime("%H:%M"), "--by", "seat"])
        self.assertIn("since ", out.getvalue())
        self.assertAlmostEqual(rep["by"]["seat"]["coordinator"]["usd"], (100 * 5 + 10 * 25) / 1e6, places=6)
        self.assertEqual(rep["by"]["seat"]["worker"]["tokens"], 6300)
        self.assertEqual(rep["unpriced_models"], [])

    def test_cost_turns_shows_where_the_coordinators_money_goes(self):
        conf = self.tmp / "conf"
        proj = conf / "projects" / cost.slug(self.desk.root)
        proj.mkdir(parents=True)
        t0 = time.time() - 3600

        def at(n):
            return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t0 + n * 60))

        def call(n, mid, u, tool=None, side=False):
            usage = {"input_tokens": u[0], "output_tokens": u[1], "cache_read_input_tokens": u[2],
                     "cache_creation_input_tokens": u[3],
                     "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": u[3]}}
            content = [{"type": "tool_use", "id": f"tu_{mid}_{tool}", "name": tool, "input": {}}] if tool else \
                [{"type": "text", "text": "SECRET-ANSWER"}]
            return {"type": "assistant", "timestamp": at(n), "isSidechain": side,
                    "message": {"id": mid, "model": "claude-opus-5", "content": content, "usage": usage}}

        def user(n, kind=None, meta=False, content="SECRET-PROMPT", side=False):
            return {"type": "user", "timestamp": at(n), "isSidechain": side, **({"isMeta": True} if meta else {}),
                    **({"origin": {"kind": kind}} if kind else {}), "message": {"role": "user", "content": content}}

        result = [{"type": "tool_result", "tool_use_id": "x", "content": "SECRET-OUTPUT"}]
        lines = [
            user(0, "human"),  # typed: one message over three lines, then a tool result and a second step
            {**call(0, "m1", (10, 50, 1000, 200)), "message": {**call(0, "m1", (10, 50, 1000, 200))["message"],
                                                               "content": [{"type": "thinking", "thinking": "SECRET"}]}},
            call(0, "m1", (10, 50, 1000, 200), "Bash"),
            call(0, "m1", (10, 50, 1000, 200), "Read"),
            user(1, content=result),
            call(1, "m2", (5, 20, 1400, 100), "Bash"),
            {"type": "queue-operation", "timestamp": at(2)},
            user(3, "peer", meta=True),  # a hansa post: isMeta, yet a turn of its own
            call(3, "m3", (4, 30, 1500, 300)),
            {"type": "system", "subtype": "scheduled_task_fire", "timestamp": at(5)},  # a scheduled wakeup
            user(5, meta=True),  # the note that follows a wakeup: no origin, carries on
            call(5, "m4", (3, 10, 1800, 50)),
            user(5, "peer", meta=True),  # a post right after a wakeup: its own turn, not the wakeup's
            call(5, "m6", (1, 5, 1860, 20), "Bash"),
            user(6, "task-notification"),  # a helper's result
            user(6, content="SECRET-SIDE", side=True),  # a sidechain: a helper's, not a turn
            call(6, "s1", (7, 70, 700, 70), "Grep", side=True),
            call(7, "m5", (2, 40, 1900, 400), "Agent"),
        ]
        text = "\n".join(json.dumps(x) for x in lines) + "\n" + json.dumps(user(8, "human"))[:40]  # half-written
        (proj / "sess-1234abcd.jsonl").write_text(text)
        helper = proj / "sess-1234abcd" / "subagents"
        helper.mkdir(parents=True)
        (helper / "agent-1.jsonl").write_text(json.dumps(call(6, "h1", (1, 10, 100, 10), "Glob", side=True)) + "\n")
        (helper / "agent-1.meta.json").write_text(json.dumps({"agentType": "scout"}))
        s = self.desk.settings()
        s["providers"]["claude"]["config_dir"] = str(conf)
        self.desk.save_settings(s)
        rep = cost.turns(self.desk, 1)
        got = [(t["kind"], t["steps"], t["length"], t["tools"]) for t in rep["turns"]]
        self.assertEqual(got, [("typed", 2, 1210, {"Bash": 2, "Read": 1}), ("peer", 1, 1804, {}),
                               ("wakeup", 1, 1853, {}), ("peer", 1, 1881, {"Bash": 1}),
                               ("helper result", 1, 2302, {"Agent": 1})])
        prices = s["prices"]

        def worth(u):
            return cost.value("claude-opus-5", {"in": u[0], "out": u[1], "cache_read": u[2], "cache_write": u[3],
                                                "cache_write_5m": 0, "cache_write_1h": u[3]}, prices)
        typed = worth((10, 50, 1000, 200)) + worth((5, 20, 1400, 100))
        self.assertAlmostEqual(rep["turns"][0]["usd"], typed, places=6)
        self.assertEqual({k: (v["turns"], v["steps"]) for k, v in rep["by_kind"].items()},
                         {"typed": (1, 2), "peer": (2, 2), "wakeup": (1, 1), "helper result": (1, 1)})
        self.assertAlmostEqual(sum(v["share"] for v in rep["by_kind"].values()), 1.0, places=6)
        self.assertAlmostEqual(rep["by_kind"]["typed"]["share"], typed / rep["total"]["usd"], places=4)
        self.assertAlmostEqual(sum(rep["token_shares"].values()), 1.0, places=6)
        steps = [(10, 50, 1000, 200), (5, 20, 1400, 100), (4, 30, 1500, 300), (3, 10, 1800, 50), (1, 5, 1860, 20),
                 (2, 40, 1900, 400)]
        pr = cost.price_for("claude-opus-5", prices)
        reads = sum(u[2] for u in steps) * pr["cache_read"] / 1e6
        self.assertAlmostEqual(rep["token_shares"]["cache_read"], reads / rep["total"]["usd"], places=4)
        self.assertEqual((rep["total"]["turns"], rep["total"]["steps"]), (5, 6))
        self.assertEqual({k: v["steps"] for k, v in rep["helpers"].items()}, {"helper": 1, "helper:scout": 1})
        seat = cost.report(self.desk, 1)["by"]["seat"]
        self.assertAlmostEqual(rep["total"]["usd"], seat["coordinator"]["usd"], places=6)
        self.assertEqual(seat["coordinator"]["tokens"], sum(sum(u) for u in steps))
        self.assertAlmostEqual(rep["helpers"]["helper"]["usd"], seat["helper"]["usd"], places=6)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["--desk", str(self.desk.root), "cost", "--turns", "--days", "1"])
        text = out.getvalue()
        self.assertNotIn("SECRET", text)
        self.assertIn("helper result", text)
        self.assertIn("Bash 2, Read 1", text)
        self.assertIn(f"worth ${seat['coordinator']['usd']:.2f}", text)
        later = cost.turns(self.desk, 1, since=t0 + 4 * 60)  # --since: the wakeup, the post and the helper's result
        self.assertEqual([t["kind"] for t in later["turns"]], ["wakeup", "peer", "helper result"])

    def test_cost_rows_add_up_to_the_total_in_every_view(self):
        tid = self.desk.new_task("Add hello.txt")
        self.settle(Dispatcher(self.desk), tid)
        conf = self.tmp / "conf"
        proj = conf / "projects" / cost.slug(self.desk.root)
        proj.mkdir(parents=True)
        (proj / "s.jsonl").write_text(json.dumps({"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
            "message": {"id": "msg_1", "model": "claude-opus-5", "usage": {"input_tokens": 100, "output_tokens": 10}}}) + "\n")
        s = self.desk.settings()
        s["providers"]["claude"]["config_dir"] = str(conf)
        self.desk.save_settings(s)
        rep = cost.report(self.desk, 1)
        self.assertEqual(rep["total"]["tokens"], 6300 + 110)
        for key in ("day", "seat", "lane", "task", "goal", "model", "provider"):
            rows = rep["by"][key].values()
            self.assertEqual(sum(v["tokens"] for v in rows), rep["total"]["tokens"], key)
            self.assertAlmostEqual(sum(v["usd"] for v in rows), rep["total"]["usd"], places=5, msg=key)
        self.assertEqual({k: v["tokens"] for k, v in rep["by"]["task"].items()}, {tid: 6300, "(coordinator)": 110})
        self.assertEqual(rep["by"]["lane"]["(coordinator)"]["tokens"], 110)
        self.assertEqual({r["goal"] for r in rep["rows"]}, {""})
        self.assertEqual(rep["by"]["goal"]["(no goal)"]["tokens"], rep["total"]["tokens"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["--desk", str(self.desk.root), "cost", "--days", "1", "--by", "task"])
        self.assertIn("  (coordinator) ", out.getvalue())
        with contextlib.redirect_stdout(out := io.StringIO()):
            main(["--desk", str(self.desk.root), "cost", "--days", "1", "--json"])
        self.assertEqual(json.loads(out.getvalue())["by"]["task"]["(coordinator)"]["tokens"], 110)
        with contextlib.redirect_stdout(out := io.StringIO()), self.assertRaises(SystemExit):
            main(["--desk", str(self.desk.root), "cost", "--help"])
        self.assertIn("counted only when it runs with the workers' Claude login", " ".join(out.getvalue().split()))

    def test_verifications_are_their_own_seat_in_the_cost(self):
        tid = self.desk.new_task("Run the change", kind="verify", parent="t0000")
        self.desk.update(tid, state="done", finished=time.time(), provider="claude",
                         usage={"claude-x": {"in": 10, "out": 1, "cache_read": 0, "cache_write": 0}})
        self.assertEqual([r["seat"] for r in cost.worker_rows(self.desk, 0)], ["verify"])

    def test_coordinator_cost_counts_every_provider_it_ran_on(self):
        s = self.desk.settings()
        s["providers"]["claude"]["config_dir"] = str(self.tmp / "cc")
        s["providers"]["mimo"] = {"kind": "compatible", "model": "mimo-x", "effort": "", "base_url": "https://example.invalid"}
        self.assertEqual(self.desk.save_settings(s), [])
        for home, mid in ((self.tmp / "cc", "m1"), (self.desk.state_dir / "claude-mimo", "m2")):
            proj = home / "projects" / cost.slug(self.desk.root)
            proj.mkdir(parents=True)
            (proj / "s.jsonl").write_text(json.dumps({"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
                "message": {"id": mid, "model": "claude-x", "usage": {"input_tokens": 10, "output_tokens": 2}}}) + "\n")
        rows = cost.transcript_rows(self.desk, 0)  # the coordinator ran on claude, then on mimo
        self.assertEqual(sorted((r["provider"], r["in"]) for r in rows), [("claude", 10), ("mimo", 10)])

    def test_cost_counts_the_coordinator_started_outside_the_desk_by_its_sessions_and_their_folders_others(self):
        conf, proj = self.coordinator_outside()
        t0 = time.time() - 3 * 3600
        self.desk_began_at(t0 - 3600)
        self.transcript(proj / "sid-coord-1.jsonl", t0, [(0, "human", [(10, "c1", 100), (70, "c2", 200)])])
        self.transcript(proj / "sid-coord-1" / "subagents" / "agent-1.jsonl", t0, [(1, "human", [(5, "h1", 7)])])
        (proj / "sid-coord-1" / "subagents" / "agent-1.meta.json").write_text(json.dumps({"agentType": "scout"}))
        # the same session after a /clear: the same process, a new id and file
        self.transcript(proj / "sid-coord-2.jsonl", t0, [(10, "peer", [(0, "c3", 1000), (60, "c4", 2000), (300, "c5", 3000)])])
        # another session in the same folder: the coordinator's working folder's, counted once one is tied
        self.transcript(proj / "sid-other-1.jsonl", t0, [(5, "human", [(1, "o1", 50000)])])
        rep = cost.report(self.desk, 1)
        self.assertNotIn("coordinator", rep["by"]["seat"])  # hansa does not know its session yet, and says so
        self.assertEqual(rep["coordinator_uncounted_kind"], "untied")
        self.assertIn(str(self.desk.root.parent), rep["coordinator_uncounted"])
        self.assertIn("not counted", self.hansa_in_session("sid-other-1", "cost", "--days", "1", pid=os.getppid()))
        self.assertEqual(cost.known_sessions(self.desk), [])  # another process's command notes nothing
        text = self.hansa_in_session("sid-coord-1", "cost", "--days", "1", "--by", "seat")
        self.assertRegex(text, r"\n  coordinator +56,300 ")  # the whole folder: both sides of the clear and the other
        self.assertIn("helper:scout", text)
        self.assertNotIn("not counted", text)
        self.assertIn(" 2 step(s)", self.hansa_in_session("sid-coord-2", "cost", "--turns", "--days", "1"))
        self.assertEqual([x["id"] for x in cost.known_sessions(self.desk)], ["sid-coord-1", "sid-coord-2"])
        for days in (1, None):  # since the desk began too
            rep = cost.report(self.desk, days)
            self.assertEqual((rep["by"]["seat"]["coordinator"]["tokens"], rep["by"]["seat"]["helper:scout"]["tokens"]),
                             (56300, 7), days)
            self.assertEqual(rep["coordinator_uncounted"], "")
            self.assertEqual(rep["work"]["coordinator_turns"], 3)  # one turn each side of the clear, and the other's
            self.assertAlmostEqual(rep["work"]["coordinator_hours"], (60 + 300) / 3600)
        turns = cost.turns(self.desk, 1)
        self.assertEqual([(t["session"], t["steps"], t["seconds"]) for t in turns["turns"]],
                         [("sid-coord-1", 2, 60), ("sid-other-1", 1, 0), ("sid-coord-2", 3, 300)])
        self.assertEqual(turns["total"]["seconds"], 360)
        self.assertIn("3 turn(s), 0.10 hour(s) of work", views.cost_text(cost.report(self.desk, 1), "seat"))
        # a window that starts inside the second turn: its steps and time from there
        later = cost.report(self.desk, since=t0 + 10 * 60 + 30)["work"]
        self.assertEqual((later["coordinator_turns"], later["coordinator_hours"] * 3600), (1, 240))

    def test_cost_counts_every_session_in_the_coordinators_working_folder_while_it_is_that_since_the_desk_began(self):
        conf, a = self.coordinator_outside()
        t = time.time() - 10 * 3600
        self.desk_began_at(t)
        h = 60  # minutes
        self.transcript(a / "sid-tied-1.jsonl", t, [(1 * h, "human", [(1, "t1", 100)])])
        self.transcript(a / "sid-tied-1" / "subagents" / "agent-1.jsonl", t, [(1 * h, "human", [(2, "t1h", 7)])])
        (a / "sid-tied-1" / "subagents" / "agent-1.meta.json").write_text(json.dumps({"agentType": "scout"}))
        self.transcript(a / "sid-free-1.jsonl", t, [(2 * h, "human", [(1, "f1", 200)])])  # never tied
        self.transcript(a / "sid-free-1" / "subagents" / "agent-2.jsonl", t, [(2 * h, "human", [(2, "f1h", 9)])])
        # began before the desk and went on after it: its turns since the desk began
        self.transcript(a / "sid-free-2.jsonl", t, [(-2 * h, "human", [(1, "f2a", 1000)]), (3 * h, "peer", [(1, "f2b", 400)])])
        self.transcript(a / "sid-old-1.jsonl", t, [(-5 * h, "human", [(1, "o1", 5000)])])  # all before the desk
        self.transcript(conf / "projects" / cost.slug(self.tmp / "elsewhere") / "sid-x.jsonl", t,
                        [(1 * h, "human", [(1, "x1", 30000)])])  # another folder's: never counted
        self.assertNotIn("coordinator", cost.report(self.desk, None)["by"]["seat"])  # none tied: the desk's folder
        self.hansa_in_session("sid-tied-1", "status")
        rep = cost.report(self.desk, None)
        self.assertEqual({k: v["tokens"] for k, v in rep["by"]["seat"].items()},
                         {"coordinator": 700, "helper:scout": 7, "helper": 9})
        self.assertEqual((rep["work"]["coordinator_turns"], rep["coordinator_uncounted"]), (3, ""))
        # the working folder changes from a to b: a's sessions up to the change, b's from then on
        b = conf / "projects" / cost.slug(self.tmp / "b")
        self.transcript(b / "sid-tied-2.jsonl", t, [(5 * h + 10, "human", [(1, "t2", 2000)])])
        self.transcript(b / "sid-free-3.jsonl", t, [(6 * h, "human", [(1, "f3", 3000)])])
        self.transcript(b / "sid-free-5.jsonl", t, [(4 * h, "human", [(1, "f5", 600000)])])  # b before the change
        self.transcript(a / "sid-free-4.jsonl", t, [(4 * h, "human", [(1, "f4a", 40)]), (7 * h, "human", [(1, "f4b", 80000)])])
        known = cost.known_sessions(self.desk)
        write_json(self.desk.state_dir / cost.SESSIONS,
                   [{**known[0], "at": t + 3600}, {**known[0], "id": "sid-tied-2", "at": t + 5 * 3600}])
        self.assertEqual([w[0] for w in cost.working_folders(self.desk, cost.coordinator_dirs(self.desk))],
                         [a.name, b.name])
        rep = cost.report(self.desk, None)
        self.assertEqual(rep["by"]["seat"]["coordinator"]["tokens"], 100 + 200 + 400 + 40 + 2000 + 3000)
        self.assertEqual(cost.report(self.desk, since=t + 4.5 * 3600)["by"]["seat"]["coordinator"]["tokens"], 5000)
        turns = cost.turns(self.desk, since=t)
        self.assertEqual(sum(x["steps"] for x in turns["turns"]), 6)
        self.assertNotIn("sid-x", {x["session"] for x in turns["turns"]})

    def test_cost_counts_a_coordinator_started_in_the_desk_as_before(self):
        conf, proj = self.coordinator_outside(self.desk.root)
        t0 = time.time() - 3600
        self.transcript(proj / "any-session.jsonl", t0, [(0, "human", [(1, "d1", 40)])])
        rep = cost.report(self.desk, 1)
        self.assertEqual((rep["by"]["seat"]["coordinator"]["tokens"], rep["coordinator_uncounted"]), (40, ""))

    def test_cost_says_why_the_coordinator_on_another_login_or_with_unreadable_records_is_not_counted(self):
        conf, proj = self.coordinator_outside()
        other = self.tmp / "other-login"
        t0 = time.time() - 3600
        self.transcript(other / "projects" / cost.slug(self.desk.root.parent) / "sid-elsewhere.jsonl", t0,
                        [(0, "human", [(1, "e1", 40)])])
        text = self.hansa_in_session("sid-elsewhere", "cost", "--days", "1", "--by", "seat", login=other)
        self.assertIn("not counted", text)
        self.assertIn(f"Claude login in {other}", text)
        rep = cost.report(self.desk, 1)
        self.assertEqual((rep["coordinator_uncounted_kind"], rep["coordinator_uncounted_where"]), ("login", str(other)))
        self.assertNotIn("coordinator", rep["by"]["seat"])
        self.hansa_in_session("sid-gone-1", "status")  # its records are not under the workers' login
        self.assertEqual(cost.report(self.desk, 1)["coordinator_uncounted_kind"], "missing")
        if os.geteuid() == 0:
            self.skipTest("root reads a file its mode closes")
        self.transcript(proj / "sid-shut-1.jsonl", t0, [(0, "human", [(1, "s1", 40)])])
        (proj / "sid-shut-1.jsonl").chmod(0)
        self.addCleanup((proj / "sid-shut-1.jsonl").chmod, 0o600)
        text = self.hansa_in_session("sid-shut-1", "cost", "--days", "1")
        self.assertIn("cannot read", text)
        self.assertIn("sid-shut-1.jsonl", text)
        self.assertEqual(cost.report(self.desk, None)["coordinator_uncounted_kind"], "unreadable")

    def test_web_history_compression_revalidation_and_token(self):
        auth = {"Authorization": "Bearer " + self.desk.web_token(), "Accept-Encoding": "gzip"}
        code, _, headers = self.web_request("/api/history", headers=auth)
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Encoding"], "gzip")
        condition = {"If-None-Match": headers["ETag"]}
        self.assertEqual(self.web_request("/api/history", headers={**auth, **condition})[:2], (304, b""))
        for credentials in ({}, {"Authorization": "Bearer wrong"}):
            self.assertEqual(self.web_request("/api/history", headers={**credentials, **condition})[0], 403)
        self.hansa("concurrency", "2")
        self.assertEqual(self.web_request("/api/history", headers={**auth, **condition})[0], 200)
        for query in ("last=0", "last=no", "kind=other&name=a", "kind=lane", "name=a"):
            self.assertEqual(self.web_request("/api/history?" + query, headers=auth)[0], 400)

    def test_web_cost_rejects_invalid_days_with_a_structured_error(self):
        token = self.desk.web_token()
        headers = {"Authorization": "Bearer " + token}
        path = "/api/cost?t=" + token
        for value in ("abc", "", "1.5", "NaN"):
            with self.subTest(value=value):
                code, body, _ = self.web_request(path + "&days=" + value, headers=headers)
                self.assertEqual(code, 400)
                self.assertFalse(body["ok"])
                self.assertEqual((body["code"], body["field"]), ("invalid_query", "days"))
                self.assertIn("whole number", body["problems"][0])
        for query, days in (("", 7), ("&days=0", 1), ("&days=999", 90), ("&days=30", 30)):
            with unittest.mock.patch("hansa.web.cost.report", return_value={"rows": []}) as report:
                self.assertEqual(self.web_request(path + query, headers=headers)[:2], (200, {}))
                report.assert_called_once_with(self.desk, days)
        self.assertEqual(self.web_request("/api/status?t=" + token, headers=headers)[0], 200)

    def test_web_needs_token_and_header(self):
        skip_unless_ports(self)
        httpd = start_web(self.desk, "127.0.0.1", 0)
        port = httpd.server_address[1]
        base = f"http://127.0.0.1:{port}"
        try:
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(base + "/api/status")
            self.assertEqual(e.exception.code, 403)
            tok = self.desk.web_token()
            with urllib.request.urlopen(urllib.request.Request(f"{base}/api/status",
                                        headers={"Authorization": "Bearer " + tok})) as r:
                self.assertIn("lanes", json.load(r))
            req = urllib.request.Request(f"{base}/api/pause", data=b"{}", method="POST",
                                         headers={"Authorization": "Bearer " + tok})
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req)
            self.assertEqual(e.exception.code, 403)
            req.add_header("X-Hansa", "1")
            with urllib.request.urlopen(req) as r:
                self.assertTrue(json.load(r)["ok"])
            self.assertTrue(self.desk.paused())
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_two_desks_pages_each_use_their_own_token(self):
        skip_unless_ports(self)
        self.desk.web_token()
        tokf = self.desk.state_dir / "web-token"
        servers = []
        try:
            for tok in ("v2_" + "a" * 43, "v2_" + "b" * 43):  # two desks: each has a token of its own
                tokf.write_text(tok)
                httpd = start_web(self.desk, "127.0.0.1", 0)
                servers.append((httpd, f"http://127.0.0.1:{httpd.server_address[1]}", tok))
            for _, base, tok in servers:
                with urllib.request.urlopen(f"{base}/?t={tok}") as r:
                    self.assertIsNone(r.headers.get("Set-Cookie"))

            def status(base, bearer):
                req = urllib.request.Request(f"{base}/api/status", headers={"Authorization": "Bearer " + bearer})
                try:
                    with urllib.request.urlopen(req) as r:
                        return r.status
                except urllib.error.HTTPError as e:
                    self.assertEqual(e.read().decode(), "Open the address that `hansa web` prints.")
                    return e.code
            for i, (_, base, tok) in enumerate(servers):
                self.assertEqual(status(base, tok), 200)
                self.assertEqual(status(base, servers[1 - i][2]), 403)
                self.assertEqual(status(base, ""), 403)
        finally:
            for httpd, _, _ in servers:
                httpd.shutdown()
                httpd.server_close()

    # -- fixed targets, and the forbidden-word scan without the desk lock -------------------------------------------
    def test_cost_timeline_errors_stay_in_section_and_recover_in_both_languages(self):
        for language in ("en", "zh"):
            with self.subTest(language=language):
                page = self.relocated_panels_page("cost-timeline-errors", language)
                self.assertTrue(page["inside"])
                self.assertIn("example timeline unavailable", page["initial"])
                self.assertNotIn("example timeline unavailable", page["recovered"])
                self.assertIn("No work" if language == "en" else "没有工作", page["recovered"])
                self.assertIn(page["recovered"], page["retained"])
                self.assertIn("example timeline unavailable", page["retained"])
                self.assertEqual(page["alerts"], 1)
                self.assertNotIn("example timeline unavailable", page["state"])

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_cost_timeline_kinds_and_empty_window_in_both_languages(self):
        from hansa import web
        at, tasks, events, releases = self.timeline_fixture()
        # A wire fixture independent of the view: this test also runs before the view exists.
        kinds = ["worker", "check", "verification", "merge", "try", "release"]
        segments = [{"kind": kind, "start": at - 3600, "end": at - 1800, "started": at - 3600,
                     "ended": at - 1800, "minutes": 30, "running": False, "failed": kind == "check",
                     "could_not_run": kind == "check", "result": "failed" if kind == "check" else "done",
                     "tasks": [] if kind in ("try", "release") else [{"id": "t0001", "title": "Two runs <&>"}],
                     "release": {"id": 7, "target": "preview"} if kind == "release" else None} for kind in kinds]
        segments[0].update(running=True, ended=None, end=at)
        harness = self.tmp / "timeline-page.js"
        harness.write_text(self.PAGE_HARNESS)
        for language in ("en", "zh"):
            for empty in (False, True):
                with self.subTest(language=language, empty=empty):
                    timeline = {"start": at - 86400, "end": at, "lanes": [
                        {"lane": "a", "segments": [] if empty else segments}, {"lane": "empty", "segments": []}]}
                    result = subprocess.run(["node", str(harness), str(web.UI), "timeline", language],
                        input=json.dumps({"/api/status": self.picture_status(), "/api/timeline": timeline,
                                          "/api/events": [], "/api/task": {"text": "Task opened"}}),
                        capture_output=True, text=True, timeout=60, env={**os.environ, "TZ": "Asia/Kolkata"})
                    self.assertEqual(result.returncode, 0, result.stderr)
                    page = json.loads(result.stdout)
                    self.assertEqual(page["rows"], ["a", "empty"])
                    self.assertEqual([s["kind"] for s in page["segments"]], [] if empty else kinds)
                    self.assertEqual(page["gets"].count("/api/timeline"), 1)
                    self.assertEqual(page["refreshGets"], 2)
                    self.assertEqual(page["statusGets"], 0)
                    self.assertEqual(page["statusReturnGets"], 2)
                    self.assertEqual(page["reopenGets"], 2)
                    self.assertEqual(page["staleReopenGets"], 3)
                    self.assertTrue(page["focused"])
                    self.assertTrue(all(period["before"] and period["after"] for period in page["periods"]))
                    self.assertTrue(all(period["window"] == 86400 for period in page["periods"]))
                    self.assertEqual([p for p in page["gets"] if p.startswith("/api/timeline")], ["/api/timeline"])
                    self.assertEqual(len(page["marks"]), 24)
                    self.assertTrue(all(label.endswith(":00") for label in page["marks"]))
                    self.assertIn("24", page["text"])
                    if empty:
                        self.assertIn("No work" if language == "en" else "没有工作", page["text"])
                    else:
                        labels = ["Worker", "Check", "Verification", "Merge check", "Lane try", "Release"] if language == "en" else ["工作智能体", "检查", "核验", "合并检查", "工作线试跑", "发布"]
                        for segment, label in zip(page["segments"], labels):
                            # a task's block holds its id, a lane try's or a release's nothing
                            self.assertEqual(segment["text"], "" if segment["kind"] in ("try", "release") else "t0001")
                            self.assertEqual(segment["idClass"], None if segment["kind"] in ("try", "release")
                                             else "timeline-label")
                            self.assertEqual(segment["aria"], segment["label"])
                            self.assertEqual(segment["hover"], segment["label"])
                            self.assertEqual(segment["tap"], segment["label"])
                            self.assertIn(label, segment["label"])
                            self.assertIn("30 min" if language == "en" else "30 分钟", segment["label"])
                            self.assertIn("Started" if language == "en" else "开始", segment["label"])
                            self.assertIn(("could not run" if language == "en" else "无法运行") if segment["kind"] == "check"
                                          else ("Done" if language == "en" else "完成"), segment["label"])
                            if segment["kind"] not in ("try", "release"):
                                self.assertTrue(segment["opened"])
                                self.assertEqual(segment["detail"], "Task opened")
                        self.assertEqual(len({re.search(r"top:(\d+)px", s["style"])[1] for s in page["segments"]}), 6)
                        # the id shows in a block 60 wide (36 needed), not in one 30 wide; blocks without one never
                        self.assertEqual([s["fits"] for s in page["segments"]], [True, False, True, False, False, False])
                        self.assertIn("timeline-failed", page["segments"][1]["tone"])
                        self.assertIn("timeline-running", page["segments"][0]["tone"])
                        self.assertIn("could not run" if language == "en" else "无法运行", page["segments"][1]["label"])
                        self.assertIn("Two runs <&>", page["segments"][0]["label"])
                        self.assertIn("preview", page["segments"][-1]["label"])
                        self.assertIn("/api/task?id=t0001", page["gets"])
                        self.assertNotIn("Task opened", page["text"], "the task opens in the page's panel, not in the timeline")
                    for css in (".timeline-row { display:grid; grid-template-columns:72px minmax(0,1fr)",
                                ".timeline-track { position:relative; min-width:0;", ".timeline-legend { display:flex; flex-wrap:wrap;",
                                '.timeline-hour:not([data-mobile="true"]) { font-size:0; }',
                                ".timeline-segment[data-label-fits] .timeline-label { visibility:visible; }"):
                        self.assertIn(css, page["css"])
                    # an id that does not fit is not seen; no phone rule makes a block's text nothing
                    self.assertRegex(page["css"], r"\.timeline-label \{[^}]*visibility:hidden")
                    self.assertNotRegex(page["css"], r"\.timeline-segment[^{]*\{ font-size:0; \}")

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_cost_timeline_task_details_survive_delayed_replies(self):
        harness = self.PAGE_HARNESS.replace(
            'return {status: 200, json: async () => JSON.parse(JSON.stringify(snapshot))};',
            '''return {status: 200, json: async () => {
              if (path.startsWith("/api/task")) {
                for (let turn = 0; turn < 3; turn++) await new Promise(resolve => setImmediate(resolve));
              }
              return JSON.parse(JSON.stringify(snapshot));
            }};''')
        self.assertNotEqual(harness, self.PAGE_HARNESS)
        with unittest.mock.patch.object(self, "PAGE_HARNESS", harness):
            self.test_cost_timeline_kinds_and_empty_window_in_both_languages()

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_cost_timeline_hour_titles_follow_page_language(self):
        from hansa import web
        harness = self.tmp / "timeline-hour-language.js"
        harness.write_text(self.PAGE_HARNESS)
        for language, title in (("zh-CN", "2026/10/23 18:00:00"), ("en", "10/23/2026, 6:00:00 PM")):
            with self.subTest(language=language):
                replies = {"/api/status": self.picture_status(), "/api/events": [],
                           "/api/timeline": {"start": 1792781777 - 3600, "end": 1792781777, "lanes": []},
                           "pagePreferences": {"local": {"hansa.language": language}},
                           "pageClock": {"now": "2026-10-23T18:56:17Z", "browserLanguage": "en"}}
                result = subprocess.run(["node", str(harness), str(web.UI), "timeline", "en"],
                                        input=json.dumps(replies), capture_output=True, text=True, timeout=60,
                                        env={**os.environ, "TZ": "UTC"})
                self.assertEqual(result.returncode, 0, result.stderr)
                shown = json.loads(result.stdout)
                self.assertEqual([mark["title"] for mark in shown["hourMarks"]], [title])

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_cost_timeline_last_hour_label_stays_inside_in_both_languages(self):
        from datetime import datetime, timezone
        from hansa import web
        at = datetime(2026, 10, 23, 22, 8, tzinfo=timezone.utc).timestamp()
        harness = self.tmp / "timeline-page.js"
        harness.write_text(self.PAGE_HARNESS)
        for language in ("en", "zh"):
            with self.subTest(language=language):
                result = subprocess.run(["node", str(harness), str(web.UI), "timeline", language],
                    input=json.dumps({"/api/status": self.picture_status(), "/api/events": [],
                                      "/api/timeline": {"start": at - 86400, "end": at, "lanes": []}}),
                    capture_output=True, text=True, timeout=60, env={**os.environ, "TZ": "UTC"})
                self.assertEqual(result.returncode, 0, result.stderr)
                page = json.loads(result.stdout)
                last = page["hourMarks"][-1]
                self.assertEqual(last["text"], "22:00")
                self.assertEqual(last["labelClass"], "timeline-hour-label")
                self.assertAlmostEqual(float(re.search(r"left:([\d.]+)%", last["style"])[1]),
                                       (1 - 8 / 1440) * 100)
                # PAGE_HARNESS has no layout engine. Guard the rendered label's CSS:
                # auto margin holds it at its tick when it fits; flex-end aligns it
                # to the track's right edge when the remaining 8 minutes are too narrow.
                hour_css = re.search(r"\.timeline-hour\s*\{([^}]+)\}", page["css"])[1]
                label_css = re.search(r"\.timeline-hour-label\s*\{([^}]+)\}", page["css"])[1]
                for declaration in ("right:0;", "display:flex;", "justify-content:flex-end;"):
                    self.assertIn(declaration, hour_css)
                for declaration in ("white-space:nowrap;", "flex-shrink:0;", "margin-right:auto;"):
                    self.assertIn(declaration, label_css)

    def test_page_keeps_cost_tab_and_period_on_reload(self):
        output = self.page_preferences(actions=[{"tab": "cost"}, {"period": 30}, {"reload": True}])
        self.assertEqual([s["tab"] for s in output["snapshots"]], ["status", "cost", "cost", "cost"])
        self.assertEqual(output["snapshots"][-1]["period"], "30")
        self.assertEqual(output["snapshots"][-1]["session"], {"hansa.tab": "cost", "hansa.costPeriod": "30"})

    def test_page_keeps_cost_period_independently_of_tab(self):
        output = self.page_preferences(session={"hansa.costPeriod": "1"}, actions=[{"tab": "cost"}])
        self.assertEqual(output["snapshots"][-1]["period"], "1")

    def test_page_token_address_always_opens_status(self):
        for search in ("?t=", "?t=example-token", "?other=1&t=example-token"):
            with self.subTest(search=search):
                output = self.page_preferences(session={"hansa.tab": "cost", "hansa.costPeriod": "30"}, search=search)
                self.assertEqual(output["snapshots"][0]["tab"], "status")
                self.assertEqual(output["snapshots"][0]["session"]["hansa.tab"], "status")
                self.assertEqual(output["historyReplacements"], [[None, "", "/"]])
        output = self.page_preferences(session={"hansa.tab": "cost"}, search="?not=token")
        self.assertEqual(output["snapshots"][0]["tab"], "cost")
        self.assertEqual(output["historyReplacements"], [])

    def test_a_refused_token_says_only_how_to_open_the_page_and_stops_polling_in_both_languages(self):
        for language in ("en", "zh"):
            with self.subTest(language=language):
                out = self.stopped_server_page("token-refused", language)
                forbidden = ("没有权限：请用 hansa web 给的地址打开" if language == "zh"
                             else "Forbidden: open the address printed by hansa web")
                self.assertEqual(out["header"], forbidden)
                self.assertEqual(out["parts"], [forbidden])
                self.assertIn(forbidden, out["status"])
                self.assertTrue(out["notice"]["hidden"])
                for words in ("Reconnecting", "重新连接", "No data received", "尚未收到数据"):
                    self.assertNotIn(words, out["notice"]["text"] + out["status"])
                self.assertEqual(out["after"], out["gets"])  # five minutes and a return to the tab ask nothing more
                self.assert_header_github_link(out["links"], language)

    def test_web_shell_failure_only_discloses_error_details_with_the_bearer_token(self):
        from hansa import web
        token = self.desk.web_token()
        missing = self.tmp / "private-page.html"
        with unittest.mock.patch.object(web, "UI", missing):
            for path, auth, allowed in (("/", {}, False),
                                        ("/", {"Authorization": "Bearer wrong"}, False),
                                        ("/?t=" + token, {}, False),
                                        ("/", {"Cookie": "hansa_t=" + token}, False),
                                        ("/", {"Authorization": "Bearer " + token}, True)):
                with self.subTest(path=path, auth=auth):
                    code, body, headers = self.web_request(path, headers=auth)
                    self.assertEqual(code, 500)
                    self.assertFalse(body["ok"])
                    self.assertEqual(body["problems"], [body["error"]])
                    self.assertEqual(headers["Cache-Control"], "no-store")
                    self.assertEqual(headers["Connection"], "close")
                    for detail in (str(missing), "FileNotFoundError", "No such file"):
                        if allowed:
                            self.assertIn(detail, body["error"])
                        else:
                            self.assertNotIn(detail, json.dumps(body))

    def test_labels_use_the_desks_groups_and_describe_model_key_and_price_behavior(self):
        self.run_settings_fix_scenario("labels")

    def test_price_save_explains_immediate_historical_repricing_with_pending_key(self):
        self.run_settings_fix_scenario("saved-prices")

    def test_discard_confirms_unadded_provider_and_price_names(self):
        self.run_settings_fix_scenario("discard")

    def test_save_adds_pending_provider_and_price_names_and_keeps_refused_entries(self):
        self.run_settings_fix_scenario("pending-names")

    def test_cost_tasks_show_turns_when_they_have_runs(self):
        self.run_settings_fix_scenario("turns")

    def test_principal_usage_rest_not_waiting(self):
        for problem in ("", "usage limit rest"):
            for page in self.principal_layout_page(providers=[{"credit_since": 0, "problem": problem}],
                                                  scenario="principal-credit"):
                self.assertFalse(page["before"]["title"].startswith("("))
                self.assertEqual(page["before"]["pipeline"], "0")
                self.assertEqual(page["before"]["root"]["kids"][1]["attrs"]["id"], "status-picture")
                self.assertFalse(any("data-principal-provider" in n["attrs"]
                                     for n in self.page_nodes(page["before"]["root"])))
                self.assertEqual(page["settingsCount"], 0)

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_cost_page_periods_breakdowns_warnings_and_csv_round_trip(self):
        aggregate = {"tokens": 2345, "usd": 2.34, "unpriced_tokens": 345, "runs": 3, "turns": 9}
        row = {"day": "2026-10-21", "seat": "worker", "lane": "a,b", "task": 't"001',
               "provider": "provider\nnext", "model": "unpriced-engine", "in": 12, "out": 34,
               "cache_read": 56, "cache_write": 78, "usd": None, "priced_by": 'table,"manual"', "runs": 2, "turns": 3}
        report = {"days": 7, "total": {"tokens": 1234567, "usd": 12.34, "runs": 3, "turns": 9},
                  "by": {category: {name: aggregate} for category, name in (
                      ("seat", "helper:operator"), ("day", "2026-10-21"), ("model", "unpriced-engine"),
                      ("lane", "lane-a"), ("provider", "provider-p"), ("task", "t-cost"))},
                  "unpriced_models": ["unpriced-engine"], "coordinator_user": "auditor",
                  "coordinator_uncounted": "Coordinator records unavailable for auditor", "rows": [row]}
        harness = self.tmp / "cost-interactions-page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        columns = ["day", "seat", "lane", "task", "provider", "model", "in", "out", "cache_read", "cache_write",
                   "usd", "priced_by", "runs", "turns"]
        for language in ("en", "zh"):
            with self.subTest(language=language):
                result = subprocess.run(["node", str(harness), str(page), "cost-interactions", language],
                                        input=json.dumps({"/api/cost": report}), capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                output = json.loads(result.stdout)
                self.assertEqual({key: output[key] for key in ("periods", "breakdowns", "warnings", "recovery")},
                                 {"periods": True, "breakdowns": True, "warnings": True, "recovery": True})
                self.assertEqual(output["name"], "cost-30d.csv")
                self.assertEqual(list(csv.reader(io.StringIO(output["csv"]))),
                                 [columns, ["" if row[column] is None else str(row[column]) for column in columns]])

    def test_cost_csv_marks_formula_text_in_every_text_column(self):
        columns = ("day", "seat", "lane", "task", "provider", "model", "priced_by")
        rows = [{c: prefix + '1,"two"\nnext' for c in columns} for prefix in ("=", "+", "-", "@")]
        self.assertEqual([{c: row[c] for c in columns} for row in self.cost_csv_rows(rows)],
                         [{c: "'" + row[c] for c in columns} for row in rows])

    def test_cost_csv_marks_text_with_leading_whitespace_and_controls(self):
        values = [prefix + "=1+1" for prefix in (" ", "\t", "\r", "\n", "\x1f", "\x7f", " \t", "\u00a0")]
        values += ["\tplain", "\rplain", "\nplain"]
        self.assertEqual([row["model"] for row in self.cost_csv_rows([{"model": v} for v in values])],
                         ["'" + v for v in values])

    def test_cost_csv_keeps_numeric_and_ordinary_values(self):
        row = {"day": "2026-10-21", "seat": "worker", "lane": "", "task": None, "provider": 'a,"b"\rnext',
               "model": "-12", "priced_by": "price table", "in": -12, "out": 0, "cache_read": 34,
               "cache_write": 56, "usd": -0.25, "runs": 1, "turns": 2}
        self.assertEqual(self.cost_csv_rows([row]),
                         [{**{c: "" if v is None else str(v) for c, v in row.items()}, "model": "'-12"}])

    def test_cost_chart_bars_match_day_rows_for_each_period_in_both_languages(self):
        for language in ("en", "zh"):
            for days in (1, 7, 30):
                with self.subTest(language=language, days=days):
                    # Reverse the reply to check chronological bars without reordering the day table.
                    rows = {f"2026-10-{day:02}": {"tokens": day * 100, "usd": 0 if day == 2 else day * 0.25,
                                                 "unpriced_tokens": 0} for day in range(days, 0, -1)}
                    output = self.cost_chart_page(days, rows, language)
                    self.assertEqual(output["charts"], 1, "daily cost chart missing")
                    self.assertEqual(output["name"], "每日折算金额" if language == "zh" else "Daily estimated value")
                    self.assertEqual(len(output["bars"]), days)
                    self.assertEqual(output["plot"], f"grid-template-columns:repeat({days},minmax(0,1fr))")
                    maximum = max(row["usd"] for row in rows.values()) or 1
                    for bar, (day, row) in zip(output["bars"], sorted(rows.items())):
                        self.assertEqual(bar["label"], f"{day} · US${row['usd']:.2f}")
                        self.assertEqual(bar["title"], bar["label"])
                        height = float(re.search(r"height:([\d.]+)%", bar["style"])[1])
                        self.assertAlmostEqual(height, row["usd"] / maximum * 100)
                    self.assertEqual(output["table"], [[day, format(row["tokens"], ","), f"US${row['usd']:.2f}", ""]
                                                       for day, row in rows.items()])
                    self.assertEqual(output["order"], ["chart", "table"])
                    self.assertEqual(output["gets"][-1], f"/api/cost?days={days}")
                    self.assertEqual(sum(label["mobile"] for label in output["labels"]), min(3, days))
                    self.assertTrue(output["labels"][0]["mobile"] and output["labels"][-1]["mobile"])
                    for label in output["labels"]:
                        day = "2026-" + label["text"][:5]
                        self.assertEqual(label["text"], f"{day[5:]}US${rows[day]['usd']:.2f}")
                    if days == 30:
                        self.assertLess(len(output["labels"]), days)
                    # PAGE_HARNESS has no layout engine: verify shrinking tracks and mobile label thinning.
                    for rule in ("minmax(0,1fr)", ".cost-chart { min-width:0; max-width:100%;",
                                 ".cost-chart-bar { width:100%;", "@media (max-width:640px)",
                                 '.cost-chart-label:not([data-mobile="true"]) { display:none; }'):
                        self.assertIn(rule, output["css"])

    def test_cost_chart_last_label_has_width_and_does_not_wrap_in_both_languages(self):
        for language in ("en", "zh"):
            for days in (7, 30):
                with self.subTest(language=language, days=days):
                    rows = {f"2026-10-{day:02}": {"tokens": 100, "usd": 1.25, "unpriced_tokens": 0}
                            for day in range(1, days + 1)}
                    output = self.cost_chart_page(days, rows, language)
                    last = output["labels"][-1]
                    self.assertEqual(last["edge"], "last")
                    self.assertEqual(last["text"], f"10-{days:02}US$1.25")
                    # The harness cannot lay out text: require a right anchor, real width and no wrapping.
                    self.assertEqual(last["style"], "right:0")
                    rule = re.search(r"\.cost-chart-label\[data-edge=last\]\s*\{([^}]+)\}", output["css"])[1]
                    declarations = dict(part.strip().split(":", 1) for part in rule.split(";") if part.strip())
                    self.assertEqual(declarations["width"], "33%")
                    self.assertEqual(declarations["white-space"], "nowrap")
                    self.assertEqual(declarations["transform"], "none")

    def test_cost_chart_marks_days_with_unpriced_tokens_in_both_languages(self):
        unpriced = {"2026-10-20": {"tokens": 1200, "usd": 0, "unpriced_tokens": 1200}}
        mixed = {**unpriced, "2026-10-22": {"tokens": 3000, "usd": 1.75, "unpriced_tokens": 500}}
        for language in ("en", "zh"):
            for rows in (unpriced, mixed):
                with self.subTest(language=language, rows=len(rows)):
                    output = self.cost_chart_page(7, rows, language)
                    self.assertEqual(output["charts"], 1, "daily cost chart missing for unpriced usage")
                    self.assertEqual(len(output["bars"]), 1 if len(rows) == 1 else 3)
                    warning = "token 没价目" if language == "zh" else "tokens without a price"
                    bars_by_day = {bar["label"][:10]: bar for bar in output["bars"]}
                    for day, row in rows.items():
                        bar = bars_by_day[day]
                        self.assertIn(f"{day} · US${row['usd']:.2f}", bar["label"])
                        self.assertIn(warning, bar["label"])
                        self.assertIn(format(row["unpriced_tokens"], ","), bar["label"])
                        self.assertIn("unpriced", bar["tone"].split())
                        self.assertEqual(bar["title"], bar["label"])
                    self.assertIn(warning, output["text"])
                    self.assertEqual([row[-1] for row in output["table"]],
                                     [format(row["unpriced_tokens"], ",") for row in rows.values()])
                    self.assertIn("height:0%", output["bars"][0]["style"])

    def test_cost_chart_empty_period_in_both_languages(self):
        for language in ("en", "zh"):
            with self.subTest(language=language):
                output = self.cost_chart_page(30, {}, language)
                self.assertEqual(output["charts"], 1, "empty period has no daily chart state")
                self.assertEqual(output["bars"], [])
                self.assertEqual(output["labels"], [])
                self.assertEqual(output["table"], [])
                self.assertIn("这段时间还没有用量" if language == "zh" else "No usage in this period", output["text"])

    # -- cost across tries ---------------------------------------------------------------------------------------
    def test_cost_counts_every_try_of_a_task_and_the_run_before_a_resume_once(self):
        conf = self.tmp / "conf"
        s = self.desk.settings()
        s["providers"]["claude"]["config_dir"] = str(conf)
        self.desk.save_settings(s)
        self.net_lane("econnreset", 1)
        s = self.desk.settings()
        s["lanes"]["a"]["env"]["FAKE_NET_USAGE"] = "1"  # the dropped try used tokens: 42
        self.assertEqual(self.desk.save_settings(s), [])
        tid = self.desk.new_task("Add hello.txt")
        # an earlier hansa serve started its worker and stopped before it recorded it: the run before the resume
        rec = conf / "projects" / "-work" / "lost-sid.jsonl"
        rec.parent.mkdir(parents=True)
        rec.write_text(json.dumps({"type": "assistant", "message": {"id": "m1", "model": "claude-x",
                                   "usage": {"input_tokens": 500, "output_tokens": 50}}}) + "\n")
        self.desk.update(tid, state="running", phase="starting", lane="a", provider="claude", launch="lost-sid",
                         session_id="lost-sid", started=time.time(), model_asked="claude-x")
        d = Dispatcher(self.desk)
        m = self.settle(d, tid)
        self.assertEqual(m["state"], "done", m)
        self.assertEqual([r["usage"]["claude-x"]["in"] for r in m["earlier_runs"]], [500])
        [a] = m["attempts"]
        self.assertEqual((a["kind"], a["usage"]["claude-x"]["in"], a["turns"]), ("network", 40, 3))
        self.assertEqual(list(m["usage"]), ["claude-haiku-4-5-20251001"])  # the last run's own: not the earlier ones
        rep = cost.report(self.desk, 1)
        total = 550 + 42 + 6300
        self.assertEqual(rep["total"]["tokens"], total)
        task = rep["by"]["task"][tid]
        self.assertEqual((task["tokens"], task["runs"], task["turns"]), (total, 3, 6))
        for key in ("day", "seat", "lane", "task", "model", "provider"):
            self.assertEqual(sum(v["tokens"] for v in rep["by"][key].values()), total, key)
        self.assertEqual(views.status(self.desk)["last_24h"]["worker_tokens"], total)
        out = self.hansa("cost", "--days", "1", "--by", "task")
        self.assertIn(f"{total:,}", out)
        self.assertIn("3 run(s), 6 turn(s)", out)
        # looked at again (another restart, another round): nothing is counted twice
        from hansa import run
        self.assertEqual(run.keep_lost_run(self.desk, self.desk.meta(tid)), {})
        self.desk.update(tid, launch="lost-sid", session_id="lost-sid")
        self.assertEqual(run.keep_lost_run(self.desk, self.desk.meta(tid)), {})
        d.tick()
        self.assertEqual(cost.report(self.desk, 1)["total"]["tokens"], total)

    @probe_minutes(0)
    def test_cost_counts_a_resumed_run_and_the_tries_around_it_once(self):
        from hansa import run, run_results
        # resumed, and the resumed run ends without its totals: its part of the session record, after the resume
        m = self.resumed_tries(FAKE_RESUME_NO_TOTALS="1")
        self.assertTrue(m["resumed"])
        self.assertEqual((m["usage"]["mimo-x"]["in"], m["usage"]["mimo-x"]["out"]), (300 + 10, 60 + 5))
        self.assertEqual(self.counted(m), (310, 310))
        # resumed, the resumed run drops its connection: queued again, a new session, resumed in its turn
        m = self.resumed_tries(FAKE_RESUMED=str(self.tmp / "r1.jsonl"), FAKE_RESUME_DROP=str(self.tmp / "dropped"))
        [a] = m["attempts"]
        self.assertEqual((a["kind"], a["usage"]["mimo-x"]["in"]), ("network", 300))  # the dropped run counted nothing
        self.assertEqual(m["usage"]["mimo-x"]["in"], 310)
        self.assertEqual(self.counted(m), (610, 610))
        self.assertIn("(2 runs, every try)", views.show_text(self.desk, m["id"]))
        # resumed, the resumed run hits the provider's usage limit: queued again without a try, resumed in its turn
        m = self.resumed_tries(FAKE_RESUME_LIMIT=str(self.tmp / "limited"))
        [a] = m["attempts"]
        self.assertEqual((a["kind"], a["usage"]["mimo-x"]["in"], a["turns"]), ("limit", 310, 5 + 1))
        self.assertEqual(self.counted(m), (620, 620))
        self.assertEqual(cost.report(self.desk, 1)["by"]["task"][m["id"]]["runs"], 2)
        # a run lost as it started is kept by its launch: a kept try of the same session but another launch is not it
        sid = "s-same"
        m = {**m, "state": "running", "phase": "starting", "launch": sid, "session_id": sid, "resumed": None,
             "attempts": [{**a, "session_id": sid, "launch": "s-earlier"}], "earlier_runs": []}
        with unittest.mock.patch.object(run_results, "usage_from_record", lambda home, s_, after=0: {"mimo-x": {"in": 1}}):
            self.assertEqual(run.keep_lost_run(self.desk, m)["earlier_runs"][0]["launch"], sid)
            m["attempts"][0]["launch"] = sid
            self.assertEqual(run.keep_lost_run(self.desk, m), {})

    # -- the coordinator's turns end with API errors (notify.Turns) --------------------------------------------------
    def test_turns_max_output_tokens_is_posted_again_once_saying_go_on(self):
        turns = self.turns_after_a_post()
        rec = self.turn(self.T0, error=notify.TURN_LONG, last_ok=self.T0 - 200)
        repost, cases = turns.tick(self.T0 + 30, rec, "idle", self.T0 + 20, 30)
        self.assertEqual((repost["why"], repost["go_on"], cases), ("long", True, []))
        self.assertTrue(notify.repost_text("/d", repost).endswith("\n- t0001 done: Add a\ngo on"))
        turns.went(self.T0 + 31, "long")
        self.assertEqual(self.at_minutes(turns, rec, [1, 5]), [])
        again = self.turn(self.T0 + 200, error=notify.TURN_LONG, since=self.T0, fails=2)
        self.assertEqual(self.at_minutes(turns, again, [4, 10]), [(4, None, ["turn"])])
        with self.subTest("the next failure is another: as that one's"):
            turns = self.turns_after_a_post()
            turns.tick(self.T0 + 30, rec, "idle", self.T0 + 20, 30)
            turns.went(self.T0 + 31, "long")
            other = self.turn(self.T0 + 200, since=self.T0, fails=2)
            self.assertEqual(self.at_minutes(turns, other, [4, 10, 29]), [(10, "wait", [])])

    # -- what an alert asks of the principal, who reads it on a phone in the alert language ---------------------------
    def test_cost_turns_heads_each_session_once_marks_a_turn_cut_by_since_and_takes_no_by(self):
        conf = self.tmp / "conf"
        proj = conf / "projects" / cost.slug(self.desk.root)
        proj.mkdir(parents=True)
        t0 = time.time() - 3600

        def at(n):
            return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t0 + n * 60))

        def turn(n, mid):
            usage = {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 100,
                     "cache_creation_input_tokens": 0}
            return [{"type": "user", "timestamp": at(n), "origin": {"kind": "human"},
                     "message": {"role": "user", "content": "hi"}},
                    {"type": "assistant", "timestamp": at(n), "message": {"id": mid, "model": "claude-opus-5",
                                                                         "content": [], "usage": usage}}]
        cut = turn(0, "a0") + [{**turn(10, "a1")[1], "message": {**turn(10, "a1")[1]["message"], "usage": {
            "input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 5000, "cache_creation_input_tokens": 0}}}]
        for name, lines in (("aaaaaaaa-1", cut + turn(20, "a2")), ("bbbbbbbb-1", turn(15, "b1") + turn(25, "b2"))):
            (proj / f"{name}.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n")
        s = self.desk.settings()
        s["providers"]["claude"]["config_dir"] = str(conf)
        self.assertEqual(self.desk.save_settings(s), [])
        rep = cost.turns(self.desk, 1, since=t0 + 5 * 60)  # the first turn started before, its second step after
        self.assertEqual([(t["session"][:1], t["before_window"], t["length"]) for t in rep["turns"]],
                         [("a", True, 5001), ("b", False, 101), ("a", False, 101), ("b", False, 101)])
        text = views.cost_turns_text(rep)
        self.assertEqual((text.count("session aaaaaaaa"), text.count("session bbbbbbbb")), (1, 1))
        lines = text.splitlines()
        a, b = lines.index("session aaaaaaaa"), lines.index("session bbbbbbbb")
        self.assertEqual(b - a, 3)  # a's two turns under its heading, then b's
        self.assertIn("(from before the window: its steps, worth and length from its first step in it)", lines[a + 1])
        self.assertNotIn("before the window", lines[a + 2])
        with self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "cost", "--turns", "--by", "lane"])
        self.assertIn("--turns lists the coordinator's turns session by session", str(e.exception))
