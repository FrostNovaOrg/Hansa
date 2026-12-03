"""The tests of the Codex provider (kind codex: its settings, homes, packages, login, rests and page), moved out of tests/test_hansa.py's DeskTest."""
import copy
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.git_env as git_env  # noqa: E402 - as hansa is imported: every git in a test reads it
git_env.apply()

from hansa import alert, notify, views  # noqa: E402
from hansa.desk import Desk, now, public_settings, validate, write_json  # noqa: E402
from hansa.run import Dispatcher, provider_problem, waiting_reason  # noqa: E402
from hansa.web import _save_settings as save_from_page  # noqa: E402
from tests.kit import setUpModule, as_home, sh, sh_out  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402


class CodexTest(DeskCase):
    # -- a Claude Code session's identity stays out of what hansa starts (hansa/__init__.py) -------------------
    def test_both_limits_reach_codex_workers_and_verifiers(self):
        from hansa import run_results
        s = self.codex_runtime_settings()
        s["lanes"]["a"].update(timeout_min=83, max_turns=47)
        self.assertEqual(self.desk.save_settings(s), [])
        for kind in ("task", "verify"):
            with self.subTest(kind=kind):
                with self.codex_runtime() as (calls, record), \
                        unittest.mock.patch.object(run_results, "now", return_value=1900000000) as clock, \
                        unittest.mock.patch("hansa.run_workers.now", clock):
                    m = self.codex_attempt(kind=kind, max_turns=13 if kind == "verify" else 0)
                self.assertEqual(m["exit"], 0, m)
                self.assertEqual((m["started"], m["finished"]), (1900000000, 1900000000))
                [call] = calls
                worker_argv = call["argv"]
                ceiling = worker_argv[worker_argv.index("--max-turns") + 1]
                self.assertEqual(ceiling, "13" if kind == "verify" else "47")
                argv = json.loads(record.read_text())["argv"]
                [system] = [json.loads(arg.split("=", 1)[1]) for arg in argv
                            if arg.startswith("developer_instructions=")]
                system = " ".join(system.split())
                self.assertIn("83 minutes in all", system)
                self.assertIn("counted from " + time.strftime("%H:%M", time.localtime(m["started"])), system)
                for words in (f"ceiling of {ceiling} (counting commands and file changes)",
                              "or when time is up", "cannot continue the run",
                              "what you have written in your messages", "a few lines at a time", "before either limit"):
                    self.assertIn(words, system)
                if kind == "verify":
                    self.assertIn("write your verdict and report well before either limit, and a verdict on what you "
                                  "reached is worth more than none", system)
                else:
                    self.assertIn("write your report well before either limit.", system)
                    self.assertNotIn("a verdict on what you reached", system)

    def test_codex_shared_rests_same_home_on_one_and_two_desks(self):
        from hansa import rests, run
        other = self.codex_rest_desks()
        home = Path(self.desk.settings()["providers"]["codex"]["codex_home"])
        home.mkdir()
        link = self.tmp / "codex-link"
        link.symlink_to(home, target_is_directory=True)
        spellings = [str(home), str(home) + "/", str(link), str(link) + "/"]
        if self.ignores_case():
            spellings.append(str(home).swapcase())
        for spelling in spellings:
            with self.subTest(spelling=spelling):
                for desk in (self.desk, other):
                    s = desk.settings()
                    s["providers"]["peer"]["codex_home"] = spelling
                    self.assertEqual(desk.save_settings(s), [])
                until = run.rest_provider(self.desk, self.desk.settings(), "codex", "quota", "usage limit")
                for desk, name in ((self.desk, "peer"), (other, "codex"), (other, "peer")):
                    st = Desk(desk.root).provider_state().get(name, {})
                    self.assertEqual(st.get("cool_until"), until)
                    self.assertTrue(st.get("shared_rest"))
                    self.assertEqual(st.get("rest_how"), "shared")
                    self.assertEqual(st.get("rest_kind"), "shared")
                self.assertEqual(len(rests.read()), 1)
                self.assertNotIn(str(home), rests.rests_file().read_text())
                rests.record(other, "peer", checked=True)
                for desk in (self.desk, other):
                    for name in ("codex", "peer"):
                        self.assertFalse(Desk(desk.root).provider_state().get(name, {}).get("cool_until"))
        run.rest_provider(self.desk, self.desk.settings(), "codex", "credit", "credit too low")
        since = self.desk.provider_state()["codex"]["credit_since"]
        for name in ("codex", "peer"):
            self.assertEqual(other.provider_state()[name]["credit_since"], since)
        from hansa.web import _top_up_provider
        self.assertTrue(_top_up_provider(other, "peer")["ok"])
        for desk in (self.desk, other):
            self.assertFalse(desk.provider_state().get("codex", {}).get("credit_since"))

    def test_codex_shared_rests_different_homes_stay_separate(self):
        from hansa import rests, run
        other = self.codex_rest_desks()
        home = Path(self.desk.settings()["providers"]["codex"]["codex_home"])
        home.mkdir()
        # On a case-sensitive volume even case-only differences name separate logins.
        separate = home.with_name(home.name.upper()) if not self.ignores_case() else self.tmp / "other-login"
        separate.mkdir()
        s = other.settings()
        for name in ("codex", "peer"):
            s["providers"][name]["codex_home"] = str(separate)
        self.assertEqual(other.save_settings(s), [])
        until = run.rest_provider(self.desk, self.desk.settings(), "codex", "quota", "usage limit")
        self.assertEqual(len(rests.read()), 1)
        for name in ("codex", "peer"):
            self.assertFalse(other.provider_state().get(name, {}).get("cool_until"))
        other_until = run.rest_provider(other, s, "codex", "quota", "usage limit")
        self.assertEqual(len(rests.read()), 2)
        for desk, expected in ((self.desk, until), (other, other_until)):
            self.assertEqual(desk.provider_state()["peer"]["cool_until"], expected)

    def test_codex_shared_rests_never_share_with_other_kinds(self):
        from hansa import rests, run
        other = self.codex_rest_desks()
        for desk in (self.desk, other):
            s = desk.settings()
            s["providers"]["claude"]["config_dir"] = s["providers"]["codex"]["codex_home"]
            s["providers"]["api"] = {"kind": "compatible", "model": "gpt-example",
                                     "base_url": "https://codex.example.invalid"}
            self.assertEqual(desk.save_settings(s), [])
            desk.write_key("api", "sk-codex-rest-test")
        until = run.rest_provider(self.desk, self.desk.settings(), "codex", "quota", "usage limit")
        self.assertEqual(len(rests.read()), 1)
        self.assertEqual(other.provider_state()["codex"]["cool_until"], until)
        for name in ("claude", "api"):
            self.assertFalse(other.provider_state().get(name, {}).get("cool_until"))
        rests.record(other, "codex", checked=True)
        for name in ("claude", "api"):
            run.rest_provider(other, other.settings(), name, "quota", "usage limit")
            for codex in ("codex", "peer"):
                self.assertFalse(self.desk.provider_state().get(codex, {}).get("cool_until"))
        self.assertEqual(len(rests.read()), 3)

    def test_codex_shared_rests_missing_home_has_no_runtime_default(self):
        from hansa import rests, run
        self.codex_rest_desks()
        run.rest_provider(self.desk, self.desk.settings(), "codex", "quota", "usage limit")
        original = rests.read()
        for value in (None, "", 42, False, "relative-home"):
            with self.subTest(home=value):
                s = self.desk.settings()
                if value is None:
                    del s["providers"]["peer"]["codex_home"]
                else:
                    s["providers"]["peer"]["codex_home"] = value
                problems = validate(s, self.desk.root)
                self.assertTrue(any(p.detail["values"].get("provider") == "peer" and
                                    p.detail["values"].get("field") == "codex_home"
                                    for p in problems))
                # A hand-written invalid provider must not acquire another login's rest or break its desk's reads.
                write_json(self.desk.settings_path, s)
                self.assertFalse(self.desk.provider_state().get("peer", {}).get("cool_until"))
                rests.record(self.desk, "peer", cool_until=time.time() + 3600)
                self.assertEqual(rests.read(), original)

    def test_codex_shared_rests_leave_subscription_and_compatible_identities_unchanged(self):
        from hansa import rests, run
        from hansa.desk import claude_home
        for compatible in (False, True):
            with self.subTest(compatible=compatible):
                other = self.shared_rest_desks(compatible)
                p = self.desk.settings()["providers"]["claude"]
                identity = ([p["base_url"], self.desk.read_key("claude")] if compatible else
                            str(claude_home(self.desk.state_dir, "claude", p).resolve()))
                self.assertEqual(rests.login(self.desk, "claude", p), rests.fingerprint(identity))
                until = run.rest_provider(self.desk, self.desk.settings(), "claude", "quota", "usage limit")
                st = other.provider_state()["claude"]
                self.assertEqual(st["cool_until"], until)
                self.assertTrue(st["shared_rest"])

    def test_a_codex_connection_entry_runs_the_named_entrys_program_and_home_with_its_own_model(self):
        from hansa import run
        from hansa.desk import provider_entry
        s = self.codex_settings()
        program = Path(s["providers"]["codex"]["codex_path"])
        program.parent.mkdir(parents=True, exist_ok=True)
        program.write_text("#!/bin/sh\n")
        program.chmod(0o755)
        s["providers"]["codex-two"] = {"connection": "codex", "model": "gpt-other", "effort": "low"}
        self.assertEqual(self.desk.save_settings(s), [])
        s = self.desk.settings()
        p = provider_entry(s, "codex-two")
        env = run.provider_env(self.desk, "codex-two", p)
        self.assertEqual((env["HANSA_CODEX_BIN"], env["HANSA_CODEX_HOME"]),
                         (str(program), s["providers"]["codex"]["codex_home"]))
        self.assertEqual(Path(env["CLAUDE_CONFIG_DIR"]).name, "claude-codex-two")
        self.assertEqual((p["model"], p["effort"]), ("gpt-other", "low"))
        with self.assertRaises(ValueError):  # Codex has no key, through a connection neither
            self.desk.write_key("codex-two", "sk-any-key-at-all")
        seen = []

        def answer(argv, **kwargs):
            seen.append((argv, kwargs["env"]))
            return subprocess.CompletedProcess(argv, 0, json.dumps({"type": "result", "result": "OK"}), "")
        with unittest.mock.patch.object(run.subprocess, "run", answer):
            self.assertTrue(run.check_provider(self.desk, "codex-two")["ok"])
        [(argv, env)] = seen
        self.assertEqual((argv[0], argv[argv.index("--model") + 1]), (str(run.CODEX_ADAPTER), "gpt-other"))
        self.assertEqual(env["HANSA_CODEX_HOME"], s["providers"]["codex"]["codex_home"])
        # the worker's read fence keeps the named entry's home closed, as for the entry itself
        self.assertIn(s["providers"]["codex"]["codex_home"], [str(x) for x in run.worker_read_denials(self.desk)])

    def test_every_codex_refusal_gives_the_page_a_rule_it_words_in_both_languages(self):
        # The page words a refused Codex field from its rule and values (validationCodex), not from the English sentence.
        page = (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text(encoding="utf-8")
        tables = re.findall(r"validationCodex:\{(.*?)\},\n", page, re.DOTALL)
        self.assertEqual(len(tables), 2)  # Chinese and English
        worded = [set(re.findall(r"(?:^|,)\s*(\w+):(?:\(\)|v) =>", t)) for t in tables]
        s = self.codex_settings()
        own = self.tmp / "account"
        (own / ".codex").mkdir(parents=True)
        link = self.tmp / "desk-link"
        link.symlink_to(self.desk.root)
        cases = {"path": {"codex_path": "relative/codex"}, "web_search": {"web_search": "sometimes"},
                 "features": {"disabled_features": ["not a name"]}, "account_home": {"codex_home": str(own)},
                 "account_codex": {"codex_home": str(own / ".codex" / "x")},
                 "overlaps": {"codex_home": str(link / "inner")},
                 "inside_denied": {"codex_path": str(self.tmp / "codex-login" / "codex")},
                 "other_kind_home": {"codex_home": str(self.tmp / "ag-login" / "inner")}}
        s["providers"]["ag"] = {"kind": "antigravity", "model": "gemini-x", "effort": "",
                                "antigravity_path": str(self.tmp / "tools" / "agy"), "antigravity_home": str(self.tmp / "ag-login")}
        seen = {}
        with as_home(own):
            for rule, fields in cases.items():
                changed = copy.deepcopy(s)
                changed["providers"]["codex"].update(fields)
                details = [p.detail for p in validate(changed, self.desk.root) if str(p).startswith("provider codex:")]
                self.assertTrue(details, rule)
                for d in details:
                    self.assertEqual((d["code"], d["values"]["reason"], d["values"]["provider"]), ("field_rule", "codex", "codex"))
                    seen.setdefault(d["values"]["rule"], d["values"])
        self.assertEqual(set(seen), set(cases))
        for table in worded:
            self.assertEqual(table, set(cases))
        self.assertEqual(seen["overlaps"]["place"], "desk")
        alias = seen["overlaps"]["alias"]  # the folder spelled two ways: the page names both
        self.assertEqual(len(alias), 2)
        self.assertIn(str(link), alias[0] + " " + alias[1])
        self.assertEqual(seen["inside_denied"]["path"], str(self.tmp / "codex-login"))
        self.assertEqual({k: seen["other_kind_home"][k] for k in ("other_provider", "other_field", "path")},
                         {"other_provider": "ag", "other_field": "antigravity_home", "path": str(self.tmp / "ag-login")})

    def test_the_settings_answer_names_the_codex_homes_kept_from_workers_in_the_tilde_form(self):
        own = self.tmp / "account"
        own.mkdir()
        s = self.desk.settings()
        s["providers"]["cx"] = {"kind": "codex", "model": "gpt-example", "effort": "",
                                "codex_path": str(self.tmp / "tools" / "codex"), "codex_home": str(own / "codex-home")}
        s["providers"]["outside"] = {**s["providers"]["cx"], "codex_home": str(self.tmp / "other-home")}
        with as_home(own):
            self.assertEqual(self.desk.save_settings(s), [])
            homes = public_settings(self.desk)["codex_homes_no_read"]
        self.assertEqual(homes, [{"provider": "cx", "path": "~/codex-home"},
                                 {"provider": "outside", "path": str(self.tmp / "other-home")}])

    def test_codex_login_check_carries_the_status_login_remedy(self):
        from hansa import run
        for status, said in ((None, ""), (401, ""), (403, ""), (401, "fixture auth detail")):
            with self.subTest(status=status, said=said):
                result = self.codex_login_check(status, said)
                reason = "not logged in" + (f" (HTTP {status})" if status else "")
                reason += f": {said}" if said else ""
                self.assertEqual((result["ok"], result["detail"]), (False, reason))
                self.assertEqual(self.desk.provider_state()["codex"]["reason"], reason)
                with unittest.mock.patch("hansa.cli.check_provider", return_value=result):
                    self.assertEqual(self.hansa("ping", "codex"), f"codex: NOT ok - {reason}\n")
                message = result["detail_message"]
                self.assertEqual(message["code"], "provider_login")
                self.assertEqual(message["text"], provider_problem(self.desk, self.desk.settings(), "codex"))
                self.assertEqual(message["values"]["login"],
                                 f"`{run.codex_login(self.desk.settings()['providers']['codex'])}`")

    def test_a_codex_ping_reply_reads_as_before_for_every_answer(self):
        """check_provider annotates its reply knowing the provider's kind; a Codex provider's reads as it did without
        it (its login reply: test_codex_login_check_carries_the_status_login_remedy)."""
        from hansa import run
        from hansa.page_messages import describe
        self.codex_login_check()  # saves the Codex provider with a program that exists
        answers = {"ok": (0, {"result": "OK", "modelUsage": {"gpt-x": {}}}),
                   "stopped": (1, {"is_error": True, "subtype": "error_max_turns", "stop_reason": "tool_use",
                                   "terminal_reason": "max_turns", "modelUsage": {"gpt-x": {}}}),
                   "model": (1, {"is_error": True, "result": "API Error: 400 model_not_found"}),
                   "credit": (1, {"is_error": True, "result": "Credit balance is too low"}),
                   "limit": (1, {"is_error": True, "result": "You've hit your usage limit", "api_error_status": 429}),
                   "server": (1, {"is_error": True, "result": "API Error: 500 upstream failed", "api_error_status": 500}),
                   "nothing": (1, None)}
        for name, (code, out) in answers.items():
            with self.subTest(answer=name):
                write_json(self.desk.state_dir / "providers.json", {})
                answer = subprocess.CompletedProcess([], code, json.dumps(out) if out else "", "")
                with unittest.mock.patch.object(run.subprocess, "run", return_value=answer):
                    result = run.check_provider(self.desk, "codex")
                self.assertEqual(result["ok"], name in ("ok", "stopped"))
                self.assertEqual(result["detail_message"], describe(result["detail"]))
                if name == "model":
                    self.assertEqual(result["detail"], run.model_text(self.desk.settings()["providers"]["codex"]["model"], kind="codex"))
                    self.assertEqual(result["detail_message"]["values"]["kind"], "codex")

    def test_codex_login_ping_and_status_read_in_the_page_language(self):
        from hansa import run
        for status, said in ((None, ""), (401, ""), (403, ""), (401, "fixture auth detail")):
            result = self.codex_login_check(status, said)
            command = run.codex_login(self.desk.settings()["providers"]["codex"])
            for language in ("zh", "en"):
                with self.subTest(status=status, said=said, language=language):
                    shown = self.message_page(check=result, language=language)
                    for where in ("check", "status"):
                        self.assertIn(command, shown[where])
                        self.assertIn("hansa ping codex", shown[where])
                        if language == "zh":
                            self.assertIn("尚未登录", shown[where])
                            self.assertNotIn("not logged in", shown[where])
                            self.assertNotIn("/login", shown[where])
                        else:
                            self.assertIn("not logged in", shown[where])
                        if status:
                            self.assertIn(f"HTTP {status}", shown[where])
                        if said:
                            self.assertIn(said, shown[where])

    def test_codex_rest_messages_name_no_key_and_keep_the_login_command(self):
        from hansa import page_messages, run as hansa_run
        s = self.codex_settings()
        program = Path(s["providers"]["codex"]["codex_path"])
        program.parent.mkdir(parents=True)
        program.write_text("#!/bin/sh\n")
        program.chmod(0o755)
        self.assertEqual(self.desk.save_settings(s), [])
        s = self.desk.settings()
        # A lost login after its timed rest has ended still gives the page the login command hansa built.
        self.desk.set_provider_state("codex", reason="not logged in (HTTP 401)", cool_until=time.time() - 60)
        text = provider_problem(self.desk, s, "codex")
        said = page_messages.provider(text, self.desk.provider_state()["codex"], "codex", codex=True)
        self.assertEqual(said["code"], "provider_login")
        self.assertIn("CODEX_HOME=", said["values"]["login"])
        self.assertIn(" login", said["values"]["login"])
        self.assertIn(said["values"]["login"], text)
        # An unknown model: the settings answer's words for a Codex provider name no key.
        hansa_run.rest_provider(self.desk, s, "codex", "model", "", model="gpt-missing")
        message = public_settings(self.desk)["provider_model_messages"]["codex"]
        self.assertEqual((message["code"], message["values"]["codex"]), ("provider_model", True))
        self.assertNotIn("key", message["text"])
        self.assertNotIn("endpoint", message["text"])
        # An installation problem still takes precedence over an expired login rest in Status.
        self.desk.set_provider_state("codex", model_since=0, model_unknown="", reason="The session has expired",
                                     rest_kind="login", cool_until=time.time() - 60)
        program.unlink()
        row = next(row for row in views.status(self.desk)["providers"] if row["name"] == "codex")
        self.assertIn("cannot be run", row["problem"])
        self.assertEqual(row["problem_message"]["code"], "unknown")

    def test_codex_accepts_paths_and_defaults_without_existing_files(self):
        s = self.codex_settings()
        self.assertFalse(Path(s["providers"]["codex"]["codex_path"]).exists())
        self.assertFalse(Path(s["providers"]["codex"]["codex_home"]).exists())
        self.assertEqual(self.desk.save_settings(s), [])
        write_json(self.desk.settings_path, s)  # a hand-written file without the optional fields loads too
        loaded = Desk(self.desk.root).settings()["providers"]["codex"]
        self.assertEqual((loaded["ca_file"], loaded["web_search"]), ("", "disabled"))
        self.assertEqual(loaded["disabled_features"], ["apps", "plugins", "browser_use", "computer_use",
                                                     "image_generation", "multi_agent", "hooks"])
        loaded["disabled_features"].append("another")
        self.assertNotIn("another", self.desk.settings()["providers"]["codex"]["disabled_features"])
        for field, value in (("model", ""), ("effort", "unknown")):
            with self.subTest(field=field):
                changed = self.codex_settings()
                changed["providers"]["codex"][field] = value
                self.codex_refusal(changed, field)

    def test_codex_requires_absolute_program_and_home(self):
        s = self.codex_settings()
        for field in ("codex_path", "codex_home"):
            old = s["providers"]["codex"][field]
            for value in (None, "", "codex", "~/.codex", 42, False, "/bad\0path"):
                with self.subTest(field=field, value=value):
                    if value is None:
                        s["providers"]["codex"].pop(field, None)
                    else:
                        s["providers"]["codex"][field] = value
                    self.codex_refusal(s, field, "full path", "/")
            s["providers"]["codex"][field] = old

    def test_codex_home_cannot_be_account_home_or_ancestor(self):
        from hansa.desk import account_home
        s = self.codex_settings()
        own = Path(account_home())
        for path in ("/", str(own), str(own.parent), str(own / "child" / "..")):
            with self.subTest(path=path):
                s["providers"]["codex"]["codex_home"] = path
                self.codex_refusal(s, "codex_home", path, "account", str(own))

    def test_codex_home_cannot_use_accounts_codex_folder(self):
        from hansa.desk import account_home
        s = self.codex_settings()
        own = account_home() + "/.codex"
        for path in (own, own + "/child", own + "/../.codex//child/."):
            with self.subTest(path=path):
                s["providers"]["codex"]["codex_home"] = path
                self.codex_refusal(s, "codex_home", path, own)

    def test_codex_save_refuses_programs_in_builtin_no_read_folders(self):
        s = self.codex_settings()
        own = self.tmp / "account"
        own.mkdir()
        link = own / "codex-link"
        with as_home(own):
            for folder in (own / ".codex", own / ".codex" / "packages-next", own / ".ssh", own / ".aws"):
                target = folder / "bin" / "codex"
                link.symlink_to(target)
                for path in (str(target), str(link)):
                    with self.subTest(path=path, target=target):
                        s["providers"]["codex"]["codex_path"] = path
                        problems = self.desk.save_settings(s)
                        matching = [p for p in problems if p.detail.get("values", {}).get("field") == "codex_path"]
                        self.assertTrue(matching, problems)
                        values = matching[0].detail["values"]
                        self.assertEqual((values["reason"], values["rule"], values["value"]),
                                         ("codex", "inside_denied", path))
                        self.assertEqual(values["path"], str(own / (".codex" if ".codex" in str(folder) else folder.name)))
                        if path == str(link):
                            self.assertIn("alias", values)
                link.unlink()

    def test_codex_save_accepts_standard_package_install_and_keeps_principal_denials(self):
        s = self.codex_settings()
        own = self.tmp / "account"
        packages = own / ".codex" / "packages"
        target = packages / "standalone" / "v1" / "bin" / "codex"
        target.parent.mkdir(parents=True)
        target.write_text("#!/bin/sh\n")
        (packages / "standalone" / "current").symlink_to("v1", target_is_directory=True)
        link = own / "codex-link"
        link.symlink_to(packages / "standalone" / "current" / "bin" / "codex")
        alias = own / "packages-alias"
        alias.symlink_to(packages, target_is_directory=True)
        with as_home(own):
            for path in (str(target), str(link)):
                s["providers"]["codex"]["codex_path"] = path
                self.assertEqual(self.desk.save_settings(s), [])
                for entry in (own / ".codex", packages, packages / "codex-resources", target, alias):
                    with self.subTest(path=path, entry=entry):
                        changed = copy.deepcopy(s)
                        changed["workers_may_not_read"] = [str(entry)]
                        self.codex_refusal(changed, "codex_path", path, str(entry))

    def test_codex_detection_uses_server_env_path_and_local_bin_without_opening_codex(self):
        from hansa.desk import codex_suggestion, program
        own = self.tmp / "server-account"
        tools = own / "path-bin"
        local = own / ".local" / "bin" / "codex"
        target = own / ".codex" / "packages" / "v1" / "codex"
        override = own / "override" / "codex"
        for path in (target, tools / "codex", override):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("#!/bin/sh\nexit 99\n")
            path.chmod(0o755)
        local.parent.mkdir(parents=True)
        local.symlink_to(target)
        env = {"PATH": str(tools), "HANSA_CODEX_BIN": str(override)}
        s = self.desk.settings()
        with as_home(own), unittest.mock.patch("builtins.open", side_effect=AssertionError("detection opened a file")), \
                unittest.mock.patch("io.open", side_effect=AssertionError("detection opened a file")), \
                unittest.mock.patch("subprocess.run", side_effect=AssertionError("detection ran a program")), \
                unittest.mock.patch("os.listdir", side_effect=AssertionError("detection scanned a folder")):
            self.assertEqual(program("codex", env), str(override))
            env["HANSA_CODEX_BIN"] = str(own / "missing")
            self.assertEqual(program("codex", env), str(tools / "codex"))
            env["PATH"] = str(own / "empty-path")
            suggestion = codex_suggestion(s, env=env)
            self.assertEqual(suggestion, {"codex_path": str(local), "codex_home": str(own / "codex-home")})
            s["workers_may_not_read"] = [str(target.parent / "private")]
            refused = codex_suggestion(s, env=env)
            self.assertEqual((refused["codex_path"], refused["problem"]["values"]["rule"]), ("", "overlaps"))
            s["workers_may_not_read"] = []
            target.chmod(0o644)
            self.assertEqual(codex_suggestion(s, env=env)["codex_path"], "")
            target.unlink()
            target.mkdir()
            self.assertEqual(program("codex", env), "")  # an executable directory is not a program
            self.assertFalse((own / "codex-home").exists())

    def test_codex_detection_refuses_the_same_paths_as_save_and_keeps_existing_login(self):
        from hansa.desk import codex_suggestion
        own = self.tmp / "server-account"
        home = own / "codex-home"
        home.mkdir(parents=True)
        auth = home / "auth.json"
        auth.write_text("existing login")
        hidden = own / ".ssh" / "codex"
        hidden.parent.mkdir()
        hidden.write_text("#!/bin/sh\n")
        hidden.chmod(0o755)
        s = self.codex_settings()
        before, rev = self.desk.settings_path.read_bytes(), self.desk.settings_rev()
        with as_home(own):
            suggestion = codex_suggestion(s, self.desk.root, {"PATH": "", "HANSA_CODEX_BIN": str(hidden)})
            self.assertEqual((suggestion["codex_path"], suggestion["found"], suggestion["codex_home"]),
                             ("", str(hidden), str(home)))
            s["providers"]["codex"]["codex_path"] = str(hidden)
            [refusal] = [p for p in self.desk.save_settings(s) if p.detail["values"].get("field") == "codex_path"]
            for key in ("rule", "value", "path"):
                self.assertEqual(suggestion["problem"]["values"][key], refusal.detail["values"][key])
        self.assertEqual(auth.read_text(), "existing login")
        self.assertEqual((self.desk.settings_path.read_bytes(), self.desk.settings_rev()), (before, rev))

    def test_codex_save_refuses_programs_in_desk_other_desk_and_provider_homes(self):
        from hansa.desk import desks_file
        s = self.codex_settings()
        other = self.tmp / "another-desk"
        (other / "tasks").mkdir(parents=True)
        write_json(other / "settings.json", {})
        desks_file().parent.mkdir(parents=True, exist_ok=True)
        write_json(desks_file(), [{"desk": str(self.desk.root)}, {"desk": str(other)}])
        second = self.tmp / "second-login"
        s["providers"]["second"] = {**s["providers"]["codex"], "codex_home": str(second)}
        s["providers"]["claude"]["config_dir"] = str(self.tmp / "claude-login")
        before = self.desk.settings_path.read_bytes()
        for i, folder in enumerate((self.desk.state_dir, self.desk.secrets_dir, other, second,
                                    Path(s["providers"]["claude"]["config_dir"]))):
            folder.mkdir(parents=True, exist_ok=True)
            alias = self.tmp / f"denied-program-link-{i}"
            alias.symlink_to(folder, target_is_directory=True)
            for path in (folder / "codex", alias / "codex"):
                with self.subTest(path=path):
                    s["providers"]["codex"]["codex_path"] = str(path)
                    problems = self.desk.save_settings(s)
                    matching = [p for p in problems if p.detail.get("values", {}).get("field") == "codex_path"]
                    self.assertTrue(matching, problems)
                    self.assertTrue(any(p.detail["values"]["rule"] == "inside_denied" for p in matching))
                    self.assertTrue(any(str(folder) in str(p) or str(self.desk.root) in str(p) for p in matching))
        self.assertEqual(self.desk.settings_path.read_bytes(), before)

    def test_codex_detection_refuses_packages_aliasing_desk_state(self):
        from hansa.desk import codex_suggestion
        own = self.tmp / "server-account"
        packages = own / ".codex" / "packages"
        packages.parent.mkdir(parents=True)
        packages.symlink_to(self.desk.state_dir, target_is_directory=True)
        target = packages / "codex"
        target.write_text("#!/bin/sh\n")
        target.chmod(0o755)
        with as_home(own):
            suggestion = codex_suggestion(self.desk.settings(), self.desk.root,
                                          {"PATH": "", "HANSA_CODEX_BIN": str(target)})
        self.assertEqual((suggestion["codex_path"], suggestion["found"]), ("", str(target)))
        self.assertEqual(suggestion["problem"]["values"]["rule"], "inside_denied")

    def test_settings_answer_codex_suggestion_uses_server_paths_without_saving(self):
        own = self.tmp / "server-account"
        local = own / ".local" / "bin" / "codex"
        local.parent.mkdir(parents=True)
        local.write_text("#!/bin/sh\nexit 99\n")
        local.chmod(0o755)
        before, rev = self.desk.settings_path.read_bytes(), self.desk.settings_rev()
        with as_home(own, PATH="", HANSA_CODEX_BIN=""):
            public = public_settings(self.desk)
        self.assertEqual(public["codex_suggestion"],
                         {"codex_path": str(local), "codex_home": str(own / "codex-home")})
        self.assertNotIn("codex_suggestion", public["settings"])
        self.assertEqual((self.desk.settings_path.read_bytes(), self.desk.settings_rev()), (before, rev))
        self.assertFalse((own / "codex-home").exists())

    def test_codex_detection_reuses_settings_home_name_lookups(self):
        from hansa.desk import _one_look, built_in_no_read, codex_suggestion
        own = self.tmp / "server-account"
        local = own / ".local" / "bin" / "codex"
        local.parent.mkdir(parents=True)
        local.write_text("#!/bin/sh\n")
        local.chmod(0o755)

        @_one_look
        def load():
            built_in_no_read()
            return codex_suggestion({"providers": {}, "lanes": {}}, env={"PATH": ""})

        with as_home(own), unittest.mock.patch("os.stat", wraps=os.stat) as stat_call, \
                unittest.mock.patch("os.lstat", wraps=os.lstat) as lstat_call:
            self.assertEqual(load()["codex_path"], str(local))
        for name in (".ssh", ".aws", ".netrc"):
            calls = [c for c in [*stat_call.call_args_list, *lstat_call.call_args_list] if str(c.args[0]) == str(own / name)]
            self.assertEqual(len(calls), 1, (name, calls))  # the page's existing summary lookup only

    def test_codex_detected_executable_keeps_aliased_and_missing_builtin_paths_closed(self):
        from hansa.desk import codex_suggestion
        own = self.tmp / "server-account"
        packages = own / ".codex" / "packages"
        binary = packages / "v1" / "codex"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o755)
        s = self.codex_settings()
        s["providers"]["codex"]["codex_path"] = str(binary)
        with as_home(own):
            for name, target, rule in ((".ssh", binary.parent, "inside_denied"),
                                       (".ssh", packages / "missing", "overlaps"),
                                       (".config", packages, "overlaps")):
                with self.subTest(name=name, target=target):
                    alias = own / name
                    alias.symlink_to(target, target_is_directory=True)
                    suggestion = codex_suggestion(s, self.desk.root, {"PATH": "", "HANSA_CODEX_BIN": str(binary)})
                    self.assertEqual(suggestion["codex_path"], "")
                    self.assertEqual(suggestion["problem"]["values"]["rule"], rule)
                    self.codex_refusal(s, "codex_path", str(own / name))
                    alias.unlink()

    def test_codex_package_read_policy_reaches_new_and_legacy_adapters_only(self):
        from hansa import run
        s = self.codex_settings()
        s["providers"]["legacy"] = {"kind": "compatible", "base_url": "http://codex.invalid", "model": "gpt-example"}
        s["workers_may_not_read"] = [str(self.tmp / "private")]
        self.desk.write_key("legacy", "placeholder")
        self.assertEqual(self.desk.save_settings(s), [])
        for check in (False, True):
            for name in ("codex", "legacy", "claude"):
                with self.subTest(check=check, name=name):
                    env = run.provider_env(self.desk, name, self.desk.settings()["providers"][name], check=check)
                    if name == "claude":
                        self.assertNotIn("HANSA_CODEX_READ_POLICY", env)
                    else:
                        expected = {"home": run.account_home(), "denied": s["workers_may_not_read"]}
                        if check:
                            expected["check_denied"] = run.worker_read_denials(self.desk, account_codex=False)
                        self.assertEqual(json.loads(env["HANSA_CODEX_READ_POLICY"]), expected)

    def test_codex_save_refuses_package_links_opening_other_codex_entries(self):
        s = self.codex_settings()
        own = self.tmp / "account"
        codex = own / ".codex"
        codex.mkdir(parents=True)
        packages = codex / "packages"
        with as_home(own):
            for target in (own, codex, codex / "private", own / ".ssh"):
                target.mkdir(exist_ok=True)
                packages.symlink_to(target, target_is_directory=True)
                s["providers"]["codex"]["codex_path"] = str(packages / "bin" / "codex")
                self.codex_refusal(s, "codex_path", str(packages), str(codex))
                packages.unlink()

    def test_codex_package_policy_keeps_another_builtin_aliased_by_codex_closed(self):
        from contrib.codex.tests.codexkit import shim
        from hansa import run
        own = self.tmp / "account"
        secret = own / ".cursor"  # a worker built-in beyond the check's shorter list
        packages = secret / "packages"
        packages.mkdir(parents=True)
        (own / ".codex").symlink_to(secret, target_is_directory=True)
        s = self.codex_settings()
        s["providers"]["legacy"] = {"kind": "compatible", "base_url": "http://codex.invalid", "model": "gpt-example"}
        self.desk.write_key("legacy", "placeholder")
        with as_home(own):
            self.assertEqual(self.desk.save_settings(s), [])
            policy = json.loads(run.provider_env(self.desk, "legacy", self.desk.settings()["providers"]["legacy"])[shim.READ_POLICY])
            self.assertIn(str(secret), policy["denied"])
            opened, blocked = shim.packages_read(str(packages / "codex"), str(own),
                                                 run.worker_read_denials(self.desk), policy["denied"])
            self.assertEqual(opened, [])
            self.assertEqual(blocked, str(secret))

    def test_codex_package_policy_keeps_desk_state_aliased_by_codex_closed(self):
        from contrib.codex.tests.codexkit import shim
        from hansa import run
        own = self.tmp / "account"
        own.mkdir()
        s = self.codex_settings()
        self.assertEqual(self.desk.save_settings(s), [])
        with as_home(own):
            for target in (self.desk.state_dir, self.desk.root):
                with self.subTest(target=target):
                    (own / ".codex").symlink_to(target, target_is_directory=True)
                    policy = json.loads(run.provider_env(self.desk, "codex", self.desk.settings()["providers"]["codex"])[shim.READ_POLICY])
                    opened, blocked = shim.packages_read(str(own / ".codex" / "packages" / "codex"), str(own),
                                                         run.worker_read_denials(self.desk), policy["denied"])
                    self.assertEqual(opened, [])
                    self.assertEqual(blocked, str(target))
                    (own / ".codex").unlink()

    def test_codex_packages_stay_closed_in_hansas_shared_worker_and_lane_sandboxes(self):
        from hansa import run
        own = self.tmp / "account"
        packages = own / ".codex" / "packages"
        packages.mkdir(parents=True)
        lane_tmp = self.tmp / "lane-tmp"
        lane_tmp.mkdir()
        s = self.codex_settings()
        s["providers"]["codex"]["codex_path"] = str(packages / "codex")
        s["providers"]["second"] = {**s["providers"]["codex"], "codex_path": str(self.tmp / "other-codex")}
        with as_home(own):
            self.assertEqual(self.desk.save_settings(s), [])
            for name in ("claude", "codex", "second"):
                p, lane = s["providers"][name], s["lanes"]["a"]
                # Workers and verifiers share sandbox_settings; every setup and lane check uses srt_settings.
                worker = run.sandbox_settings(self.desk, lane, name, p, self.repo)["sandbox"]["filesystem"]
                commands = run.srt_settings(self.desk, lane, name, p, self.repo, str(lane_tmp))["filesystem"]
                for fs in (worker, commands):
                    for path in run.full_paths([own / ".codex"]):
                        self.assertIn(path, fs["denyRead"])
                    for path in run.full_paths([packages]):
                        self.assertFalse(any(run._above(grant, path) for grant in fs["allowRead"]))

    def test_codex_home_cannot_overlap_desk_repo_or_worktrees(self):
        s = self.codex_settings()
        for fence, words in ((self.desk.root, "desk"), (Path(s["lanes"]["a"]["repo"]), "lane a"),
                             (self.desk.worktrees_dir, "worktrees")):
            for path in (str(fence), str(fence / "child"), str(fence / "child" / ".."), str(fence.parent)):
                with self.subTest(fence=fence, path=path):
                    s["providers"]["codex"]["codex_home"] = path
                    self.codex_refusal(s, "codex_home", path, str(fence), words)
        s["providers"]["codex"]["codex_home"] = str(self.tmp / "repository-next-door")
        self.assertEqual(validate(s, self.desk.root), [])
        # Every lane's repository is fenced, including one unused by this provider.
        s["lanes"]["b"] = {**s["lanes"]["a"], "repo": str(self.tmp / "other-repo")}
        s["providers"]["codex"]["codex_home"] = str(self.tmp / "other-repo" / "login")
        self.codex_refusal(s, "codex_home", "lane b", "other-repo")

    def test_codex_home_cannot_contain_hidden_entries(self):
        from hansa.desk import HIDDEN_BY
        s = self.codex_settings()
        home = s["providers"]["codex"]["codex_home"]
        for added in (False, True):
            entry = home + "/private"
            s["workers_may_not_read"] = [entry]
            s[HIDDEN_BY] = {entry: {"by": "coordinator", "at": now()}} if added else {}
            self.codex_refusal(s, "codex_home", home, entry)
        # Even an entry a run would leave out must participate in the settings fence.
        s["providers"]["codex"]["codex_home"] = "/opt"
        s["workers_may_not_read"] = ["/opt/tools/private"]
        with unittest.mock.patch.dict(os.environ, {"PATH": "/opt/tools/private/bin"}):
            self.codex_refusal(s, "codex_home", "/opt/tools/private")

    def test_codex_home_cannot_lie_inside_hidden_entries(self):
        from hansa.desk import HIDDEN_BY
        s = self.codex_settings()
        entry = str(self.tmp / "hidden")
        for added in (False, True):
            s["providers"]["codex"]["codex_home"] = entry + "/codex"
            s["workers_may_not_read"] = [entry]
            s[HIDDEN_BY] = {entry: {"by": "coordinator", "at": now()}} if added else {}
            self.codex_refusal(s, "codex_home", entry, entry + "/codex")

    def test_codex_home_can_equal_hidden_entry(self):
        from hansa.desk import HIDDEN_BY
        s = self.codex_settings()
        home = s["providers"]["codex"]["codex_home"]
        for added in (False, True):
            s["workers_may_not_read"] = [home + "/child/..//"]
            s[HIDDEN_BY] = {s["workers_may_not_read"][0]: {"by": "coordinator", "at": now()}} if added else {}
            self.assertEqual(validate(s, self.desk.root), [])
        self.assertEqual(self.desk.save_settings(s, by="page"), [])

    def test_codex_home_cannot_contain_hidden_entries_in_another_case(self):
        if not self.ignores_case():
            self.skipTest("this disk tells names apart by case")
        s = self.codex_settings()
        home = str(self.tmp.resolve() / "codex-login")
        entry = home + "/auth"  # the missing suffix follows the volume's case rule too
        s["workers_may_not_read"] = [entry]
        spellings = [home.upper()]
        if home.startswith("/private/"):
            spellings.append("/PRIVATE/" + home[len("/private/"):])
        for spelling in spellings:
            with self.subTest(spelling=spelling):
                s["providers"]["codex"]["codex_home"] = spelling
                self.codex_refusal(s, "codex_home", spelling, entry, home, "same folder as")
        s["workers_may_not_read"] = [home]
        self.assertEqual(validate(s, self.desk.root), [])  # another case is equal, not strictly inside

    def test_codex_home_cannot_use_accounts_codex_folder_in_another_case(self):
        if not self.ignores_case():
            self.skipTest("this disk tells names apart by case")
        s = self.codex_settings()
        own = self.tmp / "account"
        own.mkdir()
        with as_home(own):
            for existing in (False, True):
                with self.subTest(existing=existing):
                    if existing:
                        (own / ".codex").mkdir()
                    s["providers"]["codex"]["codex_home"] = str(own / ".CODEX")
                    self.codex_refusal(s, "codex_home", str(own / ".CODEX"), str(own / ".codex"),
                                       "same folder as")

    def test_codex_home_cannot_overlap_hidden_entries_through_links(self):
        s = self.codex_settings()
        home = self.tmp / "codex-login"
        home.mkdir()
        link = self.tmp / "login-link"
        link.symlink_to(home)
        for path, entry in ((link, home / "auth"), (link / "login", home),
                            (home, link / "auth"), (home / "login", link)):
            with self.subTest(path=path, entry=entry):
                s["providers"]["codex"]["codex_home"] = str(path)
                s["workers_may_not_read"] = [str(entry)]
                self.codex_refusal(s, "codex_home", str(path), str(entry), "same folder as")

    def test_codex_home_cannot_use_accounts_codex_folder_through_a_link(self):
        s = self.codex_settings()
        own = self.tmp / "account"
        (own / ".codex").mkdir(parents=True)
        link = self.tmp / "account-codex-link"
        link.symlink_to(own / ".codex")
        with as_home(own):
            for path in (str(link), str(link / "missing")):
                with self.subTest(path=path):
                    s["providers"]["codex"]["codex_home"] = path
                    self.codex_refusal(s, "codex_home", path, str(own / ".codex"), "same folder as")

    def test_codex_home_cannot_be_account_home_or_ancestor_through_links(self):
        s = self.codex_settings()
        own = self.tmp / "account"
        own.mkdir()
        with as_home(own):
            for i, target in enumerate((own, own.parent, Path("/"))):
                with self.subTest(target=target):
                    link = self.tmp / f"account-link-{i}"
                    link.symlink_to(target)
                    s["providers"]["codex"]["codex_home"] = str(link)
                    self.codex_refusal(s, "codex_home", str(link), str(own), "account", "same folder as")

    def test_codex_home_cannot_overlap_desk_repo_or_worktrees_through_links(self):
        s = self.codex_settings()
        for i, (fence, words) in enumerate(((self.desk.root, "desk"), (self.repo, "lane a"),
                                           (self.desk.worktrees_dir, "worktrees"))):
            link = self.tmp / f"work-link-{i}"
            link.symlink_to(fence)
            for path in (str(link), str(link / "missing")):
                with self.subTest(fence=fence, path=path):
                    s["providers"]["codex"]["codex_home"] = path
                    self.codex_refusal(s, "codex_home", path, str(fence), words, "same folder as")

    def test_codex_home_can_equal_hidden_entry_through_a_link(self):
        s = self.codex_settings()
        home = self.tmp / "codex-login"
        home.mkdir()
        link = home / "same-home"
        link.symlink_to(home)
        for path, entry in ((home, link), (link, home)):
            with self.subTest(path=path, entry=entry):
                s["providers"]["codex"]["codex_home"] = str(path)
                s["workers_may_not_read"] = [str(entry)]
                self.assertEqual(validate(s, self.desk.root), [])
        self.assertEqual(self.desk.save_settings(s), [])

    def test_codex_missing_home_through_a_link_still_loads(self):
        s = self.codex_settings()
        link = self.tmp / "missing-login-link"
        link.symlink_to(self.tmp / "missing-parent")
        home = str(link / "missing-home")
        s["providers"]["codex"]["codex_home"] = home
        s["providers"]["codex"]["ca_file"] = str(self.tmp / "missing-ca.pem")
        self.assertFalse(Path(home).exists())
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertEqual(Desk(self.desk.root).settings()["providers"]["codex"]["codex_home"], home)

    def test_codex_program_and_ca_cannot_use_hidden_entries_or_home_through_links(self):
        s = self.codex_settings()
        hidden = self.tmp / "hidden"
        hidden.mkdir()
        s["workers_may_not_read"] = [str(hidden)]
        home = Path(s["providers"]["codex"]["codex_home"])
        home.mkdir()
        for i, fence in enumerate((home, hidden)):
            link = self.tmp / f"file-link-{i}"
            link.symlink_to(fence)
            for field in ("codex_path", "ca_file"):
                for path in (str(link), str(link / "missing-file")):
                    with self.subTest(field=field, path=path):
                        changed = json.loads(json.dumps(s))
                        changed["providers"]["codex"][field] = path
                        self.codex_refusal(changed, field, path, str(fence), "same folder as")
                # A fence named through a link also keeps the file's spelling in the refusal.
                changed = json.loads(json.dumps(s))
                changed["providers"]["codex"][field] = str(fence / "missing-file")
                changed["workers_may_not_read"] = [str(link)]
                if fence == home:
                    changed["providers"]["codex"]["codex_home"] = str(link)
                self.codex_refusal(changed, field, str(fence / "missing-file"), str(link), "same folder as")

    def test_codex_program_and_ca_cannot_use_hidden_entries_or_home_in_another_case(self):
        if not self.ignores_case():
            self.skipTest("this disk tells names apart by case")
        s = self.codex_settings()
        hidden = str(self.tmp.resolve() / "hidden")
        s["workers_may_not_read"] = [hidden]
        for fence in (s["providers"]["codex"]["codex_home"], hidden):
            for field in ("codex_path", "ca_file"):
                with self.subTest(fence=fence, field=field):
                    changed = json.loads(json.dumps(s))
                    path = fence.upper() + "/missing-file"
                    changed["providers"]["codex"][field] = path
                    self.codex_refusal(changed, field, path, fence, "same folder as")

    def test_codex_program_and_ca_cannot_be_hidden_or_inside_home(self):
        s = self.codex_settings()
        home, hidden = s["providers"]["codex"]["codex_home"], str(self.tmp / "hidden")
        s["workers_may_not_read"] = [hidden]
        for field in ("codex_path", "ca_file"):
            old = s["providers"]["codex"].get(field)
            for entry in (home, hidden):
                for path in (entry, entry + "/file", entry + "/other/../file"):
                    with self.subTest(field=field, path=path):
                        s["providers"]["codex"][field] = path
                        self.codex_refusal(s, field, path, entry)
            if old is None:
                s["providers"]["codex"].pop(field)
            else:
                s["providers"]["codex"][field] = old
        s["providers"]["codex"]["codex_path"] = hidden + "-tools/codex"
        s["providers"]["codex"]["ca_file"] = home + "-certs/ca.pem"
        self.assertEqual(validate(s, self.desk.root), [])

    def test_codex_ca_file_requires_an_absolute_path_when_given(self):
        s = self.codex_settings()
        for path in ("ca.pem", "~/ca.pem", 12, None, ["/ca.pem"]):
            with self.subTest(path=path):
                s["providers"]["codex"]["ca_file"] = path
                self.codex_refusal(s, "ca_file", "full path", "/")
        for path in ("", str(self.tmp / "missing-ca.pem")):
            s["providers"]["codex"]["ca_file"] = path
            self.assertEqual(validate(s, self.desk.root), [])

    def test_codex_web_search_and_disabled_features_validate_values(self):
        s = self.codex_settings()
        for value in ("disabled", "cached", "live"):
            s["providers"]["codex"]["web_search"] = value
            self.assertEqual(validate(s, self.desk.root), [])
        for value in (None, True, "enabled", [], {}):
            s["providers"]["codex"]["web_search"] = value
            self.codex_refusal(s, "web_search", "disabled", "cached", "live")
        s["providers"]["codex"]["web_search"] = "disabled"
        for value in ("apps", None, {}, [1], [True], [""], ["--apps"], ["apps plugins"], ["apps\nhooks"],
                      ["apps=on"], [["apps"]]):
            with self.subTest(value=value):
                s["providers"]["codex"]["disabled_features"] = value
                self.codex_refusal(s, "disabled_features", "list", "names")
        for value in ([], ["apps", "future_feature", "feature2"]):
            s["providers"]["codex"]["disabled_features"] = value
            self.assertEqual(validate(s, self.desk.root), [])
        self.assertEqual(self.desk.save_settings(s), [])
        self.assertEqual(self.desk.settings()["providers"]["codex"]["disabled_features"], value)

    def test_codex_refuses_claude_fields(self):
        s = self.codex_settings()
        for field in ("base_url", "config_dir"):
            s["providers"]["codex"][field] = ""
            self.codex_refusal(s, field, "unknown field")
            del s["providers"]["codex"][field]

    def test_codex_fields_do_not_belong_to_other_provider_kinds(self):
        from hansa.desk import CODEX_FIELDS
        s = self.codex_settings()
        for kind in ("subscription", "compatible"):
            for field, default in CODEX_FIELDS.items():
                with self.subTest(kind=kind, field=field):
                    s["providers"]["codex"] = {"kind": kind, "model": "example", field: default}
                    self.codex_refusal(s, field, "unknown field")
        s["providers"]["codex"] = {"kind": "unknown", "model": "example"}
        self.codex_refusal(s, "kind", "subscription", "compatible", "codex")

    def test_codex_has_no_key_and_is_not_in_key_settings(self):
        s = self.codex_settings()
        self.assertEqual(self.desk.save_settings(s), [])
        for key in ("sk-unused", ""):
            with self.assertRaises(ValueError) as raised:
                self.desk.write_key("codex", key)
            for word in ("codex", "no key"):
                self.assertIn(word, str(raised.exception))
        self.assertFalse(self.desk.key_file("codex").exists())
        self.assertNotIn("codex", public_settings(self.desk)["keys"])

    def test_saving_a_provider_as_codex_clears_its_key_and_keeps_its_rests(self):
        from hansa import run
        for kind in ("compatible", "subscription"):
            with self.subTest(kind=kind):
                s = self.codex_settings()
                codex = s["providers"].pop("codex")
                s["providers"]["adapter"] = {"kind": kind, "model": codex["model"],
                                              "base_url": "http://codex.invalid"}
                self.assertEqual(self.desk.save_settings(s), [])
                key = "sk-made-up-for-codex-" + kind
                self.desk.write_key("adapter", key)
                self.desk.write_key("claude", "sk-other-provider-keeps-its-key")
                self.desk.set_provider_state("adapter", cool_until=time.time() + 3600, reason="usage limit",
                                             credit_since=123, credit_plan="old plan", model_since=456,
                                             model_unknown="old model", rest_how="minutes", rest_minutes=60)
                rests = (self.desk.state_dir / "providers.json").read_bytes()
                base = sh_out("git", "rev-parse", "HEAD", cwd=self.repo)
                (self.repo / "example.txt").write_text(key + "\n")
                sh("git", "add", "example.txt", cwd=self.repo)
                sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "Example text", cwd=self.repo)
                self.assertEqual(run.keys_in_change(self.desk, self.repo, base, "HEAD"), ["adapter"])
                before = len(self.history_entries())
                s["providers"]["adapter"] = codex
                self.assertEqual(self.desk.save_settings(s, by="page", dry=True), [])
                self.assertEqual(self.desk.read_key("adapter"), key)
                self.assertEqual(len(self.history_entries()), before)
                self.assertTrue(save_from_page(self.desk, {"settings": s, "rev": self.desk.settings_rev()})["ok"])
                self.assertFalse(self.desk.key_file("adapter").exists())
                self.assertNotIn("adapter", self.desk.keys())
                self.assertEqual(self.desk.read_key("claude"), "sk-other-provider-keeps-its-key")
                self.assertEqual((self.desk.state_dir / "providers.json").read_bytes(), rests)
                self.assertEqual(run.keys_in_change(self.desk, self.repo, base, "HEAD"), [])
                [entry] = [e for e in self.history_entries()[before:] if e["path"] == "providers.adapter.key"]
                self.assertEqual((entry["by"], entry["secret_action"], entry["redacted"]),
                                 ("principal", "cleared", True))
                self.assertNotIn("old", entry)
                self.assertNotIn("new", entry)
                self.assertNotIn(key, (self.desk.state_dir / "settings-history.jsonl").read_text())

    def test_saving_settings_clears_leftover_codex_keys_and_keeps_their_rests(self):
        for by in ("page", "coordinator"):
            with self.subTest(by=by):
                s = self.codex_settings()
                s["providers"]["second"] = dict(s["providers"]["codex"])
                self.assertEqual(self.desk.save_settings(s), [])
                self.desk.write_key("claude", "sk-other-provider-keeps-its-key")
                keys = {name: "sk-leftover-for-" + name for name in ("codex", "second")}
                for name, key in keys.items():
                    # A previous switch wrote settings but left the key behind.
                    self.desk.key_file(name).write_text(key + "\n")
                    self.desk.set_provider_state(name, cool_until=time.time() + 3600, reason="usage limit",
                                                 credit_since=123, credit_plan="old plan", model_since=456,
                                                 model_unknown="old model", rest_how="minutes", rest_minutes=60)
                files = [self.desk.settings_path, *(self.desk.key_file(name) for name in keys),
                         self.desk.state_dir / "providers.json", self.desk.state_dir / "settings-history.jsonl"]
                unchanged = [f.read_bytes() for f in files]
                s["cool_minutes"] += 1
                refused = copy.deepcopy(s)
                refused["providers"]["codex"]["codex_home"] = "relative/login"
                problems = self.desk.save_settings(refused, by=by)
                self.assertTrue(any("codex_home" in p for p in problems), problems)
                self.assertEqual([f.read_bytes() for f in files], unchanged)
                self.assertEqual(self.desk.save_settings(s, by=by, dry=True), [])
                self.assertEqual([f.read_bytes() for f in files], unchanged)
                before = len(self.history_entries())
                if by == "page":
                    self.assertTrue(save_from_page(self.desk, {"settings": s, "rev": self.desk.settings_rev()})["ok"])
                else:
                    self.assertEqual(self.desk.save_settings(s, by=by), [])
                self.assertEqual(self.desk.settings()["cool_minutes"], s["cool_minutes"])
                self.assertEqual(files[-2].read_bytes(), unchanged[-2])
                self.assertEqual(self.desk.read_key("claude"), "sk-other-provider-keeps-its-key")
                entries = self.history_entries()[before:]
                for name, key in keys.items():
                    self.assertFalse(self.desk.key_file(name).exists())
                    self.assertNotIn(name, self.desk.keys())
                    [entry] = [e for e in entries if e["path"] == f"providers.{name}.key"]
                    self.assertEqual((entry["by"], entry["secret_action"], entry["redacted"]),
                                     ("principal" if by == "page" else by, "cleared", True))
                    self.assertNotIn("old", entry)
                    self.assertNotIn("new", entry)
                    self.assertNotIn(key, files[-1].read_text())
                before = len(self.history_entries())
                self.assertEqual(self.desk.save_settings(s, by=by), [])
                self.assertEqual(len(self.history_entries()), before)

    def test_a_refused_change_to_codex_keeps_the_key_settings_and_rests(self):
        s = self.codex_settings()
        codex = s["providers"].pop("codex")
        s["providers"]["adapter"] = {"kind": "compatible", "model": codex["model"],
                                      "base_url": "http://codex.invalid"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("adapter", "sk-made-up-for-codex")
        self.desk.set_provider_state("adapter", cool_until=time.time() + 3600, reason="usage limit")
        files = [self.desk.settings_path, self.desk.key_file("adapter"),
                 self.desk.state_dir / "providers.json", self.desk.state_dir / "settings-history.jsonl"]
        before = [f.read_bytes() for f in files]
        codex["codex_home"] = "relative/login"
        s["providers"]["adapter"] = codex
        reply = save_from_page(self.desk, {"settings": s, "rev": self.desk.settings_rev()})
        self.assertFalse(reply["ok"])
        self.assertTrue(any("codex_home" in p for p in reply["problems"]), reply)
        self.assertEqual([f.read_bytes() for f in files], before)

    def test_codex_effort_has_no_endpoint_warning_and_compatible_effort_keeps_it(self):
        for kind, address in (("codex", ""), ("subscription", ""),
                              ("compatible", "https://example.invalid"), ("compatible", "http://codex.invalid")):
            with self.subTest(kind=kind, address=address):
                provider = {"kind": kind, "base_url": address}
                for effort, source in (("high", "task"), ("", "provider")):
                    shown = views.effort_text(effort, source, provider)
                    self.assertIn("effort high from the task's --effort" if effort else "claude's default effort", shown)
                    self.assertEqual("may ignore effort" in shown, kind == "compatible")
                    self.assertEqual("endpoint is not Claude's own" in shown, kind == "compatible")

    def test_codex_cannot_be_coordinators_provider(self):
        s = self.codex_settings()
        s["coordinator"]["provider"] = "codex"
        self.codex_refusal(s, "coordinator", "Claude Code")
        write_json(self.desk.settings_path, s)
        result = subprocess.run([sys.executable, "-m", "hansa", "--desk", str(self.desk.root), "coordinator", "-p", "hi"],
                                capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        for word in ("coordinator", "codex", "Claude Code"):
            self.assertIn(word, result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_codex_home_is_fenced_from_lane_write_lists(self):
        s = self.codex_settings()
        s["providers"]["codex"]["codex_home"] = str(self.tmp / "codex-logins" / "login")
        home = s["providers"]["codex"]["codex_home"]
        for path in (home, home + "/child", home + "/child/..", str(Path(home).parent)):
            with self.subTest(path=path):
                s["lanes"]["a"]["write"] = [path]
                problems = validate(s, self.desk.root)
                self.assertTrue(any(all(word in str(p) for word in ("lane a", "provider codex", "Codex home", home))
                                    for p in problems), problems)
        s["lanes"]["a"]["write"] = [home + "-cache"]
        self.assertEqual(validate(s, self.desk.root), [])

    def test_codex_providers_can_share_a_home(self):
        s = self.codex_settings()
        s["providers"]["second"] = dict(s["providers"]["codex"])
        self.assertEqual(self.desk.save_settings(s), [])
        loaded = self.desk.settings()["providers"]
        self.assertEqual(loaded["codex"]["codex_home"], loaded["second"]["codex_home"])

    def test_codex_legacy_compatible_endpoint_is_unchanged(self):
        s = self.codex_settings()
        s["providers"]["adapter"] = {"kind": "compatible", "model": "example", "base_url": "http://codex.invalid"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("adapter", "sk-example")
        self.assertEqual(provider_problem(self.desk, self.desk.settings(), "adapter"), "")
        self.assertEqual(self.desk.settings()["providers"]["adapter"]["base_url"], "http://codex.invalid")

    def test_old_codex_provider_explains_how_to_change_it_without_changing_it(self):
        s = self.desk.settings()
        s["providers"]["adapter"] = {"kind": "compatible", "model": "example", "base_url": "http://codex.invalid"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("adapter", "sk-made-up-for-codex")
        self.desk.set_provider_state("adapter", cool_until=time.time() + 3600, reason="usage limit")
        for kind, address, matches in (("compatible", "http://codex.invalid", True),
                                       ("compatible", "http://codex.invalid/", True),
                                       ("compatible", "https://codex.invalid", False),
                                       ("compatible", "http://codex.invalid/api", False),
                                       ("compatible", "http://codex.invalid.example", False),
                                       ("subscription", "http://codex.invalid", False)):
            with self.subTest(kind=kind, address=address):
                s["providers"]["adapter"]["kind"] = kind
                s["providers"]["adapter"]["base_url"] = address
                self.assertEqual(self.desk.save_settings(s), [])
                files = [self.desk.settings_path, self.desk.key_file("adapter"), self.desk.events_path,
                         self.desk.state_dir / "providers.json", self.desk.state_dir / "settings-history.jsonl"]
                before = [f.read_bytes() for f in files]
                shown = self.hansa("explain", "provider", "adapter")
                notes = [line for line in shown.splitlines() if "docs/codex.md" in line]
                self.assertEqual(len(notes), int(matches))
                if matches:
                    for part in ("adapter", "Codex", "old way", "choosing", "kind Codex", "page", "replaces",
                                 "made-up address and key", "More: docs/codex.md"):
                        self.assertIn(part, notes[0])
                    self.assertNotIn("automatically", notes[0])
                    self.assertEqual(public_settings(self.desk)["old_codex_providers"], ["adapter"])
                else:
                    self.assertEqual(public_settings(self.desk)["old_codex_providers"], [])
                self.assertEqual([f.read_bytes() for f in files], before)

    def test_codex_explain_provider_names_program_home_and_own_login(self):
        s = self.codex_runtime_settings(codex_home=str(self.tmp / "codex login"))
        program = self.tmp / "tools with spaces" / "codex"
        program.parent.mkdir()
        shutil.copy2(s["providers"]["codex"]["codex_path"], program)
        s["providers"]["codex"]["codex_path"] = str(program)
        self.assertEqual(self.desk.save_settings(s), [])
        shown = self.hansa("explain", "provider", "codex")
        self.assertIn(str(program), shown)
        self.assertIn(s["providers"]["codex"]["codex_home"], shown)
        self.assertIn("Codex's own login", shown)
        self.assertIn(f"CODEX_HOME={shlex.quote(s['providers']['codex']['codex_home'])} "
                      f"{shlex.quote(str(program))} login", shown)
        for word in ("key", "endpoint", "CLAUDE_CONFIG_DIR"):
            self.assertNotIn(word, self.own_words(shown))

    def test_codex_explain_lane_names_all_provider_homes_for_every_run(self):
        s = self.codex_runtime_settings()
        s["providers"]["second"] = {**s["providers"]["codex"], "codex_home": str(self.tmp / "second-login")}
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                s["lanes"]["a"]["providers"] = [provider]
                self.assertEqual(self.desk.save_settings(s), [])
                shown = self.hansa("explain", "lane", "a")
                denial = next((line for line in shown.splitlines() if "Codex homes" in line), "")
                self.assertIn("every run", denial)
                for name in ("codex", "second"):
                    self.assertIn(s["providers"][name]["codex_home"], denial)

    def test_codex_model_reminders_and_alerts_use_pings_model_only_remedy(self):
        from hansa import run
        self.codex_runtime_settings()
        out = self.alert_fake()
        answer = subprocess.CompletedProcess([], 1, json.dumps({
            "is_error": True, "api_error_status": 404, "result": "model_not_found"}), "")
        with unittest.mock.patch.object(run.subprocess, "run", return_value=answer):
            ping = self.hansa("ping", "codex")
        tid = self.desk.new_task("Wait for a known model", lane="a")
        self.desk.update(tid, attempts=[{"provider": "codex", "kind": "model", "at": now(),
                                        "error": "unknown model gpt-example"}])
        for command, shown in (("ping", ping), ("status", self.hansa("status")),
                               ("explain provider", self.hansa("explain", "provider", "codex")),
                               ("explain task", self.hansa("explain", "task", tid))):
            with self.subTest(command=command):
                line = next(line for line in shown.splitlines() if "does not know model" in line)
                self.assertIn("gpt-example", line)
                self.assertIn("its model in settings", line)
                self.assertNotIn("key", line)
                self.assertNotIn("endpoint", line)
        [event] = self.events("provider_model")
        post = notify._item(self.desk, event)[1]
        self.assertIn("its model in settings", post)
        self.assertNotIn("key", post)
        for language in ("en", "zh"):
            with self.subTest(language=language):
                if language == "zh":
                    s = self.desk.settings()
                    s["alert_language"] = language
                    self.assertEqual(self.desk.save_settings(s, by="page"), [])
                    self.desk.set_provider_state("codex", model_since=0)
                    run.rest_provider(self.desk, self.desk.settings(), "codex", "model", "missing")
                self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
                sent = self.alerted(out)[-1]
                self.assertEqual(sent["kind"], "model")
                for word in ("codex", "gpt-example", "its model in settings" if language == "en" else "模型"):
                    self.assertIn(word, sent["text"])
                for word in ("key", "endpoint", "密钥"):
                    self.assertNotIn(word, sent["text"])

    def test_codex_ping_changed_settings_does_not_name_a_key(self):
        from hansa import run
        self.codex_runtime_settings()

        def changed_meanwhile(argv, **kwargs):
            s = self.desk.settings()
            s["providers"]["codex"]["model"] = "new-model"
            self.assertEqual(self.desk.save_settings(s), [])
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": "OK"}), "")

        with unittest.mock.patch.object(run.subprocess, "run", side_effect=changed_meanwhile):
            shown = self.hansa("ping", "codex")
        self.assertIn("codex: NOT ok", shown)
        self.assertIn("settings changed", shown)
        self.assertIn("check again", shown)
        self.assertNotIn("key", shown)
        self.assertNotIn("endpoint", shown)
        self.assertNotIn("check", self.desk.provider_state().get("codex", {}))

    def test_codex_legacy_key_rejection_names_configured_login_and_ping(self):
        s = self.codex_runtime_settings(codex_home=str(self.tmp / "codex login"))
        self.desk.set_provider_state("codex", cool_until=time.time() + 3600,
                                     reason="key rejected (HTTP 401)")
        problem = provider_problem(self.desk, s, "codex")
        command = f"CODEX_HOME={shlex.quote(s['providers']['codex']['codex_home'])} " \
                  f"{shlex.quote(s['providers']['codex']['codex_path'])} login"
        self.assertIn(command, problem)
        self.assertIn("hansa ping codex", problem)
        self.assertIn("401", problem)
        self.assertNotIn("key", self.own_words(problem))
        self.assertNotIn("endpoint", problem)

    def test_codex_legacy_key_rejection_rest_expires_without_ping(self):
        s = self.codex_runtime_settings(codex_home=str(self.tmp / "codex login"))
        p = s["providers"]["codex"]
        self.desk.set_provider_state("codex", cool_until=time.time() + 3600,
                                     reason="key rejected (HTTP 401)")
        problem = provider_problem(self.desk, s, "codex")
        self.assertIn(f"CODEX_HOME={shlex.quote(p['codex_home'])} {shlex.quote(p['codex_path'])} login", problem)
        self.assertIn("hansa ping codex", problem)
        self.assertNotIn("key", self.own_words(problem))
        self.desk.set_provider_state("codex", cool_until=time.time() - 3600)
        self.assertEqual(provider_problem(self.desk, s, "codex"), "")
        shown = self.hansa("explain", "provider", "codex")
        self.assertIn("now: ready", shown)
        self.assertNotIn("key", self.own_words(shown))
        self.assertNotIn("endpoint", shown)

    def test_codex_queued_worker_uses_own_adapter_and_provider_environment(self):
        from hansa import run
        s = self.codex_runtime_settings(web_search="cached", disabled_features=["apps", "hooks"])
        os.environ.update(HANSA_CLAUDE=str(self.tmp / "missing-claude"), ANTHROPIC_API_KEY="not-for-codex",
                          HANSA_CODEX_BIN="ignored", HANSA_CODEX_CA_FILE="ignored",
                          HANSA_CODEX_DISABLE="ignored", HANSA_CODEX_WEB_SEARCH="live")
        tid = self.desk.new_task("Report the result", lane="a")
        with self.codex_runtime() as (calls, record):
            m = self.settle(Dispatcher(self.desk), tid)
        self.assertEqual((m["state"], m["provider"]), ("done", "codex"), m)
        self.assertEqual(len(calls), 1)
        self.assert_codex_adapter_env(calls[0], s["providers"]["codex"])
        home = s["providers"]["codex"]["codex_home"]
        self.assertEqual(json.loads(record.read_text())["env"]["CODEX_HOME"], home)
        argv = calls[0]["argv"]
        worker_fs = json.loads(argv[argv.index("--settings") + 1])["sandbox"]["filesystem"]
        adapter_fs = self.srt_calls()[-1]["settings"]["filesystem"]
        self.assertEqual(adapter_fs["denyRead"], [p for p in worker_fs["denyRead"] if p not in run.full_paths([home])])
        self.assertTrue((self.desk.tasks_dir / tid / "result.md").read_text().strip())
        self.assertTrue(m["usage"])

    def test_codex_provider_check_opens_only_packages_with_the_worker_read_rules(self):
        from hansa import run
        s = self.codex_runtime_settings()
        own = self.tmp / "account"
        packages = own / ".codex" / "packages"
        packages.mkdir(parents=True)
        program = packages / "codex"
        shutil.copy2(s["providers"]["codex"]["codex_path"], program)
        s["providers"]["codex"]["codex_path"] = str(program)
        with as_home(own):
            self.assertEqual(self.desk.save_settings(s), [])
            with self.codex_runtime("check_ok.jsonl"):
                result = run.check_provider(self.desk, "codex")
        self.assertTrue(result["ok"], result)
        fs = self.srt_calls()[-1]["settings"]["filesystem"]
        self.assertEqual(fs["allowRead"], run.full_paths([packages]))
        for path in run.full_paths([own / ".codex", self.desk.secrets_dir]):
            self.assertIn(path, fs["denyRead"])

    def test_codex_checks_use_own_adapter_for_ping_page_and_automatic_probe(self):
        from hansa import run, up
        s = self.codex_runtime_settings()
        os.environ["HANSA_CLAUDE"] = str(self.tmp / "missing-claude")
        with self.codex_runtime("check_ok.jsonl") as (calls, record), \
                unittest.mock.patch.object(up, "recorded_program", return_value="/missing/recorded-claude"):
            shown = self.hansa("ping", "codex")
            self.assertIn("codex: ok", shown)
            self.assertNotIn("/missing/recorded-claude", shown)
            self.assertTrue(run.check_provider(self.desk, "codex", claude="/missing/page-claude")["ok"])
            self.desk.set_provider_state("codex", unreachable_since=time.time() - 3600, probe_at=0)
            d = Dispatcher(self.desk)
            d.probe_providers(s)
            for th in d.probes.values():
                th.join(60)
                self.assertFalse(th.is_alive(), "automatic provider check did not finish")
        self.assertEqual(len(calls), 3)
        for call in calls:
            self.assert_codex_adapter_env(call, s["providers"]["codex"], check=True)
            argv = call["argv"]
            self.assertEqual(argv[argv.index("--tools") + 1], "")
            self.assertEqual(argv[argv.index("--max-turns") + 1], "1")
            self.assertNotIn("--session-id", argv)
        self.assertTrue(self.desk.provider_state()["codex"]["check"]["ok"])
        self.assertEqual(json.loads(record.read_text())["stdin"], "Reply with the single word OK.")

    def test_codex_worker_is_not_held_when_another_lane_cannot_find_claude(self):
        self.codex_runtime_settings()
        self.hansa("lane", "add", "b", "--like", "a")
        s = self.desk.settings()
        s["lanes"]["b"]["providers"] = ["claude"]
        self.assertEqual(self.desk.save_settings(s), [])
        os.environ["HANSA_CLAUDE"] = str(self.tmp / "missing-claude")
        blocked = self.desk.new_task("Wait for Claude", lane="b")
        tid = self.desk.new_task("Report the result", lane="a")
        # An unrelated, hand-edited provider without a kind must not break the shared hold either.
        s["providers"]["unfinished"] = {"model": "example"}
        s["lanes"]["b"]["providers"].append("unfinished")
        write_json(self.desk.settings_path, s)
        d = Dispatcher(self.desk)
        with self.codex_runtime():
            d.tick()
            self.assertEqual(self.desk.meta(tid)["state"], "running")
            self.assertEqual(self.settle(d, tid)["state"], "done")
        self.assertEqual(self.desk.meta(blocked)["state"], "queued")

    def test_codex_certificate_and_empty_features_are_passed_only_from_settings(self):
        from hansa import run
        ca = self.tmp / "ca.pem"
        ca.write_text("fixture certificate")
        for cert in (str(ca), ""):
            with self.subTest(cert=cert):
                s = self.codex_runtime_settings(ca_file=cert, web_search="live", disabled_features=[])
                os.environ.update(HANSA_CODEX_CA_FILE="/ignored/ca.pem", HANSA_CODEX_DISABLE="apps")
                with self.codex_runtime("check_ok.jsonl") as (calls, record):
                    self.assertTrue(run.check_provider(self.desk, "codex")["ok"])
                self.assert_codex_adapter_env(calls[0], s["providers"]["codex"], check=True)
                argv = json.loads(record.read_text())["argv"]
                self.assertIn('web_search="live"', argv)
                self.assertNotIn("apps", argv)
                actual_ca = json.loads(record.read_text())["env"]["CODEX_CA_CERTIFICATE"]
                default = "/etc/ssl/cert.pem" if Path("/etc/ssl/cert.pem").is_file() else None
                self.assertEqual(actual_ca, cert or default)

    def test_codex_missing_installation_or_program_waits_with_path_and_no_start(self):
        from hansa import run
        self.codex_runtime_settings()
        tid = self.desk.new_task("Wait for installation", lane="a")
        bad = self.tmp / "bad-program"
        cases = (("missing", None), ("not-executable", "#!/bin/sh\n"), ("directory", None))
        for which in ("adapter", "codex"):
            for state, text in cases:
                path = bad / which / state
                path.parent.mkdir(parents=True, exist_ok=True)
                if text:
                    path.write_text(text)
                    path.chmod(0o644)
                elif state == "directory":
                    path.mkdir()
                s = self.desk.settings()
                if which == "codex":
                    s["providers"]["codex"]["codex_path"] = str(path)
                    self.assertEqual(self.desk.save_settings(s), [])
                with self.subTest(which=which, state=state), \
                        unittest.mock.patch("hansa.run_providers.CODEX_ADAPTER", path if which == "adapter" else run.CODEX_ADAPTER), \
                        unittest.mock.patch("hansa.run_workers.provider_env", side_effect=AssertionError("started adapter")) as no_start, \
                        unittest.mock.patch("hansa.run_providers.provider_env", no_start):
                    problem = provider_problem(self.desk, self.desk.settings(), "codex")
                    self.assertIn(str(path), problem)
                    self.assertIn("cannot be run", problem)
                    check = run.check_provider(self.desk, "codex")
                    self.assertFalse(check["ok"])
                    self.assertEqual(check["detail"], problem)
                    Dispatcher(self.desk).tick()
                    self.assertEqual(self.desk.meta(tid)["state"], "queued")
                    self.assertIn(str(path), waiting_reason(self.desk, self.desk.settings(), self.desk.meta(tid), set()))
                    self.assertIn(str(path), self.hansa("ping", "codex"))
                    self.assertNotIn("Traceback", self.hansa("ping", "codex"))
                    no_start.assert_not_called()
        self.codex_runtime_settings()
        wrapper = self.tmp / "incomplete" / "bin" / "claude-or-codex"
        wrapper.parent.mkdir(parents=True)
        wrapper.write_text("#!/bin/sh\n")
        wrapper.chmod(0o755)
        with unittest.mock.patch("hansa.run_providers.CODEX_ADAPTER", wrapper):
            self.assertIn(str(wrapper.parent.parent / "shim" / "hansa_codex_shim.py"),
                          provider_problem(self.desk, self.desk.settings(), "codex"))

    def test_codex_usage_credit_plan_model_and_login_rests_record_real_adapter_results(self):
        from hansa import run
        self.codex_runtime_settings()
        cases = (("usage_limit.jsonl", "limit", "cool_until"),
                 ("out_of_credits.jsonl", "credit", "credit_since"),
                 ("plan_upgrade.jsonl", "credit", "credit_since"),
                 ("model_not_found.jsonl", "model", "model_since"),
                 ("not_logged_in.jsonl", "login", "cool_until"))
        for fixture, kind, field in cases:
            with self.subTest(fixture=fixture):
                write_json(self.desk.state_dir / "providers.json", {})
                with self.codex_runtime(fixture):
                    m = self.codex_attempt()
                self.assertEqual((m["state"], m["attempts"][-1]["kind"], run.tries_used(m["attempts"])),
                                 ("queued", kind, 0), m)
                st = self.desk.provider_state()["codex"]
                self.assertGreater(st[field], time.time() if field == "cool_until" else 0)
                problem = provider_problem(self.desk, self.desk.settings(), "codex")
                self.assertNotIn("key", self.own_words(problem))
                self.assertNotIn("endpoint", problem)
                if kind == "limit":
                    self.assertEqual(st["rest_how"], "reset")
                    self.assertAlmostEqual(st["cool_until"], time.time() + 3 * 3600 + 60, delta=180)
                if fixture == "plan_upgrade.jsonl":
                    self.assertIn("plan", st["credit_plan"])
                with self.codex_runtime("check_ok.jsonl"):
                    checked = run.check_provider(self.desk, "codex")
                    if kind == "credit":
                        self.assertNotIn("key", self.own_words(self.hansa("ping", "codex")))
                self.assertTrue(checked["ok"])
                self.assertEqual(checked.get("rest_kept") if kind == "credit" else checked.get("rest_ended"),
                                 "credit" if kind == "credit" else "quota" if kind == "limit" else kind)
                self.assertEqual(bool(provider_problem(self.desk, self.desk.settings(), "codex")), kind == "credit")

    def test_codex_401_and_403_are_login_rests_until_ping_with_configured_command(self):
        from hansa import run
        s = self.codex_runtime_settings()
        p = s["providers"]["codex"]
        for status in (401, 403):
            with self.subTest(status=status):
                write_json(self.desk.state_dir / "providers.json", {})
                fixture = self.tmp / f"http-{status}.jsonl"
                fixture.write_text(json.dumps({"type": "turn.failed", "error": {
                    "message": f"unexpected status {status}: authentication_error"}}) + "\n")
                with self.codex_runtime(str(fixture)):
                    m = self.codex_attempt()
                self.assertEqual((m["state"], m["attempts"][-1]["kind"], run.tries_used(m["attempts"])),
                                 ("queued", "login", 0), m)
                self.desk.set_provider_state("codex", cool_until=time.time() - 1)
                problem = provider_problem(self.desk, self.desk.settings(), "codex")
                command = f"CODEX_HOME={shlex.quote(p['codex_home'])} {shlex.quote(p['codex_path'])} login"
                self.assertIn(command, problem)
                self.assertIn("hansa ping codex", problem)
                self.assertNotIn("key", self.own_words(problem))
                self.assertNotIn("/login", problem)
                with self.codex_runtime(str(fixture)):
                    self.assertFalse(run.check_provider(self.desk, "codex")["ok"])
                self.desk.set_provider_state("codex", cool_until=time.time() - 1)
                with self.codex_runtime("check_ok.jsonl"):
                    shown = self.hansa("ping", "codex")
                    self.assertIn("codex: ok", shown)
                    self.assertIn("lost login", shown)
                self.assertEqual(provider_problem(self.desk, self.desk.settings(), "codex"), "")

    def test_codex_task_model_uses_provider_model(self):
        s = self.codex_runtime_settings()
        with self.codex_runtime() as (calls, record):
            m = self.codex_attempt(model="task-model-ignored")
        self.assertEqual(m["state"], "done", m)
        self.assert_codex_adapter_env(calls[0], s["providers"]["codex"])
        self.assertEqual(m["model_asked"], s["providers"]["codex"]["model"])
        self.assertNotIn("task-model-ignored", json.loads(record.read_text())["argv"])

    def test_codex_homes_are_denied_to_all_runs_and_adapter_opens_only_its_own(self):
        from hansa import run
        s = self.codex_runtime_settings()
        s["providers"]["second"] = {**s["providers"]["codex"], "codex_home": str(self.tmp / "second-login")}
        # The principal need not list either home; a linked spelling must also be fenced.
        own = Path(s["providers"]["codex"]["codex_home"])
        own.mkdir()
        alias = self.tmp / "login-alias"
        alias.symlink_to(own)
        s["providers"]["codex"]["codex_home"] = str(alias)
        self.assertEqual(self.desk.save_settings(s), [])
        denied = run.worker_read_denials(self.desk)
        homes = run.full_paths([alias, s["providers"]["second"]["codex_home"]])
        self.assertIn(str(own.resolve()), homes)
        for home in homes:
            self.assertIn(home, denied)
        self.assertEqual(s["workers_may_not_read"], [])
        wt = run.prepare(self.desk, "a", s["lanes"]["a"], self.desk.meta(self.desk.new_task("Prepare sandbox")))[0]
        for pname in ("claude", "codex", "second"):
            for fs in (run.sandbox_settings(self.desk, s["lanes"]["a"], pname, s["providers"][pname], wt)["sandbox"]["filesystem"],
                       run.srt_settings(self.desk, s["lanes"]["a"], pname, s["providers"][pname], wt, str(self.tmp))["filesystem"]):
                for home in homes:
                    self.assertIn(home, fs["denyRead"])
        with self.codex_runtime():
            m = self.codex_attempt()
        self.assertEqual(m["state"], "done", m)
        adapter_box = self.srt_calls()[-1]["settings"]["filesystem"]
        self.assertNotIn(str(own.resolve()), adapter_box["denyRead"])
        self.assertNotIn(str(alias), adapter_box["denyRead"])
        self.assertIn(s["providers"]["second"]["codex_home"], adapter_box["denyRead"])

    def test_codex_homes_and_shell_startup_files_are_kept_from_workers(self):
        from hansa import run
        home = self.tmp / "shell-home"
        home.mkdir()
        startup = home / ".zshenv"
        startup.write_text("export EXAMPLE=value\n")
        s = self.codex_settings()
        self.assertEqual(self.desk.save_settings(s), [])
        with unittest.mock.patch("hansa.run_sandbox.account_home", return_value=str(home)):
            box = run.sandbox_settings(self.desk, s["lanes"]["a"], "claude", s["providers"]["claude"], self.repo)
        for path in run.full_paths([s["providers"]["codex"]["codex_home"], startup]):
            self.assertIn(path, box["sandbox"]["filesystem"]["denyRead"])

    def test_codex_lane_env_is_refused_and_old_values_are_filtered_before_adapter(self):
        from hansa import run
        self.codex_runtime_settings()
        reserved = {"HANSA_CODEX_": "prefix", "HANSA_CODEX_RUN": "0", "HANSA_CODEX_BIN": "/bad/codex",
                    "HANSA_CODEX_HOME": "/bad/home", "HANSA_CODEX_CA_FILE": "/bad/ca",
                    "HANSA_CODEX_DISABLE": "apps", "HANSA_CODEX_FUTURE_SETTING": "ignored"}
        for key, value in reserved.items():
            with self.subTest(key=key), self.assertRaises(SystemExit) as e:
                self.hansa("lane", "set", "a", "env", f"{key}={value}")
            self.assertIn(key, str(e.exception))
            self.assertIn("provider", str(e.exception))
        s = self.desk.settings()
        s["lanes"]["a"]["env"] = {**reserved, "FROM_LANE_ENV": "lane value"}
        write_json(self.desk.settings_path, s)
        loaded = Desk(self.desk.root).settings()
        self.assertEqual(loaded["lanes"]["a"]["env"], s["lanes"]["a"]["env"])
        self.assertEqual(run.lane_env(self.desk, loaded["lanes"]["a"])[0], {"FROM_LANE_ENV": "lane value"})
        with self.codex_runtime() as (calls, record):
            m = self.codex_attempt()
        self.assertEqual(m["state"], "done", m)
        self.assert_codex_adapter_env(calls[0], loaded["providers"]["codex"])
        self.assertTrue(all(any(k in line for line in m["env_left_out"]) for k in reserved))
        called = json.loads(record.read_text())
        self.assertEqual(called["env"]["FROM_LANE_ENV"], "lane value")
        self.assertIsNone(called["env"]["HANSA_CODEX_BIN"])
        self.assertIsNone(called["env"]["HANSA_CODEX_RUN"])

    def test_codex_legacy_compatible_adapter_start_still_runs_alongside_native_kind(self):
        from contrib.codex.tests.codexkit import FAKES, WRAPPER
        from hansa import run
        s = self.codex_runtime_settings()
        s["providers"]["adapter"] = {"kind": "compatible", "model": "gpt-example", "base_url": "http://codex.invalid"}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("adapter", "sk-example")
        os.environ["HANSA_CLAUDE"] = str(WRAPPER)
        # The legacy adapter gets these from codex.env in a real desk; supply them at the same boundary.
        with self.codex_runtime("check_ok.jsonl", HANSA_CODEX_BIN=str(FAKES / "codex"),
                                HANSA_CODEX_HOME=s["providers"]["codex"]["codex_home"], HANSA_CODEX_SRT=run.srt_bin()):
            self.assertTrue(run.check_provider(self.desk, "adapter")["ok"])
            self.assertTrue(run.check_provider(self.desk, "codex")["ok"])
        with self.codex_runtime(HANSA_CODEX_BIN=str(FAKES / "codex"),
                                HANSA_CODEX_HOME=s["providers"]["codex"]["codex_home"],
                                HANSA_CODEX_SRT=run.srt_bin()) as (_, record):
            tid = self.desk.new_task("Legacy report", lane="a")
            proc = run.start(self.desk, tid, "a", "adapter")
            m = run.finish(self.desk, tid, proc.wait(timeout=60))
        self.assertEqual((m["state"], m["provider"]), ("done", "adapter"), m)
        [system] = [json.loads(arg.split("=", 1)[1]) for arg in json.loads(record.read_text())["argv"]
                    if arg.startswith("developer_instructions=")]
        self.assertIn("counting commands and file changes", system)
        self.assertIn("cannot continue the run", system)

    def test_codex_native_provider_works_when_serve_was_started_with_adapter(self):
        from contrib.codex.tests.codexkit import WRAPPER
        self.codex_runtime_settings()
        os.environ["HANSA_CLAUDE"] = str(WRAPPER)
        with self.codex_runtime():
            m = self.settle(Dispatcher(self.desk), self.desk.new_task("Report the result", lane="a"))
        self.assertEqual((m["state"], m["provider"]), ("done", "codex"), m)

    def test_codex_check_does_not_crash_a_resting_provider_without_kind(self):
        from hansa import run
        s = self.desk.settings()
        del s["providers"]["claude"]["kind"]
        write_json(self.desk.settings_path, s)  # hand-edited settings, not a valid save
        self.desk.set_provider_state("claude", cool_until=time.time() + 3600, reason="old rest")
        with unittest.mock.patch.object(run.subprocess, "run", side_effect=AssertionError("ran a program")):
            self.assertIn("kind", provider_problem(self.desk, self.desk.settings(), "claude"))
            self.assertIn("kind", views.provider_status_problem(self.desk, self.desk.settings(), "claude", []))
            checked = run.check_provider(self.desk, "claude")
            self.assertFalse(checked["ok"])
            self.assertIn("kind", checked["detail"])
        result = subprocess.run([sys.executable, "-m", "hansa", "--desk", str(self.desk.root), "ping", "claude"],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        for word in ("claude: NOT ok", "kind"):
            self.assertIn(word, result.stdout)
        self.assertNotIn("Traceback", result.stdout + result.stderr)

    # -- hansa hide: the coordinator adds to what workers may not read; only the principal removes ----------------
    def test_project_settings_the_start_commit_does_not_hold_are_cleared_before_a_codex_run(self):
        from contrib.codex.tests.codexkit import FAKES
        expected = self.commit_project_files()
        record = self.tmp / "seen.jsonl"
        s = self.codex_runtime_settings()
        s["providers"]["codex"]["codex_path"] = str(self.project_observer(FAKES / "codex", record))
        self.assertEqual(self.desk.save_settings(s), [])
        with self.codex_runtime():
            self.assertEqual(self.codex_attempt()["state"], "done")
            record.unlink()
            sh(sys.executable, str(self.plant_script()), cwd=self.desk.worktrees_dir / "a")
            m = self.codex_attempt()
        self.assert_project_files_cleared(m, record, expected, before_run=True)

    def test_the_project_names_hansa_clears_are_those_the_codex_adapter_protects(self):
        from contrib.codex.tests.codexkit import shim
        from hansa import project_files, run
        self.assertEqual({n.split("/")[0] for n in shim.NESTED_CONFIG}, set(run.PROJECT_SETTINGS_NAMES))
        self.assertEqual(set(project_files.NAMES), {*run.PROJECT_SETTINGS_NAMES, ".mcp.json"})

    def test_a_codex_verifier_is_given_the_quoted_report_and_how_to_end(self):
        from hansa import run
        from hansa.run import VERIFY_END
        from contrib.codex.tests.codexkit import FAKES, FIXTURES, WRAPPER, shim
        tid, text = self.verification_text(self.REPORT_LIKE_HANSA)
        vid = self.desk.meta(tid)["verify"]
        record = self.tmp / "codex-verify.json"
        s = self.desk.settings()
        s["providers"]["codex"] = {"kind": "compatible", "model": "codex", "effort": "", "base_url": shim.PLACEHOLDER}
        self.assertEqual(self.desk.save_settings(s), [])
        self.desk.write_key("codex", "sk-placeholder-1234")
        os.environ["HANSA_CLAUDE"] = str(WRAPPER)
        adapter_env = dict(HANSA_CODEX_BIN=str(FAKES / "codex"), HANSA_CODEX_HOME=str(self.tmp / "codex-home"),
                           HANSA_CODEX_LOGS=str(self.tmp / "codex-logs"), HANSA_CODEX_SRT=str(FAKES / "srt"),
                           HANSA_REAL_CLAUDE=str(FAKES / "claude"), FAKE_CODEX_RECORD=str(record),
                           FAKE_CODEX_FIXTURE=str(FIXTURES / "success.jsonl"))
        given = run.provider_env
        with unittest.mock.patch("hansa.run_workers.provider_env", lambda *a: {**given(*a), **adapter_env}):
            proc = run.start(self.desk, vid, "a", "codex")
        self.addCleanup(run.remove_sandbox_tmp, self.desk, vid)
        self.addCleanup(proc.wait, timeout=15)
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        self.assertEqual(proc.wait(timeout=60), 0, (self.desk.raw_dir(vid) / "run.err").read_text())
        stdin = json.loads(record.read_text())["stdin"]
        self.assertIn(self.quoted(text, self.REPORT_LIKE_HANSA, "the worker who did it") + "\n\n" + VERIFY_END, stdin)
        self.assertIn(text.strip(), stdin)

    # -- fixed targets, and the forbidden-word scan without the desk lock -------------------------------------------
    def test_rows_on_compatible_subscription_and_codex_cards_stay_intact_when_other_settings_save(self):
        self.run_settings_fix_scenario("models-kinds")

    def test_a_cards_endpoint_codex_home_and_key_are_one_change_for_all_its_rows(self):
        self.run_settings_fix_scenario("models-card")

    def test_the_kind_codex_shows_its_own_fields_and_help_and_no_key(self):
        self.run_settings_fix_scenario("codex-card")

    def test_codex_page_fills_server_program_and_home_only_until_save(self):
        self.run_settings_fix_scenario("codex-detect-found")

    def test_codex_page_explains_detected_program_refusal_in_both_languages(self):
        self.run_settings_fix_scenario("codex-detect-refused")

    def test_codex_page_missing_program_keeps_install_help_and_proposes_home(self):
        self.run_settings_fix_scenario("codex-detect-missing")

    def test_codex_page_preserves_typed_program_and_home(self):
        self.run_settings_fix_scenario("codex-detect-typed")

    def test_codex_page_does_not_fill_previously_saved_codex_provider(self):
        self.run_settings_fix_scenario("codex-detect-saved")

    def test_codex_page_does_not_fill_paths_from_an_older_server(self):
        self.run_settings_fix_scenario("codex-detect-legacy")

    def test_codex_page_does_not_fill_or_show_detection_refusal_when_locked(self):
        self.run_settings_fix_scenario("codex-detect-locked")

    def test_the_old_codex_provider_card_says_how_to_change_it_in_both_languages(self):
        self.run_settings_fix_scenario("old-codex")

    def test_a_saved_codex_provider_reloads_with_its_values(self):
        self.run_settings_fix_scenario("codex-reload")

    def test_a_refused_codex_field_shows_its_problem_at_the_field(self):
        self.run_settings_fix_scenario("codex-problem")

    def test_codex_builtin_program_refusal_shows_at_its_field_in_both_languages(self):
        self.run_settings_fix_scenario("codex-builtin-problem")

    def test_the_coordinator_is_not_offered_a_codex_provider(self):
        self.run_settings_fix_scenario("codex-coordinator")

    def test_switching_a_provider_to_codex_drops_its_unsaved_key(self):
        self.run_settings_fix_scenario("codex-key")

    def test_the_built_in_part_names_the_homes_of_the_codex_providers(self):
        self.run_settings_fix_scenario("codex-homes")

    def test_the_dashboards_check_button_checks_a_codex_provider(self):
        self.run_settings_fix_scenario("codex-check")
