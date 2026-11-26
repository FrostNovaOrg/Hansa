"""What the verification of the failure kinds and the check found: the kind is told from the run's final error alone,
a reset time the quota command gives that Python cannot hold is no time, a quota command that answers a status
other than SUCCESS has failed, and srt's settings lie where nothing that runs in srt can rewrite them."""
import json
import os
import time

from .agykit import MODEL, Scratch, hansa_run, shim
from . import test_check  # its Check.given, not its class: that would run its tests here too
from .test_errors import (DROPPED, NOT_SIGNED_IN, QUOTA, SAFETY, agy_error, exit_with, iso, result, stderr,
                          usage_answer)

EOF_LINE = ('API error (attempt 1): request failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:'
            'streamGenerateContent?alt=sse": EOF')
UNHELD = ("0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00")  # outside what Python's dates hold


def unheld_usage(at):
    return usage_answer({"Gemini Models": [(0, at), (0.5, at)]})


class FinalError(Scratch):
    def answer(self, *events):
        run, code = self.run_worker(self.fixture(*events, base=None))
        self.assertEqual((code, run["subtype"], run["is_error"]), (1, "error_during_execution", True))
        return run

    def plain(self, run):
        self.assertTrue(run["result"].startswith("Antigravity: "), run["result"])
        self.assertEqual((hansa_run.unusable_reason(run, self.err), hansa_run.network_reason(run, self.err),
                          hansa_run.safety_stopped(run)), (("", ""), "", False), run["result"])
        for k in ("api_error_status", "stop_reason", "login_hint"):
            self.assertNotIn(k, run)

    def test_a_retried_eof_then_a_plain_final_error_is_plain(self):
        run = self.answer(stderr(EOF_LINE), result(status="ERROR", error="the plan file is missing"), exit_with(1))
        self.plain(run)
        self.assertEqual(run["result"], "Antigravity: the plan file is missing")

    def test_an_attempt_blocked_by_safety_then_a_plain_final_error_is_plain(self):
        run = self.answer(stderr("A response attempt was blocked by content safety filters"),
                          result(status="ERROR", error="the plan file is missing"), exit_with(1))
        self.plain(run)

    def test_a_final_safety_error_is_a_safety_stop(self):
        run = self.answer(*SAFETY)
        self.assertEqual(run["stop_reason"], "content_filter")
        self.assertTrue(hansa_run.safety_stopped(run))

    def test_a_final_eof_in_the_result_is_network(self):
        run = self.answer(stderr(EOF_LINE), result(status="ERROR", error=EOF_LINE[EOF_LINE.index("request"):]),
                          exit_with(1))
        self.assertEqual(hansa_run.network_reason(run, self.err),
                         "the connection to the provider failed (Connection dropped)")
        run = self.answer(*DROPPED)  # stderr alone: the last attempt's line
        self.assertEqual(hansa_run.network_reason(run, self.err),
                         "the connection to the provider failed (Connection dropped)")

    def test_earlier_words_of_other_kinds_decide_nothing(self):
        earlier = [stderr(x) for x in ("  the tool said: authentication required", "weekly limit of the test API",
                                       "curl: status code 500 from localhost", "the build timed out once",
                                       "You have exhausted your quota on this model.")]
        for final in (result(status="ERROR", error="the plan file is missing"), stderr("error: the plan file is missing")):
            with self.subTest(final=final):
                self.plain(self.answer(*earlier, final, exit_with(1)))

    def test_not_signed_in_is_still_a_lost_sign_in(self):
        run = self.answer(*NOT_SIGNED_IN)
        self.assertEqual(hansa_run.unusable_reason(run, self.err)[0], "login")
        self.assertEqual(shim.final_error({"error": "authentication failed or timed out"}, ""),
                         "authentication failed or timed out")

    def test_the_final_error_of_each_shape(self):
        self.assertEqual(shim.final_error(None, "x\nerror: one\nmore\nerror: two\nAPI error (attempt 2): z\n"),
                         "error: two")
        self.assertEqual(shim.final_error(None, "x\nAPI error (attempt 1): a\nAPI error (attempt 2): b\n"),
                         "API error (attempt 2): b")
        self.assertEqual(shim.final_error(None, 'error: invalid model selection (x): y\nAvailable models:\n  a  A\n'),
                         "error: invalid model selection (x): y")
        self.assertEqual(json.loads(shim.final_error(None, 'error: x\nAGY_ERROR: {"status":"UNAVAILABLE"}\n')),
                         {"status": "UNAVAILABLE"})
        self.assertEqual(shim.final_error(None, "just a log line\n"), "")


class UnheldResetTime(Scratch):
    def test_a_run_answers_429_without_a_time(self):
        for at in UNHELD:
            with self.subTest(reset_time=at):
                self.fake["usage"] = self.made("usage.jsonl", unheld_usage(at))
                run, code = self.run_worker(self.fixture(*QUOTA, base=None))
                self.assertNotIn("Traceback", self.err)
                self.assertEqual((code, run["api_error_status"]), (1, 429), run["result"])
                self.assertNotIn("resets_at", run["result"])

    def test_a_check_answers_429_without_a_time(self):
        for at in UNHELD:
            with self.subTest(reset_time=at):
                test_check.Check.given(self, usage=unheld_usage(at))
                run, code = self.run_check()
                self.assertNotIn("Traceback", self.err)
                self.assertEqual((code, run["api_error_status"]), (1, 429), run["result"])
                self.assertEqual(run["result"], "API Error: 429 usage limit reached (Antigravity: the quota of "
                                                "Gemini Models is used up)")

    def test_nothing_the_quota_command_prints_raises(self):
        for at in (*UNHELD, None, 12, [], {"a": 1}, "", "2026-13-40T00:00:00Z"):
            self.assertEqual(shim.unix_time(at), 0, at)
        for usage in (None, [], {"command": []}, {"command": {"data": []}}, {"command": {"data": {"groups": [1]}}},
                      {"command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [1, {"x": 1}]}]}}}):
            self.assertEqual(shim.quota_left(usage, MODEL), (False, None), usage)


class QuotaStatusNotSuccess(Scratch):
    ERROR = {"status": "ERROR", "num_turns": 0, "error": "usage is not available right now"}

    def test_a_check_does_not_answer_ok(self):
        test_check.Check.given(self, usage=self.ERROR)
        run, code = self.run_check()
        self.assertEqual((code, run["is_error"]), (1, True), run["result"])
        self.assertNotEqual(run["result"], "OK")
        self.assertEqual(run["result"], "Antigravity: usage is not available right now")
        self.assertEqual(len(self.calls("agy")), 1, "agy models is not run")

    def test_a_check_with_a_status_and_no_words(self):
        test_check.Check.given(self, usage={"status": "ERROR"})
        run, code = self.run_check()
        self.assertEqual(run["result"], "Antigravity: agy's quota command answered with status ERROR (exit 0)")

    def test_a_runs_usage_limit_has_no_time(self):
        t = int(time.time()) + 3600
        self.fake["usage"] = self.made("usage.jsonl", {**usage_answer({"Gemini Models": [(0, iso(t))]}),
                                                       "status": "ERROR"})
        run, code = self.run_worker(self.fixture(*QUOTA, base=None))
        self.assertEqual((code, run["api_error_status"]), (1, 429))
        self.assertNotIn("resets_at", run["result"])
        self.assertEqual(len(self.calls("agy")), 2, "the quota command was run")


class SettingsOutOfReach(Scratch):
    def assert_out_of_reach(self, call):
        path = call["settings_file"]
        for grant in call["settings"]["filesystem"]["allowWrite"]:
            for spelling in shim.both([path]):
                self.assertFalse(shim.under(spelling, grant), f"{path} is under {grant}")

    def test_a_checks_settings_file(self):
        test_check.Check.given(self)
        run, code = self.run_check()
        self.assertEqual((code, run["result"]), (0, "OK"), self.err)
        calls = self.calls("srt")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["settings_file"], calls[1]["settings_file"])
        for c in calls:
            self.assert_out_of_reach(c)
        self.assertFalse(os.path.exists(calls[0]["settings_file"]), "removed with the check's folder")

    def test_a_runs_settings_file_the_quota_command_reads_again(self):
        self.fake["usage"] = self.made("usage.jsonl", usage_answer({"Gemini Models": [(0, iso(int(time.time()) + 60))]}))
        run, code = self.run_worker(self.fixture(*QUOTA, base=None))
        self.assertEqual(run["api_error_status"], 429)
        calls = self.calls("srt")
        self.assertEqual(len(calls), 2)
        for c in calls:
            self.assert_out_of_reach(c)
        self.assertFalse(os.path.exists(calls[0]["settings_file"]), "removed after the run")

    def test_no_folder_out_of_reach(self):
        with self.assertRaises(OSError):
            shim.settings_file({"filesystem": {"allowWrite": ["/"]}}, str(self.tmp))


assert agy_error  # the shapes test_errors builds
