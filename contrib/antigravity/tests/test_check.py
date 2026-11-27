"""hansa's provider check on Antigravity (a call without --session-id): no model call. In a sandbox of its own, agy's
quota command, then `agy models`; answered as the Codex shim answers a check, so hansa's check_provider judges it."""
import os
import shlex
import sys
import time
import unittest.mock

from .agykit import FAKES, MODEL, WRAPPER, Scratch, hansa_run, shim
from .test_errors import NOT_SIGNED_IN, SERVER, iso, usage_answer

from hansa.cli import init_desk  # noqa: E402

MODELS = ("gemini-4-neon-high       Gemini 4 Neon (High)", "gemini-4-neon-xhigh      Gemini 4 Neon (XHigh)",
          "gemini-4-neon-medium     Gemini 4 Neon (Medium)", "gemini-4-neon-low        Gemini 4 Neon (Low)",
          "gemini-3.8-flash-high    Gemini 3.8 Flash (High)", "gemini-3.8-flash-medium  Gemini 3.8 Flash (Medium)",
          "gemini-3.8-flash-low     Gemini 3.8 Flash (Low)", "gemini-pro-orchestrator  Gemini Pro Orchestrator",
          "claude-opus-5-5-high     Claude Opus 5.5 (High)", "gpt-oss-120b-medium      GPT OSS 120B (Medium)")
FULL = usage_answer({"Gemini Models": [(1, iso(int(time.time()) + 3600)), (0.7, iso(int(time.time()) + 86400))],
                     "Claude and GPT models": [(1, "1970-01-01T00:00:00Z"), (1, "1970-01-01T00:00:00Z")]})


class Check(Scratch):
    def given(self, usage=FULL, models=MODELS, usage_events=()):
        self.fake["usage"] = self.made("usage.jsonl", *([usage] if usage is not None else []), *usage_events)
        self.fake["models"] = self.made("models.jsonl", lines=models)

    def failed(self, run, code):
        self.assertEqual((code, run["subtype"], run["is_error"]), (1, "error_during_execution", True), run["result"])
        return run

    def test_a_good_check(self):
        self.given()
        run, code = self.run_check()
        self.assertEqual(code, 0, self.err)
        self.assertEqual((run["type"], run["subtype"], run["is_error"], run["result"]), ("result", "success", False, "OK"))
        self.assertEqual(list(run["modelUsage"]), [MODEL])  # hansa names the models of modelUsage
        self.assertEqual(run["usage"], run["modelUsage"])
        calls = self.calls("agy")
        self.assertEqual([c["argv"] for c in calls], [list(shim.USAGE_ARGS), ["models"]])
        self.assertEqual([c["stdin"] for c in calls], ["", ""])  # no task: not hansa's "Reply with ..."
        self.assertFalse((self.root / "agy-record.json").exists(), "no run")
        for c in calls:
            self.assertEqual(c["env"]["HOME"], str(self.home))
            self.assertEqual(os.listdir(c["cwd"]) if os.path.exists(c["cwd"]) else [], [])
            self.assertTrue(c["cwd"].startswith(os.path.realpath(self.tmp) + "/agy-check-"), c["cwd"])
            self.assertFalse(os.path.exists(c["cwd"]), "the check's folder is removed")
            for k in ("HANSA_TASK", "HANSA_PICTURES_DIR", "ANTHROPIC_AUTH_TOKEN", "HANSA_ANTIGRAVITY_HOME"):
                self.assertNotIn(k, c["env"])

    def test_its_sandbox(self):
        self.given()
        self.policy["check_denied"] = [str(self.root / "desk-secrets")]
        run, code = self.run_check()
        self.assertEqual(code, 0, self.err)
        [first, second] = self.calls("srt")
        self.assertEqual(first["settings"], second["settings"])
        box = first["settings"]
        folder = self.calls("agy")[0]["cwd"]  # the empty working folder: the check's only writable place
        want = {"allowedDomains": list(shim.AGY_HOSTS), "deniedDomains": []}
        if sys.platform == "darwin":
            want["allowLocalBinding"] = True
        self.assertEqual(box["network"], want)
        fs = box["filesystem"]
        self.assertEqual(fs["allowWrite"], shim.both([folder]) + shim.home_writes(str(self.home)))
        self.assertEqual((fs["allowRead"], fs["denyWrite"]), ([], []))
        for p in (self.root / "desk-secrets", self.account / ".ssh", self.account / ".gemini", self.root / "check"):
            self.assertIn(str(p), fs["denyRead"])
        self.assertNotIn("allowPty", box)

    def test_local_binding_on_macos_only(self):
        self.assertTrue(shim.check_settings("/f", "/h", [], "darwin")["network"]["allowLocalBinding"])
        self.assertNotIn("allowLocalBinding", shim.check_settings("/f", "/h", [], "linux")["network"])

    def test_not_signed_in(self):
        self.given(usage=None, usage_events=NOT_SIGNED_IN)
        run = self.failed(*self.run_check())
        hint = f"sign in again with `HOME={shlex.quote(str(self.home))} {shlex.quote(str(FAKES / 'agy'))}`"
        self.assertTrue(run["login_hint"].startswith(hint), run["login_hint"])
        self.assertEqual(hansa_run.unusable_reason(run, self.err), ("login", f"not logged in; {run['login_hint']}"))
        self.assertEqual([c["argv"][:1] for c in self.calls("agy")], [["-p"]], "agy models is not run")

    def test_another_failure_of_the_quota_command(self):
        self.given(usage=None, usage_events=SERVER)
        run = self.failed(*self.run_check())
        self.assertEqual(hansa_run.network_reason(run, self.err), "the provider had a server error (HTTP 503)")

    def test_the_models_group_has_nothing_left(self):
        t = int(time.time()) + 2 * 3600
        self.given(usage=usage_answer({"Gemini Models": [(0, iso(t)), (0.5, iso(t + 86400))]}))
        run = self.failed(*self.run_check())
        self.assertEqual(run["api_error_status"], 429)
        self.assertEqual(run["result"], f"API Error: 429 usage limit reached (Antigravity: the quota of Gemini Models "
                                        f"is used up, until {iso(t)}) · resets_at: {t}")
        self.assertEqual(hansa_run.unusable_reason(run, self.err), ("quota", "out of quota (HTTP 429)"))
        self.assertEqual(hansa_run.reset_time(run["result"]), t)
        self.assertEqual(len(self.calls("agy")), 1)

    def test_another_groups_empty_bucket_does_not_matter(self):
        self.given(usage=usage_answer({"Gemini Models": [(1, iso(int(time.time()) + 3600))],
                                       "Claude and GPT models": [(0, iso(int(time.time()) + 3600))]}))
        run, code = self.run_check()
        self.assertEqual((code, run["result"]), (0, "OK"))

    def test_a_level_the_list_has_not(self):
        self.given()
        run = self.failed(*self.run_check(model="gemini-4-neon", effort="max"))
        self.assertEqual(run["api_error_status"], 404)
        self.assertEqual(run["result"], "API Error: 404 the model is not available (Antigravity: `agy models` does not "
                                        "list gemini-4-neon-max; ids that begin like it: gemini-4-neon-high, "
                                        "gemini-4-neon-xhigh, gemini-4-neon-medium, gemini-4-neon-low; hansa's settings "
                                        "name a model by its id)")
        self.assertEqual(hansa_run.unusable_reason(run, self.err), ("model", "the provider does not know the model"))

    def test_a_display_name_is_not_an_id(self):
        self.given()
        run = self.failed(*self.run_check(model="Gemini 3.8 Flash (Low)"))
        self.assertIn("does not list Gemini 3.8 Flash (Low); no id begins like it", run["result"])
        self.assertEqual(hansa_run.unusable_reason(run, self.err)[0], "model")

    def test_names_and_levels(self):
        ids = shim.models_listed("\n".join(MODELS))
        self.assertEqual(len(ids), len(MODELS))
        for model, effort, listed in (("gemini-4-neon-high", "", True), ("gemini-4-neon-high", "low", True),
                                      ("gemini-4-neon", "high", True), ("gemini-4-neon", "", True),
                                      ("gemini-4-neon", "max", False), ("gemini-pro-orchestrator", "high", True),
                                      ("gemini-4-neon-max", "", False), ("gemini-4", "", False), ("", "", True)):
            with self.subTest(model=model, effort=effort):
                self.assertEqual(shim.model_missing(model, effort, ids) == "", listed)
        many = [f"gemini-x-{i}-high" for i in range(15)]
        self.assertEqual(shim.model_missing("gemini-x", "max", many).count("-high"), shim.MODELS_SHOWN)

    def test_json_answer_handles_deeply_nested_json(self):
        deep = "[" * 100000 + "]" * 100000
        self.assertIsNone(shim.json_answer(deep))
        self.assertEqual(shim.json_answer(f'{deep}\n{{"status": "SUCCESS"}}\n'), {"status": "SUCCESS"})

    def test_a_link_among_the_writable_folders_is_refused(self):
        self.given()
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (self.home / ".gemini").symlink_to(elsewhere, target_is_directory=True)
        run = self.failed(*self.run_check())
        self.assertEqual(run["result"], f"hansa-antigravity-shim: {self.home / '.gemini'} is a symbolic link; it must "
                                        "be a real folder (remove the link)")
        self.assertEqual(self.calls("agy"), [])
        self.assertEqual(os.listdir(elsewhere), [])


class HansasCheck(Scratch):
    """hansa's own check_provider, its command line, folder and judgment, on a desk whose provider reaches this adapter.
    hansa does not know the Antigravity kind yet: its settings reach the adapter through provider_env."""

    def setUp(self):
        super().setUp()
        state = unittest.mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")})
        state.start()
        self.addCleanup(state.stop)
        self.desk = init_desk(self.root / "desk")
        s = self.desk.settings()
        s["providers"]["agy"] = {"kind": "compatible", "model": MODEL, "effort": "",
                                 "base_url": "http://antigravity.invalid"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("agy", "sk-placeholder-0001")

    def check(self):
        (self.root / "fake.json").write_text(__import__("json").dumps(self.fake))
        settings = {k: v for k, v in self.env(TMPDIR=None).items() if k.startswith("HANSA_ANTIGRAVITY_")}
        given = hansa_run.provider_env
        with unittest.mock.patch.dict(os.environ, {"TMPDIR": str(self.tmp)}), \
                unittest.mock.patch.object(hansa_run, "provider_env",
                                           lambda *a, **kw: {**given(*a, **kw), **settings, "TMPDIR": str(self.tmp)}):
            return hansa_run.check_provider(self.desk, "agy", timeout=60, claude=str(WRAPPER))

    def test_a_good_check_passes_and_a_lost_sign_in_rests(self):
        Check.given(self)
        r = self.check()
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["detail"], MODEL)
        Check.given(self, usage=None, usage_events=NOT_SIGNED_IN)
        r = self.check()
        self.assertFalse(r["ok"], r)
        self.assertIn("not logged in; sign in again with `HOME=", r["detail"])
        self.assertIn("opens agy for signing in", hansa_run.provider_problem(self.desk, self.desk.settings(), "agy"))
