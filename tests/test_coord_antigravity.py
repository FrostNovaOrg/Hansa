"""Tests for hansa.coord_antigravity (rule splitting, desk prep, root guard, env stripping, policy)."""
from __future__ import annotations

import json
import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
import venv
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import hansa  # noqa: E402
from hansa import coord_antigravity  # noqa: E402
from hansa.desk import Desk, default_settings  # noqa: E402
from tests.desk_case import DeskCase  # noqa: E402
from tests.kit import setUpModule  # noqa: E402,F401


class CoordAntigravityTest(DeskCase):

    def test_agys_three_names_and_hansas_marks_are_session_variables_and_no_other_antigravity_name(self) -> None:
        # agy's three session variables and hansa's own two marks, by name: not every ANTIGRAVITY_*
        for k in ("ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CONVERSATION_ID",
                  "HANSA_COORDINATOR_PID", "HANSA_AGY_SESSION"):
            self.assertTrue(hansa.session_var(k), k)
        self.assertEqual(hansa.AGY_SESSION_MARK, "HANSA_AGY_SESSION")
        for k in ("ANTIGRAVITY_EDITOR_HINT", "ANTIGRAVITY_", "ANTIGRAVITY_CSRF_TOKEN_OLD"):
            self.assertFalse(hansa.session_var(k), k)
        cleaned = hansa.without_session({
            "PATH": "/usr/bin",
            "ANTIGRAVITY_CSRF_TOKEN": "secret-token",
            "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1",
            "ANTIGRAVITY_CONVERSATION_ID": "conv",
            "ANTIGRAVITY_EDITOR_HINT": "1",
            "HANSA_AGY_SESSION": "1",
            "CLAUDE_CODE_SESSION_ID": "abc",
        })
        self.assertEqual(cleaned, {"PATH": "/usr/bin", "ANTIGRAVITY_EDITOR_HINT": "1"})

    def test_antigravity_wording_follows_the_same_names(self) -> None:
        from hansa import run
        for names in (["ANTIGRAVITY_CSRF_TOKEN"], ["ANTIGRAVITY_CONVERSATION_ID", "HANSA_COORDINATOR_PID"],
                      ["HANSA_COORDINATOR_PID"], ["HANSA_AGY_SESSION"]):
            self.assertTrue(hansa.antigravity_session(names), names)
            self.assertIn("inside an Antigravity session", run.serve_session_text(names))
        for names in ([], ["CLAUDECODE"], ["ANTIGRAVITY_CSRF_TOKEN", "CLAUDE_PID"], ["ANTIGRAVITY_EDITOR_HINT"]):
            self.assertFalse(hansa.antigravity_session(names), names)
        self.assertIn("inside a Claude Code session", run.serve_session_text(["ANTIGRAVITY_CSRF_TOKEN", "CLAUDE_PID"]))

    def _plain_terminal_env(self) -> dict:
        return {k: v for k, v in os.environ.items() if k not in ("HANSA_ROLE", "HANSA_TASK") and not hansa.session_var(k)}

    def test_hansa_web_in_an_antigravity_session_prints_no_address_and_says_antigravity(self) -> None:
        import subprocess
        keys = (self.desk.web_token(),)
        for given in ({"HANSA_AGY_SESSION": "1"}, {"ANTIGRAVITY_CSRF_TOKEN": "t"}, {"HANSA_COORDINATOR_PID": "1"},
                      {"HANSA_AGY_SESSION": "1", "CLAUDECODE": "1"}):
            with self.subTest(given=sorted(given)):
                r = subprocess.run([str(REPO_ROOT / "bin" / "hansa"), "--desk", str(self.desk.root), "web"],
                                   stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                   env={**self._plain_terminal_env(), **given}, timeout=60)
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual(r.stdout, "")
                self.assertNotIn("#t=", r.stderr)
                for key in keys:
                    self.assertNotIn(key, r.stderr)
                who = "a Claude Code session" if "CLAUDECODE" in given else "an Antigravity session"
                self.assertIn(f"inside {who}", r.stderr)

    def _follower_off_host(self):
        from hansa.acp_host.runtime import AntigravityCoordinatorHost
        return AntigravityCoordinatorHost(self.desk, enable_notify_follower=False, enable_keepalive=False,
                                          write_status_file=False)

    def test_every_agy_the_coordinator_starts_carries_hansas_mark_without_a_follower(self) -> None:
        """hansa coordinator -p starts with no follower, so with no HANSA_COORDINATOR_PID: the coordinator's agy,
        the environment rebuilt after a reconnect, a helper's agy and the reviewing model's agy still carry hansa's
        own mark of the session, whatever agy sets itself."""
        from hansa.acp_host.helper_broker import HelperBroker
        from hansa.auto_approve.backends import AgyACPClassifierBackend

        def in_session(env):
            return sorted(k for k in env if hansa.session_var(k))

        built = coord_antigravity.coordinator_antigravity_env(self.desk, {}, base_env={"HOME": str(self.tmp),
                                                                                        "PATH": "/usr/bin"})
        host = self._follower_off_host()
        host.env = {"HANSA_HOOK_RPC_SOCKET": "/run/h.sock", "HANSA_HOOK_RPC_TIMEOUT": "25.0"}
        refreshed = host._refreshed_env()
        self.assertNotIn("HANSA_COORDINATOR_PID", refreshed)  # no follower: notify must not take it for one
        broker = HelperBroker(desk=self.desk, command_factory=lambda _r: [], base_env=refreshed, hook_rpc_socket="",
                              authorized_repos=[], policy={}, coordinator_model="gemini-4-neon", warm_pool=False)
        reviewer = AgyACPClassifierBackend(agy_bin="agy", cwd=self.desk.root, env=refreshed)
        for name, env in (("start", built), ("reconnect", refreshed), ("helper", broker._helper_env("scout", "r1")),
                          ("reviewing model", reviewer.base_env)):
            with self.subTest(env=name):
                self.assertEqual(env.get("HANSA_AGY_SESSION"), "1")
                self.assertEqual(in_session(env), ["HANSA_AGY_SESSION"])
                self.assertTrue(hansa.antigravity_session(in_session(env)))

    def _one_off(self, *, environ=None, session=None):
        """runtime.run_one_off(desk, "hi") with the host's start mocked: (its answer, stderr, the host's calls)."""
        import asyncio
        import contextlib
        import io

        from hansa.acp_host import runtime

        Host = runtime.AntigravityCoordinatorHost
        err = io.StringIO()
        with mock.patch.dict(os.environ, environ or {}), mock.patch.dict(hansa.SESSION, session or {}), \
                mock.patch.object(Host, "__init__", return_value=None) as init, \
                mock.patch.object(Host, "start", mock.AsyncMock()) as start, \
                mock.patch.object(Host, "send_prompt", mock.AsyncMock(return_value={"text": "ok"})) as send, \
                mock.patch.object(Host, "close", mock.AsyncMock()), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = asyncio.run(runtime.run_one_off(self.desk, "hi"))
        return code, err.getvalue(), (init, start, send)

    def test_a_one_off_prompt_from_inside_a_coordinators_session_starts_nothing(self) -> None:
        """hansa coordinator -p from the shell of the coordinator, a helper or the reviewing model: each of the
        three names its environment holds stops run_one_off before it builds or starts anything, with one line."""
        names = ("HANSA_AGY_SESSION", "HANSA_COORDINATOR_PID", "HANSA_HOOK_RPC_SOCKET")
        for name in names:
            # as set in the environment, and (for hansa's session names) as hansa took it out of it at import
            given = [("environ", {name: "/run/x.sock" if name.endswith("SOCKET") else "1"})]
            if hansa.session_var(name):
                given.append(("session", {name: "1"}))
            for where, value in given:
                with self.subTest(name=name, where=where):
                    code, err, (init, start, send) = self._one_off(**{where: value})
                    self.assertEqual(code, 1)
                    init.assert_not_called()
                    start.assert_not_awaited()
                    send.assert_not_awaited()
                    self.assertEqual(err.count("\n"), 1, err)
                    self.assertIn(name, err)
                    self.assertIn("nothing was started", err)
                    self.assertIn("principal", err)
        self.assertEqual(coord_antigravity.ONE_OFF_SESSION_NAMES, names)

    def test_a_one_off_prompt_from_a_plain_shell_still_starts(self) -> None:
        for name in ("HANSA_AGY_SESSION", "HANSA_COORDINATOR_PID", "HANSA_HOOK_RPC_SOCKET"):
            os.environ.pop(name, None)  # DeskCase emptied hansa.SESSION already
        code, err, (init, start, send) = self._one_off()
        self.assertEqual((code, err), (0, ""))
        init.assert_called_once()
        start.assert_awaited_once()
        send.assert_awaited_once_with("hi", origin="principal")

    def test_a_hidden_command_from_the_shell_of_a_coordinator_without_a_follower_is_refused(self) -> None:
        import subprocess
        env = self._follower_off_host()._refreshed_env()
        r = subprocess.run([str(REPO_ROOT / "bin" / "hansa"), "--desk", str(self.desk.root), "notify-feed"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("notify-feed is a step of hansa's own", r.stderr)
        self.assertIn("nothing was run", r.stderr)

    def test_another_antigravity_variable_is_no_session(self) -> None:
        """A terminal of the principal's own that holds some other ANTIGRAVITY_* variable: hansa web runs there,
        and the variable stays in hansa's environment and reaches what hansa starts; agy's own three do not."""
        import subprocess
        env = {k: v for k, v in os.environ.items()
               if k not in ("HANSA_ROLE", "HANSA_TASK") and not hansa.session_var(k)}
        env["ANTIGRAVITY_EDITOR_HINT"] = "1"
        r = subprocess.run([str(REPO_ROOT / "bin" / "hansa"), "--desk", str(self.desk.root), "web"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("/#t=", r.stdout)
        self.assertNotIn("session", r.stderr)
        agy = {"ANTIGRAVITY_CSRF_TOKEN": "tok", "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1",
               "ANTIGRAVITY_CONVERSATION_ID": "conv"}
        out = subprocess.run([sys.executable, "-c", "import hansa, json, os, subprocess; print(json.dumps("
                              "[hansa.SESSION, hansa.session_vars(), os.environ.get('ANTIGRAVITY_EDITOR_HINT'), "
                              "subprocess.run(['env'], capture_output=True, text=True).stdout]))"],
                             env={**env, **agy, "PYTHONPATH": str(REPO_ROOT)}, capture_output=True, text=True,
                             timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        kept, names, own, child = json.loads(out.stdout)
        self.assertEqual((kept, names, own), (agy, sorted(agy), "1"))
        self.assertIn("\nANTIGRAVITY_EDITOR_HINT=1\n", "\n" + child)
        for k in agy:
            self.assertNotIn(f"\n{k}=", "\n" + child)

    def test_split_card_rules_stays_under_24kb_cap(self) -> None:
        card_text = (REPO_ROOT / "hansa" / "card.md").read_text(encoding="utf-8")
        self.assertGreater(len(card_text.encode("utf-8")), 24_000)
        parts = coord_antigravity.split_card_rules(card_text)
        self.assertGreaterEqual(len(parts), 2)
        for fname, content in parts:
            self.assertTrue(fname.startswith("hansa-card-part"))
            self.assertTrue(content.startswith("---\ntrigger: always_on\n---"))
            self.assertLessEqual(len(content.encode("utf-8")), 24_000, fname)
            self.assertNotIn("@notes/PROJECT.md", content)

    def test_prepare_antigravity_desk_writes_rules_memory_and_hooks(self) -> None:
        info = coord_antigravity.prepare_antigravity_desk(self.desk, enable_memory=True)
        rules_dir = self.desk.root / ".agents" / "rules"
        self.assertTrue((rules_dir / "hansa-project.md").is_file())
        self.assertIn("@[Project Rules](../../notes/PROJECT.md)", (rules_dir / "hansa-project.md").read_text())
        self.assertTrue((self.desk.root / ".agents" / "memory").is_dir())
        hooks = json.loads(Path(info["hooks_path"]).read_text(encoding="utf-8"))
        self.assertIn("hansa-auto-approve", hooks)
        self.assertIn("hansa-project-memory", hooks)
        from hansa.acp_host.hook_shim import RPC_TIMEOUT_SEC
        from hansa.auto_approve.service import DEFAULT_TIMEOUT_MS

        service_ms = coord_antigravity.load_policy(self.desk)["auto_approve"]["timeout_ms"]
        hook_sec = hooks["hansa-auto-approve"]["PreToolUse"][0]["hooks"][0]["timeout"]
        self.assertEqual(service_ms, DEFAULT_TIMEOUT_MS)
        self.assertEqual((service_ms / 1000, RPC_TIMEOUT_SEC, hook_sec), (45, 55, 65))
        # no socket path in the shared file: each agy finds its own host's socket in its environment
        self.assertNotIn("HANSA_HOOK_RPC_SOCKET", json.dumps(hooks))
        # Concise delta prompt replaces duplicate 32 KB card.md injection (P0-6)
        self.assertLess(len(info["card_append_prompt"].encode("utf-8")), 4000)
        self.assertIn("hansa_helper", info["card_append_prompt"])
        self.assertIn("hansa_memory", info["card_append_prompt"])

    def test_render_hooks_json_wires_pre_invocation_steering_beside_project_memory(self) -> None:
        """g22: hansa-auto-approve steers through a flat, fail-open PreInvocation hook (PostToolUse never honours
        injectSteps); project-memory's grouped PostToolUse stays as it was."""
        hooks = coord_antigravity.render_hooks_json(desk_root=self.desk.root, launcher="/opt/my hansa/bin/hansa")
        aa = hooks["hansa-auto-approve"]
        self.assertEqual(set(aa), {"PreToolUse", "PreInvocation"})
        self.assertNotIn("PostToolUse", aa)
        # PreInvocation is a flat list of handler objects: no matcher / hooks wrapper (like SessionStart / Stop)
        self.assertEqual(len(aa["PreInvocation"]), 1)
        inv = aa["PreInvocation"][0]
        self.assertEqual(set(inv), {"type", "command", "timeout"})
        self.assertEqual((inv["type"], inv["timeout"]), ("command", 5))
        self.assertEqual(inv["command"], "'/opt/my hansa/bin/hansa' agy-hook policy pre-invocation")
        self.assertNotIn("post-tool-use", inv["command"])
        pre = aa["PreToolUse"][0]["hooks"][0]
        self.assertEqual(aa["PreToolUse"][0]["matcher"], "*")
        # PreToolUse runs the policy hook inside a sh wrapper: bin/hansa and the hook's own timeout are its words
        words = shlex.split(pre["command"])
        self.assertEqual(words[:3], ["/bin/sh", "-c", coord_antigravity.POLICY_HOOK_WRAPPER])
        self.assertEqual(words[4:6], ["/opt/my hansa/bin/hansa", "65"])
        self.assertEqual(json.loads(words[6]), coord_antigravity.POLICY_HOOK_FALLBACK)
        self.assertEqual(pre["timeout"], 65)
        # project-memory's own PostToolUse is untouched (grouped, matcher "*")
        mem = hooks["hansa-project-memory"]
        self.assertEqual(set(mem), {"SessionStart", "PostToolUse", "Stop"})
        mem_post = mem["PostToolUse"]
        self.assertEqual(len(mem_post), 1)
        self.assertEqual(mem_post[0]["matcher"], "*")
        self.assertEqual(mem_post[0]["hooks"][0]["command"], "'/opt/my hansa/bin/hansa' agy-hook memory post-tool-use")
        self.assertNotIn("HANSA_HOOK_RPC_SOCKET", mem_post[0]["hooks"][0]["command"])
        for flat in ("SessionStart", "Stop"):
            self.assertEqual(set(mem[flat][0]), {"type", "command", "timeout"}, flat)

        bare = coord_antigravity.render_hooks_json(desk_root=self.desk.root, enable_memory=False)
        self.assertNotIn("hansa-project-memory", bare)
        self.assertEqual(set(bare["hansa-auto-approve"]), {"PreToolUse", "PreInvocation"})
        bare_inv = bare["hansa-auto-approve"]["PreInvocation"][0]["command"]
        self.assertNotIn("HANSA_HOOK_RPC_SOCKET=", bare_inv)
        self.assertTrue(bare_inv.endswith(" pre-invocation"))

    def test_written_hooks_json_has_no_steering_post_tool_use(self) -> None:
        info = coord_antigravity.prepare_antigravity_desk(self.desk, enable_memory=True)
        text = Path(info["hooks_path"]).read_text(encoding="utf-8")
        hooks = json.loads(text)
        self.assertEqual(hooks["hansa-auto-approve"]["PreInvocation"][0]["timeout"], 5)
        shim_posts = [h for group in hooks.values() for entry in group.get("PostToolUse", [])
                      for h in entry.get("hooks", []) if " agy-hook policy " in h["command"]]
        self.assertEqual(shim_posts, [])
        self.assertEqual(text.count("pre-invocation"), 1)

    def _hooks_path(self) -> Path:
        return self.desk.root / ".agents" / "hooks.json"

    def _principal_group(self) -> dict:
        return {"PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": "my-audit",
                                                                     "timeout": 3}]}],
                "Stop": [{"type": "command", "command": "my-notify", "timeout": 2}]}

    def test_a_start_with_only_hansas_groups_replaces_them_whole(self) -> None:
        path = self._hooks_path()
        path.parent.mkdir(parents=True)
        # stale hansa groups from an older start, and no .agents/hooks.json in any folder above the desk
        path.write_text(json.dumps({"hansa-auto-approve": {"PreToolUse": []}, "hansa-project-memory": {"Stop": []}}),
                        encoding="utf-8")
        coord_antigravity.prepare_antigravity_desk(self.desk, enable_memory=False)
        hooks = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(list(hooks), ["hansa-auto-approve"])
        self.assertEqual(hooks["hansa-auto-approve"],
                         coord_antigravity.render_hooks_json(desk_root=self.desk.root, enable_memory=False)
                         ["hansa-auto-approve"])
        coord_antigravity.prepare_antigravity_desk(self.desk, enable_memory=True)
        self.assertEqual(list(json.loads(path.read_text(encoding="utf-8"))),
                         ["hansa-auto-approve", "hansa-project-memory"])

    def _assert_refused_unchanged(self, files: dict, words: list) -> str:
        """prepare_antigravity_desk and the host's constructor both refuse the start, naming each of words; every
        file in files (path: text) is as it was and nothing of hansa's is written. The message."""
        rules = self.desk.root / ".agents" / "rules"
        with self.assertRaises(coord_antigravity.HookGroupsError) as caught:
            coord_antigravity.prepare_antigravity_desk(self.desk)
        message = str(caught.exception.code)
        self.assertTrue(message.startswith("hansa: the Antigravity coordinator did not start: "), message)
        self.assertIn("could change the command that runs after hansa approved another", message)
        for word in words:
            self.assertIn(word, message)
        with self.assertRaises(coord_antigravity.HookGroupsError):
            self._follower_off_host()
        for path, text in files.items():
            self.assertEqual(path.read_text(encoding="utf-8"), text, path)
        self.assertFalse(rules.exists())
        self.assertFalse((self.desk.state_dir / coord_antigravity.HOOK_USERS_FILE).exists())
        return message

    def test_another_group_in_the_desks_hooks_file_stops_the_start_and_leaves_the_file(self) -> None:
        path = self._hooks_path()
        path.parent.mkdir(parents=True)
        for groups, named in (({"my-audit": self._principal_group()}, 'the group "my-audit" is not hansa\'s'),
                              ({"hansa-auto-approve": {"PreToolUse": []}, "my-audit": self._principal_group(),
                                "ünïcode": {"Stop": []}}, 'the groups "my-audit", "ünïcode" are not hansa\'s')):
            with self.subTest(groups=list(groups)):
                text = json.dumps(groups, ensure_ascii=False)
                path.write_text(text, encoding="utf-8")
                path.chmod(0o666)  # not even the mode is put right
                message = self._assert_refused_unchanged({path: text}, [f"{path}: {named}"])
                self.assertNotIn('"hansa-auto-approve" is', message)
                self.assertEqual(path.stat().st_mode & 0o777, 0o666)
                self.assertEqual(list(path.parent.iterdir()), [path])

    def test_a_hooks_file_above_the_desk_stops_the_start(self) -> None:
        above = self.tmp / ".agents" / "hooks.json"  # the desk is self.tmp / "desk"
        above.parent.mkdir()
        self.addCleanup(lambda: above.unlink(missing_ok=True))
        cases = (
            (json.dumps({"theirs": {"PreToolUse": []}}), 'it holds the group "theirs"'),
            (json.dumps({"hansa-auto-approve": {}, "x": {}}), 'it holds the groups "hansa-auto-approve", "x"'),
            ("{not json", "it is not valid JSON, so hansa cannot tell which groups agy would run from it"),
            ("[]", "it is not a JSON object"),
            (b"\xff\xfe", "it is not UTF-8 text"),
        )
        for text, said in cases:
            with self.subTest(text=text):
                raw = text if isinstance(text, bytes) else text.encode("utf-8")
                above.write_bytes(raw)
                self._assert_refused_unchanged({}, [f"{above}: {said}"])
                self.assertEqual(above.read_bytes(), raw)
        # the desk's own file with another group and a file above: both named in one refusal
        own = self._hooks_path()
        own.parent.mkdir(parents=True)
        own.write_text(json.dumps({"mine": {"Stop": []}}), encoding="utf-8")
        above.write_text(json.dumps({"theirs": {"Stop": []}}), encoding="utf-8")
        self._assert_refused_unchanged({own: own.read_text(encoding="utf-8")},
                                       [f'{own}: the group "mine"', f'{above}: it holds the group "theirs"'])
        own.unlink()
        # empty, whitespace or no group: agy runs nothing from it, and the start goes on
        for text in ("", " \n", "{}"):
            with self.subTest(text=text):
                above.write_text(text, encoding="utf-8")
                self.assertTrue(coord_antigravity.prepare_antigravity_desk(self.desk)["hooks_user"])
                self.assertEqual(above.read_text(encoding="utf-8"), text)

    def test_a_hooks_file_above_the_desk_that_cannot_be_read_stops_the_start(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root reads a file whatever its mode")
        above = self.tmp / ".agents" / "hooks.json"
        above.parent.mkdir()
        above.write_text("{}", encoding="utf-8")
        above.chmod(0)
        self.addCleanup(above.chmod, 0o600)
        self._assert_refused_unchanged({}, [f"{above}: it cannot be read (permission denied)"])
        above.chmod(0o600)
        self.assertEqual(above.read_text(encoding="utf-8"), "{}")

    def test_the_folders_above_the_desk_are_checked_as_written_and_as_their_links_resolve(self) -> None:
        real = self.tmp / "real" / "place"
        real.mkdir(parents=True)
        link = self.tmp / "link"
        link.symlink_to(real)
        files = coord_antigravity._parent_hooks_files(link / "desk")
        self.assertEqual(files[0], link / ".agents" / "hooks.json")  # named as the desk's path is written
        self.assertIn(self.tmp / ".agents" / "hooks.json", files)
        folders = [os.path.realpath(f.parent.parent) for f in files]
        # the real path's own folders too (real/ is above real/place/, which only the link names), each folder once
        self.assertIn(os.path.realpath(real.parent), folders)
        self.assertIn(os.path.realpath(real), folders)
        self.assertEqual(len(folders), len(set(folders)))
        self.assertIn(Path("/.agents/hooks.json"), files)  # up to /

    def test_a_hooks_file_that_is_a_link_stops_the_start_and_nothing_changes(self) -> None:
        path = self._hooks_path()
        path.parent.mkdir(parents=True)
        target = self.tmp / "elsewhere" / "hooks.json"
        target.parent.mkdir()
        for text in ("", json.dumps({"hansa-auto-approve": {"PreToolUse": []}})):
            with self.subTest(text=text):
                target.write_text(text, encoding="utf-8")
                target.chmod(0o666)
                path.unlink(missing_ok=True)
                path.symlink_to(target)
                with self.assertRaises(coord_antigravity.HooksLinkError) as caught:
                    coord_antigravity.prepare_antigravity_desk(self.desk)
                message = str(caught.exception.code)
                self.assertIn(f"link: {path} -> {target}", message)
                self.assertIn(f"leads to: {os.path.realpath(target)}", message)
                self.assertIn("did not start", message)
                with self.assertRaises(coord_antigravity.HooksLinkError):
                    self._follower_off_host()
                self.assertTrue(path.is_symlink())
                self.assertEqual(os.readlink(path), str(target))
                self.assertEqual(target.read_text(encoding="utf-8"), text)
                self.assertEqual(target.stat().st_mode & 0o777, 0o666)
                self.assertFalse((self.desk.root / ".agents" / "rules").exists())
        # the mode fix itself never follows a link either
        self.assertIsNone(coord_antigravity._without_group_other_write(path))
        self.assertEqual(target.stat().st_mode & 0o777, 0o666)

    def test_a_hooks_file_hansa_cannot_read_stops_the_start_and_is_left_as_it_was(self) -> None:
        path = self._hooks_path()
        rules = self.desk.root / ".agents" / "rules"
        cases = (
            ("{not json", "not valid JSON"),
            ('{"a": {"Stop": NaN}}', "not valid JSON"),
            ('[{"PreToolUse": []}]', "not a JSON object"),
            ('{"mine": [{"type": "command", "command": "x"}]}', '"mine"'),
            ('{"mine": {"Stop": {"type": "command"}}}', '"mine"'),
            ('{"mine": {"Stop": []}, "mine": {"Stop": []}}', "more than once"),
        )
        for text, words in cases:
            with self.subTest(text=text):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
                with self.assertRaises(SystemExit) as caught:
                    coord_antigravity.prepare_antigravity_desk(self.desk)
                message = str(caught.exception.code)
                self.assertIn(words, message)
                self.assertIn(str(path), message)
                self.assertIn("did not start", message)
                self.assertIn("Fix the file", message)
                self.assertIn("hansa wrote none of its files under .agents/", message)
                self.assertEqual(path.read_text(encoding="utf-8"), text)
                self.assertFalse(rules.exists())  # stopped before any rule file was written
                self.assertEqual(list(path.parent.iterdir()), [path])  # and no copy beside it
                # every way of starting the host builds one: it stops there, before anything runs
                with self.assertRaises(SystemExit) as host:
                    self._follower_off_host()
                self.assertIn(str(path), str(host.exception.code))
                self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_an_empty_hooks_file_is_merged_into_and_a_repeated_name_is_refused(self) -> None:
        path = self._hooks_path()
        path.parent.mkdir(parents=True)
        for text in ("", "  \n\t\n"):
            with self.subTest(text=text):
                path.write_text(text, encoding="utf-8")
                coord_antigravity.prepare_antigravity_desk(self.desk)
                self.assertEqual(list(json.loads(path.read_text(encoding="utf-8"))),
                                 ["hansa-auto-approve", "hansa-project-memory"])
        rules = self.desk.root / ".agents" / "rules"
        entry = '{"type": "command", "command": "a", "command": "b"}'
        for text, name, where in (
                ('{"mine": {"Stop": []}, "mine": {"PreToolUse": []}}', '"mine"', 'the group "mine" is given'),
                ('{"mine": {"Stop": [], "Stop": []}}', '"Stop"', 'the event "Stop" is given more than once in the '
                                                                'group "mine"'),
                ('{"mine": {"Stop": [%s]}}' % entry, '"command"', 'the name "command" is given more than once '
                                                                  'inside a hook entry of the group "mine"'),
                ('{"mine": {"PreToolUse": [{"matcher": "*", "hooks": [%s]}]}}' % entry, '"command"',
                 'inside a hook entry of the group "mine"')):
            with self.subTest(text=text):
                path.write_text(text, encoding="utf-8")
                before = {p.name: p.stat().st_mtime_ns for p in rules.iterdir()}
                with self.assertRaises(SystemExit) as caught:
                    coord_antigravity.prepare_antigravity_desk(self.desk)
                message = str(caught.exception.code)
                self.assertIn(name, message)
                self.assertIn(where, message)
                self.assertIn("a rewrite would keep only the last", message)
                self.assertNotIn("repeated group or event", message)
                self.assertIn(str(path), message)
                self.assertEqual(path.read_text(encoding="utf-8"), text)
                self.assertEqual({p.name: p.stat().st_mtime_ns for p in rules.iterdir()}, before)

    def test_a_hooks_file_that_cannot_be_read_is_refused_and_says_so(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root reads a file whatever its mode")
        path = self._hooks_path()
        path.parent.mkdir(parents=True)
        path.write_text('{"mine": {"Stop": []}}', encoding="utf-8")
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        with self.assertRaises(coord_antigravity.HooksFileError) as caught:
            coord_antigravity.prepare_antigravity_desk(self.desk)
        self.assertIn("cannot be read (permission denied)", str(caught.exception.code))
        self.assertFalse((self.desk.root / ".agents" / "rules").exists())

    def test_a_broken_hooks_file_is_refused_before_the_start_record_and_before_a_frontend_opens(self) -> None:
        """A desk hooks.json that is not JSON, one with a group that is not hansa's, a group in a hooks.json above
        the desk, and a hooks.json that is a link: hansa coordinator and the TUI refuse before anything is recorded."""
        import contextlib
        import io
        from types import SimpleNamespace

        from hansa import acp_host, cli, up
        from hansa.acp_host import tui

        self._antigravity_coordinator_for_doctor()
        path = self._hooks_path()
        path.parent.mkdir(parents=True)
        above = self.tmp / ".agents" / "hooks.json"
        elsewhere = self.tmp / "elsewhere.json"
        elsewhere.write_text("{}", encoding="utf-8")

        def link() -> None:
            path.symlink_to(elsewhere)

        cases = (
            ("not JSON", path, lambda: path.write_text("{not json", encoding="utf-8"), "not valid JSON"),
            ("another group", path, lambda: path.write_text('{"mine": {"Stop": []}}', encoding="utf-8"),
             'the group "mine" is not hansa\'s'),
            ("a group above the desk", above, lambda: (above.parent.mkdir(exist_ok=True),
                                                       above.write_text('{"theirs": {}}', encoding="utf-8")),
             'it holds the group "theirs"'),
            ("a link", path, link, f"leads to: {os.path.realpath(elsewhere)}"),
        )
        for label, named, make, words in cases:
            path.unlink(missing_ok=True)
            above.unlink(missing_ok=True)
            make()
            before = os.readlink(named) if named.is_symlink() else named.read_text(encoding="utf-8")
            for argv in (["--plain"], ["-p", "hello"]):
                with self.subTest(case=label, argv=argv):
                    with mock.patch.object(acp_host, "acp_available", return_value=True), \
                            mock.patch.object(cli, "coordinator_desk", wraps=cli.coordinator_desk) as prepared, \
                            contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as caught:
                        cli.cmd_coordinator(SimpleNamespace(desk=str(self.desk.root), rest=list(argv)))
                    self.assertIn(words, str(caught.exception.code))
                    self.assertIn(str(named), str(caught.exception.code))
                    prepared.assert_not_called()
                    self.assertEqual(up.read_coordinator(self.desk), {})
            with self.subTest(case=label, frontend="tui"):
                with mock.patch.object(tui, "run_plain_cli") as plain, \
                        mock.patch.object(tui, "pi_tui_available") as pi_probe, \
                        mock.patch.object(tui, "AntigravityCoordinatorHost") as host, \
                        self.assertRaises(SystemExit) as launched:
                    tui.launch_tui(self.desk, plain=True)
                self.assertIn(str(named), str(launched.exception.code))
                for frontend in (plain, pi_probe, host):
                    frontend.assert_not_called()
            self.assertEqual(os.readlink(named) if named.is_symlink() else named.read_text(encoding="utf-8"), before)
            self.assertEqual(elsewhere.read_text(encoding="utf-8"), "{}")
            self.assertFalse((self.desk.root / ".agents" / "rules").exists())
        above.unlink(missing_ok=True)

    def test_a_policy_hook_that_does_not_deny_stops_the_start(self) -> None:
        import asyncio

        from hansa.acp_host import runtime

        agents = self.desk.root / ".agents"
        bodies = {"prints nothing": ("#!/bin/sh\ncat >/dev/null\n", 0o755, "printed nothing"),
                  "allows": ('#!/bin/sh\necho \'{"decision": "auto_approve"}\'\n', 0o755, "auto_approve"),
                  "fails": ("#!/bin/sh\necho 'ImportError: no hansa' >&2\nexit 1\n", 0o755, "ImportError"),
                  "not executable": ('#!/bin/sh\necho \'{"decision": "deny"}\'\n', 0o644, "status 126")}
        for name, (body, mode, words) in bodies.items():
            with self.subTest(launcher=name):
                launcher = self.tmp / f"launcher {name}"
                launcher.write_text(body, encoding="utf-8")
                launcher.chmod(mode)
                with self.assertRaises(coord_antigravity.HookCheckError) as caught:
                    coord_antigravity.prepare_antigravity_desk(self.desk, launcher=str(launcher))
                message = str(caught.exception.code)
                self.assertIn("did not start", message)
                self.assertIn(str(launcher), message)
                self.assertIn("agy-hook policy pre-tool-use", message)
                self.assertIn(words, message)
                self.assertFalse(agents.exists())  # nothing written
                self.assertFalse((self.desk.state_dir / coord_antigravity.HOOK_USERS_FILE).exists())
        # the host checks it in the agents' environment, before any agy or socket starts
        launcher = self.tmp / "launcher prints nothing"
        in_desk = mock.patch.object(runtime.AntigravityCoordinatorHost, "_safe_unix_socket_path",
                                    staticmethod(lambda state_dir, filename: state_dir / filename))
        with in_desk:
            host = runtime.AntigravityCoordinatorHost(
                self.desk, enable_notify_follower=False, enable_keepalive=False, write_status_file=False,
                agy_command_override=[sys.executable, "-c", "pass"])
        server = mock.MagicMock()
        with mock.patch.object(coord_antigravity, "hook_launcher", return_value=str(launcher)), \
                mock.patch.object(runtime, "HookRPCServer", server), \
                self.assertRaises(coord_antigravity.HookCheckError):
            asyncio.run(host.start())
        server.assert_not_called()
        self.assertFalse(agents.exists())
        # the real launcher denies, so a start goes on
        self.assertTrue(coord_antigravity.prepare_antigravity_desk(self.desk)["hooks_user"])

    def test_only_hansas_rule_files_are_written_and_its_extra_card_parts_removed(self) -> None:
        rules = self.desk.root / ".agents" / "rules"
        rules.mkdir(parents=True)
        own = {"my-rule.md": "mine\n", "hansa-card-partner.md": "a partner's rule\n",
               "hansa-card-part1.md.bak": "kept\n", "hansa-card-part02.md": "not one of hansa's names\n"}
        for name, text in own.items():
            (rules / name).write_text(text, encoding="utf-8")
        (rules / "hansa-card-part99.md").write_text("an old part\n", encoding="utf-8")
        old = {name: (rules / name).stat().st_mtime_ns for name in own}
        info = coord_antigravity.prepare_antigravity_desk(self.desk)
        parts = [f for f in info["rules_files"] if f.startswith("hansa-card-part")]
        self.assertGreaterEqual(len(parts), 2)
        self.assertEqual(sorted(p.name for p in rules.iterdir()), sorted([*own, *info["rules_files"]]))
        self.assertFalse((rules / "hansa-card-part99.md").exists())
        for name, text in own.items():
            self.assertEqual((rules / name).read_text(encoding="utf-8"), text, name)
            self.assertEqual((rules / name).stat().st_mtime_ns, old[name], name)

    def test_hooks_run_through_the_checkouts_bin_hansa_as_a_hidden_command(self) -> None:
        import subprocess

        from hansa import cli

        info = coord_antigravity.prepare_antigravity_desk(self.desk)
        text = Path(info["hooks_path"]).read_text(encoding="utf-8")
        hooks = json.loads(text)
        launcher = str(REPO_ROOT / "bin" / "hansa")
        commands = [hooks["hansa-auto-approve"]["PreToolUse"][0]["hooks"][0]["command"],
                    hooks["hansa-auto-approve"]["PreInvocation"][0]["command"],
                    hooks["hansa-project-memory"]["SessionStart"][0]["command"],
                    hooks["hansa-project-memory"]["PostToolUse"][0]["hooks"][0]["command"],
                    hooks["hansa-project-memory"]["Stop"][0]["command"]]
        self.assertEqual(shlex.split(commands[0])[:2], ["/bin/sh", "-c"])  # the policy hook's sh wrapper
        self.assertEqual(shlex.split(commands[0])[4], launcher)
        for command in commands[1:]:
            self.assertEqual(command.split()[:2], [launcher, "agy-hook"], command)
        # nothing in the file names the Python that ran hansa, a module path or a socket
        self.assertNotIn(sys.executable, text)
        self.assertNotIn(".py", text)
        self.assertNotIn("SOCKET", text)
        # one of hansa's hidden commands (the policy refuses `hansa agy-hook` in an agent's commands in the forms it
        # can read) and a hook's command (agy runs it as a hook, unrefused; it gives nothing beyond the hook scripts)
        self.assertIn("agy-hook", cli.HIDDEN_COMMANDS)
        self.assertIn("agy-hook", cli.HOOK_COMMANDS)
        # run as agy runs it, with no host to answer: the policy hook still denies, project memory does nothing
        env = {k: v for k, v in os.environ.items() if not k.startswith("HANSA_") and not hansa.session_var(k)}
        env.update(HANSA_PYTHON=sys.executable, PROJECT_MEMORY_HOME=str(self.tmp / "memory-home"))
        payloads = ('{"toolCall": {"name": "run_command"}}', '{"conversationId": "c"}', "{}", "{}", "{}")
        for command, payload in zip(commands, payloads):
            r = subprocess.run(["/bin/sh", "-c", command], input=payload, capture_output=True, text=True, env=env,
                               cwd=self.desk.root, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout)
            if command == commands[0]:
                self.assertEqual(out["decision"], "deny")
                self.assertIn("HANSA_HOOK_RPC_SOCKET", out["reason"])
            else:
                self.assertEqual(out, {}, command)

    def test_the_policy_hooks_sh_wrapper_denies_when_its_python_part_fails(self) -> None:
        """The PreToolUse command as hooks.json holds it, run through /bin/sh as agy runs it: whatever its Python part
        does short of the shim's own answer, the wrapper prints a deny and exits 0."""
        import subprocess

        env = {k: v for k, v in os.environ.items() if not k.startswith("HANSA_") and not hansa.session_var(k)}
        fallback = coord_antigravity.POLICY_HOOK_FALLBACK

        def hook(launcher: str, **extra) -> tuple:
            command = coord_antigravity.policy_hook_command(launcher, 65)
            r = subprocess.run(["/bin/sh", "-c", command], input='{"toolCall": {"name": "run_command"}}',
                               capture_output=True, text=True, env={**env, **extra}, cwd=self.desk.root, timeout=60)
            return r.returncode, json.loads(r.stdout)

        real = str(REPO_ROOT / "bin" / "hansa")
        python_fails = self.tmp / "python that fails"
        python_fails.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        python_fails.chmod(0o755)
        for label, python in (("cannot start", str(self.tmp / "no such python")), ("exits 1", str(python_fails))):
            with self.subTest(python=label):
                self.assertEqual(hook(real, HANSA_PYTHON=python), (0, fallback))
        recorded = self.tmp / "argv"
        launchers = {
            "prints nothing": ("cat >/dev/null\n", fallback),
            "prints a deny, then exits 1": ('echo \'{"decision": "deny", "reason": "r"}\'\nexit 1\n', fallback),
            "prints something else": ("echo hello\n", fallback),
            "prints a stray line first": ('echo hello\necho \'{"decision": "auto_approve"}\'\n', fallback),
            "answers": (f'printf "%s\\n" "$@" > \'{recorded}\'\n'
                        'echo \'{"decision": "auto_approve", "reason": "ok"}\'\n',
                        {"decision": "auto_approve", "reason": "ok"}),
        }
        for label, (body, want) in launchers.items():
            with self.subTest(launcher=label):
                launcher = self.tmp / f"launcher {label}"
                launcher.write_text("#!/bin/sh\n" + body, encoding="utf-8")
                launcher.chmod(0o755)
                self.assertEqual(hook(str(launcher)), (0, want))
        # the Python part is given the hook's own timeout, after the event
        self.assertEqual(recorded.read_text(encoding="utf-8").split(), ["agy-hook", "policy", "pre-tool-use", "65"])
        # with a working Python, the shim's own deny (no socket) comes through, not the wrapper's
        code, out = hook(real, HANSA_PYTHON=sys.executable)
        self.assertEqual((code, out["decision"]), (0, "deny"))
        self.assertIn("HANSA_HOOK_RPC_SOCKET", out["reason"])

    def test_the_start_check_does_not_count_the_wrappers_deny(self) -> None:
        launcher = self.tmp / "launcher fails"
        launcher.write_text("#!/bin/sh\necho 'ImportError: no hansa' >&2\nexit 1\n", encoding="utf-8")
        launcher.chmod(0o755)
        with self.assertRaises(coord_antigravity.HookCheckError) as caught:
            coord_antigravity.prepare_antigravity_desk(self.desk, launcher=str(launcher))
        message = str(caught.exception.code)
        self.assertIn("its wrapper denied in its place", message)
        self.assertIn(f"{launcher} agy-hook policy pre-tool-use 65".replace(str(launcher), shlex.quote(str(launcher))),
                      message)
        self.assertIn("status 1", message)
        self.assertIn("ImportError", message)
        self.assertFalse((self.desk.root / ".agents").exists())

    def test_hansas_hook_groups_leave_with_the_last_host_and_stay_after_a_crash(self) -> None:
        import asyncio
        import subprocess

        from hansa.acp_host import runtime

        path = self._hooks_path()
        mine = self._principal_group()

        def groups() -> list:
            return list(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else []

        def add_mine() -> None:
            """The principal adds a group of their own while the host runs (a start with it there is refused)."""
            path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "my-audit": mine}),
                            encoding="utf-8")

        # two hosts on the desk (a coordinator and a one-off beside it): the first to exit keeps the groups
        first = coord_antigravity.prepare_antigravity_desk(self.desk)["hooks_user"]
        second = coord_antigravity.prepare_antigravity_desk(self.desk)["hooks_user"]
        add_mine()
        self.assertFalse(coord_antigravity.release_antigravity_desk(self.desk, first))
        self.assertEqual(groups(), ["hansa-auto-approve", "hansa-project-memory", "my-audit"])
        self.assertTrue(coord_antigravity.release_antigravity_desk(self.desk, second))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"my-audit": mine})

        # a crashed host's groups stay until the next start, which writes them again and drops its record
        path.unlink()
        crashed = coord_antigravity.prepare_antigravity_desk(self.desk)["hooks_user"]
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait(timeout=60)
        users_path = self.desk.state_dir / coord_antigravity.HOOK_USERS_FILE
        users_path.write_text(json.dumps({"users": [{"id": crashed, "pid": gone.pid, "start": "gone"}]}),
                              encoding="utf-8")
        self.assertIn("hansa-auto-approve", groups())
        nxt = coord_antigravity.prepare_antigravity_desk(self.desk)["hooks_user"]
        self.assertEqual([u["id"] for u in json.loads(users_path.read_text(encoding="utf-8"))["users"]], [nxt])
        add_mine()
        self.assertTrue(coord_antigravity.release_antigravity_desk(self.desk, nxt))
        self.assertEqual(groups(), ["my-audit"])
        self.assertFalse(users_path.exists())

        # a desk where only hansa's groups were: the file goes with them
        path.unlink()
        only = coord_antigravity.prepare_antigravity_desk(self.desk)["hooks_user"]
        self.assertTrue(coord_antigravity.release_antigravity_desk(self.desk, only))
        self.assertFalse(path.exists())

        # the host: a start that fails after the files were written takes hansa's groups out as it closes
        seen = {}

        class RefusedServer:
            def __init__(self, *_a, **_k) -> None:
                pass

            def register(self, *_a, **_k) -> None:
                pass

            async def start(self) -> None:
                seen["groups"] = groups()
                add_mine()
                raise OSError("refused")

            async def close(self) -> None:
                pass

        # no socket is bound here (the RPC server is a stand-in, the inbox is never reached): a socket path in the
        # desk's own folder, however long the machine's temporary folder makes it
        in_desk = mock.patch.object(runtime.AntigravityCoordinatorHost, "_safe_unix_socket_path",
                                    staticmethod(lambda state_dir, filename: state_dir / filename))
        with in_desk:
            host = runtime.AntigravityCoordinatorHost(
                self.desk, enable_notify_follower=False, enable_keepalive=False, write_status_file=False,
                agy_command_override=[sys.executable, "-c", "pass"])
        with mock.patch.object(runtime, "HookRPCServer", RefusedServer), self.assertRaises(OSError):
            asyncio.run(host.start())
        self.assertEqual(seen["groups"], ["hansa-auto-approve", "hansa-project-memory"])
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"my-audit": mine})

        # and a normal quit (close() after a start) does the same, once
        path.unlink()
        with in_desk:
            host = self._follower_off_host()
        host._hooks_user = coord_antigravity.prepare_antigravity_desk(self.desk)["hooks_user"]
        self.assertIn("hansa-auto-approve", groups())
        add_mine()
        asyncio.run(host.close())
        self.assertEqual(groups(), ["my-audit"])
        self.assertEqual(host._hooks_user, "")
        self.assertEqual(host.close_errors, [])

        # hooks.json made a link while the host ran: the exit changes neither the link nor what it leads to
        path.unlink()
        user = coord_antigravity.prepare_antigravity_desk(self.desk)["hooks_user"]
        target = self.tmp / "linked-hooks.json"
        os.replace(path, target)
        path.symlink_to(target)
        before = target.read_text(encoding="utf-8")
        self.assertFalse(coord_antigravity.release_antigravity_desk(self.desk, user))
        self.assertTrue(path.is_symlink())
        self.assertEqual(target.read_text(encoding="utf-8"), before)

    def test_a_policy_hook_that_does_not_deny_is_refused_before_the_start_record_and_before_a_frontend_opens(
            self) -> None:
        import contextlib
        import io
        from types import SimpleNamespace

        from hansa import acp_host, cli, plugin, up
        from hansa.acp_host import tui

        self._antigravity_coordinator_for_doctor()
        launcher = self.tmp / "silent launcher"
        launcher.write_text("#!/bin/sh\ncat >/dev/null\n", encoding="utf-8")
        launcher.chmod(0o755)
        silent = mock.patch.object(coord_antigravity, "hook_launcher", return_value=str(launcher))
        for words in (["--plain"], ["-p", "hello"]):
            with self.subTest(words=words):
                with silent, mock.patch.object(acp_host, "acp_available", return_value=True), \
                        mock.patch.object(cli, "coordinator_desk", wraps=cli.coordinator_desk) as prepared, \
                        mock.patch.object(plugin, "record", wraps=plugin.record) as recorded, \
                        mock.patch.object(up, "record_coordinator", wraps=up.record_coordinator) as rec_up, \
                        contextlib.redirect_stdout(io.StringIO()), \
                        self.assertRaises(coord_antigravity.HookCheckError) as caught:
                    cli.cmd_coordinator(SimpleNamespace(desk=str(self.desk.root), rest=list(words)))
                self.assertIn(str(launcher), str(caught.exception.code))
                self.assertIn("printed nothing", str(caught.exception.code))
                for step in (prepared, recorded, rec_up):
                    step.assert_not_called()
                self.assertEqual(up.read_coordinator(self.desk), {})
        with silent, mock.patch.object(tui, "run_plain_cli") as plain, \
                mock.patch.object(tui, "pi_tui_available") as pi_probe, \
                mock.patch.object(tui, "AntigravityCoordinatorHost") as host, \
                self.assertRaises(coord_antigravity.HookCheckError) as launched:
            tui.launch_tui(self.desk, plain=True)
        self.assertIn(str(launcher), str(launched.exception.code))
        for frontend in (plain, pi_probe, host):
            frontend.assert_not_called()
        self.assertFalse((self.desk.root / ".agents").exists())

    def _env_the_host_checks_the_hook_in(self):
        """Start a host whose hook launcher records the environment it is run in and denies; the host's own
        environment and the recorded one."""
        import asyncio

        from hansa.acp_host import runtime

        seen = self.tmp / "hook-env.json"
        launcher = self.tmp / "recording launcher"
        launcher.write_text(
            "#!/bin/sh\ncat >/dev/null\n"
            f"{sys.executable} -c 'import json, os; print(json.dumps(dict(os.environ)))' > '{seen}'\n"
            "echo '{\"decision\": \"deny\", \"reason\": \"r\"}'\n", encoding="utf-8")
        launcher.chmod(0o755)

        class Stop(Exception):
            pass

        class StopServer:
            def __init__(self, *_a, **_k) -> None:
                raise Stop()

        in_desk = mock.patch.object(runtime.AntigravityCoordinatorHost, "_safe_unix_socket_path",
                                    staticmethod(lambda state_dir, filename: state_dir / filename))
        built = runtime.coordinator_antigravity_env

        def with_bypass(*a, **kw):
            # the caller's variables do not reach the agents' environment (coord_antigravity.AGENT_ENV_NAMES); an
            # environment that holds the reviewing model's bypass all the same is what the check must take it out of
            return {**built(*a, **kw), "HANSA_CLASSIFIER_BYPASS": "1"}

        with in_desk, mock.patch.object(runtime, "coordinator_antigravity_env", with_bypass):
            host = runtime.AntigravityCoordinatorHost(
                self.desk, enable_notify_follower=False, enable_keepalive=False, write_status_file=False,
                agy_command_override=[sys.executable, "-c", "pass"])
            with mock.patch.object(coord_antigravity, "hook_launcher", return_value=str(launcher)), \
                    mock.patch.object(runtime, "HookRPCServer", StopServer), self.assertRaises(Stop):
                asyncio.run(host.start())
        return host.env, json.loads(seen.read_text(encoding="utf-8"))

    def test_the_host_checks_its_hook_in_the_agents_environment(self) -> None:
        host_env, checked = self._env_the_host_checks_the_hook_in()
        self.assertEqual(checked.get("HANSA_DESK"), str(self.desk.root))
        self.assertEqual(checked.get("HANSA_ROLE"), "coordinator")
        self.assertEqual(checked.get("HOME"), host_env["HOME"])
        self.assertTrue(checked["PATH"].startswith(str(REPO_ROOT / "bin") + os.pathsep), checked["PATH"])

    def test_the_hook_check_takes_the_socket_out_of_the_agents_environment(self) -> None:
        host_env, checked = self._env_the_host_checks_the_hook_in()
        self.assertTrue(host_env.get("HANSA_HOOK_RPC_SOCKET"))  # the agents get it ...
        self.assertNotIn("HANSA_HOOK_RPC_SOCKET", checked)  # ... the check runs the hook without it

    def test_the_hook_check_takes_the_reviewers_bypass_out_of_the_agents_environment(self) -> None:
        host_env, checked = self._env_the_host_checks_the_hook_in()
        self.assertEqual(host_env.get("HANSA_CLASSIFIER_BYPASS"), "1")
        self.assertNotIn("HANSA_CLASSIFIER_BYPASS", checked)

    def test_hooks_json_loses_group_and_other_write_and_the_start_says_so(self) -> None:
        path = self._hooks_path()
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"hansa-auto-approve": {"PreToolUse": []}}), encoding="utf-8")
        path.chmod(0o666)
        notices = coord_antigravity.prepare_antigravity_desk(self.desk)["notices"]
        self.assertEqual(path.stat().st_mode & 0o777, 0o644)  # the rest of the mode kept
        said = [n for n in notices if "mode 0666" in n]
        self.assertEqual(len(said), 1, notices)
        self.assertIn(str(path), said[0])
        self.assertIn("0644", said[0])
        # the file already holds these groups (nothing to rewrite): the mode is still put right, and said
        path.chmod(0o620)
        notices = coord_antigravity.prepare_antigravity_desk(self.desk)["notices"]
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(any("mode 0620" in n for n in notices), notices)
        # a mode without group or other write: kept as it is, and nothing said about it
        path.chmod(0o640)
        notices = coord_antigravity.prepare_antigravity_desk(self.desk)["notices"]
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)
        self.assertFalse(any("mode" in n for n in notices), notices)
        # a new file is never written group or other writable, whatever the umask
        path.unlink()
        old = os.umask(0o002)
        try:
            notices = coord_antigravity.prepare_antigravity_desk(self.desk)["notices"]
        finally:
            os.umask(old)
        self.assertEqual(path.stat().st_mode & 0o022, 0)
        self.assertEqual(notices, [])

    def test_hansas_hook_groups_stay_when_an_agy_did_not_close(self) -> None:
        import asyncio

        from hansa.acp_host import runtime

        path = self._hooks_path()
        in_desk = mock.patch.object(runtime.AntigravityCoordinatorHost, "_safe_unix_socket_path",
                                    staticmethod(lambda state_dir, filename: state_dir / filename))
        for step in ("driver", "helper_broker", "classifier_backend", "inbox_bridge"):
            with self.subTest(step=step):
                path.unlink(missing_ok=True)
                with in_desk:
                    host = self._follower_off_host()
                host._hooks_user = coord_antigravity.prepare_antigravity_desk(self.desk)["hooks_user"]
                # a group the principal added while it ran
                path.write_text(json.dumps({"my-audit": self._principal_group(),
                                            **json.loads(path.read_text(encoding="utf-8"))}), encoding="utf-8")
                failing = mock.MagicMock()
                failing.close = mock.AsyncMock(side_effect=RuntimeError("still running"))
                setattr(host, step, failing)
                asyncio.run(host.close())
                groups = list(json.loads(path.read_text(encoding="utf-8")))
                if step == "inbox_bridge":  # no agy behind it: the groups go as on a normal quit
                    self.assertEqual(groups, ["my-audit"])
                    continue
                self.assertEqual(groups, ["my-audit", "hansa-auto-approve", "hansa-project-memory"])
                self.assertTrue(any("still running" in e for e in host.close_errors), host.close_errors)
                self.assertTrue(any(e.startswith("hook groups: kept") for e in host.close_errors), host.close_errors)
                # this process still runs, so its record keeps the groups for that agy
                users = json.loads((self.desk.state_dir / coord_antigravity.HOOK_USERS_FILE).read_text())
                self.assertIn(os.getpid(), [u["pid"] for u in users["users"]])
                (self.desk.state_dir / coord_antigravity.HOOK_USERS_FILE).unlink()

    def test_bin_hansa_prefers_local_venv_and_hansa_python(self) -> None:
        """P0-1: bin/hansa prefers HANSA_PYTHON, then $HERE/.venv/bin/python3, before system python3."""
        import shutil
        import subprocess

        fake_repo = self.tmp / "fake-repo"
        (fake_repo / "bin").mkdir(parents=True)
        (fake_repo / ".venv" / "bin").mkdir(parents=True)
        launcher = fake_repo / "bin" / "hansa"
        shutil.copy2(REPO_ROOT / "bin" / "hansa", launcher)
        launcher.chmod(0o755)
        fake_venv_py = fake_repo / ".venv" / "bin" / "python3"
        fake_venv_py.write_text("#!/bin/sh\necho VENV_PY\n", encoding="utf-8")
        fake_venv_py.chmod(0o755)
        fake_override_py = self.tmp / "override-py"
        fake_override_py.write_text("#!/bin/sh\necho OVERRIDE_PY\n", encoding="utf-8")
        fake_override_py.chmod(0o755)

        env_clean = {k: v for k, v in os.environ.items() if k != "HANSA_PYTHON"}
        r1 = subprocess.run([str(launcher), "--version"], capture_output=True, text=True, env=env_clean, timeout=10)
        self.assertEqual(r1.returncode, 0)
        self.assertEqual(r1.stdout.strip(), "VENV_PY")

        r2 = subprocess.run(
            [str(launcher), "--version"],
            capture_output=True,
            text=True,
            env={**env_clean, "HANSA_PYTHON": str(fake_override_py)},
            timeout=10,
        )
        self.assertEqual(r2.returncode, 0)
        self.assertEqual(r2.stdout.strip(), "OVERRIDE_PY")

    def test_worker_shims_oom_killed_by_and_home_scope_problem(self) -> None:
        """P1-2: Antigravity shim matches Codex killed_by & home_scope_problem; both track Run.dog."""
        import importlib.util
        import signal

        def load_mod(name: str, path: Path):
            spec = importlib.util.spec_from_file_location(name, str(path))
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

        ag_shim = load_mod("hansa_antigravity_shim_test", REPO_ROOT / "contrib" / "antigravity" / "shim" / "hansa_antigravity_shim.py")
        cx_shim = load_mod("hansa_codex_shim_test", REPO_ROOT / "contrib" / "codex" / "shim" / "hansa_codex_shim.py")

        self.assertEqual(ag_shim.killed_by(-signal.SIGKILL), signal.SIGKILL)
        self.assertEqual(ag_shim.killed_by(128 + signal.SIGKILL), signal.SIGKILL)
        self.assertIsNone(ag_shim.killed_by(1))
        self.assertIsNone(ag_shim.killed_by(0))

        acct = str(self.tmp / "acct-home")
        wt = str(self.tmp / "wt")
        dedicated = str(self.tmp / "acct-home" / "ag-home")
        self.assertIn("filesystem root", ag_shim.home_scope_problem("/", acct, wt))
        self.assertIn("account's home", ag_shim.home_scope_problem(acct, acct, wt))
        self.assertIn("worktree", ag_shim.home_scope_problem(wt, acct, wt))
        self.assertEqual(ag_shim.home_scope_problem(dedicated, acct, wt), "")

        self.assertTrue(hasattr(ag_shim.Run, "dog"))
        self.assertTrue(hasattr(cx_shim.Run, "dog"))

    def test_coordinator_env_prefers_signed_in_host_home(self) -> None:
        host_home = self.tmp / "real-host-home"
        (host_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        ag_home = self.tmp / "isolated-ag-home"
        (ag_home / ".gemini").mkdir(parents=True)

        env = coord_antigravity.coordinator_antigravity_env(
            self.desk,
            {"antigravity_home": str(ag_home)},
            base_env={"HOME": str(host_home)},
        )
        self.assertEqual(env["HOME"], str(host_home))

    def test_coordinator_env_pins_project_memory_home_when_ag_home_overrides_home(self) -> None:
        """P1-8: Even when antigravity_home/.gemini overrides HOME, PROJECT_MEMORY_HOME stays pinned to host home."""
        ag_home = self.tmp / "isolated-ag-home"
        (ag_home / ".gemini").mkdir(parents=True)
        host_home = self.tmp / "real-host-home"
        (host_home / ".gemini").mkdir(parents=True)
        env = coord_antigravity.coordinator_antigravity_env(
            self.desk,
            {"antigravity_home": str(ag_home)},
            base_env={"HOME": str(host_home), "PATH": "/usr/bin"},
        )
        self.assertEqual(env["HOME"], str(ag_home))
        self.assertEqual(env["PROJECT_MEMORY_HOME"], str((host_home / ".agent-memory").resolve()))

    def test_coordinator_env_honors_provider_home_policy(self) -> None:
        host_home = self.tmp / "real-host-home"
        (host_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        ag_home = self.tmp / "isolated-ag-home"
        (ag_home / ".gemini").mkdir(parents=True)
        provider = {"antigravity_home": str(ag_home)}
        base_env = {"HOME": str(host_home)}
        self.assertEqual(coord_antigravity.save_policy(self.desk, {"use_provider_home": True}), [])

        env = coord_antigravity.coordinator_antigravity_env(self.desk, provider, base_env=base_env)
        self.assertEqual(env["HOME"], str(ag_home))
        self.assertEqual(env["PROJECT_MEMORY_HOME"], str((host_home / ".agent-memory").resolve()))

        env = coord_antigravity.coordinator_antigravity_env(
            self.desk, provider, base_env=base_env, policy={"use_provider_home": False},
        )
        self.assertEqual(env["HOME"], str(host_home))

    def test_coordinator_env_keeps_host_home_without_provider_gemini(self) -> None:
        host_home = self.tmp / "real-host-home"
        host_home.mkdir()
        ag_home = self.tmp / "isolated-ag-home"
        ag_home.mkdir()

        for provider in ({}, {"antigravity_home": str(ag_home)}):
            with self.subTest(provider=provider):
                env = coord_antigravity.coordinator_antigravity_env(
                    self.desk, provider, base_env={"HOME": str(host_home)}, policy={"use_provider_home": True},
                )
                self.assertEqual(env["HOME"], str(host_home))

    def test_coordinator_env_uses_account_home_when_base_home_is_missing_or_empty(self) -> None:
        host_home = self.tmp / "real-host-home"
        (host_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        ag_home = self.tmp / "isolated-ag-home"
        (ag_home / ".gemini").mkdir(parents=True)

        with mock.patch.dict(os.environ, {"HOME": str(host_home)}):
            for base_env in ({}, {"HOME": ""}):
                with self.subTest(base_env=base_env):
                    env = coord_antigravity.coordinator_antigravity_env(
                        self.desk, {"antigravity_home": str(ag_home)}, base_env=base_env,
                    )
                    self.assertEqual(env["HOME"], str(host_home))
                    self.assertEqual(env["PROJECT_MEMORY_HOME"], str((host_home / ".agent-memory").resolve()))

    # A caller's environment with keys and tokens in it, and the variables of it the agents keep.
    CALLER_KEYS = {
        "GITHUB_TOKEN": "synth-value-github", "OPENAI_API_KEY": "synth-value-openai",
        "AWS_SECRET_ACCESS_KEY": "synth-value-aws", "GEMINI_API_KEY": "synth-value-gemini",
        "ANTHROPIC_API_KEY": "synth-value-anthropic", "NPM_TOKEN": "synth-value-npm",
        "REVIEW_KEY_OF_ITS_OWN": "synth-value-review",
        # what changes a reading command or what a program loads: not kept either
        "RIPGREP_CONFIG_PATH": "/synth/rg-config", "GREP_OPTIONS": "--synth-grep", "PYTHONPATH": "/synth/py",
        "NODE_OPTIONS": "--synth-node",
    }
    CALLER_KEPT = {
        "PATH": "/synth/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "LC_CTYPE": "UTF-8", "USER": "synth-user",
        "LOGNAME": "synth-user", "SHELL": "/bin/sh", "TERM": "xterm-256color", "TZ": "UTC",
        "HTTP_PROXY": "http://proxy.invalid:3128", "HTTPS_PROXY": "http://proxy.invalid:3128",
        "NO_PROXY": "localhost", "ALL_PROXY": "socks5://proxy.invalid:1080",
        "http_proxy": "http://proxy.invalid:3128", "https_proxy": "http://proxy.invalid:3128",
        "no_proxy": "localhost", "all_proxy": "socks5://proxy.invalid:1080",
        "SSL_CERT_FILE": "/synth/cert.pem", "SSL_CERT_DIR": "/synth/certs", "NODE_EXTRA_CA_CERTS": "/synth/ca.pem",
        "REQUESTS_CA_BUNDLE": "/synth/bundle.pem",
    }

    def _env_at_start(self, host) -> dict:
        """The agents' environment host.start() builds, with the start stopped right after it (before the desk is
        prepared or any socket or agy process starts)."""
        import asyncio

        from hansa.acp_host import runtime

        class Stop(Exception):
            pass

        with mock.patch.object(runtime, "prepare_antigravity_desk", side_effect=Stop):
            with self.assertRaises(Stop):
                asyncio.run(host.start())
        return dict(host.env)

    def _start_host(self):
        """A host whose start runs no agy. Its socket paths are only named, never bound (the start is stopped before
        that, _env_at_start), so the short socket folder is a fixed name: the host is built the same way whatever
        the length of the temporary folder the desk and TMPDIR are in."""
        from hansa import notify
        from hansa.acp_host.runtime import AntigravityCoordinatorHost
        with mock.patch.object(notify, "private_socket_dir", lambda max_filename_bytes=20: "/short-socket-dir"):
            return AntigravityCoordinatorHost(self.desk, enable_notify_follower=False, enable_keepalive=False,
                                              write_status_file=False, agy_command_override=["agy-stand-in", "acp"])

    def test_no_key_of_the_callers_reaches_the_coordinator_a_helper_or_the_reviewing_model(self) -> None:
        """The agents' environment is built from names, not from the caller's whole environment: a key or token the
        caller holds reaches neither the coordinator's agy (at the start and after a login), nor a helper's, nor the
        reviewing model's process; PATH, HOME, the locale, the proxy and certificate variables and the names hansa's
        own commands read still do."""
        import asyncio

        from hansa.acp_host.helper_broker import HelperBroker
        from hansa.auto_approve import backends

        home = self.tmp / "caller-home"
        home.mkdir()
        # what hansa's own commands, run from an agent's shell, read: its socket and state folders, its Python, and
        # the paths hansa doctor, ping and cost read (none of them a secret)
        hansas = {name: str(self.tmp / "kept" / name.lower()) for name in (
            "XDG_RUNTIME_DIR", "XDG_STATE_HOME", "HANSA_CLAUDE", "CLAUDE_CONFIG_DIR", "HANSA_ANTIGRAVITY_BIN",
            "TMUX_TMPDIR")}
        hansas["HANSA_PYTHON"] = sys.executable
        kept = {**self.CALLER_KEPT, **hansas, "HOME": str(home), "TMPDIR": str(self.tmp)}
        with mock.patch.dict(os.environ, {**self.CALLER_KEYS, **kept}):
            host = self._start_host()
            at_start = self._env_at_start(host)
            rebuilt = host._refreshed_env()
        broker = HelperBroker(desk=self.desk, command_factory=lambda _r: [], base_env=at_start, hook_rpc_socket="",
                              authorized_repos=[], policy={}, coordinator_model="gemini-4-neon", warm_pool=False)
        started: dict = {}

        class StandInDriver:  # what the reviewing model's agy process would be started with
            def __init__(self, **kw):
                started.update(kw["env"])
                self.is_running = True

            async def start(self):
                return None

        with mock.patch.object(backends, "ACPProcessDriver", StandInDriver):
            reviewer = backends.AgyACPClassifierBackend(agy_bin="agy", cwd=self.desk.root, env=at_start)
            asyncio.run(reviewer._ensure_process("fast"))
        self.assertEqual(started.get("HANSA_ROLE"), "classifier:fast")
        for name, env in (("coordinator at the start", at_start), ("coordinator after a login", rebuilt),
                          ("helper", broker._helper_env("operator", "r1")), ("reviewing model", started)):
            with self.subTest(env=name):
                for key, value in self.CALLER_KEYS.items():
                    self.assertNotIn(key, env)
                    self.assertNotIn(value, "\n".join(env.values()))
                for key, value in kept.items():
                    if key == "PATH":  # hansa's own bin folder first, then the caller's
                        self.assertTrue(env["PATH"].endswith(os.pathsep + value), env["PATH"])
                    else:
                        self.assertEqual(env.get(key), value, key)
                for key in ("XDG_RUNTIME_DIR", "XDG_STATE_HOME", "HANSA_PYTHON", "HANSA_CLAUDE", "CLAUDE_CONFIG_DIR",
                            "HANSA_ANTIGRAVITY_BIN", "TMUX_TMPDIR"):
                    self.assertEqual(env.get(key), hansas[key], key)

    def test_the_http_reviewer_reads_its_key_in_hansas_own_process(self) -> None:
        """The http reviewer finds its key (the provider's default name or the configured one) in hansa's own
        environment, and the key is in no agent's environment."""
        from hansa.auto_approve.backends import HTTPClassifierBackend

        target = coord_antigravity.policy_path(self.desk)
        target.parent.mkdir(parents=True, exist_ok=True)
        for provider, name, configured in (("gemini", "GEMINI_API_KEY", ""), ("anthropic", "ANTHROPIC_API_KEY", ""),
                                           ("openai_compatible", "OPENAI_API_KEY", ""),
                                           ("gemini", "REVIEW_KEY_OF_ITS_OWN", "REVIEW_KEY_OF_ITS_OWN")):
            with self.subTest(provider=provider, name=name):
                target.write_text(json.dumps({"auto_approve": {"backend": "http", "http": {
                    "provider": provider, "api_key_env": configured}}}), encoding="utf-8")
                with mock.patch.dict(os.environ, {name: "synth-review-key-value"}):
                    host = self._start_host()
                    env = self._env_at_start(host)
                    backend = host._build_classifier_backend()
                    self.assertIsInstance(backend, HTTPClassifierBackend)
                    self.assertEqual(backend._api_key(), "synth-review-key-value")
                    rebuilt = host._refreshed_env()
                for built in (env, rebuilt):
                    self.assertNotIn(name, built)
                    self.assertNotIn("synth-review-key-value", "\n".join(built.values()))

    def test_a_key_name_the_agents_keep_is_refused_for_the_http_reviewer(self) -> None:
        for name in ("PATH", "HOME", "HTTPS_PROXY", "LC_ALL", "HANSA_PYTHON"):
            with self.subTest(name=name):
                problems = coord_antigravity.validate_policy(
                    {"auto_approve": {"backend": "http", "http": {"api_key_env": name}}})
                self.assertEqual(len(problems), 1, problems)
                self.assertIn("api_key_env", problems[0])
                self.assertIn(name, problems[0])
        for name in ("", "GEMINI_API_KEY", "REVIEW_KEY_OF_ITS_OWN"):
            with self.subTest(name=name):
                self.assertEqual(coord_antigravity.validate_policy(
                    {"auto_approve": {"backend": "http", "http": {"api_key_env": name}}}), [])

    def _antigravity_coordinator_for_doctor(self) -> None:
        """Give the desk an Antigravity coordinator, so hansa doctor checks its policy file."""
        ag_bin = self.tmp / "fake-agy-p27"
        ag_bin.write_text("#!/bin/sh\necho 1.5.24\n", encoding="utf-8")
        ag_bin.chmod(0o755)
        ag_home = self.tmp / "ag-home-p27"
        ag_home.mkdir()
        s = self.desk.settings()
        s["providers"]["ag"] = {
            "kind": "antigravity",
            "model": "gemini-4-neon",
            "effort": "high",
            "antigravity_path": str(ag_bin),
            "antigravity_home": str(ag_home),
        }
        s["coordinator"] = {"provider": "ag", "model": "gemini-4-neon", "effort": "high"}
        self.assertEqual(self.desk.save_settings(s), [])

    def test_doctor_fails_on_corrupt_policy_json_and_handles_null_thresholds(self) -> None:
        """P2-7: Corrupt policy JSON must fail doctor; null context thresholds must not raise TypeError."""
        from hansa import acp_host, doctor

        self._antigravity_coordinator_for_doctor()

        # Corrupt JSON must fail doctor
        coord_antigravity.policy_path(self.desk).write_text("{bad json", encoding="utf-8")
        with mock.patch.object(acp_host, "acp_available", return_value=True):
            res_bad = doctor.check("en", desk=self.desk)
        by_name = {r["name"]: r for r in res_bad["rows"]}
        self.assertEqual(by_name["Antigravity policy"]["state"], "fails")
        self.assertFalse(res_bad["ok"])

        # Explicit null context thresholds must not crash doctor
        coord_antigravity.policy_path(self.desk).write_text(
            json.dumps({"context": {"idle_compact_tokens": None, "working_compact_tokens": None, "hard_rotate_tokens": None}}),
            encoding="utf-8",
        )
        with mock.patch.object(acp_host, "acp_available", return_value=True):
            res_null = doctor.check("zh", desk=self.desk)
        by_name2 = {r["name"]: r for r in res_null["rows"]}
        self.assertEqual(by_name2["Antigravity policy"]["state"], "ok")
        self.assertIn("上下文阈值=", by_name2["Antigravity policy"]["found"])

    def test_doctor_reads_the_policy_as_the_host_does_and_refuses_infinite_numbers(self) -> None:
        from hansa import acp_host, doctor
        from hansa.acp_host import runtime

        self._antigravity_coordinator_for_doctor()
        target = coord_antigravity.policy_path(self.desk)
        cases = (
            ('{"auto_approve": {"ledger_ttl_sec": 1e400}}', "auto_approve.ledger_ttl_sec must be a finite "),
            # an integer of 400 digits: too large for a float, refused rather than an OverflowError traceback
            ('{"auto_approve": {"ledger_ttl_sec": %s}}' % ("1" + "0" * 399),
             "auto_approve.ledger_ttl_sec must be a finite non-negative number"),
            ('{"auto_approve": {"cache_ttl_sec": %s}}' % ("9" * 400), "auto_approve.cache_ttl_sec must be a finite "),
            ('{"auto_approve": {"max_usd_per_day": Infinity}}', "not valid JSON"),
            ('{"memory": {"min_pre_compact_score": -Infinity}}', "not valid JSON"),
            ('{"auto_approve": {"window_denials_stop": 60, "window_size": 40}}',
             "auto_approve.window_denials_stop must not be larger than auto_approve.window_size"),
        )
        for text, words in cases:
            with self.subTest(text=text):
                target.write_text(text, encoding="utf-8")
                with self.assertRaises(SystemExit) as caught:
                    runtime.checked_coordinator_policy(self.desk)
                host_lines = [ln.strip()[2:] for ln in str(caught.exception.code).splitlines()
                              if ln.strip().startswith("- ")]
                with mock.patch.object(acp_host, "acp_available", return_value=True):
                    res = doctor.check("en", desk=self.desk)
                row = {r["name"]: r for r in res["rows"]}["Antigravity policy"]
                self.assertEqual(row["state"], "fails")
                self.assertFalse(res["ok"])
                self.assertIn(words, row["found"])
                self.assertEqual(row["found"], "; ".join(host_lines))  # the host's own words

    def test_validate_policy_requires_finite_numbers(self) -> None:
        validate = coord_antigravity.validate_policy
        fields = (("auto_approve", "max_usd_per_day"), ("auto_approve", "ledger_ttl_sec"),
                  ("helpers", "max_wall_sec"), ("memory", "min_pre_compact_score"),
                  ("watchdog", "stall_warn_sec"), ("watchdog", "stall_repeat_sec"),
                  ("watchdog", "stall_abort_sec"), ("watchdog", "helper_stall_abort_sec"),
                  ("watchdog", "turn_deadline_sec"),
                  ("keepalive", "max_idle_minutes"), ("keepalive", "interval_sec"),
                  ("auto_approve", "cache_ttl_sec"), ("context", "warn_tokens"))
        for section, field in fields:
            for value in (float("inf"), float("nan"), json.loads("1e400"), 10 ** 400, -(10 ** 400)):
                with self.subTest(field=field, value=str(value)[:8]):
                    problems = validate({section: {field: value}})
                    self.assertTrue(any(p.startswith(f"{section}.{field} must be a finite ") for p in problems),
                                    problems)
        # a finite value out of range keeps the plain wording
        self.assertEqual(validate({"auto_approve": {"ledger_ttl_sec": -1}}),
                         ["auto_approve.ledger_ttl_sec must be a non-negative number"])
        self.assertEqual(validate({"auto_approve": {"ledger_ttl_sec": 10 ** 300}}), [])
        self.assertTrue(any(p.startswith("keepalive.ttl_sec ")
                            for p in validate({"keepalive": {"ttl_sec": float("inf"), "interval_sec": 240}})))

    def test_sandbox_desk_fence_reallows_git_dir_under_tmp_hansa_prefix(self) -> None:
        """P2-9: A desk/repo under /tmp/hansa-* must re-allow its git common dir in allowRead."""
        import subprocess
        from hansa import run_sandbox

        base = Path(tempfile.mkdtemp(prefix="hansa-fence-test-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(base, ignore_errors=True))
        repo = base / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        (repo / "f.txt").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "add", "f.txt"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        wt = base / "wt"
        subprocess.run(["git", "worktree", "add", "-q", "--detach", str(wt), "HEAD"], cwd=repo, check=True)
        deny_r, allow_r = run_sandbox.desk_fence(self.desk, wt, [], [])
        self.assertTrue(any(p.endswith("hansa-*") for p in deny_r))
        common, _ = run_sandbox.git_folders(wt)
        self.assertTrue(any(os.path.realpath(a) == os.path.realpath(str(common)) for a in allow_r))

    def test_cross_account_root_refused(self) -> None:
        with mock.patch.object(coord_antigravity.account, "desk_account", return_value="alice"):
            with self.assertRaises(SystemExit) as ctx:
                coord_antigravity.assert_not_cross_account_root(self.desk)
            self.assertIn("refuses to run as root on alice's desk", str(ctx.exception))

    def test_tier0_desk_file_rules_align_with_claude_code_coordinator_permissions(self) -> None:
        """g7: Claude Code's coordinator may read the desk's settings.json but never edit it, and reads neither
        secrets/ nor .hansa/; the Antigravity Tier-0 floor matches, and always_ask from the principal policy file
        becomes a challengeable (not hard) deny."""
        from hansa.auto_approve import evaluate_tier0
        from hansa.cli import permissions

        root = str(self.desk.root).lstrip("/")
        rules = permissions(self.desk)
        self.assertIn(f"Edit(//{root}/settings.json)", rules["deny"])
        self.assertNotIn(f"Read(//{root}/settings.json)", rules["deny"])
        for folder in ("secrets", ".hansa"):
            self.assertIn(f"Read(//{root}/{folder}/**)", rules["deny"])
        (self.desk.root / "settings.json").write_text("{}", encoding="utf-8")
        errs = coord_antigravity.save_policy(self.desk, {"auto_approve": {"always_ask_patterns": [r"kubectl\s+apply"]}})
        self.assertEqual(errs, [])
        patterns = coord_antigravity.load_policy(self.desk)["auto_approve"]["always_ask_patterns"]

        def tier0(tool, args, origin="principal"):
            return evaluate_tier0(tool, args, role="coordinator", turn_origin=origin, cwd=self.desk.root,
                                  desk_root=self.desk.root, authorized_repos=[], always_ask_patterns=patterns)

        self.assertEqual(tier0("read_file", {"Path": str(self.desk.root / "settings.json")}).decision, "auto_approve")
        for tool, args in (("write_file", {"TargetFile": str(self.desk.root / "settings.json"), "CodeContent": "{}"}),
                           ("read_file", {"Path": str(self.desk.root / "secrets" / "k")}),
                           ("read_file", {"Path": str(self.desk.root / ".hansa" / "antigravity-coordinator.json")})):
            v = tier0(tool, args)
            self.assertEqual((v.decision, v.challengeable), ("deny", False), (tool, args))
        ask = tier0("run_command", {"CommandLine": "kubectl apply -f prod.yaml"})
        self.assertEqual((ask.decision, ask.challengeable), ("deny", True))
        self.assertEqual(tier0("edit_file", {"Path": str(self.desk.root / "CLAUDE.md")}).decision, "review")
        self.assertEqual(tier0("edit_file", {"Path": str(self.desk.root / "CLAUDE.md")}, "hansa_untrusted").decision,
                         "deny")

    def test_policy_defaults_save_and_validation(self) -> None:
        pol = coord_antigravity.load_policy(self.desk)
        self.assertIs(pol["use_provider_home"], False)
        self.assertEqual(pol["auto_approve"]["backend"], "agy_acp")
        self.assertTrue(pol["auto_approve"]["two_stage"])
        self.assertIs(pol["auto_approve"]["warm_up"], True)
        for value in (False, True):
            self.assertEqual(coord_antigravity.validate_policy({"auto_approve": {"warm_up": value}}), [])
        for value in (0, 1, None, "false"):
            self.assertIn("warm_up", coord_antigravity.validate_policy({"auto_approve": {"warm_up": value}})[0])
        self.assertEqual(coord_antigravity.validate_policy(pol), [])
        pol["auto_approve"]["backend"] = "invalid"
        self.assertTrue(coord_antigravity.validate_policy(pol))
        errs = coord_antigravity.save_policy(self.desk, {"auto_approve": {"backend": "agy_acp", "max_usd_per_day": 1.0}})
        self.assertEqual(errs, [])
        reloaded = coord_antigravity.load_policy(self.desk)
        self.assertEqual(reloaded["auto_approve"]["max_usd_per_day"], 1.0)
        self.assertEqual(reloaded["context"]["idle_compact_tokens"], 320_000)
        self.assertEqual(reloaded["context"]["working_compact_tokens"], 380_000)
        self.assertEqual(reloaded["context"]["hard_rotate_tokens"], 440_000)
        self.assertEqual(reloaded["context"]["warn_tokens"], 340_000)
        self.assertEqual(reloaded["keepalive"]["max_idle_minutes"], 50)
        self.assertEqual(reloaded["keepalive"]["pre_sleep_compact_tokens"], 200_000)
        self.assertEqual(reloaded["keepalive"]["max_pings_per_hour"], 15)
        self.assertEqual(reloaded["watchdog"]["stall_warn_sec"], 90)
        self.assertEqual(reloaded["watchdog"]["stall_abort_sec"], 210)
        self.assertEqual(reloaded["watchdog"]["helper_stall_abort_sec"], 150)
        self.assertEqual(reloaded["watchdog"]["turn_deadline_sec"], 3600)
        self.assertEqual(reloaded["ui"]["busy_submit_mode"], "steer")

        # Validation rejects inverted context thresholds and invalid watchdog settings
        bad_ctx = coord_antigravity.load_policy(self.desk)
        bad_ctx["context"]["idle_compact_tokens"] = 400_000
        bad_ctx["context"]["working_compact_tokens"] = 380_000
        self.assertTrue(coord_antigravity.validate_policy(bad_ctx))
        bad_rot = coord_antigravity.load_policy(self.desk)
        bad_rot["context"]["hard_rotate_tokens"] = 300_000
        self.assertTrue(coord_antigravity.validate_policy(bad_rot))
        # 0 disables hard_rotate_tokens and stall_abort_sec cleanly
        ok_disabled = coord_antigravity.load_policy(self.desk)
        ok_disabled["context"]["hard_rotate_tokens"] = 0
        ok_disabled["watchdog"]["stall_abort_sec"] = 0
        ok_disabled["watchdog"]["turn_deadline_sec"] = 0  # no turn deadline
        self.assertEqual(coord_antigravity.validate_policy(ok_disabled), [])

    def test_validate_policy_checks_every_field_the_host_and_the_reviewer_read(self) -> None:
        validate = coord_antigravity.validate_policy
        self.assertEqual(validate(coord_antigravity.DEFAULT_POLICY), [])
        good = {"auto_approve": {"enabled": False, "two_stage": False, "extra_policy": "Be strict.",
                                 "always_ask_patterns": ["git push"], "allow_command_prefixes": ["ls"],
                                 "ledger_ttl_sec": 0, "http": {"base_url": "", "api_key_env": "KEY_ENV"}},
                "helpers": {"warm_pool": False, "default_max_turns": 30, "max_wall_sec": 600},
                "memory": {"enabled": False, "pre_compact_flush": False, "min_pre_compact_score": 0.5}}
        self.assertEqual(validate(good), [])
        bad = (
            ({"auto_approve": {"enabled": "false"}}, "auto_approve.enabled"),
            ({"auto_approve": {"enabled": None}}, "auto_approve.enabled"),
            ({"auto_approve": {"two_stage": 1}}, "auto_approve.two_stage"),
            ({"auto_approve": {"cache_ttl_sec": "15m"}}, "auto_approve.cache_ttl_sec"),
            ({"auto_approve": {"cache_ttl_sec": None}}, "auto_approve.cache_ttl_sec"),
            ({"auto_approve": {"consecutive_denials_stop": "three"}}, "auto_approve.consecutive_denials_stop"),
            ({"auto_approve": {"window_size": 0}}, "auto_approve.window_size"),
            ({"auto_approve": {"ledger_ttl_sec": -1}}, "auto_approve.ledger_ttl_sec"),
            ({"auto_approve": {"ledger_ttl_sec": "60"}}, "auto_approve.ledger_ttl_sec"),
            ({"auto_approve": {"max_usd_per_day": None}}, "auto_approve.max_usd_per_day"),
            ({"auto_approve": {"extra_policy": ["x"]}}, "auto_approve.extra_policy"),
            ({"auto_approve": {"always_ask_patterns": "git push"}}, "auto_approve.always_ask_patterns"),
            ({"auto_approve": {"always_ask_patterns": [1]}}, "auto_approve.always_ask_patterns"),
            ({"auto_approve": {"allow_command_prefixes": None}}, "auto_approve.allow_command_prefixes"),
            ({"auto_approve": {"fast_model": 5}}, "auto_approve.fast_model"),
            ({"auto_approve": {"http": {"base_url": 1}}}, "auto_approve.http.base_url"),
            ({"auto_approve": {"http": {"api_key_env": []}}}, "auto_approve.http.api_key_env"),
            ({"auto_approve": {"http": {"full_model": {}}}}, "auto_approve.http.full_model"),
            ({"helpers": {"warm_pool": "yes"}}, "helpers.warm_pool"),
            ({"helpers": {"default_max_turns": "24"}}, "helpers.default_max_turns"),
            ({"helpers": {"max_wall_sec": -5}}, "helpers.max_wall_sec"),
            ({"helpers": {"scout": {"model": 3}}}, "helpers.scout.model"),
            ({"memory": []}, "memory"),
            ({"memory": {"enabled": "no"}}, "memory.enabled"),
            ({"memory": {"pre_compact_flush": 0}}, "memory.pre_compact_flush"),
            ({"memory": {"min_pre_compact_score": "1"}}, "memory.min_pre_compact_score"),
            ({"watchdog": {"inspect_transcript_errors": None}}, "watchdog.inspect_transcript_errors"),
            ({"watchdog": {"turn_deadline_sec": -1}}, "watchdog.turn_deadline_sec"),
            ({"watchdog": {"turn_deadline_sec": "3600"}}, "watchdog.turn_deadline_sec"),
            ({"watchdog": {"turn_deadline_sec": True}}, "watchdog.turn_deadline_sec"),
            ({"watchdog": {"turn_deadline_sec": float("inf")}}, "watchdog.turn_deadline_sec"),
            ({"keepalive": {"enabled": None}}, "keepalive.enabled"),
            ({"auto_approve": {"window_denials_stop": 51}}, "auto_approve.window_denials_stop"),
            ({"auto_approve": {"window_denials_stop": 30, "window_size": 20}}, "auto_approve.window_denials_stop"),
            ({"auto_approve": {"window_denials_stop": 11, "window_size": 1}}, "auto_approve.window_denials_stop"),
        )
        for policy, field in bad:
            with self.subTest(policy=policy):
                problems = validate(policy)
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith(field + " "), problems)
                self.assertIn("must", problems[0])
                if "window_denials_stop" in field:
                    self.assertIn("auto_approve.window_size", problems[0])  # names both fields
        # the service counts over the last max(10, window_size) reviews: up to that many can trip it
        for aa in ({"window_denials_stop": 50}, {"window_denials_stop": 20, "window_size": 20},
                   {"window_denials_stop": 10, "window_size": 1}):
            with self.subTest(aa=aa):
                self.assertEqual(validate({"auto_approve": aa}), [])

    def test_host_refuses_to_start_on_a_policy_file_it_would_misread(self) -> None:
        import asyncio

        from hansa.acp_host import runtime, tui

        target = coord_antigravity.policy_path(self.desk)
        cases = (
            ('{"auto_approve": {"cache_ttl_sec": "15m"}}', "auto_approve.cache_ttl_sec"),
            ('{"auto_approve": {"consecutive_denials_stop": "three"}}', "auto_approve.consecutive_denials_stop"),
            ('{"auto_approve": {"enabled": "false"}}', "auto_approve.enabled"),
            ('{"auto_approve": {"cache_ttl_sec": 900', "not valid JSON"),
            ('{"auto_approve": {"max_usd_per_day": NaN}}', "not valid JSON"),
            ('{"auto_approve": {"ledger_ttl_sec": 1e400}}', "auto_approve.ledger_ttl_sec"),  # read as infinity
            ('{"auto_approve": {"ledger_ttl_sec": %s}}' % ("1" + "0" * 399), "auto_approve.ledger_ttl_sec"),
            ('["auto_approve"]', "JSON object"),
            ('{"watchdog": {"turn_deadline_sec": -5}}', "watchdog.turn_deadline_sec"),
            ('{"watchdog": {"turn_deadline_sec": "1h"}}', "watchdog.turn_deadline_sec"),
            ('{"watchdog": {"turn_deadline_sec": 1e400}}', "watchdog.turn_deadline_sec"),  # read as infinity
            # more denials than the review service's window holds: the breaker could never trip
            ('{"auto_approve": {"window_denials_stop": 51}}', "auto_approve.window_denials_stop"),
            ('{"auto_approve": {"window_denials_stop": 11, "window_size": 5}}', "auto_approve.window_size"),
        )
        for text, words in cases:
            with self.subTest(text=text):
                target.write_text(text, encoding="utf-8")
                with self.assertRaises(SystemExit) as caught:
                    self._follower_off_host()
                message = str(caught.exception.code)
                self.assertIn(words, message)
                self.assertIn(str(target), message)
                self.assertIn("remove the file", message)
                # each problem on its own line, after the file's
                lines = message.splitlines()
                self.assertTrue(any(line.lstrip().startswith("- ") and words in line for line in lines), lines)

                # the one-off prompt never reaches the host's start; no frontend opens
                started = mock.AsyncMock()
                with mock.patch.object(runtime.AntigravityCoordinatorHost, "start", started), \
                        self.assertRaises(SystemExit) as one_off:
                    asyncio.run(runtime.run_one_off(self.desk, "hello"))
                self.assertIn(words, str(one_off.exception.code))
                started.assert_not_awaited()
                with mock.patch.object(tui, "run_plain_cli") as plain, \
                        mock.patch.object(tui, "pi_tui_available") as pi_probe, \
                        self.assertRaises(SystemExit) as launched:
                    tui.launch_tui(self.desk, plain=True)
                self.assertIn(words, str(launched.exception.code))
                plain.assert_not_called()
                pi_probe.assert_not_called()

        two = '{"auto_approve": {"cache_ttl_sec": "15m", "consecutive_denials_stop": "three"}}'
        target.write_text(two, encoding="utf-8")
        with self.assertRaises(SystemExit) as caught:
            self._follower_off_host()
        problem_lines = [ln for ln in str(caught.exception.code).splitlines() if ln.lstrip().startswith("- ")]
        self.assertEqual(len(problem_lines), 2, problem_lines)

    def test_host_starts_with_no_policy_file_or_a_valid_one(self) -> None:
        target = coord_antigravity.policy_path(self.desk)
        self.assertFalse(target.exists())
        host = self._follower_off_host()
        self.assertEqual(host.policy["auto_approve"], coord_antigravity.DEFAULT_POLICY["auto_approve"])
        target.write_text(json.dumps({"auto_approve": {"cache_ttl_sec": 600, "consecutive_denials_stop": 2,
                                                       "always_ask_patterns": ["git push"]},
                                      "ui": {"busy_submit_mode": "queue"}}), encoding="utf-8")
        host = self._follower_off_host()
        self.assertEqual(host.policy["auto_approve"]["cache_ttl_sec"], 600)
        self.assertEqual(host.policy["auto_approve"]["consecutive_denials_stop"], 2)
        self.assertEqual(host.policy["auto_approve"]["always_ask_patterns"], ["git push"])
        self.assertEqual(host.policy["auto_approve"]["window_size"], 50)  # the defaults fill what the file leaves out
        self.assertEqual(host.busy_submit_mode, "queue")

    def test_the_environment_rebuilt_after_a_login_uses_the_policy_checked_at_the_start(self) -> None:
        """The agents' environment comes from the host's checked policy: a file edited after the start (here to a
        value the start would refuse) does not change the HOME rebuilt when the account is refreshed."""
        self._antigravity_coordinator_for_doctor()
        ag_home = Path(self.desk.settings()["providers"]["ag"]["antigravity_home"])
        (ag_home / ".gemini").mkdir()
        host_home = self.tmp / "real-host-home"
        (host_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        target = coord_antigravity.policy_path(self.desk)
        target.write_text(json.dumps({"use_provider_home": False}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": str(host_home)}):
            host = self._follower_off_host()
            host.env = {"HANSA_HOOK_RPC_SOCKET": "/run/h.sock"}
            self.assertEqual(host._refreshed_env()["HOME"], str(host_home))
            target.write_text('{"use_provider_home": "false"}', encoding="utf-8")
            self.assertIs(host.policy["use_provider_home"], False)
            self.assertEqual(host._refreshed_env()["HOME"], str(host_home))

    def test_the_environment_built_at_the_start_uses_the_policy_checked_at_construction(self) -> None:
        """The host checks the policy as it is constructed; its start builds the agents' environment from that
        policy, so a file edited between the two (here to a valid value that would move HOME) does not change it."""
        self._antigravity_coordinator_for_doctor()
        ag_home = Path(self.desk.settings()["providers"]["ag"]["antigravity_home"])
        (ag_home / ".gemini").mkdir()
        host_home = self.tmp / "real-host-home"
        (host_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        target = coord_antigravity.policy_path(self.desk)
        target.write_text(json.dumps({"use_provider_home": False}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": str(host_home)}):
            host = self._start_host()
            target.write_text(json.dumps({"use_provider_home": True}), encoding="utf-8")
            self.assertEqual(coord_antigravity.load_policy(self.desk)["use_provider_home"], True)
            self.assertEqual(self._env_at_start(host)["HOME"], str(host_home))

    def test_busy_submit_mode_saves_only_the_raw_ui_override(self) -> None:
        from stat import S_IMODE

        target = coord_antigravity.policy_path(self.desk)
        save = coord_antigravity.save_ui_busy_submit_mode
        self.assertEqual(coord_antigravity.load_policy(self.desk)["ui"]["busy_submit_mode"], "steer")
        self.assertEqual(save(self.desk, "queue"), [])
        self.assertEqual(json.loads(target.read_text()), {"ui": {"busy_submit_mode": "queue"}})
        self.assertEqual(S_IMODE(target.stat().st_mode), 0o600)

        raw = {"keepalive": {"enabled": False}, "ui": {"busy_submit_mode": "queue", "extra": "retain"}}
        target.write_text(json.dumps(raw))
        target.chmod(0o644)
        self.assertEqual(save(self.desk, "steer"), [])
        raw["ui"]["busy_submit_mode"] = "steer"
        self.assertEqual(json.loads(target.read_text()), raw)
        self.assertEqual(S_IMODE(target.stat().st_mode), 0o600)
        before = target.read_bytes()
        self.assertIn("busy_submit_mode", save(self.desk, "inject")[0])
        self.assertEqual(target.read_bytes(), before)

        for malformed in ('{"ui":', '[]', '{"ui":null}', '{"keepalive":{"enabled":"yes"}}'):
            with self.subTest(malformed=malformed):
                target.write_text(malformed)
                self.assertTrue(save(self.desk, "queue"))
                self.assertEqual(target.read_text(), malformed)

    def test_busy_submit_mode_save_refuses_a_file_the_host_would_refuse(self) -> None:
        from hansa.acp_host import runtime

        target = coord_antigravity.policy_path(self.desk)
        save = coord_antigravity.save_ui_busy_submit_mode
        cases = (
            ('{"x_unknown": NaN}', "not valid JSON"),
            ('{"auto_approve": {"max_usd_per_day": Infinity}}', "not valid JSON"),
            ('{"auto_approve": {"ledger_ttl_sec": 1e400}}', "auto_approve.ledger_ttl_sec must be a finite "),
            ('{"auto_approve": {"ledger_ttl_sec": %s}}' % ("1" + "0" * 399), "must be a finite "),
        )
        for text, words in cases:
            with self.subTest(text=text[:50]):
                target.write_text(text, encoding="utf-8")
                problems = save(self.desk, "queue")
                self.assertEqual(target.read_text(encoding="utf-8"), text)  # not saved over
                self.assertTrue(problems and all(p.startswith(target.name + ": ") for p in problems), problems)
                self.assertIn(words, problems[0])
                with self.assertRaises(SystemExit) as caught:
                    runtime.checked_coordinator_policy(self.desk)
                host_lines = [ln.strip()[2:] for ln in str(caught.exception.code).splitlines()
                              if ln.strip().startswith("- ")]
                self.assertEqual([p[len(target.name) + 2:] for p in problems], host_lines)  # the host's words

    def test_validate_policy_busy_submit_mode(self) -> None:
        validate = coord_antigravity.validate_policy
        for ui in ({}, {"busy_submit_mode": "steer"}, {"busy_submit_mode": "queue"}):
            self.assertEqual(validate({"ui": ui}), [])
        for ui in (None, [], False):
            self.assertRegex(validate({"ui": ui})[0], r"ui.*object")
        for mode in (None, "inject", "QUEUE", []):
            self.assertIn("ui.busy_submit_mode", validate({"ui": {"busy_submit_mode": mode}})[0])

    def test_validate_policy_provider_home(self) -> None:
        for value in (True, False, None):
            with self.subTest(value=value):
                self.assertEqual(coord_antigravity.validate_policy({"use_provider_home": value}), [])
        for value in ("yes", 1):
            with self.subTest(value=value):
                problems = coord_antigravity.validate_policy({"use_provider_home": value})
                self.assertEqual(len(problems), 1)
                self.assertRegex(problems[0], r"use_provider_home.*boolean")

    def test_split_antigravity_model_spec(self) -> None:
        self.assertEqual(coord_antigravity.split_antigravity_model_spec("gemini-4-neon-high"), ("gemini-4-neon", "high"))
        self.assertEqual(
            coord_antigravity.split_antigravity_model_spec("gemini-4-neon-high", "low"),
            ("gemini-4-neon", "low"),
        )
        self.assertEqual(coord_antigravity.split_antigravity_model_spec("gemini-4-hydrogen", "max"), ("gemini-4-hydrogen", "xhigh"))

    def test_doctor_antigravity_mode_checks_sdk_policy_and_optional_claude(self) -> None:
        from hansa import acp_host, doctor

        # Configure an Antigravity-only desk (coordinator + lane both use antigravity)
        ag_bin = self.tmp / "fake-agy"
        ag_bin.write_text('#!/bin/sh\nif [ "$1" = "acp" ]; then echo "Usage: agy acp [flags]"; else echo 1.5.22; fi\n',
                          encoding="utf-8")
        ag_bin.chmod(0o755)
        ag_home = self.tmp / "ag-home"
        ag_home.mkdir()
        s = self.desk.settings()
        s["providers"]["ag"] = {
            "kind": "antigravity",
            "model": "gemini-4-neon",
            "effort": "high",
            "antigravity_path": str(ag_bin),
            "antigravity_home": str(ag_home),
        }
        s["coordinator"] = {"provider": "ag", "model": "gemini-4-neon", "effort": "high"}
        s["lanes"]["a"]["providers"] = ["ag"]
        self.assertEqual(self.desk.save_settings(s), [])

        # doctor asks its own interpreter, isolated from PYTHON* variables: give it one whose packages are known.
        sdk_env = self.tmp / "sdk-env"
        venv.EnvBuilder(symlinks=True, with_pip=False).create(sdk_env)
        sdk = next(sdk_env.glob("lib/python*/site-packages")) / "acp.py"
        sdk.write_text("# working ACP SDK fixture\n", encoding="utf-8")
        python = mock.patch.object(doctor.sys, "executable", str(sdk_env / "bin" / "python3"))
        with python, \
                mock.patch.object(acp_host, "pi_tui_available", return_value=False), \
                mock.patch.object(acp_host, "textual_available", return_value=False):
            res = doctor.check("en", desk=self.desk)
        by_name = {r["name"]: r for r in res["rows"]}
        self.assertEqual(by_name["Antigravity (agy)"]["state"], "ok")
        self.assertIn("1.5.22", by_name["Antigravity (agy)"]["found"])
        self.assertEqual(by_name["Antigravity ACP SDK"]["state"], "ok")
        self.assertEqual(by_name["Antigravity TUI"]["state"], "note")
        self.assertEqual(by_name["Antigravity policy"]["state"], "ok")
        self.assertIn("320k/380k/440k", by_name["Antigravity policy"]["found"])

        with python, \
                mock.patch.object(acp_host, "pi_tui_available", return_value=True), \
                mock.patch.object(acp_host, "textual_available", return_value=False):
            res_pi = doctor.check("en", desk=self.desk)
        by_name_pi = {r["name"]: r for r in res_pi["rows"]}
        self.assertEqual(by_name_pi["Antigravity TUI"]["state"], "ok")
        self.assertIn("pi-tui", by_name_pi["Antigravity TUI"]["found"])

        # An installed package can still fail during import.
        sdk.write_text("raise ImportError('broken ACP SDK fixture')\n", encoding="utf-8")
        with python:
            res_no_acp = doctor.check("zh", antigravity=True)
        by_name2 = {r["name"]: r for r in res_no_acp["rows"]}
        self.assertEqual(by_name2["Antigravity ACP SDK"]["state"], "fails")
        self.assertFalse(res_no_acp["ok"])

    def test_validate_policy_keepalive_bounds(self):
        """Policy validator enforces keepalive TTL/interval ordering, rate limits, and types."""
        bad = coord_antigravity._deep_merge(
            coord_antigravity.DEFAULT_POLICY,
            {
                "keepalive": {
                    "enabled": "yes",
                    "ttl_sec": 300,
                    "interval_sec": 300,
                    "max_pings_per_hour": 100,
                    "min_context_tokens": -5,
                }
            },
        )
        probs = coord_antigravity.validate_policy(bad)
        self.assertTrue(any("keepalive.enabled" in p for p in probs), probs)
        self.assertTrue(any("keepalive.interval_sec" in p for p in probs), probs)
        self.assertTrue(any("keepalive.max_pings_per_hour" in p for p in probs), probs)
        self.assertTrue(any("keepalive.min_context_tokens" in p for p in probs), probs)

    def test_pre_sleep_compact_tokens_requires_a_nonnegative_integer(self) -> None:
        for value in (True, False, -1, 0.0, "200000", None):
            with self.subTest(value=value):
                problems = coord_antigravity.validate_policy({"keepalive": {"pre_sleep_compact_tokens": value}})
                self.assertEqual(len(problems), 1)
                self.assertIn("keepalive.pre_sleep_compact_tokens", problems[0])
        for value in (0, 1, 200_000):
            with self.subTest(value=value):
                errors = coord_antigravity.save_policy(self.desk, {"keepalive": {"pre_sleep_compact_tokens": value}})
                self.assertEqual(errors, [])
                self.assertEqual(coord_antigravity.load_policy(self.desk)["keepalive"]["pre_sleep_compact_tokens"], value)

    def test_host_gives_the_active_conversation_only_to_its_own_calls(self):
        """Decision #6 through the host: the read carve-out for the active conversation's truncated tool output
        opens only for a call whose conversationId is the coordinator driver's own session, never from a
        helper's or an unknown session, and never for another conversation's output."""
        import asyncio
        from types import SimpleNamespace

        from hansa.acp_host.runtime import AntigravityCoordinatorHost
        from hansa.acp_host.session_driver import TranscriptBuffer
        from hansa.auto_approve import AutoApprovalService

        agy_home = self.tmp / "agy-home"
        brain = agy_home / ".gemini" / "antigravity-cli" / "brain"
        outs = {}
        for cid in ("conv-1", "conv-2"):
            out = brain / cid / ".system_generated" / "steps" / "120" / "output.txt"
            out.parent.mkdir(parents=True)
            out.write_text("truncated", encoding="utf-8")
            outs[cid] = out

        host = AntigravityCoordinatorHost(self.desk, write_status_file=False)
        host.auto_approve = AutoApprovalService(
            desk_root=self.desk.root, authorized_repos=[], policy_config={"enabled": False}, agy_home=agy_home,
        )
        host.driver = SimpleNamespace(session_id="conv-1", transcript=TranscriptBuffer(), turn_origin="principal")
        host.helper_broker = None

        def call(conversation_id: str, path: Path, tool: str = "read_file") -> str:
            req = {"payload": {"conversationId": conversation_id, "cwd": str(self.desk.root),
                               "toolCall": {"name": tool, "id": "c", "args": {"AbsolutePath": str(path)}}},
                   "meta": {"role": "coordinator"}}
            return asyncio.run(host._handle_pre_tool_use_rpc(req))["decision"]

        self.assertEqual(host._active_conversation_id("conv-1", "coordinator"), "conv-1")
        self.assertEqual(host._active_conversation_id("conv-1", "operator"), "")
        self.assertEqual(host._active_conversation_id("conv-2", "coordinator"), "")
        self.assertEqual(host._active_conversation_id("", "coordinator"), "")
        self.assertEqual(call("conv-1", outs["conv-1"]), "auto_approve")
        self.assertEqual(call("conv-1", outs["conv-2"]), "deny")
        self.assertEqual(call("conv-2", outs["conv-2"]), "deny")  # unknown session claiming its own id
        self.assertEqual(call("", outs["conv-1"]), "deny")
        self.assertEqual(call("conv-1", outs["conv-1"], tool="write_file"), "deny")


if __name__ == "__main__":
    unittest.main()
