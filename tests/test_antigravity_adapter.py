"""hansa and the Antigravity adapter run together: a desk with a provider of kind antigravity starts the real
contrib/antigravity/bin/claude-or-agy, which runs the adapter's fake agy (contrib/antigravity/tests/fakes/agy) under
its fake srt. tests/test_antigravity.py replaces the adapter with a stub, and contrib/antigravity/tests call the
adapter as they believe hansa calls claude; these see a change on either side that breaks the other, as
tests/test_codex.py's codex_runtime does for Codex."""
import json
import os
import shlex
import signal
import sys
import time
import unittest
import unittest.mock
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.git_env as git_env  # noqa: E402 - as hansa is imported: every git in a test reads it
git_env.apply()

from hansa.desk import write_json  # noqa: E402
from hansa.run import Dispatcher, provider_problem  # noqa: E402
from tests.kit import setUpModule, sh_out, until  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
AGY_TESTS = REPO / "contrib" / "antigravity" / "tests"
FAKES, FIXTURES = AGY_TESTS / "fakes", AGY_TESTS / "fixtures"
MODEL = "gemini-3.8-flash-low"  # the model the adapter's fixtures name (their init event)
# The srt hansa names (run_providers.srt_bin, patched to it), which hansa gives the adapter (HANSA_ANTIGRAVITY_SRT): the adapter's
# calls (their command runs its inner script, named hansa-agy) go to the adapter's fake srt, every other to the
# suite's. The srt first on PATH, which the adapter falls back to when hansa names none, refuses the adapter's calls.
SRT = """#!{py}
import os, sys
if "hansa-agy" in sys.argv:
    if not {named}:
        sys.exit("srt on PATH, not the one hansa named, was given agy")
    fake = {agy_srt!r}
else:
    fake = {suite_srt!r}
os.execv(fake, [fake, *sys.argv[1:]])
"""


class AntigravityAdapterTest(DeskCase):
    """A provider of kind antigravity whose antigravity_path is the adapter's fake agy; the real adapter between
    hansa and it. The fakes find what to print in fake.json in a folder above their TMPDIR: every run's own
    temporary folder is made here, in the test's folder, and a provider check's under TMPDIR, also here."""

    def setUp(self):
        super().setUp()
        from hansa import run_sandbox
        for f in FAKES.iterdir():  # as agykit does: the fakes may have lost their mode in a checkout
            if f.is_file() and not f.name.startswith("."):
                f.chmod(0o755)
        if sys.platform != "darwin":  # the adapter has been tried on macOS only (run.ANTIGRAVITY_SYSTEMS)
            patch = unittest.mock.patch("hansa.run_providers.ANTIGRAVITY_SYSTEMS", (sys.platform,))
            patch.start()
            self.addCleanup(patch.stop)
        # the fakes' folder: fake.json and their records (srt-calls.jsonl apart from the suite's srt's, in self.tmp)
        self.agy = self.tmp / "agy"
        for folder in ("runs", "checks"):
            (self.agy / folder).mkdir(parents=True)
        root = unittest.mock.patch.object(run_sandbox, "WORKER_TMP_ROOT", str(self.agy / "runs"))
        root.start()
        self.addCleanup(root.stop)
        os.environ["TMPDIR"] = str(self.agy / "checks")  # a check's TMPDIR (BASE_ENV); put back after the test
        suite = self.tmp / "suite-srt"
        suite.mkdir()
        (self.tmp / "bin" / "srt").rename(suite / "srt")
        (self.tmp / "hansa-srt").mkdir()
        for srt, named in ((self.tmp / "hansa-srt" / "srt", True), (self.tmp / "bin" / "srt", False)):
            srt.write_text(SRT.format(py=sys.executable, named=named, agy_srt=str(FAKES / "srt"),
                                      suite_srt=str(suite / "srt")))
            srt.chmod(0o755)
        named = unittest.mock.patch("hansa.run_providers.srt_bin", lambda: str(self.tmp / "hansa-srt" / "srt"))
        named.start()
        self.addCleanup(named.stop)
        self.home = self.tmp / "agy-home"
        self.fake = {}

    def save(self, *, localhost=True):
        s = self.desk.settings()
        s["providers"]["ag"] = {"kind": "antigravity", "model": MODEL, "effort": "",
                                "antigravity_path": str(FAKES / "agy"), "antigravity_home": str(self.home)}
        lane = s["lanes"]["a"]
        lane["providers"] = ["ag"]
        lane["network"] = [h for h in lane.get("network", []) if h != "localhost"] + (["localhost"] if localhost else [])
        self.assertEqual(self.desk.save_settings(s), [])
        return self.desk.settings()

    def made(self, name, *events, lines=()):
        """A fixture of the fake agy's: `events` (dicts), after `lines` written to its stdout as they are."""
        path = self.agy / name
        path.write_text("".join(json.dumps(e) + "\n" for e in
                                [*({"fake": "stdout", "text": x} for x in lines), *events]))
        return str(path)

    def fake_says(self, fixture="success.jsonl", **more):
        """fake.json, where the fakes read what agy prints: `fixture` for a run (a name in the adapter's fixtures,
        or a path), "usage" and "models" for the quota command and the model list."""
        path = fixture if os.path.isabs(fixture) else str(FIXTURES / fixture)
        write_json(self.agy / "fake.json", {"fixture": path, **self.fake, **more})

    def calls(self, name):
        """Every call of the fake agy or srt, in order."""
        path = self.agy / f"{name}-calls.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines() if x.strip()] if path.exists() else []

    def attempt(self, text="Add hello.txt", **fields):
        """A real run through hansa's start and finish, waited for."""
        from hansa import run
        tid = self.desk.new_task(text, lane="a", **fields)
        proc = run.start(self.desk, tid, "a", "ag")
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        code = proc.wait(timeout=90)
        return run.finish(self.desk, tid, code)

    def failed_with(self, *events):
        """A fixture of a failed run: `events` (dicts) and an exit of 1."""
        return self.made(f"failed-{len(list(self.agy.glob('failed-*')))}.jsonl", *events, {"fake": "exit", "code": 1})

    def full_quota(self):
        """The quota command's answer with quota left for the model's group, and `agy models` listing the model."""
        later = int(time.time()) + 3600
        self.fake["usage"] = self.made("usage-full.jsonl", usage_answer([(1, iso(later)), (0.7, iso(later + 86400))]))
        self.fake["models"] = self.made("models.jsonl", lines=MODELS)

    def ran_the_adapter(self):
        """The real adapter ran agy for a task: srt was given agy, and agy the task."""
        self.assertTrue(any("hansa-agy" in c["command"] for c in self.calls("srt")), self.calls("srt"))
        self.assertTrue((self.agy / "agy-record.json").exists(), "agy was not given the task")

    def nothing_committed(self, m):
        self.assertEqual(sh_out("git", "rev-parse", f"task/{m['id']}", cwd=self.repo),
                         sh_out("git", "rev-parse", "main", cwd=self.repo))

    # -- the rows ---------------------------------------------------------------------------------------------
    def test_a_task_on_a_lane_with_localhost_is_done_committed_and_shows_agys_answer(self):
        self.save()
        change = {"fake": "command", "line": "printf 'hello\\n' > hello.txt", "wait": True}
        success = [json.loads(x) for x in (FIXTURES / "success.jsonl").read_text().splitlines() if x.strip()]
        self.fake_says(self.made("changes.jsonl", change, *success))
        tid = self.desk.new_task("Add hello.txt", lane="a")
        m = self.settle(Dispatcher(self.desk), tid)
        self.ran_the_adapter()
        self.assertEqual((m["state"], m["provider"], m["files"]), ("done", "ag", ["hello.txt"]), m)
        self.assertEqual(sh_out("git", "show", f"task/{tid}:hello.txt", cwd=self.repo), "hello")
        self.assertNotEqual(sh_out("git", "rev-parse", f"task/{tid}", cwd=self.repo),
                            sh_out("git", "rev-parse", "main", cwd=self.repo))
        shown = self.hansa("show", tid)
        # the adapter counts a run's tool steps as its turns (2 in the fixture) and agy's tokens, cache read apart
        self.assertIn(f"{tid} · done · lane a · ag ({MODEL}", shown)
        self.assertIn(" · 2 turns · ", shown.splitlines()[0])
        self.assertEqual(shown.partition("report:\n")[2].partition("\n")[0], "  Created [c.txt](c.txt).")
        self.assertIn(f"usage {MODEL}: in 11,250 · out 217 · cache read 6,865 · cache write 0", shown)

    def test_a_long_worker_answer_is_saved_and_shown_whole(self):
        start, end = "报告开始\n", "\n报告结束"
        report = start + "x" * (100_000 - len(start) - len(end)) + end
        self.save()
        self.fake_says(self.made("long-response.jsonl", {"event": "result", "result": {
            "status": "SUCCESS", "response": report}}))
        tid = self.desk.new_task("Add hello.txt", lane="a")
        m = self.settle(Dispatcher(self.desk), tid)
        self.ran_the_adapter()
        self.assertEqual((m["state"], m["provider"]), ("done", "ag"), m)
        folder = self.desk.tasks_dir / tid
        answer = json.loads((folder / "run.json").read_text(encoding="utf-8"))["result"]
        self.assertEqual(len(answer), 100_000)
        self.assertEqual(answer, report)
        self.assertEqual((folder / "result.md").read_text(encoding="utf-8"), report + "\n")
        shown = self.hansa("show", tid)
        self.assertIn(start, shown)
        self.assertNotIn(end[1:], shown)
        self.assertIn(f"hansa show {tid} --report", shown)
        indented = "".join(f"  {line}\n" for line in report.splitlines())
        self.assertIn("\nreport:\n" + indented, self.hansa("show", tid, "--full"))
        self.assertEqual(self.hansa("show", tid, "--report"), report + "\n")

    def test_a_lane_without_localhost_fails_with_the_adapters_sentence_and_commits_nothing(self):
        if sys.platform != "darwin":
            self.skipTest("the adapter asks for localhost on macOS alone (local_binding_problem reads its own "
                          "sys.platform, in its own process, which this test cannot patch)")
        self.save(localhost=False)
        self.fake_says()
        m = self.attempt()
        self.assertEqual(m["state"], "failed", m)
        for words in ("agy must open a local port at start", "add `localhost` to the lane's network list"):
            self.assertIn(words, m["error"])
            self.assertIn(words, self.hansa("show", m["id"]))
        self.assertFalse((self.agy / "agy-record.json").exists(), "agy ran")
        self.nothing_committed(m)

    def test_not_signed_in_rests_for_a_lost_sign_in_and_queues_the_task_without_a_try(self):
        from hansa import run
        self.save()
        self.fake_says("not_signed_in.jsonl")
        m = self.attempt()
        self.ran_the_adapter()
        self.assertEqual((m["state"], m["attempts"][-1]["kind"], run.tries_used(m["attempts"])), ("queued", "login", 0), m)
        self.assertEqual(self.desk.provider_state()["ag"]["rest_kind"], "login")
        login = f"HOME={shlex.quote(str(self.home))} {shlex.quote(str(FAKES / 'agy'))}"
        line = next(x for x in self.hansa("status").splitlines() if "not logged in" in x)
        self.assertIn(f"`{login}`", line)
        self.assertIn("hansa ping ag", line)
        self.nothing_committed(m)

    def test_a_used_up_quota_rests_until_the_reset_its_quota_command_gives(self):
        from hansa import run
        self.save()
        reset = int(time.time()) + 3 * 3600
        self.fake["usage"] = self.made("usage-empty.jsonl", usage_answer([(0, iso(reset)), (0.4, iso(reset + 86400))]))
        self.fake_says(self.failed_with(agy_error(short_error="You have exhausted your quota on this model.",
                                                 status="RESOURCE_EXHAUSTED", code=429)))
        m = self.attempt()
        self.ran_the_adapter()
        self.assertEqual((m["state"], m["attempts"][-1]["kind"], run.tries_used(m["attempts"])), ("queued", "limit", 0), m)
        st = self.desk.provider_state()["ag"]
        self.assertEqual(st["rest_how"], "reset")
        self.assertEqual(st["cool_until"], reset + 60)  # the reset time its error gave, and a minute
        self.assertEqual([c["argv"][:2] for c in self.calls("agy")][1:], [["-p", "/usage"]])

    def test_an_unknown_model_rests_until_its_model_is_changed(self):
        from hansa import run
        self.save()
        said = (f'error: invalid model selection (--model "{MODEL}" --effort ""): model {MODEL} is not recognized as '
                "a known model or custom model in settings")
        self.fake_says(self.failed_with(stderr(said), stderr("Available models:"),
                                       stderr("  gemini-4-neon-high       Gemini 4 Neon (High)")))
        m = self.attempt()
        self.ran_the_adapter()
        self.assertEqual((m["state"], m["attempts"][-1]["kind"], run.tries_used(m["attempts"])), ("queued", "model", 0), m)
        st = self.desk.provider_state()["ag"]
        self.assertEqual((st["rest_kind"], st["model_unknown"]), ("model", MODEL))
        problem = provider_problem(self.desk, self.desk.settings(), "ag")
        self.assertIn(f"does not know model {MODEL}", problem)
        self.assertIn("changes its model in settings", problem)
        self.assertNotIn("key", problem)

    def test_a_safety_block_is_treated_as_codexs_safety_stop(self):
        from contrib.codex.tests.codexkit import FIXTURES as CODEX_FIXTURES
        # first a Codex run its provider's safety check stopped, through the real Codex adapter
        self.codex_runtime_settings()
        with self.codex_runtime(str(CODEX_FIXTURES / "content_filter.jsonl")):
            codex = self.codex_attempt()
        self.save()
        self.fake_says(self.failed_with(agy_error(short_error="The response was blocked by content safety filters.",
                                                 status="INVALID_ARGUMENT")))
        m = self.attempt()
        self.ran_the_adapter()
        self.assertEqual(codex["state"], "blocked", codex)
        same = ("state", "error", "attempts", "exit", "head", "commits", "files", "usage", "conversation")
        self.assertEqual({k: m.get(k) for k in same}, {k: codex.get(k) for k in same})
        bare = lambda b: {k: v for k, v in b.items() if k not in ("provider", "model", "at", "todo")}
        self.assertEqual(bare(m["blocked"]), bare(codex["blocked"]))
        self.assertEqual((m["blocked"]["provider"], m["blocked"]["todo"]), ("ag", codex["blocked"]["todo"] + 1))
        for words in ("blocked", "safety check stopped the run", f"to-do: #{m['blocked']['todo']}, open"):
            self.assertIn(words, self.hansa("show", m["id"]))
        branches = lambda tid: sh_out("git", "branch", "--list", f"task/{tid}", cwd=self.repo)
        self.assertEqual(bool(branches(m["id"])), bool(branches(codex["id"])))

    def test_a_dropped_connection_queues_the_run_again_as_a_network_failure(self):
        self.save()
        self.fake_says(self.failed_with(stderr('API error (attempt 1): request failed: Post "https://daily-cloudcode-pa'
                                              '.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF')))
        m = self.attempt()
        self.ran_the_adapter()
        self.assertEqual((m["state"], m["attempts"][-1]["kind"]), ("queued", "network"), m)
        self.assertIn("the connection to the provider failed (Connection dropped)", m["error"])
        st = self.desk.provider_state()["ag"]
        self.assertGreater(st["unreachable_since"], 0)
        self.assertNotIn("rest_kind", st)

    def test_ping_signed_in_with_quota_and_the_model_listed_answers_well_without_a_task(self):
        self.save()
        self.full_quota()
        self.fake_says()
        shown = self.hansa("ping", "ag")
        self.assertIn("ag: ok", shown)
        self.assertTrue(self.desk.provider_state()["ag"]["check"]["ok"])
        self.assertEqual([c["argv"][:2] for c in self.calls("agy")], [["-p", "/usage"], ["models"]])
        self.assertEqual([c["stdin"] for c in self.calls("agy")], ["", ""])
        self.assertFalse((self.agy / "agy-record.json").exists(), "agy was given a task")
        # what hansa's read policy gives a check (check_denied): what workers may not read, the desk's keys among it
        for call in self.calls("srt"):
            deny = call["settings"]["filesystem"]["denyRead"]
            self.assertTrue({str(self.desk.secrets_dir), os.path.realpath(self.desk.secrets_dir)} & set(deny), deny)

    def test_ping_not_signed_in_rests_for_the_lost_sign_in_and_a_good_ping_ends_it(self):
        self.save()
        self.fake["usage"] = str(FIXTURES / "not_signed_in.jsonl")
        self.fake_says()
        shown = self.hansa("ping", "ag")
        self.assertIn("ag: NOT ok", shown)
        self.assertIn("not logged in", shown.lower())
        self.assertEqual(self.desk.provider_state()["ag"]["rest_kind"], "login")
        login = f"HOME={shlex.quote(str(self.home))} {shlex.quote(str(FAKES / 'agy'))}"
        self.assertIn(f"`{login}`", provider_problem(self.desk, self.desk.settings(), "ag"))
        self.desk.set_provider_state("ag", cool_until=time.time() - 1)  # as test_antigravity's: a ping may end it
        self.full_quota()
        self.fake_says()
        shown = self.hansa("ping", "ag")
        self.assertIn("ag: ok", shown)
        self.assertIn("ag: ended its rest after the lost login", shown)
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "ag"), "")
        self.assertFalse((self.agy / "agy-record.json").exists(), "agy was given a task")

    def test_a_follow_up_on_the_same_lane_starts_a_new_conversation(self):
        self.save()
        self.fake_says()
        d = Dispatcher(self.desk)
        first = self.settle(d, self.desk.new_task("Report the result", lane="a"))
        self.assertEqual(first["state"], "done", first)
        said = self.hansa("retry", first["id"], "Say more.")
        tid = said.split()[0]
        (self.agy / "agy-record.json").unlink()
        m = self.settle(d, tid)
        self.assertEqual((m["state"], m["parent"]), ("done", first["id"]), m)
        self.ran_the_adapter()
        self.assertNotEqual(m["session_id"], first["session_id"])
        self.assertNotIn("--resume", json.loads((self.agy / "agy-record.json").read_text())["argv"])
        shown = self.hansa("show", tid)
        self.assertEqual(shown.partition("report:\n")[2].partition("\n")[0], "  Created [c.txt](c.txt).")
        self.assertIn("conversation: a new one, as the earlier task ran on the Antigravity adapter, which leaves no "
                      "conversation to go on from", shown)

    def test_a_run_past_the_lanes_ceiling_of_turns_stops_without_continuing_and_shows_the_ceiling(self):
        from contrib.antigravity.tests.agykit import processes_refused as agy_processes_refused
        from hansa import run
        s = self.save()
        s["lanes"]["a"]["max_turns"] = 2
        self.assertEqual(self.desk.save_settings(s), [])
        cid = "8bfc5a1a-0000-4000-8000-000000000002"
        check_children = not agy_processes_refused()
        # A child in its own session, as agy runs a command on its pty (test_stop.py's RUNNING), waited until its
        # pid files exist before the third tool step stops the run; skipped only where the adapter cannot list procs.
        left_running = [
            {"fake": "command", "line": "sleep 300 & echo $! > @@DIR@@/cmd-child; echo $$ > @@DIR@@/cmd-shell; wait"},
            {"fake": "command", "line": "while [ ! -s @@DIR@@/cmd-child ] || [ ! -s @@DIR@@/cmd-shell ]; do sleep 0.05; done",
             "wait": True},
        ] if check_children else []

        def recorded_pids():
            pids = []
            for name in ("agy-record.json", "srt-record.json"):
                path = self.agy / name
                if path.exists():
                    pids.append(json.loads(path.read_text())["pid"])
            for name in ("cmd-shell", "cmd-child"):
                path = self.agy / name
                if path.exists() and path.read_text().strip().isdigit():
                    pids.append(int(path.read_text().strip()))
            return pids

        def reap():
            for pid in recorded_pids():
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        self.addCleanup(reap)

        self.fake_says(self.made(
            "over-turns.jsonl",
            {"event": "init", "conversation_id": cid, "init": {"model": MODEL, "cwd": "/w", "tools": ["run_command"],
                                                               "permission_mode": "always-proceed"}},
            agent_text(cid, 1, "Looking at the files.\n"),
            agent_done(cid, 1, input_tokens=4000, output_tokens=100, cache_read_tokens=1000),
            tool_step(cid, 2, "ACTIVE"),
            tool_step(cid, 2, "DONE"),
            *left_running,
            agent_text(cid, 3, "Still working.\n"),
            agent_done(cid, 3, input_tokens=7000, output_tokens=150, cache_read_tokens=2000),
            tool_step(cid, 4, "ACTIVE"),
            tool_step(cid, 4, "DONE"),
            tool_step(cid, 5, "ACTIVE"),  # third tool step, past the lane's ceiling of 2 turns
            {"fake": "hang"},
        ))
        tid = self.desk.new_task("Keep taking steps", lane="a")
        t0 = time.time()
        m = self.settle(Dispatcher(self.desk), tid)
        self.assertLess(time.time() - t0, 60, "the fake agy hangs 300 s: it was stopped at the ceiling, not waited for")
        self.ran_the_adapter()
        # The task fails at the turn ceiling, keeping everything agy wrote so far, with no retry and no provider rest.
        expected_error = f"stopped at the ceiling of 2 turns: {run.CEILING}"
        self.assertEqual((m["state"], m["error"]), ("failed", expected_error), m)
        self.assertNotIn("report was written after the stop", m["error"])
        # Stopped at the ceiling, with the adapter's answer as the run's record.
        self.assertEqual(len(self.calls("agy")), 1, self.calls("agy"))
        self.assertEqual(len(self.calls("srt")), 1, self.calls("srt"))
        self.assertIsNone(m.get("wrap_up"), m)
        self.assertEqual((m["subtype"], m["turns"]), ("error_max_turns", 3))
        answer = json.loads((self.desk.tasks_dir / tid / "run.json").read_text())
        report = ("Looking at the files.\n\nStill working.\n\nRecent tool steps\n"
                  "- run_command: ls\n- run_command: ls\n- run_command: ls")
        self.assertEqual((answer["subtype"], answer["num_turns"], answer["result"]),
                         ("error_max_turns", 3, report))
        self.assertEqual(m["attempts"], [], m)
        self.assertEqual(self.desk.provider_state(), {})
        self.nothing_committed(m)
        self.assertEqual((self.desk.tasks_dir / tid / "result.md").read_text(), report + "\n")
        shown = self.hansa("show", tid)
        self.assertIn(f"{tid} · failed · lane a · ag ({MODEL}", shown)
        self.assertIn(f"error: {expected_error}", shown)
        self.assertNotIn("report was written after the stop", shown)
        self.assertIn("report:\n  Looking at the files.\n  \n  Still working.\n", shown)
        self.assertNotIn("resume is not supported", shown)
        self.assertIn(f"usage {MODEL}: in 11,000 · out 250 · cache read 3,000 · cache write 0", shown)
        self.assertIn(f"the report (hansa show {tid} --report) holds what the worker had written", shown)
        self.assertIn("hansa lane set a max_turns N or --max-turns on the task", shown)
        pids = recorded_pids()
        self.assertEqual(len(pids), 4 if check_children else 2, pids)
        until(self, lambda: not any(run.alive(pid) for pid in pids), 10,
              failure=lambda: f"still running after turn ceiling: {[p for p in pids if run.alive(p)]}")


def stderr(text) -> dict:
    return {"fake": "stderr", "text": text}


def agent_text(cid: str, index: int, text: str) -> dict:
    return {"event": "step_update", "step_update": {"conversation_id": cid, "step_index": index, "state": "ACTIVE",
                                                    "step_type": "agent_response", "text_delta": text}}


def agent_done(cid: str, index: int, *, input_tokens: int, output_tokens: int, cache_read_tokens: int) -> dict:
    total = input_tokens + output_tokens + cache_read_tokens
    return {"event": "step_update", "step_update": {
        "conversation_id": cid, "step_index": index, "state": "DONE", "step_type": "agent_response",
        "duration_seconds": 1.0, "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens,
                                           "thinking_tokens": 0, "cache_read_tokens": cache_read_tokens,
                                           "total_tokens": total}}}


def tool_step(cid: str, index: int, state: str = "ACTIVE", command: str = "ls") -> dict:
    return {"event": "step_update", "step_update": {
        "conversation_id": cid, "step_index": index, "state": state, "step_type": "tool", "tool_name": "run_command",
        "tool_info": {"name": "run_command", "parameters": {"CommandLine": command}}}}


def agy_error(**fields) -> dict:
    """agy's AGY_ERROR line on stderr, as it prints one when a turn ends on a model or API error."""
    return stderr("AGY_ERROR: " + json.dumps(fields))


def iso(t: int) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def usage_answer(gemini) -> dict:
    """The quota command's answer (the shape contrib/antigravity/tests/test_errors.py measured): the Gemini group's
    buckets, each (remaining_fraction, reset_time)."""
    return {"status": "SUCCESS", "num_turns": 0, "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [{"id": f"b{i}", "remaining_fraction": left, "reset_time": at}
                                              for i, (left, at) in enumerate(gemini)]}]}}}


MODELS = ("gemini-4-neon-high       Gemini 4 Neon (High)", f"{MODEL}     Gemini 3.8 Flash (Low)")
