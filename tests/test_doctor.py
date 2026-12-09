"""Installation diagnostics with executable fakes, no real login or sandbox."""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch
import venv

from hansa import cli, doctor
from hansa.desk import Desk, desks_file, program


class DoctorTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name).resolve()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.calls = self.tmp / "calls.jsonl"
        env = patch.dict(os.environ, {"HOME": str(self.tmp), "PATH": str(self.bin), "LANG": "C",
                                     "TMPDIR": str(self.tmp), "PYTHONDONTWRITEBYTECODE": "1"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        platform = patch.object(doctor.sys, "platform", "darwin")
        platform.start()
        self.addCleanup(platform.stop)
        # Exercise desk.program's real fallback search, excluding tools on the host.
        fallback = patch.object(doctor, "program", side_effect=lambda name, env:
                                self.local_program(name, env))
        fallback.start()
        self.addCleanup(fallback.stop)
        for name, body in {"git": "print('git version 2.43.0')",
                           "node": "print('v22.12.0')", "tmux": "print('tmux 3.5')",
                           "bwrap": "", "socat": "", "rg": "", "apt-get": "", "brew": ""}.items():
            self.tool(name, body)
        self.claude()
        self.package = self.tmp / "lib/node_modules/@anthropic-ai/sandbox-runtime"
        (self.package / "dist").mkdir(parents=True)
        self.metadata(doctor.SRT_VERSION)
        target = self.tool("srt", "", self.package / "dist/cli.js")
        (self.bin / "srt").symlink_to(target)

    def local_program(self, name, env):
        path = program(name, env)
        return path if path and str(self.tmp) in path else ""

    def tool(self, name, body, path=None):
        path = path or self.bin / name
        path.parent.mkdir(parents=True, exist_ok=True)
        source = f"""
import json, os, sys
from pathlib import Path
record = dict(name={name!r}, args=sys.argv[1:], cwd=os.getcwd(),
              env={{k: v for k, v in os.environ.items() if k.startswith(('CLAUDE', 'AI_AGENT')) or k == 'TMPDIR'}})
if '--settings' in sys.argv:
    record['settings'] = json.loads(Path(sys.argv[sys.argv.index('--settings') + 1]).read_text())
with open({str(self.calls)!r}, 'a') as out:
    out.write(json.dumps(record) + '\\n')
"""
        path.write_text("#!" + sys.executable + "\n" + source + textwrap.dedent(body), encoding="utf-8")
        path.chmod(0o755)
        return path

    def claude(self, version="2.1.306", login=0, path=None):
        return self.tool("claude", f"""
            if sys.argv[1:] == ['auth', 'status']:
                print('private auth stdout')
                print('private auth stderr', file=sys.stderr)
                sys.exit({login})
            print({version!r} + ' (Claude Code)')
        """, path)

    def interpreter(self, name):
        """A new virtual environment's Python and its site-packages: no ACP package until one is put there."""
        root = self.tmp / name
        venv.EnvBuilder(symlinks=True, with_pip=False).create(root)
        return str(root / "bin" / "python3"), next(root.glob("lib/python*/site-packages"))

    def metadata(self, version):
        (self.package / "package.json").write_text(json.dumps(
            {"name": "@anthropic-ai/sandbox-runtime", "version": version}), encoding="utf-8")

    def check(self, platform="darwin", **kwargs):
        with patch.object(doctor.sys, "platform", platform):
            return doctor.check(**kwargs)

    def rows(self, **kwargs):
        return {r["name"]: r for r in self.check(**kwargs)["rows"]}

    def recorded(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def command(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            try:
                code = cli.main(["doctor", *args])
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def test_antigravity_probes_acp_and_worker_tools_follow_the_desks_lanes(self):
        agy = self.tool("agy", """
            if sys.argv[1:] == ['--version']:
                print('1.5.22')
            elif sys.argv[1:] == ['acp', '--help']:
                print('Usage: agy acp [flags]')
            else:
                sys.exit(2)
        """)
        python, site = self.interpreter("sdk-env")
        sdk = site / "acp.py"
        sdk.write_text("# importable SDK fixture\n", encoding="utf-8")
        for tool in ("node", "srt", "claude"):
            (self.bin / tool).unlink()
        desk = Desk(self.tmp / "desk")
        settings = {"coordinator": {"provider": "ag"}, "lanes": {}, "providers": {
            "ag": {"kind": "antigravity", "antigravity_path": str(agy)},
            "claude": {"kind": "subscription"}, "codex": {"kind": "codex"}}}
        with patch.object(desk, "settings", return_value=settings), patch.object(doctor.sys, "executable", python):
            rows = self.rows(desk=desk)
            self.assertEqual(rows["Antigravity (agy)"]["state"], "ok")
            self.assertIn("ACP", rows["Antigravity (agy)"]["found"])
            self.assertEqual(rows["Antigravity ACP SDK"]["state"], "ok")
            self.assertTrue(any(c["name"] == "agy" and c["args"] == ["acp", "--help"] for c in self.recorded()))
            agy_folders = {c["cwd"] for c in self.recorded() if c["name"] == "agy"}
            self.assertNotIn(os.path.realpath(os.getcwd()), {os.path.realpath(f) for f in agy_folders})
            self.assertTrue(all("hansa-doctor-agy-" in f and not os.path.exists(f) for f in agy_folders), agy_folders)
            self.assertEqual([rows[name]["state"] for name in ("Node", "srt", "Claude Code")], ["note"] * 3)

            for provider, claude_state in (("claude", "fails"), ("codex", "note")):
                with self.subTest(provider=provider):
                    settings["lanes"] = {"worker": {"providers": [provider]}}
                    rows = self.rows(desk=desk)
                    self.assertEqual([rows[name]["state"] for name in ("Node", "srt")], ["fails", "fails"])
                    self.assertEqual(rows["Claude Code"]["state"], claude_state)

            sdk.write_text("raise ImportError('broken dependency fixture')\n", encoding="utf-8")
            self.tool("agy", "print('Usage: agy [flags]')", path=agy)
            rows = self.rows(desk=desk)
            self.assertEqual(rows["Antigravity (agy)"]["state"], "fails")
            self.assertIn("agy acp --help", rows["Antigravity (agy)"]["found"])
            self.assertEqual(rows["Antigravity ACP SDK"]["state"], "fails")
            self.assertIn("--seed", rows["Antigravity ACP SDK"]["fix"])

    def test_antigravity_checks_run_nothing_from_the_folder_doctor_runs_in(self):
        marker = self.tmp / "planted-ran"
        planted = f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n"
        empty, _ = self.interpreter("empty-env")
        installed, site = self.interpreter("sdk-env")
        (site / "acp.py").write_text("# installed SDK fixture\n", encoding="utf-8")
        neutral = self.tmp / "neutral"
        neutral.mkdir()
        # The machine running this test may or may not have the package: ask from a folder without one.
        host_has_acp = subprocess.run([sys.executable, "-E", "-c", "import acp"], cwd=neutral, env=os.environ,
                                      capture_output=True, timeout=60).returncode == 0
        desk = Desk(self.tmp / "desk")
        settings = {"coordinator": {"provider": "ag"}, "lanes": {},
                    "providers": {"ag": {"kind": "antigravity", "antigravity_path": ""}}}
        self.addCleanup(os.chdir, os.getcwd())
        for layout in ("acp.py", "acp/__init__.py"):
            folder = self.tmp / ("work-" + layout.replace("/", "-"))
            (folder / layout).parent.mkdir(parents=True)
            (folder / layout).write_text(planted, encoding="utf-8")
            # A relative agy path names a program in this folder: it must not run either. It climbs to / first,
            # so it names that program from any folder agy might be started in.
            (folder / "agy-here").write_text(f"#!/bin/sh\necho ran > {shlex.quote(str(marker))}\n", encoding="utf-8")
            (folder / "agy-here").chmod(0o755)
            relative = "../" * 64 + str(folder / "agy-here").lstrip("/")
            self.assertFalse(os.path.isabs(relative))
            settings["providers"]["ag"]["antigravity_path"] = relative
            os.chdir(folder)
            for python, expected in ((empty, "fails"), (installed, "ok"),
                                     (sys.executable, "ok" if host_has_acp else "fails")):
                for args in ((), ("--json",), ("--desk", str(desk.root), "--json")):
                    with self.subTest(layout=layout, python=python, args=args), \
                            patch.object(doctor.sys, "executable", python), \
                            patch.object(Desk, "find", return_value=desk), \
                            patch.object(desk, "settings", return_value=settings), \
                            contextlib.redirect_stdout(io.StringIO()) as out, \
                            self.assertRaises(SystemExit) as stop:
                        # --desk is hansa's own option, before the command.
                        cli.main([*args[:2], "doctor", "--antigravity", *args[2:]] if "--desk" in args
                                 else ["doctor", "--antigravity", *args])
                    code, output = stop.exception.code, out.getvalue()
                    with self.subTest(layout=layout, python=python, args=args):
                        self.assertFalse(marker.exists(), output)
                        if "--json" in args:
                            rows = {r["name"]: r for r in json.loads(output)["rows"]}
                            self.assertEqual(rows["Antigravity ACP SDK"]["state"], expected)
                            self.assertEqual(rows["Antigravity (agy)"]["state"], "fails")
                            self.assertIn("not a full path", rows["Antigravity (agy)"]["found"])
                        self.assertEqual(code, 1)

    def test_acp_check_ignores_the_callers_python_variables(self):
        marker = self.tmp / "planted-ran"
        planted = self.tmp / "on-pythonpath"
        planted.mkdir()
        (planted / "acp.py").write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n",
                                        encoding="utf-8")
        empty, _ = self.interpreter("empty-env")
        with patch.dict(os.environ, {"PYTHONPATH": str(planted)}), patch.object(doctor.sys, "executable", empty):
            rows = self.rows(antigravity=True)
        self.assertFalse(marker.exists())
        self.assertEqual(rows["Antigravity ACP SDK"]["state"], "fails")

    def test_all_rows_and_commands_on_both_systems(self):
        for platform in ("darwin", "linux"):
            with self.subTest(platform=platform):
                result = self.check(platform)
                self.assertTrue(result["ok"], result)
                expected = ["Python", "Git", "Node", "Claude Code", "Claude login", "srt", "tmux"]
                if platform == "linux":
                    expected += ["bubblewrap", "socat", "rg"]
                self.assertEqual([r["name"] for r in result["rows"]], expected + ["Sandbox"])
                for row in result["rows"]:
                    self.assertEqual(set(row), {"name", "state", "found", "need", "fix"})
                    self.assertEqual(row["state"], "ok", row)
                    self.assertTrue(row["found"] and row["need"])
                    self.assertEqual(row["fix"], "")
                self.assertNotIn("private auth", json.dumps(result))
        calls = self.recorded()
        for name, args in (("git", ["--version"]), ("claude", ["--version"]),
                           ("claude", ["auth", "status"]), ("node", ["--version"]), ("tmux", ["-V"])):
            self.assertTrue(any(c["name"] == name and c["args"] == args for c in calls))
        self.assertTrue(all(c["args"][-2:] == ["--", "/usr/bin/true"] for c in calls if c["name"] == "srt"))
        self.assertFalse(any(c["args"] == ["--version"] for c in calls if c["name"] == "srt"))

    def test_python_minimum_and_running_interpreter(self):
        for version, state in (((3, 8, 20), "fails"), ((3, 9, 0), "ok"), ((3, 14, 0), "ok")):
            with self.subTest(version=version), patch.object(doctor.sys, "version_info", version):
                row = self.rows()["Python"]
                self.assertEqual(row["state"], state)
                self.assertIn(sys.executable, row["found"])
                if state == "fails":
                    self.assertEqual(row["fix"], "brew install python")
        with patch.object(doctor.sys, "version_info", (3, 8, 20)):
            self.assertEqual(self.rows(platform="linux")["Python"]["fix"], "sudo apt-get install python3")

    def test_unlisted_other_hansa_on_path_fails_in_text_and_json_without_running_it(self):
        other = self.tool("hansa", "raise SystemExit('must not run')", self.tmp / "old tools/hansa")
        target = Path(doctor.__file__).resolve().parent.parent / "bin/hansa"
        local = self.tmp / ".local/bin/hansa"
        local.parent.mkdir(parents=True)
        local.symlink_to(target)
        first = self.tmp / "first bin/hansa"
        first.parent.mkdir()
        for kind in ("file", "link", "relative"):
            with self.subTest(kind=kind):
                if kind == "file":
                    first.write_bytes(other.read_bytes())
                    first.chmod(0o755)
                else:
                    first.symlink_to(other)
                # A relative entry must be resolved from the current directory.
                path = os.path.relpath(first.parent) if kind == "relative" else str(first.parent)
                with patch.dict(os.environ, PATH=os.pathsep.join((path, str(self.bin), str(local.parent)))):
                    for lang in ("en", "zh"):
                        found = (f"{first} comes first on PATH and is another installation" if lang == "en"
                                 else f"{first} 在 PATH 中优先找到，指向另一处安装")
                        need = (f"hansa on PATH resolves to {target}" if lang == "en"
                                else f"PATH 中的 hansa 指向 {target}")
                        if kind == "file":
                            repair = (f"Remove {first.parent} from PATH in your shell profile, or put ~/.local/bin "
                                      "before it, then open a new terminal." if lang == "en" else
                                      f"请在 shell 配置文件中从 PATH 移除 {first.parent}，或将 ~/.local/bin 放在它前面，"
                                      "然后打开新终端。")
                        else:
                            repair = (f"Point the link {first} at {target} or remove the link, then open a new terminal."
                                      if lang == "en" else f"请将链接 {first} 指向 {target}，或删除该链接，然后打开新终端。")
                        for output_type in ((), ("--json",)):
                            with self.subTest(lang=lang, output_type=output_type):
                                code, output = self.command(*output_type, "--lang", lang)
                                self.assertEqual(code, 1, output)
                                if output_type:
                                    result = json.loads(output)
                                    self.assertFalse(result["ok"])
                                    row = next(r for r in result["rows"] if r["name"] == "hansa PATH")
                                    self.assertEqual(row["state"], "fails")
                                    self.assertEqual(row["found"], found)
                                    self.assertEqual(row["need"], need)
                                    self.assertEqual(row["fix"], repair)
                                    self.assertTrue(all(r["state"] == "ok" for r in result["rows"]
                                                        if r["name"] != "hansa PATH"))
                                self.assertIn(found, output)
                                self.assertIn(repair, output)
                                if kind != "file":
                                    self.assertNotIn("shell profile" if lang == "en" else "配置文件", repair)
                first.unlink()
        self.assertFalse(any(c["name"] == "hansa" for c in self.recorded()))

    def test_other_hansa_used_by_listed_desks_is_a_note_not_a_failure(self):
        other = self.tool("hansa", "raise SystemExit('must not run')", self.tmp / "other installation/bin/hansa")
        alias = self.tmp / "shared bin/hansa"
        alias.parent.mkdir()
        alias.symlink_to(other)
        first = self.tmp / "package-manager/bin/hansa"
        first.parent.mkdir(parents=True)
        first.symlink_to(alias)
        target = Path(doctor.__file__).resolve().parent.parent / "bin/hansa"
        desks = (self.tmp / "desk one", self.tmp / "desk two")
        listed = desks_file()
        listed.parent.mkdir(parents=True)
        listed.write_text(json.dumps([
            {"desk": str(desks[0]), "hansa": str(other), "at": "earlier"},
            {"desk": str(desks[1]), "hansa": str(alias), "at": "later"},
            {"desk": str(self.tmp / "another desk"), "hansa": str(target), "at": "then"},
        ]), encoding="utf-8")
        folders = ", ".join(str(desk) for desk in desks)
        with patch.dict(os.environ, PATH=os.pathsep.join((str(first.parent), str(self.bin)))):
            for lang in ("en", "zh"):
                found = (f"{first} comes first on PATH; it is the installation of desk {folders}" if lang == "en"
                         else f"{first} 在 PATH 中优先找到；它是工作台 {folders} 的安装")
                need = (f"hansa on PATH resolves to {target}" if lang == "en"
                        else f"PATH 中的 hansa 指向 {target}")
                repair = (f"Plain hansa runs that installation; run this one by its full path {target}; hansa up --all "
                          "and the menu start each desk with its own installation." if lang == "en" else
                          f"直接运行 hansa 会使用该安装；请通过完整路径 {target} 运行当前安装；hansa up --all 和菜单会使用"
                          "各自的安装启动每个工作台。")
                for output_type in ((), ("--json",)):
                    with self.subTest(lang=lang, output_type=output_type):
                        code, output = self.command(*output_type, "--lang", lang)
                        self.assertEqual(code, 0, output)
                        if output_type:
                            result = json.loads(output)
                            self.assertTrue(result["ok"], result)
                            row = next(r for r in result["rows"] if r["name"] == "hansa PATH")
                            self.assertEqual(row, {"name": "hansa PATH", "state": "note", "found": found,
                                                   "need": need, "fix": repair})
                            self.assertTrue(all(r["state"] == "ok" for r in result["rows"]
                                                if r["name"] != "hansa PATH"))
                        self.assertIn(found, output)
                        self.assertIn(repair, output)
                        self.assertNotIn("shell profile" if lang == "en" else "配置文件", output)
        self.assertFalse(any(c["name"] == "hansa" for c in self.recorded()))

    def test_unreadable_desk_list_keeps_unlisted_hansa_link_diagnosis(self):
        other = self.tool("hansa", "raise SystemExit('must not run')", self.tmp / "other/hansa")
        first = self.tmp / "first/hansa"
        first.parent.mkdir()
        first.symlink_to(other)
        target = Path(doctor.__file__).resolve().parent.parent / "bin/hansa"
        listed = desks_file()
        listed.parent.mkdir(parents=True)
        with patch.dict(os.environ, PATH=os.pathsep.join((str(first.parent), str(self.bin)))):
            for problem in ("not JSON", "directory"):
                with self.subTest(problem=problem):
                    if listed.is_dir():
                        listed.rmdir()
                    elif listed.exists():
                        listed.unlink()
                    if problem == "directory":
                        listed.mkdir()
                    else:
                        listed.write_text("not JSON", encoding="utf-8")
                    result = self.check()
                    row = next(r for r in result["rows"] if r["name"] == "hansa PATH")
                    self.assertEqual(row["state"], "fails")
                    self.assertEqual(row["found"], f"{first} comes first on PATH and is another installation")
                    self.assertEqual(row["fix"], f"Point the link {first} at {target} or remove the link, "
                                                   "then open a new terminal.")
                    self.assertTrue(all(r["state"] == "ok" for r in result["rows"] if r["name"] != "hansa PATH"))
        self.assertFalse(any(c["name"] == "hansa" for c in self.recorded()))

    def test_hansa_path_matching_installation_or_missing_adds_no_row(self):
        target = Path(doctor.__file__).resolve().parent.parent / "bin/hansa"
        first = self.bin / "hansa"
        later = self.tool("hansa", "raise SystemExit('must not run')", self.tmp / "later/hansa")
        first.symlink_to(os.path.relpath(target, first.parent))
        with patch.dict(os.environ, PATH=str(self.bin) + os.pathsep + str(later.parent)):
            result = self.check()
            self.assertTrue(result["ok"], result)
            self.assertNotIn("hansa PATH", {row["name"] for row in result["rows"]})
        first.unlink()
        result = self.check()
        self.assertTrue(result["ok"], result)
        self.assertNotIn("hansa PATH", {row["name"] for row in result["rows"]})
        self.assertFalse(any(c["name"] == "hansa" for c in self.recorded()))

    def test_hansa_path_ignores_unusable_entries(self):
        other = self.tool("hansa", "raise SystemExit('must not run')")
        earlier = self.tmp / "earlier/hansa"
        earlier.parent.mkdir()
        for kind in ("broken-link", "link-loop", "directory", "not-executable", "unreadable-file", "unreadable-folder"):
            with self.subTest(kind=kind):
                if kind == "broken-link":
                    earlier.symlink_to(self.tmp / "missing")
                elif kind == "link-loop":
                    earlier.symlink_to("hansa")
                elif kind == "directory":
                    earlier.mkdir()
                else:
                    earlier.write_text("must not run\n")
                    earlier.chmod(0o644 if kind == "not-executable" else 0o111 if kind == "unreadable-file" else 0o755)
                if kind == "unreadable-folder":
                    earlier.parent.chmod(0o111)
                try:
                    if kind.startswith("unreadable") and os.access(
                            earlier.parent if kind == "unreadable-folder" else earlier, os.R_OK):
                        self.skipTest("this account can read permission-restricted paths")
                    path = os.pathsep.join((os.path.relpath(earlier.parent), str(self.bin)))
                    with patch.dict(os.environ, PATH=path):
                        row = self.rows()["hansa PATH"]
                    self.assertEqual(row["state"], "fails")
                    self.assertIn(str(other), row["found"])
                    self.assertNotIn(str(earlier), row["found"])
                finally:
                    earlier.parent.chmod(0o755)
                    if earlier.is_dir():
                        earlier.rmdir()
                    else:
                        earlier.unlink()
        self.assertFalse(any(c["name"] == "hansa" for c in self.recorded()))

    def test_missing_tools_and_platform_specific_fixes(self):
        for path in self.bin.iterdir():
            if path.name not in ("apt-get", "brew"):
                path.unlink()
        for platform, prefix in (("darwin", "brew install "), ("linux", "sudo apt-get install ")):
            with self.subTest(platform=platform):
                rows = self.rows(platform=platform)
                for label, package in (("Git", "git"), ("tmux", "tmux")):
                    self.assertEqual(rows[label]["state"], "note" if label == "tmux" else "fails")
                    self.assertEqual(rows[label]["fix"], prefix + package)
                self.assertIn("hansa up", rows["tmux"]["need"])
                self.assertEqual(rows["Claude Code"]["fix"], "npm install -g @anthropic-ai/claude-code@2.1.306")
                self.assertEqual(rows["srt"]["fix"], "npm install -g @anthropic-ai/sandbox-runtime@0.0.79")
                self.assertEqual(rows["srt"]["state"], "fails")
                self.assertEqual(rows["Claude login"]["state"], "fails")
                self.assertIn("claude auth login", rows["Claude login"]["fix"])
                self.assertEqual(rows["Sandbox"]["state"], "skipped")
                self.assertEqual(rows["Sandbox"]["fix"], rows["srt"]["fix"])
                if platform == "linux":
                    for label in ("bubblewrap", "socat"):
                        self.assertEqual(rows[label]["state"], "fails")
                        self.assertEqual(rows[label]["fix"], prefix + label)
        (self.bin / "apt-get").unlink()
        rows = self.rows(platform="linux")
        for label in ("Git", "tmux", "bubblewrap", "socat"):
            self.assertIn("docs/getting-started.md", rows[label]["fix"])

    def test_linux_rg_found(self):
        row = self.rows(platform="linux")["rg"]
        self.assertEqual(row["state"], "ok")
        self.assertEqual(row["found"], str(self.bin / "rg"))
        self.assertEqual(row["fix"], "")

    def test_linux_missing_rg_is_a_note(self):
        (self.bin / "rg").unlink()
        for lang, words in (("en", ("missing", "srt", "skips", "nested", "settings")),
                            ("zh", ("未找到", "srt", "跳过", "嵌套", "设置"))):
            with self.subTest(lang=lang):
                result = self.check(platform="linux", lang=lang)
                self.assertTrue(result["ok"], result)
                row = next(r for r in result["rows"] if r["name"] == "rg")
                self.assertEqual(row["state"], "note")
                for word in words:
                    self.assertIn(word, row["found"])
                self.assertIn("sudo apt-get install ripgrep", row["fix"])
                self.assertIn("rg:", doctor.text(result, lang))
        (self.bin / "apt-get").unlink()
        self.assertIn("docs/getting-started.md", self.rows(platform="linux")["rg"]["fix"])

    def test_macos_has_no_rg_row(self):
        self.assertNotIn("rg", self.rows())
        (self.bin / "rg").unlink()
        self.assertNotIn("rg", self.rows())

    def test_macos_without_brew_explains_how_to_get_it_in_both_languages(self):
        for name in ("brew", "git", "node", "tmux"):
            (self.bin / name).unlink()
        for lang, words in (("en", "not on PATH"), ("zh", "PATH 中未找到")):
            with self.subTest(lang=lang), patch.object(doctor.sys, "version_info", (3, 8, 20)):
                code, output = self.command("--json", "--lang", lang)
                self.assertEqual(code, 1)
                rows = {row["name"]: row for row in json.loads(output)["rows"]}
                for label, package in (("Python", "python"), ("Git", "git"), ("Node", "node"), ("tmux", "tmux")):
                    fix = rows[label]["fix"]
                    self.assertIn(words, fix)
                    self.assertIn("Homebrew", fix)
                    self.assertIn("https://brew.sh", fix)
                    self.assertIn("brew install " + package, fix)
                    self.assertLess(fix.index("https://brew.sh"), fix.index("brew install"))

    def test_node_fix_uses_brew_or_node_download_for_missing_and_old_versions(self):
        for platform in ("darwin", "linux", "freebsd"):
            for apt in (True, False):
                if apt:
                    self.tool("apt-get", "")
                else:
                    (self.bin / "apt-get").unlink()
                for version in (None, "v18.19.0", "v20.19.0", "v22.11.9"):
                    with self.subTest(platform=platform, apt=apt, version=version):
                        if version is None:
                            (self.bin / "node").unlink(missing_ok=True)
                        else:
                            self.tool("node", f"print({version!r})")
                        row = self.rows(platform=platform)["Node"]
                        self.assertEqual(row["state"], "fails")
                        if platform == "darwin":
                            self.assertEqual(row["fix"], "brew install node")
                        else:
                            self.assertIn("https://nodejs.org/en/download", row["fix"])
                            self.assertIn("22.12.0 or newer", row["fix"])
                            self.assertNotIn("apt-get", row["fix"])
        row = self.rows(platform="linux", lang="zh")["Node"]
        self.assertIn("https://nodejs.org/en/download", row["fix"])
        self.assertIn("22.12.0", row["fix"])
        self.assertIn("更新", row["fix"])

    def test_guide_paths_follow_language_and_installed_chinese_file(self):
        root = self.tmp / "installation"
        chinese = root / "docs/zh-CN/getting-started.md"
        chinese.parent.mkdir(parents=True)
        (root / "docs/getting-started.md").write_text("# Getting started\n")
        for name in ("git", "apt-get"):
            (self.bin / name).unlink()
        self.tool("srt", "raise SystemExit(1)", self.package / "dist/cli.js")
        for present in (True, False):
            if present:
                chinese.write_text("# 上手指南\n", encoding="utf-8")
            else:
                chinese.unlink()
            for lang in ("en", "zh", None):
                guide = str(chinese if present and lang != "en" else root / "docs/getting-started.md")
                section = "#安装所需工具" if present and lang != "en" else "#install-the-tools"
                args = ["--lang", lang] if lang else []
                with self.subTest(present=present, lang=lang), \
                        patch.object(doctor, "__file__", str(root / "hansa/doctor.py")), \
                        patch.object(doctor.sys, "platform", "linux"), \
                        patch.dict(os.environ, {"LANG": "zh_CN.UTF-8"}):
                    code, output = self.command(*args)
                    self.assertEqual(code, 1)
                    self.assertIn(("See " if lang == "en" else "参阅 ") + guide, output)
                    self.assertIn(guide + section, output)
                    other = "docs/getting-started.md" if present and lang != "en" else "docs/zh-CN/getting-started.md"
                    self.assertNotIn(other, output)
                    with patch.dict(os.environ, {"LANG": "C" if lang == "en" else "zh_CN.UTF-8", "COLUMNS": "45"}):
                        _, help_text = self.command("--help")
                    self.assertIn(guide, help_text)
                    self.assertNotIn(other, help_text)

    def test_guide_references_use_repository_url_when_docs_are_not_installed(self):
        for name in ("git", "apt-get"):
            (self.bin / name).unlink()
        self.tool("srt", "raise SystemExit(1)", self.package / "dist/cli.js")
        guide = "https://github.com/FrostNovaOrg/Hansa/blob/main/docs/getting-started.md"
        for lang in ("en", "zh"):
            with self.subTest(lang=lang), \
                    patch.object(doctor, "__file__", str(self.tmp / "no-docs/hansa/doctor.py")), \
                    patch.object(doctor.sys, "platform", "linux"), \
                    patch.dict(os.environ, {"COLUMNS": "45"}):
                code, output = self.command("--lang", lang)
                self.assertEqual(code, 1)
                self.assertIn(("See " if lang == "en" else "参阅 ") + guide, output)
                self.assertIn(guide + "#install-the-tools", output)
                self.assertIn(guide, self.command("--help")[1])

    def test_old_unknown_and_new_versions(self):
        for tool, label, versions in (("claude", "Claude Code", ("2.1.305", "unknown", "2.1.306", "2.2.0")),
                                      ("node", "Node", ("v22.11.0", "unknown", "v22.12.0", "v24.22.0"))):
            for index, version in enumerate(versions):
                with self.subTest(tool=tool, version=version):
                    if tool == "claude":
                        self.claude(version)
                    else:
                        self.tool(tool, f"print({version!r})")
                    row = self.rows()[label]
                    self.assertEqual(row["state"], "fails" if index < 2 else "ok")
                    self.assertIn(version, row["found"])

    def test_login_uses_only_exit_code_and_never_exposes_output(self):
        self.claude(login=1)
        code, output = self.command("--json")
        self.assertEqual(code, 1)
        row = next(r for r in json.loads(output)["rows"] if r["name"] == "Claude login")
        self.assertEqual(row["state"], "fails")
        self.assertIn("claude auth login", row["fix"])
        self.assertIn("yourself", row["fix"])
        self.assertNotIn("private auth", output)
        self.assertTrue(any(c["args"] == ["auth", "status"] for c in self.recorded()))

    def test_srt_package_version_notes_do_not_fail(self):
        for version in ("0.0.78", "0.0.80", None):
            with self.subTest(version=version):
                self.metadata(version)
                result = self.check()
                self.assertTrue(result["ok"])
                row = next(r for r in result["rows"] if r["name"] == "srt")
                self.assertEqual(row["state"], "note")
                self.assertIn("@0.0.79", row["fix"])
        for content in ("broken JSON", "[]", '{"name": "another-package", "version": "0.0.79"}'):
            with self.subTest(content=content):
                (self.package / "package.json").write_text(content)
                self.assertEqual(self.rows()["srt"]["state"], "note")

    def test_extra_folder_tools_get_path_notes(self):
        (self.bin / "claude").unlink()
        fallback = self.claude(path=self.tmp / ".local/bin/claude")
        (self.bin / "tmux").unlink()
        tmux = self.tool("tmux", "print('tmux 3.5')", self.tmp / "extra tools/tmux")
        with patch.dict(os.environ, {"HANSA_TMUX": str(tmux)}):
            result = self.check()
        self.assertTrue(result["ok"])
        rows = {r["name"]: r for r in result["rows"]}
        for label, tool in (("Claude Code", fallback), ("tmux", tmux)):
            self.assertEqual(rows[label]["state"], "note")
            self.assertIn("outside PATH", rows[label]["found"])
            self.assertIn("hansa serve", rows[label]["found"])
            self.assertIn(str(tool.parent), rows[label]["fix"])
            self.assertIn("export PATH=", rows[label]["fix"])
        self.claude(version="2.1.1", path=fallback)
        self.assertEqual(self.rows()["Claude Code"]["state"], "fails")

    def test_invalid_hansa_claude_is_a_problem_even_with_claude_on_path(self):
        missing = self.tmp / "missing-claude"
        unrunnable = self.tool("unrunnable-claude", "raise SystemExit(99)")
        unrunnable.chmod(0o644)
        directory = self.tmp / "a-directory"
        directory.mkdir()
        for given, reason in ((missing, "does not exist"), (unrunnable, "cannot be run"),
                              (directory, "cannot be run")):
            with self.subTest(given=given), patch.dict(os.environ, {"HANSA_CLAUDE": str(given)}):
                code, output = self.command("--lang", "en")
                self.assertEqual(code, 1)
                self.assertIn("[fails] Claude Code: HANSA_CLAUDE", output)
                for words in (str(given), reason, "unset", "path"):
                    self.assertIn(words, output)
                self.assertFalse(any(c["name"] == "claude" for c in self.recorded()))

    def test_program_does_not_fall_back_from_invalid_hansa_claude(self):
        for given in (self.tmp / "missing-claude", self.bin):
            with self.subTest(given=given), patch.dict(os.environ, {"HANSA_CLAUDE": str(given)}):
                self.assertEqual(program("claude"), "")
                self.assertEqual(program("claude", dict(os.environ)), "")

    def test_empty_or_unset_hansa_claude_uses_path(self):
        from hansa import run
        for given in (None, ""):
            with self.subTest(given=given), patch.dict(os.environ):
                if given is None:
                    os.environ.pop("HANSA_CLAUDE", None)
                else:
                    os.environ["HANSA_CLAUDE"] = given
                self.assertEqual(program("claude"), str(self.bin / "claude"))
                self.assertEqual(run.claude_bin(), str(self.bin / "claude"))
                self.assertEqual(self.rows()["Claude Code"]["state"], "ok")

    def test_command_failure_and_cannot_start_do_not_stop_other_rows(self):
        for name, label in (("git", "Git"), ("claude", "Claude Code"), ("node", "Node"), ("tmux", "tmux")):
            path = self.bin / name
            original = path.read_text()
            for body in ("#!/missing/interpreter\n", "#!" + sys.executable + "\nraise SystemExit(4)\n"):
                with self.subTest(name=name, body=body):
                    path.write_text(body)
                    rows = self.rows()
                    self.assertEqual(rows[label]["state"], "fails")
                    self.assertEqual(rows["Sandbox"]["state"], "ok")
                    if name == "claude":
                        self.assertEqual(rows["Claude login"]["state"], "fails")
            path.write_text(original)

    def test_hung_tool_times_out_and_remaining_checks_run(self):
        self.tool("git", """
            import signal, subprocess
            child = subprocess.Popen([sys.executable, '-c',
                                      'import signal; signal.alarm(45); signal.pause()'])
            child.wait()
        """)
        started = time.monotonic()
        rows = self.rows()
        self.assertGreaterEqual(time.monotonic() - started, 15)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(rows["Git"]["state"], "fails")
        self.assertIn("15", rows["Git"]["found"])
        self.assertEqual(rows["Sandbox"]["state"], "ok")

    def test_detached_child_holding_output_does_not_hold_doctor(self):
        ready, stop, stopped = (self.tmp / name for name in ("child-ready", "stop-child", "child-stopped"))
        child_source = textwrap.dedent(f"""
            import signal, time
            from pathlib import Path
            signal.alarm(45)
            Path({str(ready)!r}).touch()
            try:
                while not Path({str(stop)!r}).exists():
                    time.sleep(0.01)
            finally:
                Path({str(stopped)!r}).touch()
        """)
        self.tool("git", f"""
            import subprocess, time
            subprocess.Popen([sys.executable, '-c', {child_source!r}], start_new_session=True)
            deadline = time.monotonic() + 10
            while not Path({str(ready)!r}).exists():
                if time.monotonic() > deadline:
                    raise RuntimeError('child did not start')
                time.sleep(0.01)
        """)
        started = time.monotonic()
        try:
            rows = self.rows()
            self.assertLess(time.monotonic() - started, 30)
            self.assertEqual(rows["Git"]["state"], "fails")
            self.assertIn("15", rows["Git"]["found"])
            self.assertNotIn("cannot start", rows["Git"]["found"])
            self.assertEqual(rows["Sandbox"]["state"], "ok")
        finally:
            stop.touch()
            deadline = time.monotonic() + 10
            while not stopped.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(stopped.exists(), "detached child did not stop")

    def test_sandbox_settings_environment_and_cleanup(self):
        with patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_PID": "42", "AI_AGENT": "agent",
                                     "CLAUDE_CODE_SESSION_ID": "secret", "CLAUDE_CODE_MESSAGING_TOKEN": "secret"}):
            result = self.check()
        self.assertTrue(result["ok"])
        for call in self.recorded():
            self.assertFalse(any(k in call["env"] for k in ("CLAUDECODE", "CLAUDE_PID", "AI_AGENT",
                                                            "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_MESSAGING_TOKEN")))
            if call["name"] == "srt":
                self.assertEqual(call["settings"]["network"]["allowedDomains"], [])
                self.assertEqual(call["settings"]["filesystem"]["allowWrite"], [call["cwd"]])
                self.assertEqual(call["env"]["TMPDIR"], call["cwd"])
                self.assertEqual(call["env"]["CLAUDE_CODE_TMPDIR"], call["cwd"])
                self.assertFalse(Path(call["cwd"]).exists())

    def test_sandbox_failure_includes_last_lines_and_cleans_up(self):
        self.tool("srt", "for i in range(20): print('sandbox-line-' + str(i))\nraise SystemExit(5)\n",
                  self.package / "dist/cli.js")
        row = self.rows()["Sandbox"]
        self.assertEqual(row["state"], "fails")
        self.assertIn("exit 5", row["found"])
        self.assertIn("sandbox-line-19", row["found"])
        self.assertNotIn("sandbox-line-0", row["found"])
        self.assertTrue(row["fix"])
        self.assertFalse(Path(self.recorded()[-1]["cwd"]).exists())

    def test_sandbox_fix_includes_missing_prerequisites(self):
        self.tool("srt", "raise SystemExit(1)", self.package / "dist/cli.js")
        (self.bin / "node").unlink()
        self.assertIn("brew install node", self.rows()["Sandbox"]["fix"])
        (self.bin / "bwrap").unlink()
        (self.bin / "socat").unlink()
        fix = self.rows(platform="linux")["Sandbox"]["fix"]
        self.assertIn("https://nodejs.org/en/download", fix)
        self.assertIn("22.12.0 or newer", fix)
        for package in ("bubblewrap", "socat"):
            self.assertIn("sudo apt-get install " + package, fix)
        self.assertIn("docs/getting-started.md", fix)

    def test_sandbox_timeout_start_and_temporary_folder_errors(self):
        communicate = subprocess.Popen.communicate
        sandbox_folders = []
        drain_timeout = False

        def fail_srt(process, *args, **kwargs):
            if "--settings" in process.args:
                if kwargs.get("timeout") == 15:
                    self.assertEqual(kwargs["timeout"], 15)
                    sandbox_folders.append(Path(process.args[2]).parent)
                    raise subprocess.TimeoutExpired(process.args, 15)
                self.assertGreater(kwargs["timeout"], 0)
                self.assertLessEqual(kwargs["timeout"], 2)
                communicate(process, *args, **kwargs)
                if drain_timeout:
                    raise subprocess.TimeoutExpired(process.args, kwargs["timeout"],
                                                    output=b"sandbox timeout detail\n")
                return "sandbox timeout detail\n", None
            self.assertEqual(kwargs["timeout"], 15)
            return communicate(process, *args, **kwargs)

        for drain_timeout in (False, True):
            with self.subTest(drain_timeout=drain_timeout), \
                    patch.object(doctor.subprocess.Popen, "communicate", fail_srt), \
                    patch.object(doctor.os, "killpg", side_effect=PermissionError("group already exited")):
                row = self.rows()["Sandbox"]
            self.assertEqual(row["state"], "fails")
            self.assertIn("sandbox timeout detail", row["found"])
            self.assertIn("15", row["found"])
        self.assertTrue(sandbox_folders)
        self.assertTrue(all(not folder.exists() for folder in sandbox_folders))
        (self.package / "dist/cli.js").write_text("#!/missing/interpreter\n")
        self.assertEqual(self.rows()["Sandbox"]["state"], "fails")
        with patch.object(doctor.tempfile, "TemporaryDirectory", side_effect=OSError("cannot create temporary folder")):
            self.assertIn("cannot create", self.rows()["Sandbox"]["found"])

    def test_reads_only_package_metadata_and_writes_only_probe_settings(self):
        read, write = Path.read_text, Path.write_text
        writes = []

        def read_metadata(path, *args, **kwargs):
            self.assertEqual(path.name, "package.json", "doctor must not read login or key files")
            return read(path, *args, **kwargs)

        def write_probe(path, *args, **kwargs):
            self.assertEqual(path.name, "settings.json")
            self.assertTrue(path.parent.name.startswith("hansa-doctor-"))
            writes.append(path)
            return write(path, *args, **kwargs)

        with patch.object(Path, "read_text", read_metadata), patch.object(Path, "write_text", write_probe):
            self.assertTrue(self.check()["ok"])
        self.assertEqual(len(writes), 1)
        self.assertFalse(writes[0].parent.exists())

    def test_json_exit_codes_languages_and_no_desk_hooks(self):
        with patch.object(Desk, "find", side_effect=AssertionError("doctor needs no desk")), \
                patch.object(cli, "_as_desk_account", side_effect=AssertionError("no account switch")), \
                patch.object(cli.cost, "note_session", side_effect=AssertionError("no session writes")), \
                patch.object(cli.notify, "session_here", return_value=True):
            code, output = self.command("--json")
        self.assertEqual(code, 0)
        result = json.loads(output)
        self.assertTrue(result["ok"])
        self.assertEqual(set(result), {"ok", "rows"})
        (self.bin / "tmux").unlink()
        self.assertEqual(self.command("--json")[0], 0)
        (self.bin / "git").unlink()
        code, output = self.command("--json")
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(output)["ok"])
        with patch.dict(os.environ, {"LANG": "zh_CN.UTF-8"}):
            self.assertIn("只读检查", self.command()[1])
            self.assertIn("read-only checks", self.command("--lang", "en")[1])
        with patch.dict(os.environ, {"LC_ALL": "en_US.UTF-8", "LANG": "zh_CN.UTF-8"}):
            self.assertIn("read-only checks", self.command()[1])
            self.assertIn("只读检查", self.command("--lang", "zh")[1])
            self.assertIn("未找到", self.command("--json", "--lang", "zh")[1])

    def test_cli_runs_outside_a_desk(self):
        root = Path(__file__).resolve().parent.parent
        result = subprocess.run([sys.executable, "-B", "-m", "hansa", "doctor", "--json"],
                                cwd=self.tmp, env={**os.environ, "PYTHONPATH": str(root)},
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["ok"])
        self.assertFalse((self.tmp / ".hansa").exists())

    def test_guide_table_matches_doctor_versions_and_stays_short(self):
        guide = (Path(__file__).resolve().parent.parent / "docs/getting-started.md").read_text()
        table = dict(re.findall(r"^\| (.+?) \| (.+?) \|$", guide, re.M))
        for tool, version in (("Python", doctor.PYTHON_MIN),
                              ("[Claude Code](https://code.claude.com/docs/en/overview)", doctor.CLAUDE_MIN),
                              ("Node", doctor.NODE_MIN)):
            self.assertEqual(re.search(r"\d+\.\d+(?:\.\d+)?", table[tool]).group(), doctor.version_text(version))
        self.assertEqual(table["srt (`@anthropic-ai/sandbox-runtime`)"], doctor.SRT_VERSION)
        self.assertLess(len(guide.split()), 1500)
        commands = "\n".join(re.findall(r"```sh\n(.*?)```", guide, re.S))
        self.assertRegex(commands, r"(?m)^hansa doctor$")
