"""A worker run's ordinary path: the answer, the progress file while it runs, and what agy was given."""
import json
import os

from .agykit import FIXTURES, MODEL, SYSTEM, Scratch, shim, wait_for


class WorkerRun(Scratch):
    def test_two_tool_calls_and_an_answer(self):
        run, code = self.run_worker()
        self.assertEqual(code, 0, self.err)
        self.assertEqual((run["type"], run["subtype"], run["is_error"]), ("result", "success", False))
        self.assertEqual(run["result"], "Created [c.txt](c.txt).\n")
        self.assertEqual(run["session_id"], self.sid)
        self.assertEqual(run["num_turns"], 2)  # steps 3 and 4, each seen twice; agy's own num_turns says 1
        self.assertEqual((run["permission_denials"], run["total_cost_usd"]), ([], 0))
        self.assertEqual(run["antigravity_conversation_id"], "8bfc5a1a-0000-4000-8000-000000000001")
        usage = {"inputTokens": 11250, "outputTokens": 217, "cacheReadInputTokens": 6865,
                 "cacheCreationInputTokens": 0}
        self.assertEqual(run["modelUsage"], {MODEL: usage})  # under the model init named
        self.assertEqual(run["usage"], {MODEL: usage})

    def test_the_model_is_the_one_init_names(self):
        run, code = self.run_worker(argv=self.worker_argv(model="gemini-asked-for"))
        self.assertEqual(code, 0, self.err)
        self.assertEqual(list(run["modelUsage"]), [MODEL])
        self.assertEqual(self.agy_called()["argv"][3:5], ["--model", "gemini-asked-for"])

    def test_a_long_response_is_kept_whole_on_success_and_refusal(self):
        end = "\nEnd of report."
        message = "长" * (100_000 - len(end)) + end
        for denied in ([], ["write_file: /etc/hosts"]):
            with self.subTest(denied=denied):
                fixture = self.fixture({"event": "result", "result": {
                    "status": "SUCCESS", "response": message, "denied_actions": denied}}, base=None)
                run, code = self.run_worker(fixture)
                if denied:
                    self.assertEqual((code, run["subtype"]), (1, "error_during_execution"), self.err)
                    report = run["result"].partition("\n\n")[2]
                else:
                    self.assertEqual((code, run["subtype"]), (0, "success"), self.err)
                    report = run["result"]
                self.assertEqual(len(report), 100_000)
                self.assertEqual(report, message)


class TheReport(Scratch):
    """agy's result.response is every agent_response step's text joined (measured on agy 1.5.14); Claude Code's
    result, which hansa takes as the worker's report, is the last message."""

    THREE = "Running the tests.\nWaiting for the tests to finish.\nAll tests pass.\nChanged a.py and b.py.\n"

    def test_a_success_answers_with_the_third_message_alone(self):
        run, code = self.run_worker("three_messages.jsonl")
        self.assertEqual((code, run["subtype"], run["is_error"]), (0, "success", False), self.err)
        self.assertEqual(run["result"], "All tests pass.\nChanged a.py and b.py.\n")
        self.assertEqual(run["num_turns"], 2)

    def test_the_done_event_s_text_delta_ends_the_message(self):
        events = shim.Events(shim.Progress("", self.sid))
        for state, delta in (("ACTIVE", "Created "), ("DONE", "[c.txt](c.txt).\n")):
            events.line(json.dumps({"event": "step_update", "step_update": {
                "step_index": 6, "state": state, "step_type": "agent_response", "text_delta": delta}}).encode())
        self.assertEqual(events.texts, {6: "Created [c.txt](c.txt).\n"})
        self.assertEqual(events.last_said(), "Created [c.txt](c.txt).\n")

    def test_the_last_message_is_the_highest_step_with_text(self):
        events = shim.Events(shim.Progress("", self.sid))
        for index, delta in ((8, " \n"), (3, "Third.\n"), (1, "First.\n")):  # 8 is blank; 3 began after 1
            events.line(json.dumps({"event": "step_update", "step_update": {
                "step_index": index, "state": "DONE", "step_type": "agent_response", "text_delta": delta}}).encode())
        self.assertEqual(events.last_said(), "Third.\n")
        self.assertEqual(shim.Events(shim.Progress("", self.sid)).last_said(), "")

    def test_without_any_text_the_response_is_the_answer(self):
        fixture = self.fixture(
            {"event": "init", "conversation_id": "c-1", "init": {"model": MODEL}},
            {"event": "result", "result": {"status": "SUCCESS", "response": "Only here.\n", "num_turns": 1}}, base=None)
        run, code = self.run_worker(fixture)
        self.assertEqual((code, run["subtype"], run["result"]), (0, "success", "Only here.\n"), self.err)

    def test_refused_actions_keep_every_message(self):
        lines = (FIXTURES / "three_messages.jsonl").read_text().splitlines()
        ending = json.loads(lines[-1])
        ending["result"]["denied_actions"] = ["write_file: /etc/hosts"]
        run, code = self.run_worker(self.fixture(ending, base="three_messages.jsonl", drop_last=1))
        self.assertEqual((code, run["subtype"]), (1, "error_during_execution"), self.err)
        refusal, response, steps = run["result"].split("\n\n")
        self.assertTrue(refusal.startswith("Antigravity: agy refused 1 action(s)"), refusal)
        self.assertEqual(response, self.THREE.strip())
        self.assertEqual(steps.splitlines(), ["Recent tool steps", "- run_command: python3 -m unittest",
                                              "- command_status: status", "- run_command: git status"])


class Usage(Scratch):
    """agy's input_tokens is the part of a call's input that missed the cache, cache_read_tokens the part that hit
    it (measured on agy 1.5.14: their sum grows with the conversation)."""

    def test_the_measured_result_row(self):
        u = {"input_tokens": 16182, "output_tokens": 772, "thinking_tokens": 369, "cache_read_tokens": 22044,
             "total_tokens": 16954}
        self.assertEqual(shim.usage_of(u), {"inputTokens": 16182, "outputTokens": 772, "cacheReadInputTokens": 22044,
                                            "cacheCreationInputTokens": 0})

    def test_a_run_s_usage_from_its_result(self):
        run, code = self.run_worker("three_messages.jsonl")
        self.assertEqual(code, 0, self.err)
        self.assertEqual(run["modelUsage"], {"gemini-4-neon": {
            "inputTokens": 13942, "outputTokens": 560, "cacheReadInputTokens": 14257, "cacheCreationInputTokens": 0}})

    def test_a_run_s_usage_from_its_steps_when_the_result_has_none(self):
        lines = (FIXTURES / "three_messages.jsonl").read_text().splitlines()
        ending = json.loads(lines[-1])
        del ending["result"]["usage"]
        run, code = self.run_worker(self.fixture(ending, base="three_messages.jsonl", drop_last=1))
        self.assertEqual(code, 0, self.err)
        self.assertEqual(run["modelUsage"]["gemini-4-neon"],
                         {"inputTokens": 8955 + 2510 + 2477, "outputTokens": 244 + 219 + 97,
                          "cacheReadInputTokens": 6898 + 7359, "cacheCreationInputTokens": 0})


class CommandsTemporaryFolder(Scratch):
    """agy's commands get the run's temporary folder as TMPDIR, though srt sets its child's TMPDIR from its own
    CLAUDE_CODE_TMPDIR, else to /tmp/claude (as the fake srt does)."""

    def test_a_command_gets_the_runs_temporary_folder_and_makes_folders_in_it(self):
        line = ('t=$(mktemp -d "$TMPDIR/x.XXXXXX") && p=$(@@PY@@ -c "import tempfile; print(tempfile.mkdtemp())") '
                '&& printf "%s\\n%s\\n%s\\n" "$TMPDIR" "$t" "$p" > @@DIR@@/cmd-tmp')
        fixture = self.fixture({"fake": "command", "line": line, "wait": True}, base="success.jsonl")
        run, code = self.run_worker(fixture)
        self.assertEqual((code, run["subtype"]), (0, "success"), self.err)
        seen = (self.root / "cmd-tmp").read_text().splitlines() if (self.root / "cmd-tmp").exists() else []
        self.assertEqual(len(seen), 3, "the command's mktemp -d or tempfile.mkdtemp() failed")
        self.assertEqual(seen[0], str(self.tmp))
        for made in seen[1:]:
            self.assertEqual(os.path.dirname(made), str(self.tmp))
        self.assertEqual(self.srt_called()["env"][shim.SRT_TMP_VAR], str(self.tmp))
        self.assertNotIn(shim.SRT_TMP_VAR, self.agy_called()["env"])


class Progress(Scratch):
    def test_the_progress_file_shows_replies_growing_and_a_note(self):
        p = self.start("progress.jsonl")
        try:
            self.assertTrue(wait_for(lambda: (self.root / "paused-1").exists()), "agy did not reach its first pause")
            first = wait_for(lambda: (self.progress() or {}).get("replies") == 1 and self.progress())
            self.assertTrue(first, self.progress())
            self.assertEqual(first["note"], "run_command: ls")
            self.assertEqual(set(first), {"replies", "last", "note"})
            (self.root / "go-1").touch()
            self.assertTrue(wait_for(lambda: (self.root / "paused-2").exists()))
            second = wait_for(lambda: (self.progress() or {}).get("replies") == 2 and self.progress())
            self.assertTrue(second, self.progress())
            self.assertEqual(second["note"], "write_to_file")
            self.assertGreaterEqual(second["last"], first["last"])
            (self.root / "go-2").touch()
            out, _ = p.communicate(timeout=60)
        finally:
            if p.poll() is None:
                p.kill()
                p.communicate()
        self.assertEqual(p.returncode, 0)

    def test_the_note_is_the_latest_text_when_no_tool_runs(self):
        events = shim.Events(shim.Progress(str(self.root / "claude-home"), self.sid))
        events.line(b'{"event":"step_update","step_update":{"step_index":1,"state":"ACTIVE",'
                    b'"step_type":"agent_response","text_delta":"Reading "}}')
        events.line(b'{"event":"step_update","step_update":{"step_index":1,"state":"ACTIVE",'
                    b'"step_type":"agent_response","text_delta":"the task.\\nMore."}}')
        self.assertEqual((self.progress()["replies"], self.progress()["note"]), (0, "Reading the task."))
        events.line(b"not json")
        self.assertEqual(events.other, ["not json"])

    def test_events_line_keeps_deeply_nested_json_in_other(self):
        deep = "[" * 100000 + "]" * 100000
        events = shim.Events(shim.Progress(str(self.root / "claude-home"), self.sid))
        events.line(deep.encode("utf-8"))
        self.assertEqual(events.other, [deep])


class WhatAgyWasGiven(Scratch):
    def test_command_line_stdin_and_environment(self):
        run, code = self.run_worker(task="Add hello.txt.\n")
        self.assertEqual(code, 0, self.err)
        agy = self.agy_called()
        self.assertEqual(agy["argv"], ["--output-format", "stream-json", "--dangerously-skip-permissions",
                                       "--model", MODEL, "--print-timeout", "86400s",  # MODEL has its level
                                       "--log-file", os.path.join(str(self.tmp), "agy.log")])
        self.assertNotIn("-p", agy["argv"])
        self.assertEqual(agy["stdin"], SYSTEM + "\n\nAdd hello.txt.\n")
        self.assertEqual(os.path.realpath(agy["cwd"]), os.path.realpath(self.wt))
        self.assertFalse(agy["stdin_tty"] or agy["stdout_tty"])
        env = agy["env"]
        self.assertEqual(env["HOME"], str(self.home))
        self.assertEqual(env["AGY_CLI_DISABLE_AUTO_UPDATE"], "true")
        self.assertEqual(env["TMPDIR"], str(self.tmp))
        self.assertEqual(env.get("SSL_CERT_FILE"),
                         shim.DEFAULT_CA_FILE if os.path.isfile(shim.DEFAULT_CA_FILE) else None)
        self.assertEqual((env["FROM_LANE_ENV"], env["GIT_AUTHOR_NAME"], env["HANSA_TASK"]), ("lane value", "hansa", "t1"))
        self.assertEqual(env["HANSA_PICTURES_DIR"], str(self.root / "pictures"))
        self.assertEqual([k for k in env if k.startswith(("ANTHROPIC_", "HANSA_ANTIGRAVITY_", "CLAUDE_"))], [])
        self.assertNotIn("HANSA_SHIM_ENV0", env)
        self.assertNotIn("HANSA_SHIM_ENV0", self.srt_called()["env"])

    def test_variables_not_named_do_not_reach_agy_or_srt(self):
        extra = {"GIT_ASKPASS": "/bin/echo", "GIT_CONFIG_PARAMETERS": "'http.extraheader'='Authorization: x'",
                 "HANSA_CODEX_HOME": "/somewhere", "HANSA_RUN": "r1", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00"}
        run, code = self.run_worker(**extra)
        self.assertEqual(code, 0, self.err)
        for env in (self.agy_called()["env"], self.srt_called()["env"]):
            for k in ("GIT_ASKPASS", "GIT_CONFIG_PARAMETERS", "HANSA_CODEX_HOME"):
                self.assertNotIn(k, env)
            self.assertEqual((env["HANSA_RUN"], env["GIT_COMMITTER_DATE"]), ("r1", "2026-01-01T00:00:00"))

    def test_hansas_variables_for_commands_reach_agy_when_set(self):
        given = {"HANSA_TASK": "t7", "HANSA_RUN": "r7", "HANSA_PICTURES_DIR": str(self.root / "pictures"),
                 "HANSA_BENCH_DIR": str(self.root / "bench"), "HANSA_BENCH_EPOCH": "1764000000"}
        self.assertEqual(set(given), set(shim.HANSA_VARS))
        run, code = self.run_worker(**given)
        self.assertEqual(code, 0, self.err)
        env = self.agy_called()["env"]
        self.assertEqual({k: env.get(k) for k in given}, given)
        run, code = self.run_worker(**{k: None for k in given})  # unset: none is made up
        self.assertEqual(code, 0, self.err)
        self.assertEqual([k for k in given if k in self.agy_called()["env"]], [])

    def test_a_model_id_with_its_level_gets_no_effort(self):
        run, code = self.run_worker(argv=self.worker_argv(model="gemini-4-neon-high", effort="low"))
        self.assertEqual(code, 0, self.err)
        argv = self.agy_called()["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-4-neon-high")
        self.assertNotIn("--effort", argv)

    def test_a_model_name_without_a_level_gets_the_effort(self):
        run, code = self.run_worker(argv=self.worker_argv(model="gemini-4-neon", effort="high"))
        self.assertEqual(code, 0, self.err)
        argv = self.agy_called()["argv"]
        self.assertEqual((argv[argv.index("--model") + 1], argv[argv.index("--effort") + 1]), ("gemini-4-neon", "high"))

    def test_the_levels_a_model_id_ends_in(self):
        for model, level in (("gemini-4-neon-xhigh", "xhigh"), ("claude-opus-5-5-high", "high"),
                             ("gemini-pro-orchestrator", ""), ("gemini-4-neon", ""), ("gpt-oss-120b-medium", "medium"),
                             ("", ""), ("my-lowest", "")):
            with self.subTest(model=model):
                self.assertEqual(shim.model_level(model), level)

    def test_no_effort_no_effort_flag(self):
        run, code = self.run_worker(argv=self.worker_argv(effort=""))
        self.assertEqual(code, 0, self.err)
        self.assertNotIn("--effort", self.agy_called()["argv"])

    def test_an_ssl_cert_file_already_set_is_kept(self):
        run, code = self.run_worker(SSL_CERT_FILE="/somewhere/certs.pem")
        self.assertEqual(code, 0, self.err)
        self.assertEqual(self.agy_called()["env"]["SSL_CERT_FILE"], "/somewhere/certs.pem")
