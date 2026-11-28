"""Every end that is not a success is an error answer: of a kind hansa tells apart (a lost sign-in, an unknown model,
a usage limit, credit, a safety stop, a dropped connection) in the fields and sentences the Codex shim gives for the
same kind, else in agy's own words; and thinking tokens in the usage."""
import importlib.util
import json
import shlex
import signal
import time
from datetime import datetime, timezone

from .agykit import FAKES, MODEL, REPO, Scratch, hansa_run, shim, wait_for
from .test_stop import INIT, text, tool

# The Codex shim, loaded here only to compare: the adapter itself imports nothing of it
_spec = importlib.util.spec_from_file_location("codex_shim_compared",
                                               REPO.parent / "codex" / "shim" / "hansa_codex_shim.py")
codex = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(codex)


def agy_error(**fields) -> dict:
    return {"fake": "stderr", "text": "AGY_ERROR: " + json.dumps(fields)}


def result(**fields) -> dict:
    return {"event": "result", "result": {"conversation_id": "8bfc5a1a-0000-4000-8000-000000000001", **fields}}


def exit_with(code) -> dict:
    return {"fake": "exit", "code": code}


def stderr(text) -> dict:
    return {"fake": "stderr", "text": text}


def iso(t: int) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def usage_answer(groups) -> dict:
    """The quota command's answer (measured shape): `groups` {name: [(remaining_fraction, reset_time), ...]}."""
    return {"status": "SUCCESS", "num_turns": 0, "command": {"name": "usage", "data": {"description": "Usage", "groups": [
        {"name": name, "description": "…", "buckets": [
            {"id": f"b{i}", "name": "Five Hour Limit Remaining" if i == 0 else "Weekly Limit Remaining",
             "window": "5h" if i == 0 else "weekly", "remaining_fraction": left, "reset_time": at}
            for i, (left, at) in enumerate(buckets)]} for name, buckets in groups.items()]}}}


NONE = "1970-01-01T00:00:00Z"

# agy's failures (measured unless the shim says documented), each with Codex's words for the same kind
NOT_SIGNED_IN = (stderr("Error: authentication required. Run 'agy' to log in, then retry."),
                 stderr("error: authentication failed or timed out"),
                 result(status="ERROR", error="authentication failed or timed out", finished_reason="error"),
                 exit_with(1))
UNKNOWN_MODEL = (stderr('error: invalid model selection (--model "gemini-no-such-model" --effort ""): model '
                        "gemini-no-such-model is not recognized as a known model or custom model in settings"),
                 stderr("Available models:"), stderr("  gemini-4-neon-high       Gemini 4 Neon (High)"),
                 stderr("  gemini-3.8-flash-low     Gemini 3.8 Flash (Low)"), exit_with(1))
CONFLICT = (stderr('invalid model selection (--model "gemini-3.8-flash-low" --effort "high"): --model '
                   "gemini-3.8-flash-low conflicts with --effort=high"), exit_with(1))
NO_LEVEL = (stderr('error: invalid model selection (--model "gemini-3.8-flash" --effort "max"): gemini-3.8-flash has '
                   'no "max" effort (available: low, medium, high)'), exit_with(1))
QUOTA = (agy_error(short_error="You have exhausted your quota on this model.", status="RESOURCE_EXHAUSTED", code=429,
                   retryable=False, error_number=8), exit_with(3))
CREDIT = (agy_error(short_error="You have reached your spend cap for this billing period.",
                    status="FAILED_PRECONDITION", code=402, retryable=False), exit_with(3))
PREPAID = (agy_error(short_error="Your prepaid balance is used up.", status="FAILED_PRECONDITION", retryable=False),
           exit_with(3))
SAFETY = (agy_error(short_error="The response was blocked by content safety filters.", status="INVALID_ARGUMENT",
                    retryable=False), exit_with(3))
DROPPED = (stderr('API error (attempt 1): request failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:'
                  'streamGenerateContent?alt=sse": EOF'), exit_with(1))
TIMEOUT = (agy_error(short_error="print timeout after 20s (2 tasks running)", status="DEADLINE_EXCEEDED",
                     retryable=False, reason="print_timeout", tasks=[]),
           result(status="ERROR", finished_reason="print_timeout"), exit_with(3))
SERVER = (agy_error(short_error="backend error", status="UNAVAILABLE", code=503, retryable=True), exit_with(3))
CAPACITY = (agy_error(short_error="No capacity available for model gemini-4-neon-high", status="RESOURCE_EXHAUSTED",
                      reason="MODEL_CAPACITY_EXHAUSTED", code=503, retryable=True), exit_with(3))
REFUSED_HOST = (stderr('error: Eligibility check failed: Get "https://www.googleapis.com/oauth2/v2/userinfo": Forbidden'),
                exit_with(1))
REFUSED_POST = (stderr('error: Eligibility check failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:'
                       'loadCodeAssist": Forbidden'), exit_with(1))
INTERRUPTED = (stderr("error: interrupted"), result(status="ERROR", finished_reason="interrupted"), exit_with(1))


class Errors(Scratch):
    def failed(self, *events, argv=None, plain=True):
        run, code = self.run_worker(self.fixture(*events, base=None) if events and not isinstance(events[0], str)
                                    else events[0], argv=argv)
        self.assertEqual((code, run["subtype"], run["is_error"]), (1, "error_during_execution", True))
        self.assertEqual(run["session_id"], self.sid)
        if plain:
            self.assertTrue(run["result"].startswith("Antigravity: "), run["result"])
            self.assertEqual(self.readings(run), (("", ""), "", False), run["result"])
        return run

    def readings(self, run, err=None):
        """How hansa reads the answer: (unusable_reason, network_reason, safety_stopped)."""
        err = self.err if err is None else err
        return (hansa_run.unusable_reason(run, err), hansa_run.network_reason(run, err), hansa_run.safety_stopped(run))

    def answer_with_notice(self, message, notice, ending):
        first = "Checking the fixture." if ending == "provider error" else message
        events = [INIT, text(1, first), text(2, "I checked the fixture."), tool(3, command="git status")]
        if ending == "turn ceiling":
            events.append(tool(4, command="git status"))
        if ending == "provider error":
            events.extend((result(status="ERROR", error=notice), exit_with(1)))
        if ending == "time limit":
            events.append({"fake": "pause", "name": "after-tool"})
        fixture = self.fixture(*events, base=None)

        if ending == "time limit":
            p = self.start(fixture)
            try:
                self.assertTrue(wait_for((self.root / "paused-after-tool").exists, timeout=20),
                                "agy did not finish replaying its fixture")
            finally:
                p.terminate()  # the signal hansa sends at the time limit
                out, err = p.communicate(timeout=20)
            self.err = err.decode(errors="replace")
            self.assertEqual(p.returncode, 128 + signal.SIGTERM, self.err)
            run = json.loads(out)
        else:
            argv = self.worker_argv(max_turns=1) if ending == "turn ceiling" else None
            run, code = self.run_worker(fixture, argv=argv)
            self.assertEqual(code, 1, self.err)
        subtype = "error_max_turns" if ending == "turn ceiling" else "error_during_execution"
        self.assertEqual((run["subtype"], run["is_error"]), (subtype, True), run)
        if ending != "provider error":
            self.assertTrue(run["result"].startswith(message), run["result"])
        return run

    def test_safety_notice_in_the_report_or_from_the_provider(self):
        notice = "The provider's safeguards flagged this message. The response was blocked by content safety filters."
        for ending in ("turn ceiling", "time limit", "provider error"):
            with self.subTest(ending=ending):
                run = self.answer_with_notice(notice, notice, ending)
                if ending != "provider error":
                    self.assertIsNotNone(hansa_run.SAFETY_NOTICE.match(run["result"]))
                self.assertEqual(hansa_run.safety_stopped(run), ending == "provider error", run["result"])

    def test_usage_limit_in_the_report_or_from_the_provider(self):
        notice = "Usage limit reached: quota exhausted for this model."
        for ending in ("turn ceiling", "time limit", "provider error"):
            with self.subTest(ending=ending):
                run = self.answer_with_notice(f'The fixture says "{notice}"', notice, ending)
                reason = ("quota", "out of quota (HTTP 429)") if ending == "provider error" else ("", "")
                self.assertEqual(hansa_run.unusable_reason(run, self.err), reason, run["result"])

    def like_codex(self, run, codex_text):
        """The answer has the fields Codex's has for the same kind, the same sentence before agy's words, and hansa
        reads both alike."""
        theirs = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                  **codex.classify(codex_text, str(self.home), "codex")}
        mine = {k: v for k, v in run.items() if k in theirs or k in ("api_error_status", "stop_reason", "login_hint")}
        self.assertEqual(set(mine), set(theirs), run["result"])
        for k in ("api_error_status", "stop_reason"):
            self.assertEqual(mine.get(k), theirs.get(k), k)
        self.assertEqual(run["result"].removeprefix("Antigravity: ").split(" (")[0],
                         theirs["result"].removeprefix("Codex: ").split(" (")[0])
        kind, why = hansa_run.unusable_reason(run, "")
        their_kind, their_why = hansa_run.unusable_reason(theirs, "")
        self.assertEqual(kind, their_kind, run["result"])
        if kind != "login":  # a sign-in's reason names each adapter's own command
            self.assertEqual(why, their_why)
        self.assertEqual(hansa_run.network_reason(run, ""), hansa_run.network_reason(theirs, ""))
        self.assertEqual(hansa_run.safety_stopped(run), hansa_run.safety_stopped(theirs))
        return run

    def test_not_signed_in_is_a_lost_sign_in(self):
        run = self.like_codex(self.failed(*NOT_SIGNED_IN, plain=False), "Not logged in")
        login = f"HOME={shlex.quote(str(self.home))} {shlex.quote(str(FAKES / 'agy'))}"
        self.assertEqual(run["login_hint"], f"sign in again with `{login}`, which opens agy for signing in")
        self.assertEqual(run["result"], "Not logged in (Antigravity: authentication failed or timed out); "
                                        + run["login_hint"])
        self.assertEqual(self.readings(run), (("login", f"not logged in; {run['login_hint']}"), "", False))
        self.assertNotIn("/login", run["result"])

    def test_not_signed_in_from_stderr_alone(self):
        run = self.failed("not_signed_in.jsonl", plain=False)
        self.assertEqual(hansa_run.unusable_reason(run, self.err)[0], "login")
        self.assertNotIn("antigravity_conversation_id", run)

    def test_an_unknown_model_is_not_available(self):
        run = self.like_codex(self.failed(*UNKNOWN_MODEL, plain=False), "Unknown model: example")
        self.assertEqual(run["result"], "API Error: 404 the model is not available (Antigravity: invalid model "
                                        'selection (--model "gemini-no-such-model" --effort ""): model '
                                        "gemini-no-such-model is not recognized as a known model or custom model in "
                                        "settings)")
        self.assertNotIn("Available models", run["result"])
        self.assertEqual(self.readings(run), (("model", "the provider does not know the model"), "", False))

    def test_a_level_the_model_has_not_is_a_plain_failure(self):
        run = self.failed(*NO_LEVEL)
        self.assertEqual(run["result"], 'Antigravity: invalid model selection (--model "gemini-3.8-flash" --effort '
                                        '"max"): gemini-3.8-flash has no "max" effort (available: low, medium, high)')

    def test_a_level_against_the_model_names_is_a_plain_failure(self):
        run = self.failed(*CONFLICT)
        self.assertIn("gemini-3.8-flash-low conflicts with --effort=high", run["result"])

    def test_a_refused_host_is_a_plain_failure_naming_it(self):
        for events, host in ((REFUSED_HOST, "www.googleapis.com"), (REFUSED_POST, "daily-cloudcode-pa.googleapis.com")):
            with self.subTest(host=host):
                run = self.failed(*events)
                self.assertTrue(run["result"].startswith(f"Antigravity: the sandbox refused agy the host {host}, "),
                                run["result"])
                self.assertIn("the adapter's host list", run["result"])
                self.assertIn("the lane's network list lacks it", run["result"])

    def test_quota_used_up_is_a_usage_limit(self):
        run = self.like_codex(self.failed(*QUOTA, plain=False), "You've hit your usage limit.")
        self.assertEqual(run["result"], "API Error: 429 usage limit reached (Antigravity: You have exhausted your "
                                        "quota on this model.)")
        self.assertEqual(hansa_run.unusable_reason(run, self.err), ("quota", "out of quota (HTTP 429)"))

    def test_spend_cap_and_prepaid_balance_are_credit(self):
        for events in (CREDIT, PREPAID):
            with self.subTest(said=events[0]["text"]):
                run = self.like_codex(self.failed(*events, plain=False), "Your workspace is out of credits.")
                self.assertEqual(hansa_run.unusable_reason(run, self.err), ("credit", "credit balance too low"))
                self.assertTrue(run["result"].startswith("API Error: 402 credit balance too low (Antigravity: "))

    def test_a_safety_block_is_a_safety_stop(self):
        step = {"event": "step_update", "step_update": {
            "step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command"}}
        run = self.like_codex(self.failed(step, *SAFETY, plain=False), "flagged for possible cybersecurity risk")
        self.assertEqual(run["result"], "Antigravity: the provider's safety check stopped the run (blocked by "
                                        "content safety filters)")
        self.assertEqual(run["num_turns"], 1)
        self.assertEqual(run["stop_reason"], "content_filter")
        self.assertTrue(hansa_run.safety_stopped(run))

    def test_a_dropped_connection_is_network(self):
        run = self.like_codex(self.failed(*DROPPED, plain=False), "stream disconnected before completion: x")
        self.assertEqual(self.readings(run),
                         (("", ""), "the connection to the provider failed (Connection dropped)", False))

    def test_a_timeout_is_network(self):
        for events in (TIMEOUT, ("deadline.jsonl",), ("deadline_no_error.jsonl",)):
            with self.subTest(events=events):
                run = self.like_codex(self.failed(*events, plain=False), "error sending request for url")
                self.assertEqual(self.readings(run),
                                 (("", ""), "the connection to the provider failed (Connection error)", False))
        self.assertEqual(run["result"], "API Error: Connection error (Antigravity: model call timed out)")

    def test_a_server_error_is_network(self):
        run = self.like_codex(self.failed(*SERVER, plain=False), "unexpected status 503 Service Unavailable")
        self.assertEqual(self.readings(run), (("", ""), "the provider had a server error (HTTP 503)", False))

    def test_no_capacity_is_network(self):
        run = self.like_codex(self.failed(*CAPACITY, plain=False), "Selected model is at capacity")
        self.assertEqual(self.readings(run), (("", ""), "the provider was overloaded (HTTP 529)", False))

    def test_interrupted_is_a_plain_failure(self):
        run = self.failed(*INTERRUPTED)
        # the last lines of stderr: a system's python may write its own notes before agy's words
        self.assertTrue(run["result"].endswith("error: interrupted"), run["result"])

    def test_denied_actions_at_exit_0_are_a_failure(self):
        denied = [{"tool": "run_command", "command": "rm -rf /"}, "write_file: /etc/hosts"]
        run = self.failed(result(status="SUCCESS", response="Did what I could.", denied_actions=denied, num_turns=1),
                          exit_with(0))
        self.assertTrue(run["result"].startswith("Antigravity: agy refused 2 action(s) the run asked for: "),
                        run["result"])
        self.assertIn('"command": "rm -rf /"', run["result"])
        self.assertIn("write_file: /etc/hosts", run["result"])
        self.assertTrue(run["result"].endswith("\n\nDid what I could."))
        self.assertEqual(run["antigravity_conversation_id"], "8bfc5a1a-0000-4000-8000-000000000001")

    def test_a_task_failure_is_neither(self):
        run = self.failed("exit_1_after_success.jsonl")
        self.assertTrue(run["result"].endswith("crashed late"), run["result"])

    def test_a_tool_only_error_keeps_its_diagnostic_and_steps(self):
        step = {"event": "step_update", "step_update": {
            "step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "write_to_file",
            "tool_info": {"parameters": {"TargetFile": "not logged in.txt"}}}}
        run = self.failed(step, result(status="ERROR", error="the plan file is missing"), exit_with(1))
        self.assertEqual(run["result"], "Antigravity: the plan file is missing\n\nRecent tool steps\n"
                                       "- write_to_file: not logged in.txt")

    def test_success_with_an_empty_response_is_an_error(self):
        run = self.failed("empty_response.jsonl")
        self.assertIn("run ended with no output", run["result"])
        self.assertIn(MODEL, run["modelUsage"])

    def test_status_error_with_a_response_at_exit_0_is_an_error(self):
        # agy's own time limit (print_timeout): a timeout, as any other
        run = self.failed("status_error_with_response.jsonl", plain=False)
        self.assertEqual(run["result"], "API Error: Connection error (Antigravity: print timeout)")

    def test_words_when_agy_said_nothing(self):
        self.assertEqual(shim.error_words(None, "", ["not json", "nor this"]), "not json\nnor this")
        self.assertEqual(shim.error_words({"error": {"message": "boom"}}, "AGY_ERROR: x", []), "boom")
        self.assertEqual(shim.error_words(None, "AGY_ERROR: not json\n", []), "not json")
        self.assertEqual(shim.error_words(None, "", []), "")

    def test_agy_error_handles_deeply_nested_json(self):
        deep = "[" * 100000 + "]" * 100000
        self.assertEqual(shim.agy_error(f"AGY_ERROR: {deep}\n"), {})

    def test_error_words_handles_deeply_nested_json(self):
        deep = "[" * 100000 + "]" * 100000
        self.assertEqual(shim.error_words(None, f"AGY_ERROR: {deep}\n", []), deep)

    def test_the_login_hint_quotes_the_home_and_agy(self):
        hint = shim.login_failure("x", "/a home/with 'quotes'", "/bin dir/agy")["login_hint"]
        command = hint.split("`")[1]
        self.assertEqual(shlex.split(command), ["HOME=/a home/with 'quotes'", "/bin dir/agy"])


class QuotaReset(Scratch):
    """A usage limit's reset, from agy's quota command run in the run's own sandbox."""

    def limited(self, usage=None, model=MODEL):
        if usage is not None:
            self.fake["usage"] = str(self.made("usage.jsonl", usage))
        run, code = self.run_worker(self.fixture(*QUOTA, base=None), argv=self.worker_argv(model=model))
        self.assertEqual((code, run["api_error_status"]), (1, 429), run["result"])
        self.assertEqual(hansa_run.unusable_reason(run, self.err)[0], "quota")
        return run

    def test_the_empty_bucket_gives_the_time(self):
        t = int(time.time()) + 3 * 3600
        run = self.limited(usage_answer({"Gemini Models": [(0, iso(t)), (0.4, iso(t + 86400 * 5))],
                                         "Claude and GPT models": [(0, iso(t + 3600)), (1, NONE)]}))
        self.assertEqual(run["result"], f"API Error: 429 usage limit reached (Antigravity: You have exhausted your "
                                        f"quota on this model.) · resets_at: {t}")
        self.assertEqual(hansa_run.reset_time(run["result"]), t)
        calls = self.calls("agy")
        self.assertEqual([c["argv"][:2] for c in calls][1:], [["-p", "/usage"]])
        self.assertEqual(calls[1]["argv"], list(shim.USAGE_ARGS))
        self.assertEqual(calls[1]["stdin"], "")
        srt = self.calls("srt")
        self.assertEqual(len(srt), 2)
        self.assertEqual(srt[1]["settings"], srt[0]["settings"])  # the run's own sandbox

    def test_both_empty_gives_the_later(self):
        t = int(time.time()) + 3 * 3600
        run = self.limited(usage_answer({"Gemini Models": [(0, iso(t)), (0.0, iso(t + 86400 * 5))]}))
        self.assertEqual(hansa_run.reset_time(run["result"]), t + 86400 * 5)

    def test_the_quota_command_fails(self):
        run = self.limited()  # the fake has no answer for it: exit 1
        self.assertEqual(run["result"], "API Error: 429 usage limit reached (Antigravity: You have exhausted your "
                                        "quota on this model.)")
        self.assertIsNone(hansa_run.reset_time(run["result"]))

    def test_a_group_that_gives_1970(self):
        run = self.limited(usage_answer({"Gemini Models": [(0, iso(int(time.time()) + 3600))],
                                         "Claude and GPT models": [(0, NONE), (0, NONE)]}), model="claude-opus-5-5-high")
        self.assertNotIn("resets_at", run["result"])
        self.assertIsNone(hansa_run.reset_time(run["result"]))

    def test_the_groups_of_models(self):
        for model, group in (("gemini-4-neon-high", "Gemini Models"), ("claude-opus-5-5-high", "Claude and GPT models"),
                             ("gpt-oss-120b-medium", "Claude and GPT models"), ("other-model", "")):
            with self.subTest(model=model):
                self.assertEqual(shim.usage_group(model), group)


class Thinking(Scratch):
    def test_thinking_outside_the_total_is_added(self):
        run, code = self.run_worker("thinking_outside.jsonl")
        self.assertEqual(code, 0, self.err)
        self.assertEqual(run["modelUsage"][MODEL]["outputTokens"], 217 + 50)

    def test_thinking_inside_the_total_is_not(self):
        run, code = self.run_worker("thinking_inside.jsonl")
        self.assertEqual(code, 0, self.err)
        self.assertEqual(run["modelUsage"][MODEL]["outputTokens"], 217)
        self.assertEqual(run["modelUsage"][MODEL]["inputTokens"], 11250)
