"""Codex's failures, worded so that hansa's own unusable_reason, network_reason and reset_time class them as they
would Claude Code's: the provider rests for a usage limit (until its reset) or a login, a dropped connection is
tried once more."""
import json
import shlex
import signal
import subprocess
import time
import unittest
from unittest import mock

from .codexkit import FAKES, FIXTURES, WRAPPER, Scratch, hansa_run, shim

from hansa.cli import init_desk
from hansa.desk import Desk
from hansa import views
from hansa.web import _top_up_provider
from tests.kit import until


class ErrorMappings(Scratch):
    def failed_run(self, fixture):
        run, code = self.run_worker(fixture)
        self.assertEqual(code, 1)
        self.assertEqual((run["type"], run["subtype"], run["is_error"], run["session_id"]),
                         ("result", "error_during_execution", True, self.sid))
        return run

    def test_a_failed_turn_keeps_messages_and_tools_without_classifying_them(self):
        fixture = self.root / "failed-turn.jsonl"
        messages = ["Checking the page.", "The page says not logged in.", "The test failed."]
        events = [{"type": "item.completed", "item": {"type": "agent_message", "text": m}} for m in messages]
        events += [{"type": "item.started", "item": {
            "id": "c", "type": "command_execution", "command": "rg 'Connection dropped' tests/"}},
            {"type": "turn.failed", "error": {"message": "The fixture broke"}}]
        fixture.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        run = self.failed_run(fixture)
        diagnostic, *report = run["result"].split("\n\n")
        self.assertIn("The fixture broke", diagnostic)
        self.assertEqual(report, [*messages, "Recent tool steps\n- command: rg 'Connection dropped' tests/"])
        self.assertEqual(hansa_run.unusable_reason(run, self.err, codex=True), ("", ""))
        self.assertEqual(hansa_run.network_reason(run, self.err), "")

    def answer_with_notice(self, message, notice, ending):
        def command(step):
            return {"type": "item.started", "item": {
                "id": f"cmd-{step}", "type": "command_execution", "command": "git status"}}

        first = "Checking the fixture." if ending == "provider error" else message
        messages = [first, "I checked the fixture."]
        events = [{"type": "item.completed", "item": {"type": "agent_message", "text": m}} for m in messages]
        events.append(command(1))
        if ending == "turn ceiling":
            events.append(command(2))
        if ending == "provider error":
            events.append({"type": "turn.failed", "error": {"message": notice}})
        fixture = self.root / "notice.jsonl"
        fixture.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")

        if ending == "time limit":
            self.codex_record.unlink(missing_ok=True)
            p = self.start(self.worker_argv(), self.env(fixture, FAKE_CODEX_HANG_AFTER="1"))
            try:
                until(self, lambda: hansa_run.read_json(self.codex_record, {}).get("children"), timeout=20,
                      failure=lambda: "Codex did not finish replaying its fixture")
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
        notice = "The provider's safeguards flagged this message. It was flagged for possible cybersecurity risk."
        for ending in ("turn ceiling", "time limit", "provider error"):
            with self.subTest(ending=ending):
                run = self.answer_with_notice(notice, notice, ending)
                if ending != "provider error":
                    self.assertIsNotNone(hansa_run.SAFETY_NOTICE.match(run["result"]))
                self.assertEqual(hansa_run.safety_stopped(run), ending == "provider error", run["result"])

    def test_usage_limit_in_the_report_or_from_the_provider(self):
        notice = "You've hit your usage limit. Try again later."
        for ending in ("turn ceiling", "time limit", "provider error"):
            with self.subTest(ending=ending):
                run = self.answer_with_notice(f'The fixture says "{notice}"', notice, ending)
                reason = ("quota", "out of quota (HTTP 429)") if ending == "provider error" else ("", "")
                self.assertEqual(hansa_run.unusable_reason(run, self.err), reason, run["result"])

    def test_usage_limit_rests_until_the_reset(self):
        run = self.failed_run("usage_limit.jsonl")
        kind, why = hansa_run.unusable_reason(run, self.err)
        self.assertEqual(kind, "quota", run["result"])
        # the rest hansa's rest_provider gives: reset_time of the result and stderr, as finish passes them
        reset = hansa_run.reset_time(f"{run['result']}\n{self.err}")
        self.assertIsNotNone(reset, run["result"])
        self.assertAlmostEqual(reset, time.time() + 3 * 3600, delta=120)
        self.assertEqual(hansa_run.network_reason(run, self.err) if not kind else "", "")

    def test_usage_limit_without_a_time(self):
        run = self.failed_run("usage_limit_no_time.jsonl")
        self.assertEqual(hansa_run.unusable_reason(run, self.err)[0], "quota")
        self.assertIsNone(hansa_run.reset_time(f"{run['result']}\n{self.err}"))

    def test_workspace_credits_and_plan_upgrade_are_credit_errors(self):
        run = self.failed_run("out_of_credits.jsonl")
        self.assertEqual((run["api_error_status"], hansa_run.unusable_reason(run, self.err)),
                         (402, ("credit", "credit balance too low")))
        run = self.failed_run("plan_upgrade.jsonl")
        kind, why = hansa_run.unusable_reason(run, self.err)
        self.assertEqual((run["api_error_status"], kind), (402, "credit"))
        # what is the matter, and the provider's own sentence; not an empty balance
        for part in ("plan cannot use Codex", "upgrad", "To use Codex with your ChatGPT plan, upgrade to Plus"):
            self.assertIn(part, why)
        self.assertNotIn("credit balance", why)

    def test_401_is_a_failed_login(self):
        run = self.failed_run("unauthorized.jsonl")
        self.assertEqual(hansa_run.unusable_reason(run, self.err), ("login", f"not logged in; {run['login_hint']}"))
        self.assertIn(f"CODEX_HOME={shlex.quote(str(self.home))} {shlex.quote(str(FAKES / 'codex'))} login",
                      run["login_hint"])
        self.assertNotIn("/login", run["result"])
        self.assertEqual(hansa_run.network_reason(run, self.err), "")

    def test_not_logged_in(self):
        run = self.failed_run("not_logged_in.jsonl")
        self.assertEqual(hansa_run.unusable_reason(run, self.err), ("login", f"not logged in; {run['login_hint']}"))

    def test_dropped_stream_is_a_dropped_connection(self):
        run = self.failed_run("dropped_stream.jsonl")
        self.assertEqual(hansa_run.unusable_reason(run, self.err), ("", ""))
        self.assertEqual(hansa_run.network_reason(run, self.err),
                         "the connection to the provider failed (Connection dropped)")
        self.assertEqual(run["num_turns"], 1)

    def test_refused_connection(self):
        run = self.failed_run("connection_refused.jsonl")
        self.assertEqual(hansa_run.unusable_reason(run, self.err), ("", ""))
        self.assertEqual(hansa_run.network_reason(run, self.err),
                         "the connection to the provider failed (Connection error)")

    def test_workspace_routing_discovery_failed_is_a_connection_error(self):
        run = self.failed_run("workspace_routing_discovery_failed.jsonl")
        self.assertEqual(hansa_run.unusable_reason(run, self.err), ("", ""))
        self.assertEqual(hansa_run.network_reason(run, self.err),
                         "the connection to the provider failed (Connection error)")
        self.assertTrue(run["result"].startswith(
            "API Error: Connection error (Codex: workspace routing discovery failed)"))
        self.assertEqual(run["codex_warnings"], ["Falling back from WebSockets to HTTPS transport."])

    def test_server_error(self):
        run = self.failed_run("server_error.jsonl")
        self.assertEqual(hansa_run.unusable_reason(run, self.err), ("", ""))
        self.assertEqual(hansa_run.network_reason(run, self.err), "the provider had a server error (HTTP 503)")


class Wordings(unittest.TestCase):
    """Other forms Codex has used, through classify alone."""

    def test_model_error_patterns_match_hansa(self):
        for name in ("NO_MODEL", "HTTP_STATUS"):
            with self.subTest(pattern=name):
                core, adapter = getattr(hansa_run, name, None), getattr(shim, name)
                self.assertIsNotNone(core, name)
                self.assertEqual((core.pattern, core.flags), (adapter.pattern, adapter.flags))

    def kind(self, text):
        run = {"type": "result", "is_error": True, **shim.classify(text)}
        return hansa_run.unusable_reason(run, "")[0] or hansa_run.network_reason(run, ""), run

    def test_reset_forms(self):
        now = time.time()
        for text, want in (
                ("You've hit your usage limit. Try again in 2 hours 5 minutes.", now + 7500),
                ("You've hit your usage limit. Try again in 1 day 3 hours.", now + 97200),
                ('usage_limit_reached {"resets_in_seconds": 600}', now + 600),
                (f'{{"type":"usage_limit_reached","resets_at":{int(now) + 900}}}', now + 900)):
            kind, run = self.kind(text)
            self.assertEqual(kind, "quota", text)
            self.assertAlmostEqual(hansa_run.reset_time(run["result"]), want, delta=90, msg=text)

    def test_clock_reset_is_the_next_one(self):
        at = time.mktime((2026, 10, 10, 16, 0, 0, 0, 0, -1))
        self.assertEqual(shim.reset_at("or try again at 3:05 PM.", at), time.mktime((2026, 10, 11, 15, 5, 0, 0, 0, -1)))
        self.assertEqual(shim.reset_at("or try again at 5:30 PM.", at), time.mktime((2026, 10, 10, 17, 30, 0, 0, 0, -1)))

    def test_other_wordings(self):
        for text, want in (
                ("exceeded retry limit, last status: 429 Too Many Requests", "quota"),
                ("Rate limit reached for gpt in organization", "quota"),
                ("unexpected status 403 Forbidden: denied", "key"),
                ("Your access token could not be refreshed because your refresh token was already used. "
                 "Please log out and sign in again.", "login"),
                ("Token data is not available.", "login"),
                ("stream disconnected before completion: idle timeout waiting for SSE",
                 "the connection to the provider failed (Connection dropped)"),
                ("error sending request for url (https://chatgpt.com/backend-api/codex/responses): operation timed out",
                 "the connection to the provider failed (Connection error)"),
                ("workspace routing discovery failed", "the connection to the provider failed (Connection error)"),
                ("workspace routing discovery timed out", "the connection to the provider failed (Connection error)"),
                ("unexpected status 500 Internal Server Error", "the provider had a server error (HTTP 500)")):
            self.assertEqual(self.kind(text)[0], want, text)

    def test_other_routing_messages_are_not_connection_errors(self):
        for text, want in (
                ("workspace routing discovery unauthorized (401)", "key"),
                ("selected workspace missing from routing discovery", "")):
            with self.subTest(text=text):
                kind, run = self.kind(text)
                self.assertEqual(kind, want)
                self.assertEqual(hansa_run.network_reason(run, ""), "")

    def test_a_task_failure_is_neither(self):
        kind, run = self.kind("model produced invalid tool call")
        self.assertEqual(kind, "")
        self.assertTrue(run["result"].startswith("Codex failed: "))

    def test_an_adapter_hint_does_not_change_a_subscription_login(self):
        run = {"is_error": True, "result": "Not logged in", "login_hint": "sign in with the adapter"}
        self.assertEqual(hansa_run.unusable_reason(run, "", subscription=True),
                         ("login", "not logged in (Please run /login)"))

    def test_login_hint_quotes_the_configured_home_and_executable(self):
        home, codex = "/tmp/adapter's home", "/tmp/codex tools/bin/codex"
        run = shim.classify("Not logged in", home, codex)
        command = run["login_hint"].split("`")[1]
        self.assertEqual(shlex.split(command), [f"CODEX_HOME={home}", codex, "login"])


class ProviderFailures(Scratch):
    """Fixture failures through finish and the views, on any platform, without starting a Codex worker."""

    def setUp(self):
        super().setUp()
        self.desk = init_desk(self.root / "desk", str(self.root / "repo"), "a")
        s = self.desk.settings()
        s["providers"]["adapter"] = {"kind": "compatible", "model": shim.DEFAULT_MODEL, "base_url": shim.PLACEHOLDER}
        s["lanes"]["a"]["providers"] = ["adapter"]
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("adapter", "sk-placeholder-0001")
        self.home = str(self.root / "codex home's login")

    def failure(self, fixture):
        events = [json.loads(line) for line in (FIXTURES / fixture).read_text().splitlines()]
        text = next(e["error"]["message"] for e in events if e["type"] == "turn.failed")
        return {"type": "result", "subtype": "error_during_execution", "is_error": True,
                **shim.classify(text, self.home)}

    def finish_failure(self, run, stderr="", code=1):
        tid = self.desk.new_task("Add hello.txt")
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.wt, text=True).strip()
        self.desk.update(tid, state="running", lane="a", provider="adapter", worktree=str(self.wt),
                         branch="task/t1", base=head)
        logs = self.desk.state_dir / "runs" / tid
        logs.mkdir(parents=True)
        if run:
            (logs / "run.json").write_text(json.dumps(run))
        if stderr:
            (logs / "run.err").write_text(stderr)
        return hansa_run.finish(self.desk, tid, code)

    def test_failure_summary_uses_the_diagnostic_and_the_report_keeps_the_tail(self):
        diagnostic = "Codex failed: the fixture broke"
        report = diagnostic + "\n\nRecent tool steps\n- command: git status"
        meta = self.finish_failure({"type": "result", "subtype": "error_during_execution", "is_error": True,
                                    "result": report, "error_diagnostic": diagnostic})
        self.assertEqual((meta["state"], meta["error"]), ("failed", "error_during_execution: " + diagnostic))
        self.assertEqual((self.desk.tasks_dir / meta["id"] / "result.md").read_text(), report + "\n")

    def test_codex_and_hansa_agree_on_failure_kinds(self):
        error = {"type": "result", "subtype": "error_during_execution", "is_error": True}

        def outcome(run, stderr="", code=1):
            m = self.finish_failure(run, stderr, code)
            attempt = (m.get("attempts") or [{}])[-1].get("kind")
            return m["state"], attempt

        fixture = self.root / "classification.jsonl"
        failed = ("failed", None)
        model = ("queued", "model")
        network = ("queued", "network")
        final_event = ("turn.failed",)
        all_sources = (*final_event, "error", "stderr", "retry", "provider check")
        for text, direct, adapted, sources in (
                ("You've hit your usage limit. Try again later.", ("queued", "limit"), None, final_event),
                ("Your workspace is out of credits.", ("queued", "credit"), None, final_event),
                ("Not logged in", ("queued", "login"), None, final_event),
                # The adapter translates Codex's refresh wording and supplies its login command.
                ("Your access token could not be refreshed", failed, ("queued", "login"), final_event),
                ("Unknown model: example", model, None, final_event),
                ("unexpected status 404 Not Found: model_not_found", model, None, final_event),
                ("API Error: 503 model_not_found", network, None, final_event),
                # The adapter translates Codex's stream refusal into the structured safety stop hansa expects.
                ("stream disconnected before completion: Incomplete response returned, reason: content_filter",
                 failed, ("blocked", None), final_event),
                ("unexpected status 404 Not Found: route not found", failed, None, all_sources),
                ("Codex failed: 422 model_not_found", failed, None, all_sources),
                ("Model example was selected.\nThe requested file was not found.", failed, None, all_sources),
                ("Model example was selected.\nConnection reset: the peer was not found.", network, None, all_sources)):
            with self.subTest(text=text, source="raw result"):
                self.assertEqual(outcome({**error, "result": text}), direct)
            with self.subTest(text=text, source="raw stderr"):
                self.assertEqual(outcome(error, text), direct)
            for source in sources:
                with self.subTest(text=text, source=source):
                    final = {"type": "turn.failed", "error": {"message": text}}
                    event = {"error": {"type": "error", "message": text},
                             "stderr": {"fake": "stderr", "text": text},
                             "retry": {"type": "error", "message": f"Reconnecting... 5/5 ({text})"}}.get(source, final)
                    fixture.write_text(json.dumps(event) + "\n" + json.dumps({"fake": "exit", "code": 1}) + "\n")
                    if source == "provider check":
                        with mock.patch("hansa.run_providers.provider_env", return_value=self.env(fixture)):
                            check = hansa_run.check_provider(self.desk, "adapter", claude=str(WRAPPER))
                        self.assertFalse(check["ok"])
                        self.assertIn("Connection error" if direct == network else "Codex failed:", check["detail"])
                        self.assertIn(text.splitlines()[-1], check["detail"])
                        continue
                    run, code = self.run_worker(fixture)
                    self.assertEqual(code, 1)
                    self.assertEqual(outcome(run, self.err, code), adapted or direct, run["result"])

        # A kill and a turn ceiling are signalled by an exit and a subtype respectively.
        # A report or stderr line saying "usage limit" cannot turn either stop into a provider rest.
        with self.subTest(stop="kill"):
            fixture.write_text(json.dumps({"fake": "stderr", "text": "usage limit reached"}) + "\n"
                               + json.dumps({"fake": "exit", "code": 128 + signal.SIGKILL}) + "\n")
            p = self.start(self.worker_argv(), self.env(fixture))
            out, err = p.communicate(timeout=60)
            self.assertEqual(out, b"")
            self.assertEqual(outcome({}, err.decode(), p.returncode), ("queued", "killed"))
            self.assertEqual(outcome({}, "usage limit reached", -signal.SIGKILL), ("queued", "killed"))
        with self.subTest(stop="turn ceiling"):
            run, code = self.run_worker("many_items.jsonl", argv=self.worker_argv(max_turns=3))
            self.assertEqual(run["subtype"], "error_max_turns")
            for answer in (run, {**error, "subtype": "error_max_turns", "result": "usage limit reached"}):
                m = self.finish_failure(answer, code=code)
                self.assertEqual(m["state"], "failed")
                self.assertIn("stopped at the ceiling", m["error"])

    def problem(self):
        return hansa_run.provider_problem(Desk(self.desk.root), self.desk.settings(), "adapter")

    def credit_events(self):
        return [e for e in map(json.loads, self.desk.events_path.read_text().splitlines())
                if e.get("event") == "provider_credit"]

    def test_unknown_model_codex_runs_rest_once_and_use_no_try(self):
        for run in (self.failure("model_not_found.jsonl"),
                    *({"is_error": True, **shim.classify(f"unexpected status {status}: model_not_found")}
                      for status in (400, 404))):
            with self.subTest(run=run):
                self.desk.write_key("adapter", "sk-placeholder-0001")
                for _ in range(2):
                    m = self.finish_failure(run)
                    self.assertEqual((m["state"], hansa_run.tries_used(m["attempts"])), ("queued", 0))
                self.assertIn(f"does not know model {shim.DEFAULT_MODEL}", self.problem())
                self.assertFalse(self.desk.provider_state()["adapter"].get("cool_until"))
        events = [e for e in map(json.loads, self.desk.events_path.read_text().splitlines())
                  if e.get("event") == "provider_model"]
        self.assertEqual(len(events), 3)  # one per rest, even when two tasks had already started

    def test_unknown_model_server_errors_use_the_outage_path(self):
        for text in ("API Error: 503 The model is currently not available, please try again later",
                     "500 model temporarily not available"):
            with self.subTest(text=text):
                m = self.finish_failure({"is_error": True, **shim.classify(text)})
                self.assertEqual((m["state"], m["attempts"][-1]["kind"]), ("queued", "network"))
                st = self.desk.provider_state()["adapter"]
                self.assertTrue(st.get("unreachable_since"))
                self.assertFalse(st.get("model_since"))
                self.assertIn("server error", self.problem())

    def test_lost_codex_login_shows_its_home_and_working_remedy(self):
        for fixture in ("refresh_token_expired.jsonl", "unauthorized.jsonl"):
            with self.subTest(fixture=fixture):
                m = self.finish_failure(self.failure(fixture))
                self.assertEqual((m["state"], m["attempts"][-1]["kind"], hansa_run.tries_used(m["attempts"])),
                                 ("queued", "login", 0))
                self.assertAlmostEqual(self.desk.provider_state()["adapter"]["cool_until"],
                                       time.time() + 24 * 3600, delta=30)
                problem = self.problem()
                self.assertIn(f"sign in again with `CODEX_HOME={shlex.quote(self.home)} codex login`", problem)
                self.assertIn("then `hansa ping adapter`", problem)
                for shown in (problem, m["error"], views.explain_text(self.desk, "provider", "adapter")):
                    self.assertNotIn("/login", shown)
                    self.assertNotIn("saving a new key", shown)

    def test_credit_and_plan_failures_wait_for_top_up_once_and_use_no_try(self):
        for fixture in ("out_of_credits.jsonl", "plan_upgrade.jsonl"):
            with self.subTest(fixture=fixture):
                self.desk.write_key("adapter", "sk-placeholder-0001")
                before = len(self.credit_events())
                run = self.failure(fixture)
                for _ in range(2):  # two tasks already running on the same provider
                    m = self.finish_failure(run)
                    self.assertEqual((m["state"], m["attempts"][0]["kind"], hansa_run.tries_used(m["attempts"])),
                                     ("queued", "credit", 0))
                    self.assertFalse(m["attempts"][0]["counted"])
                st = self.desk.provider_state()["adapter"]
                self.assertGreater(st["credit_since"], 0)
                self.assertEqual((st["cool_until"], st["rest_how"]), (0, "credit"))
                events = self.credit_events()
                self.assertEqual(len(events), before + 1)
                if fixture == "plan_upgrade.jsonl":
                    quoted = f'"{run["plan_upgrade"]}"'
                    self.assertEqual((st["credit_plan"], events[-1]["plan"]), (quoted, quoted))
                    self.assertEqual(m["attempts"][0]["error"], f"provider message {quoted}")
                shown = (self.problem(), events[-1]["text"], views.explain_text(self.desk, "provider", "adapter"),
                         next(x for x in views.status_text(views.status(self.desk)).splitlines()
                              if "adapter" in x and "rests until" in x))
                for text in (*shown, m["error"]):  # the task's own error says what, as for credit: no remedy
                    if fixture == "plan_upgrade.jsonl":  # what is the matter, and what the principal confirms
                        for part in ("plan cannot use Codex", "upgrade to Plus") + (
                                ("plan is upgraded", "page") if text in shown else ()):
                            self.assertIn(part, text)
                        self.assertNotIn("credit balance too low", text)
                        self.assertNotIn("topped up", text)
                    else:
                        self.assertIn("credit balance too low", text)
                remedy = "plan is upgraded" if fixture == "plan_upgrade.jsonl" else "topped up on the page"
                self.assertIn(remedy, self.problem())
                with mock.patch.object(hansa_run.time, "time", return_value=time.time() + 40 * 86400):
                    self.assertIn(remedy, self.problem())
                with mock.patch.object(hansa_run.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], 0, json.dumps({"type": "result", "result": "OK"}), "")):
                    self.assertTrue(hansa_run.check_provider(self.desk, "adapter", claude=str(FAKES / "claude"))["ok"])
                self.assertIn(remedy, self.problem())
                self.desk.write_key("adapter", "sk-topped-up")
                self.assertEqual(self.problem(), "")
                self.finish_failure(run)
                self.assertEqual(_top_up_provider(self.desk, "adapter"), {"ok": True})
                self.assertEqual(self.problem(), "")

    def test_raw_out_of_credits_precedes_a_429_and_reset(self):
        run = {"is_error": True, "api_error_status": 429,
               "result": "Your workspace is out of credits. Add credits; resets in 1 minute."}
        self.assertEqual(hansa_run.unusable_reason(run, ""), ("credit", "credit balance too low"))


if __name__ == "__main__":
    unittest.main()
