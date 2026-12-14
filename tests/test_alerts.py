"""The tests of alerts (the principal's alert command, Bark, alert languages, release codes and coordinator alerts), moved out of tests/test_hansa.py's DeskTest."""
import contextlib
import fcntl
import io
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.git_env as git_env  # noqa: E402 - as hansa is imported: every git in a test reads it
git_env.apply()

import hansa  # noqa: E402
from hansa.desk import Desk, now, public_settings, read_json, validate, write_json  # noqa: E402
from hansa.run import Dispatcher  # noqa: E402
from hansa import alert, alert_bark, alert_push, cli, notify, plugin, up, views  # noqa: E402
from hansa.cli import main  # noqa: E402
from hansa.web import _save_settings as save_from_page, start_web  # noqa: E402
from tests.kit import setUpModule, until  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402


class AlertTest(DeskCase):
    # -- a Claude Code session's identity stays out of what hansa starts (hansa/__init__.py) -------------------
    def test_a_release_the_alert_and_git_get_no_claude_code_session(self):
        from hansa import alert, release
        import hansa.run as run
        seen, alerted = self.tmp / "release-env.txt", self.tmp / "alert-env.txt"
        self.with_release(f"env > {seen}")
        self.assertEqual(self.page_save(lambda s: s.update(releases_without_asking=["a"], alert={
            "command": f"env > {alerted}"})), {"ok": True, "problems": []})
        self.hansa("release", "a")
        gits, plain = [], subprocess.run

        def spy(argv, *a, **kw):  # the environment hansa gives its git (which runs no hook to show it)
            if argv[:1] == ["git"]:
                gits.append(kw.get("env") or {})
            return plain(argv, *a, **kw)
        with unittest.mock.patch.dict(os.environ, self.SESSION_ENV):  # set after hansa was imported, as a test can
            self.assertEqual(self.settle_release(Dispatcher(self.desk), 1)["state"], "done")
            alert.test(self.desk)
            with unittest.mock.patch.object(run.subprocess, "run", spy):
                run.git("checkout", "-q", "-b", "other", cwd=self.repo)
        self.assertEqual(len(gits), 1)
        self.assertEqual(set(gits[0]) & set(self.SESSION_ENV), set())
        for f in (seen, alerted):
            names = {x.split("=", 1)[0] for x in f.read_text().splitlines() if "=" in x}
            self.assertEqual(names & set(self.SESSION_ENV), set(), f.name)
        self.assertIn("HANSA_RELEASE", seen.read_text())

    # -- hansa posts to a coordinator's session (hansa/notify.py) ------------------------------------------
    def test_ask_records_why_holds_defaults_and_the_same_alert(self):
        from hansa import alert
        self.desk.write_key("mimo", "sk-todo-test-12345678")
        s = self.desk.settings()
        s["alert"] = {"command": "true"}
        self.assertEqual(self.desk.save_settings(s, by="page"), [])
        self.hansa_out("ask", "Review <b>x</b>", "--why", "Only you have sk-todo-test-12345678", "--holds")
        self.hansa_out("ask", "Pick a name")
        first, second = views.status(self.desk)["asks"]
        self.assertEqual((first["text"], first["why"], first["holds"]),
                         ("Review <b>x</b>", "Only you have [key of mimo]", True))
        self.assertEqual((second["why"], second["holds"]), ("", False))
        self.assertTrue(first["created"])
        self.assertEqual([a["text"] for a in alert.queued(self.desk)],
                         ["to-do #1 for you: Review <b>x</b>",
                          "to-do #2 for you: Pick a name"])

    # -- the status line's summary, which hansa serve writes at each round (plugin.summary) --------------------------
    def test_the_status_lines_summary_says_a_failed_alert_command_until_a_later_run_goes_out(self):
        from hansa import alert
        s = self.desk.settings()
        s["alert"] = {"command": "true"}
        self.assertEqual(self.desk.save_settings(s, by="page"), [])
        write_json(alert.last_file(self.desk), {"failed": {"at": 100, "exit": 1}, "last": {"at": 50, "ok": True}})
        self.assertEqual(plugin.summary(self.desk)["push_failed"], ["command"])
        self.assertIn("alert command FAILED", alert.failure_line(self.desk))
        write_json(alert.last_file(self.desk), {"failed": {"at": 100, "exit": 1}, "last": {"at": 200, "ok": True}})
        self.assertEqual(plugin.summary(self.desk)["push_failed"], [])
        self.assertEqual(alert.failure_line(self.desk), "")
        self.assertEqual(views.status(self.desk)["alert_failed"], "")

    # -- a Linux server: the desk belongs to an account, the coordinator is root ---------------------
    def test_start_holds_tell_the_coordinator_without_alerting_the_principal(self):
        from hansa import alert, run
        with unittest.mock.patch("hansa.alert.command", return_value="true"):
            s = self.desk.settings()
            s["alert_language"] = "zh"
            self.assertEqual(self.desk.save_settings(s, by="page"), [])
            for cause, why in (("claude", "claude was not found"), ("claude", "HANSA_CLAUDE is /missing"),
                               ("repo", "its repository folder /repo is gone"),
                               ("worktree", "git cannot prepare the worktree")):
                with self.subTest(cause=cause, why=why):
                    tid = self.desk.new_task("Wait for the lane")
                    run.start_hold(self.desk, tid, "a", run.LaneCannotStart(why, cause))
                    self.assertIn(why, self.told_starts()[-1])
                    self.assertEqual(alert.queued(self.desk), [])

    def test_no_hansa_help_pointer_reaches_the_page_or_the_alerts(self):
        """The principal reads the page and the alerts, not the command line: hansa help is for the coordinator."""
        from hansa import alert, disk, run
        self.assertEqual(self.page_save(lambda s: s.update(alert={"command": "cat > /dev/null"}))["ok"], True)
        tid = self.desk.new_task("Add more")
        run.hold(self.desk, tid, "a", "the sandbox could not start: x", "", "worker")
        low = [{"mount": "/", "what": ["the desk's folder"], "free": 10 ** 9, "size": 10 ** 12}]
        with unittest.mock.patch.object(disk, "held", return_value=low):
            st = views.status(self.desk)
            shown = views.status_text(st)
            explained = self.hansa_out("explain", "server")
            waiting = run.waiting_reason(self.desk, self.desk.settings(), self.desk.meta(tid), set())
        self.assertTrue(st["disk"]["low_text"].startswith("DISK LOW"))
        alert.from_event(self.desk, "disk_low", {"floor": 10, "volumes": [st["disk"]["low_text"]]})
        sent = [x["text"] for x in alert.queued(self.desk)]
        self.assertEqual(sorted({x["kind"] for x in alert.queued(self.desk)}), ["disk", "sandbox"])
        for text in [json.dumps(st), waiting, *sent]:  # what the page and the alerts show
            self.assertNotIn("hansa help", text)
        # the coordinator's own commands keep them, as a sentence of their own
        self.assertIn(". More: hansa help free-space", shown)
        self.assertIn("\n      More: hansa help sandbox-probe", shown)
        self.assertIn("  More: hansa help sandbox-probe\n", explained)
        self.assertIn("  More: hansa help free-space\n", explained)

    def test_the_coordinator_cannot_push_or_publish_from_its_own_shell(self):
        self.assertEqual(self.echo_coordinator().returncode, 0)  # the desk's permissions brought up to date
        deny = json.loads((self.desk.root / ".claude" / "settings.json").read_text())["permissions"]["deny"]
        rules = [r[5:-1] for r in deny if r.startswith("Bash(")]

        def matches(rule, cmd):  # as Claude Code matches a Bash rule: a prefix before :*, else * as any text
            if rule.endswith(":*") and "*" not in rule[:-2]:
                return cmd == rule[:-2] or cmd.startswith(rule[:-2] + " ")
            lone = rule.endswith(" *") and rule.count("*") == 1
            pattern = ".*".join(re.escape(x) for x in (rule[:-2] if lone else rule).split("*")) + ("( .*)?" if lone else "")
            return re.fullmatch(pattern, cmd, re.S) is not None

        def denied(cmd):
            return any(matches(r, cmd) for r in rules)
        for cmd in ("git push origin main", "git push", "gh release create v1", "gh pr merge 3 --squash",
                    "gh repo delete x", "npm publish", "twine upload dist/*", "cargo publish", "docker push img:1",
                    "git -C /some/repo push", "git -C /some/repo push origin main", "git --no-pager push",
                    "git -c http.extraHeader=x push --force", "npm --prefix pkg publish", "mvn -B deploy",
                    "cargo --locked publish", "gh -R o/r release create v1", "docker --context x push img",
                    "git --git-dir=/r/.git --work-tree /r push -f", "mvn deploy", "mvn clean deploy",
                    "./mvnw deploy", "./mvnw clean deploy", "./mvnw -B -DskipTests deploy", "mvnw deploy",
                    "mvnw -q clean deploy", "gradle publish", "gradle clean publish", "gradle --no-daemon publish",
                    "./gradlew publish", "./gradlew build publish --info", "gradlew publish", "gradlew -q publish",
                    "docker image push img", "git subtree push --prefix=d origin main", "git lfs push origin main",
                    "git submodule foreach git push", "git -C /r subtree push --prefix=d origin main",
                    "git send-email --to=x@y 0001.patch", "git -C /r send-email HEAD~1", "git svn dcommit",
                    "git -C /r svn dcommit --dry-run", "./gradlew :sub:publish", "./gradlew build :a:b:publish",
                    "./gradlew publishToMavenCentral", "gradle clean publishToMavenLocal", "gradlew publishPlugins",
                    "mvn deploy:deploy-file -Dfile=x.jar", "mvn -B clean deploy:deploy", "./mvnw deploy:deploy-file",
                    "../mvnw deploy", "../mvnw -B clean deploy", "sub/gradlew publish", "/r/sub/gradlew -q publish",
                    "../gradlew :x:publishToSonatype"):
            self.assertTrue(denied(cmd), cmd)
        for cmd in ("hansa status", "hansa git a log --oneline", "hansa git a show HEAD", "hansa release a",
                    "hansa lane set a release \"git push origin main\"", "hansa merge t0001", "git status",
                    "gh pr view 3", "git -C /some/repo status", "git -C /some/repo log --oneline",
                    "hansa git a -C x push", "npm --prefix pkg test", "hansa git a log --grep push",
                    "hansa git a grep push", "./mvnw verify", "./mvnw clean install", "gradle build",
                    "./gradlew test", "gradlew assemble", "../mvnw verify", "sub/gradlew test", "mvn -B test",
                    "./gradlew :sub:test"):
            self.assertFalse(denied(cmd), cmd)
        for cmd in ("git log --grep push", "git grep push"):  # refused here, read through hansa git
            self.assertTrue(denied(cmd), cmd)
        self.assertIn("Bash(hansa status:*)", cli.permissions(self.desk)["allow"])
        self.assertNotIn("Bash(hansa:*)", cli.permissions(self.desk)["allow"])

    # -- hansa hide: the coordinator adds to what workers may not read; only the principal removes ----------------
    def test_two_lanes_held_for_the_same_reason_each_alert_once(self):
        from hansa import alert, run
        s = self.desk.settings()
        s["lanes"]["b"] = json.loads(json.dumps(s["lanes"]["a"]))
        self.assertEqual(self.desk.save_settings(s), [])
        self.refusing_srt("settings['filesystem']['denyRead']")
        with unittest.mock.patch("hansa.alert.command", lambda s: "true"):
            ta, tb = self.desk.new_task("Add a.txt", lane="a"), self.desk.new_task("Add b.txt", lane="b")
            Dispatcher(self.desk).tick()
            self.assertEqual([self.desk.meta(t)["state"] for t in (ta, tb)], ["queued", "queued"])
            self.assertEqual(set(run.sandbox_held(self.desk)), {"a", "b"})
            run.SANDBOX_TRIES.clear()  # a restart: held again for the same reason, and not alerted again
            Dispatcher(self.desk).tick()
            said = sorted(x["text"] for x in alert.queued(self.desk) if x["kind"] == "sandbox")
        self.assertEqual(len(said), 2, said)
        self.assertIn("lane a cannot run", said[0])
        self.assertIn("lane b cannot run", said[1])

    def test_queue_time_verification_manual_review_alert_survives_verification(self):
        self.queue_time_review_alert(automatic=False)

    def test_queue_time_verification_requested_review_alert_starts_with_each_verdict(self):
        self.queue_time_review_alert(automatic=True)

    def test_waiting_startup_notice_does_not_start_coordinator_alerts(self):
        self.coordinator_desk("startup-only", no_session_min=1, window_min=1, review_min=1, turn_min=1)
        self.agents_say({"4242": "waiting"})
        with unittest.mock.patch.object(notify, "post") as post:
            _, _, carried = self.follow_on_a_clock(5, restart_at=4)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(self.coordinator_alerts(), [])
        self.assertGreater(self.looked_up(), 0)
        self.assertIsNone(carried["last_post"])
        self.assertEqual(carried["watch"]["count"], 0)
        self.assertEqual(carried["turns"], notify.Turns().state())

    def test_web_history_reports_earlier_alert_status(self):
        from hansa.desk import append_event
        path = self.desk.state_dir / "settings-history.jsonl"
        auth = {"Authorization": "Bearer " + self.desk.web_token()}
        for field, old, new in (("alert.command", "printf page-first", "printf page-second"),
                                ("alert", None, {"command": "printf page-second"})):
            with self.subTest(field=field):
                append_event(path, json.dumps({"ts": 1900000000, "by": "principal", "path": field,
                                               "old": old, "new": new}))
                before = path.read_bytes()
                code, data, _ = self.web_request("/api/history?last=1", headers=auth)
                self.assertEqual(code, 200)
                [entry] = data["entries"]
                self.assertEqual(entry["path"], field)
                self.assertTrue(entry.get("redacted"))
                self.assertNotIn("old", entry)
                self.assertNotIn("new", entry)
                self.assertIn("values withheld", entry["change"])
                for part in ("page-first", "page-second"):
                    self.assertNotIn(part, json.dumps(data))
                self.assertEqual(path.read_bytes(), before)

    def test_outside_locked_refuses_alert_test_without_running(self):
        self.assert_outside_action_refused(*self.OUTSIDE_CLOSED_POSTS[0])

    def test_outside_locked_refuses_push_test_without_sending(self):
        self.assert_outside_action_refused(*self.OUTSIDE_CLOSED_POSTS[1])

    def test_outside_locked_refuses_push_preview_without_parsing(self):
        self.assert_outside_action_refused(*self.OUTSIDE_CLOSED_POSTS[2])

    # -- releases (hansa release; hansa/release.py) --------------------------------------------------------------
    def test_release_push_destination_words_and_advice(self):
        destination = self.tmp / "outside.git"
        self.git_out("init", "--bare", "-q", str(destination))
        command = f"git push {shlex.quote(str(destination))} main"
        text = self.hansa("lane", "target", "a", "pub", command)
        self.assertIn("outside destination the command sends to: " + str(destination.resolve()), text)
        self.assertNotIn("outside folder the command runs in", text)
        self.assertNotIn("move the files", text)
        for args in (("release", "a", "pub"), ("explain", "lane", "a")):
            self.assertIn("outside destination the command sends to: " + str(destination.resolve()), self.hansa(*args))
        # Existing cwd and script words and advice stay as they are, even alongside a push.
        script = self.tmp / "release.sh"
        script.write_text("true\n")
        text = self.hansa("lane", "target", "a", "pub", f"sh {script} && {command}")
        self.assertIn("outside file: " + str(script.resolve()), text)
        self.assertIn("move the files into the repository", text)
        text = self.hansa("lane", "target", "a", "cwd", f"cd {destination} && true")
        self.assertIn("outside folder the command runs in: " + str(destination.resolve()), text)
        self.assertIn("move the files into the repository", text)

    def test_release_push_destination_preserves_other_path_roles(self):
        from hansa import outside
        destination = self.tmp / "outside repo.git"
        destination.mkdir()
        path = str(destination.resolve())
        quoted = shlex.quote(str(destination))
        for command in (f"git push {quoted} main", f"git push --repo={quoted} main",
                        f"git -c push.default=simple push --repo {quoted} main",
                        f"git push --receive-pack pack {quoted} main", "sh -c " + shlex.quote(f"git push {quoted} main")):
            with self.subTest(command=command):
                found = outside.inspect(command, self.repo)
                self.assertIn("outside destination the command sends to: " + path, "\n".join(outside.lines(found)))
                self.assertEqual(found["outside_folders"], [path])
        for command in (f"cd {quoted} && git push {quoted} main", f"echo git push {quoted} main"):
            text = "\n".join(outside.lines(outside.inspect(command, self.repo)))
            self.assertIn("outside folder the command runs in: " + path, text)
            self.assertNotIn("outside destination", text)

        # Display classification must keep inspection's tolerance of paths that cannot be resolved.
        loop = self.tmp / "loop"
        loop.symlink_to(loop)
        self.assertEqual(outside.inspect(f"git push {loop} main", self.repo),
                         {"outside": [], "outside_folders": []})

    def test_release_push_branch_detection_requires_one_push_of_the_base(self):
        from hansa import outside
        for command, base in (
                ("git push public main;other:preview", "main;other"),
                ("git push public main\ngit push mirror main", "main"),
                ("git push public '$HANSA_RELEASE_COMMIT:preview'", "main"),
                ("git push --all public", "main"),
                ("git push public topic:preview", "main")):
            with self.subTest(command=command):
                self.assertIsNone(outside.push_branch(command, base))
        self.assertEqual(outside.push_branch('git push --repo public "$HANSA_RELEASE_COMMIT:refs/heads/preview"', "main"),
                         ("public", "preview"))

    # -- free space: the floor, and what old tasks kept (hansa/disk.py) ----------------------------------------------
    def test_push_by_address_after_merge_does_not_hold_direct_commits_already_sent(self):
        from hansa import release
        destination = self.tmp / "delivery.git"
        self.git_out("init", "--bare", "-q", "-b", "main", str(destination))
        self.recorded_after_merge(time.time() - 120, "first-landing.txt")
        direct = self.commit_in_repo("fix.txt", "direct fix\n")
        command = f"git push {shlex.quote(str(destination))} main"
        self.hansa("lane", "target", "a", "ship", command, "--after-merge", "1")
        self.assertTrue(self.page_save(lambda s: s.update(release_direct="hold"))["ok"])
        self.tick_targets("ship")
        self.hansa("release", "a", "ship", "--direct", "Send the fix")
        first = release.get(self.desk, 1)
        self.assertEqual(first["state"], "waiting")
        self.assertIn(direct, [c["sha"] for c in first["direct"]])
        self.assertTrue(release.answer(self.desk, 1, True, commit=direct, command=first["command"])["ok"])
        d = Dispatcher(self.desk)
        first = self.settle_release(d, 1)
        self.assertEqual(first["state"], "done")
        self.assertEqual(self.git_out("rev-parse", "main", cwd=destination), direct)

        landed_at = first["asked"] + 1
        head = self.recorded_after_merge(landed_at)
        with unittest.mock.patch.object(release, "now", return_value=landed_at + 120):
            [pending] = views.status(self.desk)["after_merge_waiting"]
            self.assertIn("starts when the server next looks", pending["what"])
            d.tick()
            r = self.settle_release(d, 2)
        self.assertEqual((r["state"], r["since"], r["count"], r["checked"], r["direct_count"]),
                         ("done", direct, 1, 1, 0))
        self.assertTrue(r["after_merge"])
        self.assertEqual([c["sha"] for c in r["commits"]], [head])
        self.assertEqual(self.git_out("rev-parse", "main", cwd=destination), head)

    def test_a_bare_push_stops_counting_when_only_the_setting_that_chooses_its_remote_changes(self):
        from hansa import release
        self.add_release_remote("origin")
        self.add_release_remote("mirror")
        self.with_targets(ship="git push")  # names no remote: git's settings choose it
        self.hansa("release", "a", "ship")
        waiting = release.releases(self.desk)[-1]
        self.assertEqual(waiting["state"], "waiting")
        self.tick_targets("ship")
        self.assertTrue(release.lane_listed(self.desk.settings(), "a", "ship"))
        addresses = waiting["push_to"]
        self.git_out("config", "remote.pushDefault", "mirror")  # no address changes, only which remote is used
        self.assertEqual(release.push_record(self.repo, "main")["push_to"], addresses)
        settings = "the git settings that choose where it sends (remote.*, url.*, push.* or branch.main.*) changed"
        s = self.desk.settings()
        self.assertFalse(release.lane_listed(s, "a", "ship"))
        self.assertIn(f"{settings} since the list was saved", release.tick_lapsed(s, "a", "ship"))
        [u] = public_settings(self.desk)["release_unmatched"]
        self.assertIn(f"{settings} since the list was saved", u["why"])
        said = release.answer(self.desk, waiting["id"], True, "", waiting["commit"], waiting["command"])
        self.assertFalse(said["ok"])
        v = release.get(self.desk, waiting["id"])
        self.assertEqual(v["state"], "void")
        self.assertIn(f"{settings} since it was asked", v["void"])
        self.assertIn("branch.main.*", v["void_zh"])
        self.git_out("config", "--unset", "remote.pushDefault")  # as it was when ticked: the tick counts again
        s = self.desk.settings()
        self.assertTrue(release.lane_listed(s, "a", "ship"))
        self.assertEqual(public_settings(self.desk)["release_unmatched"], [])

    def test_a_bare_push_pointed_elsewhere_after_a_release_counts_and_scans_every_commit(self):
        from hansa import release
        self.add_release_remote("origin")
        old = self.commit_in_repo("old.txt", "private falcon\n")
        self.with_targets(ship="git push")  # names no remote
        self.hansa("release", "a", "ship")
        first = release.releases(self.desk)[-1]
        self.assertEqual((first["commit"], set(first["push_to"])), (old, {"origin"}))
        release.change(self.desk, first["id"], lambda x: {"state": "done", "ended": now()})  # it went out
        self.commit_in_repo("new.txt", "clean\n")
        self.git_out("remote", "set-url", "origin", str(self.other_server()))
        self.forbid("falcon")
        said = self.refused("release", "a", "ship")
        self.assertIn("old.txt: private falcon", said)  # sent before, but not to this address
        r = release.releases(self.desk)[-1]
        every = int(self.git_out("rev-list", "--count", "main"))
        self.assertGreater(every, 2)
        self.assertEqual((r["state"], r["count"], r["checked"], r["since"]), ("forbidden", every, every, ""))

    def test_legacy_approved_release_is_rescanned_for_its_changed_push_command(self):
        from hansa import release
        self.add_release_remote("mirror")
        self.add_release_remote("public")
        self.git_out("push", "-q", "public", "main")
        head = self.commit_in_repo("note.txt", "private falcon\n")
        self.with_targets(ship="git push mirror main")
        self.tick_targets("ship")
        self.hansa("release", "a", "ship")
        self.assertEqual(self.settle_release(Dispatcher(self.desk), 1)["state"], "done")
        self.with_targets(ship="git push public main")
        self.hansa("release", "a", "ship")
        r = release.change(self.desk, 2, lambda _: {"previous_release": None, "push_destination": None,
            "since": head, "since_release": 1, "count": 0, "checked": 0, "scanned": "old-scan"})
        self.assertTrue(release.answer(self.desk, 2, True, commit=head, command=r["command"])["ok"])
        self.forbid("falcon")
        process = release.start(self.desk, 2)
        if process is not None:
            process.wait(timeout=30)
            release.finish(self.desk, 2)
        self.assertIsNone(process)
        r = release.get(self.desk, 2)
        self.assertEqual((r["state"], r["checked"], r["hits"][0]["where"]), ("forbidden", 1, "note.txt"))

    # -- fixed targets, and the forbidden-word scan without the desk lock -------------------------------------------
    def test_header_says_how_many_alerts_the_hourly_limit_holds_and_until_when_in_both_languages(self):
        until = 1793000000
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(until))
        for language in ("en", "zh"):
            with self.subTest(language=language):
                [page] = self.interactive_header(language, alert_held={"count": 3, "until": until})["snapshots"]
                said = (f"3 alerts held by the hourly limit until {stamp}" if language == "en"
                        else f"3 条提醒因每小时上限暂缓，到 {stamp} 一起发出")
                self.assertEqual(page["text"], said)  # a warning: in view, steadily
                self.assertEqual((page["tone"], page["dot"]), ("warn", "warn"))
                self.assertEqual(page["parts"][0], {"text": said, "tone": "warn", "warning": True})
                [page] = self.interactive_header(language, alert_held={"count": 1, "until": until})["snapshots"]
                self.assertTrue(page["text"].startswith("1 alert held" if language == "en" else "1 条提醒"))
                [page] = self.interactive_header(language, alert_held=None)["snapshots"]
                self.assertEqual(page["dot"], "muted")

    # -- release targets (hansa lane target; hansa release L TARGET) ---------------------------------------------
    def test_documented_github_watch_retries_absent_runs_and_network_errors_for_the_pushed_commit(self):
        from hansa import release
        guide = (Path(__file__).resolve().parent.parent / "docs" / "releases.md").read_text()
        example = guide.split("### Watching CI after a push", 1)[1].split("```sh\n", 1)[1].split("```", 1)[0]
        args = shlex.split(example)
        self.assertEqual(args[:6], ["hansa", "lane", "target", "L", "NAME", "--watch"])
        calls = self.tmp / "gh-calls.json"
        scenario = self.tmp / "gh-scenario.json"
        clock = self.tmp / "gh-clock"
        fake = self.tmp / "bin" / "gh"
        fake.write_text(f'''#!{sys.executable}
import json, pathlib, sys
p = pathlib.Path({str(calls)!r})
calls = json.loads(p.read_text()) if p.exists() else []
calls.append(sys.argv[1:])
p.write_text(json.dumps(calls))
command = " ".join(sys.argv[1:3])
steps = json.loads(pathlib.Path({str(scenario)!r}).read_text())[command]
step = steps[min(sum(1 for c in calls if " ".join(c[:2]) == command), len(steps)) - 1]
if step == "network":
    print("network unavailable", file=sys.stderr)
    sys.exit(1)
if step == "empty":
    sys.exit(0)
if step == "42":
    print("42")
elif command == "run watch":
    sys.exit(0)  # without --exit-status gh ends 0 once the run ends, whatever its conclusion
else:
    print("" if step == "running" else step)
''')
        fake.chmod(0o755)
        # Retry immediately in the fixture; the example itself keeps its ten-second poll interval.
        fake_sleep = self.tmp / "bin" / "sleep"
        fake_sleep.write_text(f"#!/bin/sh\nn=$(cat {shlex.quote(str(clock))} 2>/dev/null || echo 0)\n"
                              f"echo $(( n + 1 )) > {shlex.quote(str(clock))}\n")
        fake_sleep.chmod(0o755)
        fake_date = self.tmp / "bin" / "date"  # the five-minute wait passes in the fixture without real waiting
        fake_date.write_text(f"#!/bin/sh\nn=$(cat {shlex.quote(str(clock))} 2>/dev/null || echo 0)\n"
                             f"echo $(( 1000000 + n * 10 ))\n")
        fake_date.chmod(0o755)
        self.with_targets(push="true")
        self.hansa("lane", "target", "a", "push", *args[5:])
        self.tick_targets("push")
        d = Dispatcher(self.desk)

        def prepare(rid, lists, watches, views):
            """Have the fake gh do these, in turn, for the next release's run list, watch and view calls."""
            calls.unlink(missing_ok=True)
            clock.write_text("0")
            scenario.write_text(json.dumps({"run list": lists, "run watch": watches, "run view": views}))
            self.hansa("release", "a", "push")
            self.assertTrue(release.get(self.desk, rid))

        def log_of(rid):
            return (release.log_dir(self.desk) / f"{rid}.watch.log").read_text()

        def recorded():
            return json.loads(calls.read_text()) if calls.exists() else []

        with self.subTest("the run appears at once and ends in success"):
            prepare(1, ["42"], ["success"], ["success"])
            w = self.settle_watch(d, 1)
            self.assertEqual((w["state"], w["exit"]), ("passed", 0))

        with self.subTest("the run ends in failure"):
            prepare(2, ["42"], ["failure"], ["failure"])
            w = self.settle_watch(d, 2)
            self.assertEqual(w["state"], "failed")
            self.assertNotEqual(w["exit"], 0)
            self.assertIn("failure", log_of(2))

        with self.subTest("one network error while the run is going, then the run ends in success"):
            prepare(3, ["42"], ["network", "success"], ["success"])
            w = self.settle_watch(d, 3)
            self.assertEqual((w["state"], w["exit"]), ("passed", 0))
            watched = [c for c in recorded() if c[:2] == ["run", "watch"]]
            self.assertEqual([c[:3] for c in watched], [["run", "watch", "42"]] * 2)

        with self.subTest("a network error, then nothing, then the run while it appears (as before)"):
            prepare(4, ["network", "empty", "42"], ["failure"], ["failure"])
            w = self.settle_watch(d, 4)
            self.assertEqual(w["state"], "failed")
            self.assertNotEqual(w["exit"], 0)
            self.assertIn("failure", log_of(4))
            sha = release.get(self.desk, 4)["commit"]
            listed = [c for c in recorded() if c[:2] == ["run", "list"]]
            self.assertEqual(len(listed), 3)
            self.assertTrue(all(c[c.index("--commit") + 1] == sha for c in listed))
            self.assertEqual([c[:3] for c in recorded() if c[:2] == ["run", "watch"]],
                             [["run", "watch", "42"]])

        with self.subTest("no run within five minutes"):
            prepare(5, ["empty"], ["success"], ["success"])
            w = self.settle_watch(d, 5)
            self.assertEqual((w["state"], w["exit"]), ("failed", 1))
            self.assertIn("No CI run appeared within five minutes", log_of(5))
            seen = recorded()
            self.assertTrue(seen)
            self.assertTrue(all(c[:2] == ["run", "list"] for c in seen))

        with self.subTest("a network error reading the conclusion, then it succeeds"):
            prepare(6, ["42"], ["success"], ["network", "success"])
            w = self.settle_watch(d, 6)
            self.assertEqual((w["state"], w["exit"]), ("passed", 0))
            viewed = [c for c in recorded() if c[:2] == ["run", "view"]]
            self.assertEqual([c[:3] for c in viewed], [["run", "view", "42"]] * 2)

    def test_plan_upgrade_is_recorded_as_one_capped_quoted_message_in_posts_alerts_and_status(self):
        out = self.alert_fake()
        raw = 'Upgrade "Plus" at https://example.invalid/plan\n\x1b[2K · next: details '
        plan = raw + "x" * (2000 - len(raw))
        answer = {"type": "result", "is_error": True, "api_error_status": 402, "plan_upgrade": plan}
        fake = self.tmp / "adapter"
        fake.write_text(f"#!{sys.executable}\nprint({json.dumps(answer)!r})\n")
        fake.chmod(0o755)
        os.environ["HANSA_CLAUDE"] = str(fake)
        start = r'"Upgrade \"Plus\" at https://example.invalid/plan\n\x1b[2K - next\x3a details '
        quoted = start + "x" * (158 - len(start)) + '…"'
        labelled = "provider message " + quoted
        self.assertIn(labelled, self.hansa("ping", "claude"))
        st = self.desk.provider_state()["claude"]
        self.assertEqual((st["credit_plan"], st["reason"]), (quoted, labelled))
        [event] = self.events("provider_credit")
        self.assertEqual(event["plan"], quoted)
        [post] = notify.items_for(self.desk, [event], {})
        [queued] = alert.queued(self.desk)
        self.assertIn(f"服务商消息 {quoted}", queued["translations"]["zh"])
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        [sent] = self.alerted(out)
        status = next(x for x in self.hansa("status").splitlines() if "its plan is upgraded" in x)
        self.assertTrue(post["line"].endswith("it rests until you say on the page that its plan is upgraded"))
        for shown in (post["line"], sent["text"], status):
            self.assertIn(labelled, shown)
            self.assertEqual(len(shown.splitlines()), 1)
            self.assertNotIn("\x1b", shown)
            self.assertNotIn("next:", shown)

    # -- the principal's alert command (hansa/alert.py) ------------------------------------------------------------
    def test_alert_channels_command_only_keeps_command_behavior(self):
        from hansa import alert
        out = self.alert_fake("sys.exit(7)\n")
        self.desk.add_ask("Renew the login")
        with unittest.mock.patch.object(alert_push, "send") as bark:
            result = alert.send_due(self.desk, gather=0)
        self.assertEqual((result["ok"], result["exit"]), (False, 7))
        bark.assert_not_called()
        [sent] = self.alerted(out)
        self.assertIn("Renew the login", sent["text"])
        self.assertEqual((sent["kind"], sent["level"], sent["task"]), ("ask", "active", None))
        self.assertEqual(self.events("alert_failed")[0]["channel"], "command")
        self.assertIsNone(alert.send_due(self.desk, gather=0))  # never retry the command
        self.assertEqual(len(self.alerted(out)), 1)

    def test_alert_channels_bark_only_queues_release_without_making_a_code(self):
        from hansa import alert, release
        sender, http = self.bark_fake()
        self.with_release("true")
        with unittest.mock.patch.object(release, "new_code") as new_code, \
                unittest.mock.patch.object(alert, "run") as command:
            self.hansa("release", "a")
            self.assertEqual([x["kind"] for x in alert.queued(self.desk)], ["release_waiting"])
            self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        command.assert_not_called()
        new_code.assert_not_called()
        sender.assert_called_once()
        [request] = http.call_args.args[0]
        self.assertIn("waits for your yes on the page", request["json"]["body"])
        self.assertNotIn("code", request["json"]["body"])
        self.assertFalse(views.status(self.desk)["release_codes"])
        self.assertIn("last ok: sent", self.hansa("status"))
        self.assertEqual(len(alert._last(self.desk)["runs"]), 1)

    def test_alert_channels_both_share_one_batch_but_only_command_gets_code(self):
        from hansa import alert
        out = self.alert_fake()
        sender, http = self.bark_fake()
        self.with_release("true")
        self.hansa("release", "a")
        self.desk.add_ask("Renew the login")
        self.assertIsNone(alert.send_due(self.desk))  # the same gathering window covers both channels
        sender.assert_not_called()
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        [sent] = self.alerted(out)
        code = re.search(r"code ([A-Z0-9]{6})", sent["text"])[1]
        sender.assert_called_once()
        self.assertEqual([x["kind"] for x in sender.call_args.args[2]], ["release_waiting", "ask"])
        self.assertTrue(all(not x.get("code") for x in sender.call_args.args[2]))
        [request] = http.call_args.args[0]
        self.assertIn("Renew the login", request["json"]["body"])
        self.assertNotIn(code, request["json"]["body"])
        self.assertEqual((sent["kind"], sent["level"]), ("release_waiting,ask", "active"))
        self.assertEqual(len(alert._last(self.desk)["runs"]), 1)

    def test_alert_channels_bark_failure_does_not_change_or_notify_command(self):
        from hansa import alert
        out = self.alert_fake()
        sender, http = self.bark_fake("network")
        self.desk.add_ask("Renew the login")
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.assertTrue(alert._last(self.desk)["last"]["ok"])
        self.assertEqual(alert_bark.last_result(self.desk)["why"], "network")
        [failed] = self.events("alert_failed")
        self.assertEqual((failed["channel"], failed["why"]), ("push", "network"))
        self.assertIn("last failed: network", self.hansa("status"))
        self.assertEqual([x["kind"] for x in self.alerted(out)], ["ask"])
        self.assertEqual(alert.queued(self.desk), [])
        self.assertIsNone(alert.send_due(self.desk, gather=0))
        sender.assert_called_once()
        http.assert_called_once()  # retries belong to alert_http, never to the batch

    def test_alert_channels_hanging_command_does_not_delay_bark(self):
        from hansa import alert
        started = self.tmp / "command-started"
        self.alert_fake(f"from pathlib import Path\nPath({str(started)!r}).touch()\nimport time\ntime.sleep(60)\n")
        sender, http = self.bark_fake()
        pushed = []
        began = time.monotonic()

        def push(*args, **kwargs):
            self.soon(started.exists, timeout=10)
            pushed.append(time.monotonic() - began)
            self.assertNotIn("last", alert._last(self.desk))  # command is still running
            return [{"ok": True, "why": "sent", "status": 200, "tries": 1}]
        http.side_effect = push
        self.desk.add_ask("Renew the login")
        result = alert.send_due(self.desk, gather=0)  # the real 30-second command limit
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["limit"], 30)
        self.assertEqual(len(pushed), 1)
        self.assertLess(pushed[0], 10)
        self.assertEqual(alert_bark.last_result(self.desk)["why"], "sent")
        self.assertEqual(self.events("alert_failed")[0]["channel"], "command")

    def test_alert_channels_neither_does_not_queue_or_send(self):
        from hansa import alert
        for on, key in ((False, False), (True, False), (False, True)):
            with self.subTest(on=on, key=key):
                # a key while switching (the page refuses on without one), then the key the case asks for:
                # on with no key is a key file gone missing since
                alert_bark.save_key(self.desk, "fixture-bark-key", by="page")
                self.assertTrue(self.page_save(lambda s: s["alert_push"][0].update(on=on))["ok"])
                alert_bark.save_key(self.desk, "fixture-bark-key" if key else "", by="page")
                self.assertFalse(alert.add(self.desk, "disk", "Low disk"))
                self.assertEqual(alert.queued(self.desk), [])
                self.assertIn("no alert channel", " ".join(alert.test(self.desk)["problems"]))
                with unittest.mock.patch.object(alert_push, "send") as bark, \
                        unittest.mock.patch.object(alert, "run") as command:
                    self.assertIsNone(alert.send_due(self.desk, gather=0))
                bark.assert_not_called()
                command.assert_not_called()

    def test_alert_channels_bark_only_page_test_and_hourly_batch_limit(self):
        from hansa import alert
        sender, http = self.bark_fake()
        t = time.time()
        write_json(alert.last_file(self.desk), {"runs": [t] * alert.MOST_RUNS})
        self.assertTrue(alert.add(self.desk, "disk", "Low disk"))
        self.assertIsNone(alert.send_due(self.desk, gather=0))
        sender.assert_not_called()
        self.assertEqual(len(self.events("alert_held")), 1)
        self.assertTrue(alert.test(self.desk)["ok"])  # the principal's test bypasses the cap for the whole batch
        self.assertEqual([x["kind"] for x in sender.call_args.args[2]], ["disk", "test"])
        self.assertEqual(sender.call_args.args[3], 1)
        self.assertEqual(len(alert._last(self.desk)["runs"]), alert.MOST_RUNS + 1)

    def test_alert_channels_slow_bark_and_sender_exception_leave_command_independent(self):
        from hansa import alert
        out = self.alert_fake()
        sender, http = self.bark_fake()
        self.desk.add_ask("Renew the login")

        def push(*args, **kwargs):
            self.soon(lambda: alert._last(self.desk).get("last", {}).get("ok"), timeout=15)
            self.desk.add_ask("This belongs to the next batch")
            self.assertIsNone(alert.send_due(self.desk, gather=0))  # the whole batch still holds the one-run lock
            raise OSError("fixture-bark-device-key must never be logged")
        http.side_effect = push
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.assertEqual(len(self.alerted(out)), 1)
        self.assertEqual(alert_bark.last_result(self.desk)["why"], "network")
        self.assertNotIn("fixture-bark-device-key", self.desk.events_path.read_text())
        self.assertEqual(len(alert.queued(self.desk)), 1)

    def test_alert_channels_command_setup_failure_does_not_change_bark(self):
        from hansa import alert
        self.alert_fake()
        sender, http = self.bark_fake()
        self.desk.add_ask("Renew the login")
        with unittest.mock.patch.object(alert, "run", side_effect=OSError("fixture-bark-device-key")):
            self.assertFalse(alert.send_due(self.desk, gather=0)["ok"])
        self.assertEqual(alert_bark.last_result(self.desk)["why"], "sent")
        self.assertEqual(self.events("alert_failed")[0]["channel"], "command")
        self.assertEqual(alert.queued(self.desk), [])
        sender.assert_called_once()
        http.assert_called_once()
        self.assertNotIn("fixture-bark-device-key", self.desk.events_path.read_text())

    def test_alert_channels_bark_only_unheard_coordinator_gate(self):
        from hansa import alert
        sender, http = self.bark_fake()
        alert.unheard_check(self.desk)
        self.coordinator_task_ended("Review the work")
        at = self.events("task_finished")[0]["ts"]
        alert.unheard_check(self.desk, at + 11 * 60)
        self.assertEqual(len(self.coordinator_alerts()), 1)
        self.assertIn("no session hears", self.coordinator_alerts()[0])
        alert.unheard_check(self.desk, at + 20 * 60)
        self.assertEqual(len(self.coordinator_alerts()), 1)
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        sender.assert_called_once()

    def test_alert_channels_bark_only_follower_gates(self):
        from hansa import alert
        for case in ("inbox", "window", "review", "turn"):
            with self.subTest(case=case):
                self.coordinator_desk(f"bark-{case}", command=False, no_session_min=1, window_min=1,
                                      review_min=1, turn_min=1)
                sender, http = self.bark_fake()
                self.agents_say({"4242": "waiting" if case == "window" else "idle"})
                if case == "inbox":
                    self.follow_with_refusing_inbox(240, lambda _: False, at={
                        1: lambda: self.coordinator_task_ended("Refused work")})
                else:
                    start = float(int(time.time()))
                    changes = {0.2: lambda: self.coordinator_task_ended("Review the work")}
                    if case == "turn":
                        record = self.desk.state_dir / "coordinator-turns" / "4242.json"
                        record.parent.mkdir(exist_ok=True)
                        changes[0.5] = lambda: write_json(record, self.turn(start + 30, last_ok=start - 100))
                        changes[3] = lambda: write_json(record, self.turn(start + 180, ok=True))
                    self.follow_on_a_clock(5, start=start, at=changes)
                    self.assertGreater(self.looked_up(), 0)
                texts = self.coordinator_alerts()
                expected = {"inbox": "inbox refuses", "window": "waited on its window",
                            "review": "waited for review", "turn": "turns end with an API error"}[case]
                self.assertTrue(any(expected in x for x in texts), texts)
                if case == "turn":
                    self.assertTrue(any("works again" in x for x in texts), texts)
                after = max(x["at"] for x in alert.queued(self.desk)) + 1
                with unittest.mock.patch.object(alert, "time", unittest.mock.Mock(wraps=time, time=lambda: after)):
                    self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
                sender.assert_called_once()

    def test_push_page_has_one_settings_save_and_no_retired_bark_endpoints(self):
        from hansa import web
        with unittest.mock.patch.object(web.http.server, "ThreadingHTTPServer") as server, \
                unittest.mock.patch.object(web.threading, "Thread"):
            start_web(self.desk, "127.0.0.1", 0)
        page = object.__new__(server.call_args.args[1])
        for path in ("/api/alert/bark/key", "/api/alert/bark-test"):
            page.path = path
            data = b"{}"
            page.headers = {"Authorization": "Bearer " + self.desk.web_token(), "Host": "127.0.0.1:8765", "X-Hansa": "1",
                            "Content-Length": str(len(data))}
            page.rfile, page._send = io.BytesIO(data), unittest.mock.Mock()
            page.do_POST()
            self.assertEqual(page._send.call_args.args[0], 404)
        reply = public_settings(self.desk)
        self.assertEqual(reply["alert_push"], [])
        for key in ("alert_bark_key_set", "alert_bark_last"):
            self.assertNotIn(key, reply)
        self.assertNotIn("alert_bark", reply["settings"])
        self.assertNotIn("alert_bark", views.status(self.desk))
        from hansa import alert
        self.assertFalse(hasattr(alert, "bark_ready"))
        ui = (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text()
        for retired in ("alert_bark", "/api/alert/bark", "bark-key"):
            self.assertNotIn(retired, ui.lower())
        self.assertEqual(ui.count("function pushSection("), 1)
        self.assertEqual(ui.count("pushSection()"), 2)

    def test_alert_language_is_validated_recorded_and_principal_only(self):
        self.assertEqual(self.desk.settings()["alert_language"], "en")
        self.assertFalse(public_settings(self.desk)["alert_language_saved"])
        self.hansa("concurrency", "2")
        self.assertFalse(public_settings(self.desk)["alert_language_saved"])
        for language in ("zh", "en"):
            self.assertEqual(self.page_save(lambda s: s.update(alert_language=language)), {"ok": True, "problems": []})
            entry = [e for e in self.history_entries() if e["path"] == "alert_language"][-1]
            self.assertEqual((entry["by"], entry["new"]), ("principal", language))
            self.assertTrue(public_settings(self.desk)["alert_language_saved"])
        for bad in ("fr", "zh-CN", "", None, False, 1, [], {}):
            with self.subTest(bad=bad):
                rev = self.desk.settings_rev()
                said = self.page_save(lambda s: s.update(alert_language=bad))
                self.assertFalse(said["ok"])
                self.assertIn('alert_language must be "en" or "zh"', said["problems"])
                self.assertEqual(self.desk.settings_rev(), rev)
                s = self.desk.settings()
                s["alert_language"] = bad
                write_json(self.desk.settings_path, s)
                self.assertEqual(self.desk.settings()["alert_language"], "en")
        self.assertEqual(self.page_save(lambda s: s.update(alert_language="zh")), {"ok": True, "problems": []})
        s = self.desk.settings()
        s["alert_language"] = "en"
        self.assertEqual(self.desk.save_settings(s, by="coordinator"), [
            "alert_language is the principal's, set only on the web page (Settings); ask with hansa ask"])
        self.hansa("concurrency", "3")
        self.assertEqual(self.desk.settings()["alert_language"], "zh")
        helped = self.hansa_out("help", "alerts")
        for word in ("alert_language", "HANSA_ALERT_LEVEL", "passive", "active", "urgent"):
            self.assertIn(word, helped)

    def test_settings_saves_that_omit_alert_language_keep_the_principals_choice(self):
        def omit_language(s):
            s.pop("alert_language")
            provider = s["providers"]["claude"]
            provider["model"] = "sonnet" if provider["model"] != "sonnet" else "haiku"

        for language in ("zh", "en"):
            for by in ("page", "coordinator"):
                with self.subTest(language=language, by=by):
                    self.assertTrue(self.page_save(lambda s: s.update(alert_language=language))["ok"])
                    before = len(self.history_entries())
                    previous = self.desk.settings()["providers"]["claude"]["model"]
                    if by == "page":
                        self.assertTrue(self.page_save(omit_language)["ok"])
                    else:
                        s = self.desk.settings()
                        omit_language(s)
                        self.assertEqual(self.desk.save_settings(s, by=by), [])
                    self.assertEqual(self.desk.settings()["alert_language"], language)
                    self.assertEqual(json.loads(self.desk.settings_path.read_text())["alert_language"], language)
                    self.assertNotEqual(self.desk.settings()["providers"]["claude"]["model"], previous)
                    entries = self.history_entries()[before:]
                    self.assertEqual([e["path"] for e in entries], ["providers.claude.model"])
                    self.assertEqual(entries[0]["by"], "principal" if by == "page" else "coordinator")
        # Naming the field still changes it and records the principal's choice.
        self.assertTrue(self.page_save(lambda s: s.update(alert_language="zh"))["ok"])
        entry = [e for e in self.history_entries() if e["path"] == "alert_language"][-1]
        self.assertEqual((entry["old"], entry["new"], entry["by"]), ("en", "zh", "principal"))

    def test_settings_save_omitting_unsaved_alert_language_does_not_record_a_choice(self):
        self.assertTrue(self.page_save(lambda s: s.pop("alert_language"))["ok"])
        self.assertFalse(public_settings(self.desk)["alert_language_saved"])
        self.assertEqual(self.desk.settings()["alert_language"], "en")
        self.assertNotIn("alert_language", json.loads(self.desk.settings_path.read_text()))
        self.assertFalse([e for e in self.history_entries() if e["path"] == "alert_language"])

    def test_chinese_sandbox_alert_names_the_held_runs_and_keeps_the_reason(self):
        from hansa import alert
        out = self.alert_fake()
        self.assertTrue(self.page_save(lambda s: s.update(alert_language="zh"))["ok"])
        for kind, why, task, who, problem in (
            ("worker", "the sandbox could not start: sandbox_apply: Invalid argument", "t123",
             "工作智能体", "沙箱无法启动"),
            ("verifier", "the sandbox could not start: bwrap: permission denied", "",
             "核验者", "沙箱无法启动"),
            ("check", "reason", "t124", "检查", "沙箱无法启动"),
            (None, None, "", "运行", "沙箱无法启动"),
            ("worker", "the sandbox starts, but the deny-read list keeps nothing", "t125",
             "工作智能体", "沙箱已启动，但未通过检查"),
        ):
            with self.subTest(kind=kind, why=why, task=task):
                self.desk.event("sandbox_held", lane="a", run=kind, why=why, task=task, alert=True)
                self.assertTrue(alert.send_due(self.desk, gather=0, capped=False)["ok"])
                sent = self.alerted(out)[-1]
                self.assertEqual((sent["kind"], sent["level"]), ("sandbox", "urgent"))
                said = (why or "?").removeprefix("the sandbox could not start: ").removeprefix("the sandbox starts, but ")
                for words in ("工作线 a", f"其{who}的{problem}：「{said}」", "其工作智能体和核验者",
                              "沙箱试跑通过后会自动恢复", "修复后 hansa serve 重新启动或设置改动时会再试",
                              "下一步：告诉协调员；它可以用 hansa explain server 查明原因",
                              f"任务 {task} 暂缓" if task else "其任务暂缓", "没有失败"):
                    self.assertIn(words, sent["text"])

    def test_chinese_release_void_alert_keeps_both_execution_modes(self):
        from hansa import alert, release
        out = self.alert_fake()
        self.assertTrue(self.page_save(lambda s: s.update(alert_language="zh"))["ok"])
        self.hansa("lane", "target", "a", "default", "true")
        r = release.ask(self.desk, "a", target="default")
        alert.send_due(self.desk, gather=0)
        self.hansa("lane", "target", "a", "default", "--fixed")
        answered = release.answer(self.desk, r["id"], True, commit=r["commit"])
        self.assertIn("from a fixed checkout, or in the repository", answered["void"])
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        sent = self.alerted(out)[-1]
        self.assertEqual((sent["kind"], sent["level"]), ("release_ended", "active"))
        for words in ("作废", "工作线 a", "发布目标 default", "--fixed", "固定检出", "或在仓库里运行", "什么都没运行"):
            self.assertIn(words, sent["text"])

    @unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
    def test_alert_language_select_prefills_from_the_page_and_saves_its_choice(self):
        harness = self.tmp / "page.js"
        harness.write_text(self.PAGE_HARNESS)
        page = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
        for browser, saved, prefill in (("en", None, "en"), ("zh-CN", None, "zh"),
                                        ("zh-CN", "en", "en"), ("en", "zh", "zh")):
            with self.subTest(browser=browser, saved=saved):
                given = public_settings(self.desk)
                given["alert_language_saved"] = saved is not None
                if saved is not None:
                    given["settings"]["alert_language"] = saved
                r = subprocess.run(["node", str(harness), str(page), "alert-language", browser],
                                   input=json.dumps({"/api/settings": given}), capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)
                out = json.loads(r.stdout)
                self.assertEqual(out["before"], prefill)
                self.assertEqual(out["options"], ["en", "zh"])
                self.assertEqual(out["group"], "alerts")
                self.assertEqual(out["posted"]["settings"]["alert_language"], "zh" if prefill == "en" else "en")
                self.assertTrue(out["dirty"])

    def test_alert_kinds_and_cases_in_both_languages_with_levels(self):
        from hansa import alert, release
        out = self.alert_fake()
        self.hansa("lane", "target", "a", "default", "true")
        self.hansa("release", "a", "备注")
        alert.send_due(self.desk, gather=0)
        base = release.get(self.desk, 1)
        tid = self.desk.new_task("待审内容")
        self.desk.change(tid, lambda m: m.update(state="done", finished=100))
        me = {"session": {"pid": 4242}, "name": "desk-session"}
        seen = set()

        def check(kind, action, en, zh, level, language):
            action()
            items = alert.queued(self.desk)
            self.assertEqual([x["level"] for x in items], [level])
            self.assertTrue(alert.send_due(self.desk, gather=0, capped=False)["ok"])
            sent = self.alerted(out)[-1]
            self.assertEqual((sent["kind"], sent["level"]), (kind, level))
            self.assertIn(zh if language == "zh" else en, sent["text"])
            self.assertIn(f"{'工作台' if language == 'zh' else 'desk'} {self.desk.root.parent.name}/{self.desk.root.name}",
                          sent["text"])
            self.assertLessEqual(len(sent["text"]), 1000)
            seen.add(kind)

        for language in ("en", "zh"):
            self.assertTrue(self.page_save(lambda s: s.update(alert_language=language))["ok"])
            rows = [
                ("release_waiting", "release_waits", {"state": "waiting", "direct_count": 1},
                 "1 direct commit(s)", "直接提交：1 个", "active"),

                ("release_ended", "release_ended", {"state": "done", "ended": 100, "seconds": 2},
                 "(exit 0, 2 s)", "完成（退出码 0，2 秒）", "passive"),
                ("release_ended", "release_ended", {"state": "done", "ended": 100, "seconds": 2,
                 "stop_late": True, "stop_asked": 99, "stopped_by": "coordinator"},
                 "came after its command had ended", "它的命令已经结束了", "passive"),
                ("release_ended", "release_ended", {"state": "failed", "ended": 100, "exit": 4, "problem": "problem"},
                 "(exit 4): problem", "失败（退出码 4）：problem", "active"),
                ("release_ended", "release_ended", {"state": "failed", "ended": 100},
                 "FAILED", "失败", "active"),
                ("release_ended", "release_void", {"state": "void", "void": "changed", "void_zh": "已改动"},
                 "void: changed; nothing was run", "作废：已改动；什么都没运行", "active"),
                ("release_ended", "release_forbidden", {"state": "forbidden", "hits": [{"kind": "word"}]},
                 "what goes out holds words", "要发出去的内容里有禁词", "active"),
                ("release_ended", "release_forbidden", {"state": "forbidden", "hits": [{"kind": "pattern_limit"}]},
                 "1 line(s) could not be checked", "1 行无法用正则检查", "active"),
                ("release_ended", "release_forbidden", {"state": "forbidden", "hits": [{"kind": "mailbox", "commit": "abc",
                 "where": "mail.txt", "word": "a@unreserved.hansa", "line": "a@unreserved.hansa"}]},
                 "mailbox", "邮箱未使用保留的示例域名", "active"),
                ("release_stopped", "release_stopped", {"state": "stopped", "ended": 100, "stopped_by": "coordinator", "ran": True},
                 "its command had run", "命令已运行", "active"),
                ("release_stopped", "release_stopped", {"state": "stopped", "ended": 100, "stopped_by": "coordinator", "ran": False},
                 "nothing was run", "什么都没运行", "active"),
            ]
            for kind, event, changes, en, zh, level in rows:
                with self.subTest(language=language, kind=kind, changes=changes):
                    release.change(self.desk, 1, lambda r: {**base, **changes})
                    check(kind, lambda: self.desk.event(event, id=1, by="coordinator"), en, zh, level, language)
                    sent = self.alerted(out)[-1]["text"]
                    for name in ("a", "default", base["base"], base["commit"][:10]):
                        self.assertIn(name, sent)
                    if kind == "release_waiting" and changes["state"] == "waiting":
                        match = re.search(r"(?:code|一次性码) ([A-Z2-9]{6})", sent)
                        self.assertIsNotNone(match, sent)
                        for path in (alert.queue_file(self.desk), release.releases_file(self.desk)):
                            self.assertNotIn(match[1], path.read_text())
            for kind, fields, en, zh in (
                ("ask", {"id": 99}, "to-do #99 for you:", "你的待办 #99"),
                ("provider_credit", {"provider": "demo", "since": 100, "text": "provider demo: credit balance too low"},
                 "provider demo: credit balance too low", "服务商 demo：余额不足"),
                ("provider_model", {"provider": "demo", "since": 100, "model": "missing-model"},
                 "does not know model missing-model", "不认识模型 missing-model"),
                ("sandbox_held", {"lane": "a", "alert": True, "run": "worker", "why": "reason", "task": tid},
                 f"task {tid} is held, not failed", f"任务 {tid} 暂缓，没有失败"),
                ("sandbox_held", {"lane": "a", "alert": True, "run": "check", "why": "reason"},
                 "its tasks are held, not failed", "其任务暂缓，没有失败"),
                ("disk_low", {"floor": 10, "volumes": ["/volume"]}, "free space is under the floor (10 GB)", "磁盘空间低于下限（10 GB）"),
            ):
                alert_kind = {"provider_credit": "credit", "provider_model": "model",
                              "sandbox_held": "sandbox", "disk_low": "disk"}.get(kind, kind)
                with self.subTest(language=language, event=kind, fields=fields):
                    check(alert_kind, lambda: self.desk.event(kind, **fields), en, zh,
                          "active" if alert_kind == "ask" else "urgent", language)
            check("page_held", lambda: alert.page_held(self.desk, 9123), "port 9123, where it was served last time, "
                  "is held by something else", "端口 9123 被别的程序占用", "urgent", language)
            write_json(self.desk.state_dir / "heartbeat", time.time() - alert.STUCK_ALERT - 60)
            check("server_stuck", lambda: alert.stuck_check(self.desk, 0), "hansa serve has finished no round",
                  "分钟没跑完一轮", "urgent", language)
            for case, en, zh in (("inbox", "its inbox refuses posts", "收件箱已拒收"),
                                 ("window", "has waited on its window", "已在窗口上等了"),
                                 ("review", "has waited for review", "分钟待审")):
                with self.subTest(language=language, coordinator=case):
                    write_json(alert.reviews_file(self.desk), {})
                    self.desk.update(tid, state="done", finished=time.time() - 180)
                    check("coordinator", lambda: alert.from_follower(self.desk, me, {
                        "case": case, "since": time.time() - 120, "posted": time.time() - 120,
                        "count": 1, "oldest": tid, "task": tid}), en, zh, "urgent", language)
            items = [{"at": time.time() - 120, "line": tid}]
            for records, gone, en, zh in (([], False, "none has on this desk yet", "这个工作台还没有会话接收过"),
                ([{**me, "seen": 100}], True, "its session ended", "会话已结束"),
                ([{**me, "seen": 100}], False, "its session runs, but notifications were turned off", "会话仍在运行，但提醒已关闭")):
                with self.subTest(language=language, last_session=records, gone=gone), \
                        unittest.mock.patch.object(notify, "records", return_value=records), \
                        unittest.mock.patch.object(notify, "gone", return_value=gone):
                    check("coordinator", lambda: alert.add(self.desk, "coordinator", alert.unheard_text(self.desk, items, time.time()),
                          zh=alert.unheard_text(self.desk, items, time.time(), zh=True)), en, zh, "urgent", language)
            self.assertTrue(alert.test(self.desk)["ok"])
            self.assertEqual(self.alerted(out)[-1]["level"], "active")
            self.assertIn("测试提醒" if language == "zh" else "a test alert from the page", self.alerted(out)[-1]["text"])
            seen.add("test")
        self.assertEqual(seen, set(alert.KINDS))

    def test_release_alert_description_is_kept_from_the_asking(self):
        from hansa import alert, release
        out = self.alert_fake()
        for language in ("en", "zh"):
            self.assertTrue(self.page_save(lambda s: s.update(alert_language=language))["ok"])
            self.hansa("lane", "target", "a", "default", "true", "--about", "Original description")
            self.hansa("release", "a")
            rid = release.releases(self.desk)[-1]["id"]
            self.hansa("lane", "target", "a", "default", "--about", "Changed description")
            self.assertEqual(release.get(self.desk, rid)["about"], "Original description")
            self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
            text = self.alerted(out)[-1]["text"]
            self.assertIn(" · Original description · ", text)
            self.assertTrue(text.startswith("[hansa] " + ("工作台 " if language == "zh" else "desk ")))
            self.assertLess(text.index("一次性码" if language == "zh" else "code "), text.index("Original description"))
            self.assertNotIn("Changed description", text)
            release.void(self.desk, rid, "finished")
            alert.send_due(self.desk, gather=0)
            self.assertIn(" · Original description", self.alerted(out)[-1]["text"])

    def test_long_alert_batch_keeps_every_start_with_urgent_first(self):
        from hansa import alert
        out = self.alert_fake()
        _, http = self.bark_fake()
        for language in ("en", "zh"):
            with self.subTest(language=language):
                self.assertTrue(self.page_save(lambda s: s.update(alert_language=language))["ok"])
                for n in range(1, 4):
                    self.desk.add_ask(f"Question {n}: " + "long text " * 45)
                self.desk.event("disk_low", floor=10, volumes=["/volume"])
                self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
                command = self.alerted(out)[-1]["text"]
                body = http.call_args.args[0][0]["json"]["body"]
                for text in (command, body):
                    self.assertLessEqual(len(text), alert.MOST_TEXT)
                    self.assertIn("4 条提醒" if language == "zh" else "4 alerts", text)
                    lines = text.splitlines()[1:]
                    self.assertEqual(len(lines), 4)
                    self.assertIn("磁盘空间" if language == "zh" else "free space", lines[0])
                    for n, line in enumerate(lines[1:], 1):
                        self.assertIn(f"Question {n}:", line)

        text = alert.text_of(self.desk, [
            {"kind": "release_waiting", "text": "release #7 code K7P3QX: answer " + "x" * 900,
             "code": "K7P3QX", "release": 7},
            {"kind": "ask", "text": "to-do #9: " + "y" * 900},
            {"kind": "disk", "text": "free space warning"}])
        self.assertEqual(len(text), 1000)
        self.assertIn("#7 一次性码 K7P3QX", text.splitlines()[0])
        self.assertEqual(text.splitlines()[1], "- free space warning")
        self.assertTrue(text.splitlines()[2].startswith("- release #7 code K7P3QX: answer"))
        self.assertTrue(text.splitlines()[3].startswith("- to-do #9:"))

    def test_long_alert_batches_keep_steps_and_crowded_summaries_on_both_channels(self):
        out = self.alert_fake()
        _, http = self.bark_fake()
        for language, step in (("en", " · next: ask the coordinator to review t0001"),
                               ("zh", " · 下一步：让协调员审阅 t0001")):
            self.assertTrue(self.page_save(lambda s: s.update(alert_language=language))["ok"])
            for count in (3, 300):
                with self.subTest(language=language, count=count):
                    for i in range(count):
                        self.assertTrue(alert.add(self.desk, "coordinator", f"session {i}: " + "detail " * 100 + step))
                    self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
                    for text in (self.alerted(out)[-1]["text"], http.call_args.args[0][0]["json"]["body"]):
                        self.assertLessEqual(len(text), alert.MOST_TEXT)
                        lines = text.splitlines()[1:]
                        if count == 3:
                            self.assertEqual(len(lines), count)
                            for line in lines:
                                self.assertIn("…", line)
                                self.assertTrue(line.endswith(step), line)
                        else:
                            self.assertIn("hansa status", lines[-1])
                            self.assertIn(str(count - len(lines) + 1), lines[-1])
                            for i, line in enumerate(lines[:-1]):
                                self.assertTrue(line.startswith(f"- session {i}:"), line)
                                self.assertGreaterEqual(len(line[2:]), 60)
                    self.assertEqual(alert.queued(self.desk), [])

    def test_failed_code_alert_says_it_may_not_have_reached_the_principal(self):
        from hansa import alert, release
        self.with_release("true")
        self.assertTrue(self.page_save(lambda s: s.update(alert={"command": "exit 7"}))["ok"])
        self.hansa("release", "a")
        self.assertFalse(alert.send_due(self.desk, gather=0)["ok"])
        self.assertIn("alert command FAILED", self.hansa("status"))
        row = release.page_rows(self.desk, self.desk.settings())[0]
        self.assertNotIn("went out", row["code"])
        self.assertIn("alert carrying its one-time code", row["code"])
        self.assertIn("may not have reached", row["code"])
        self.assertIn("page", row["code"])
        self.assertIn("可能没有送达", row["code_zh"])
        self.assertIn("网页", row["code_zh"])
        # The failed batch stays consumed, including its code-bearing alert.
        self.assertEqual(alert.queued(self.desk), [])
        self.assertIsNone(alert.send_due(self.desk, gather=0))
        failed_code = release.get(self.desk, 1)["code"]
        self.assertTrue(self.page_save(lambda s: s.update(alert={"command": "true"}))["ok"])
        self.assertTrue(alert.test(self.desk)["ok"])
        self.assertEqual(release.get(self.desk, 1)["code"], failed_code)
        self.assertEqual(release.page_rows(self.desk, self.desk.settings())[0]["code"], row["code"])
        self.assertEqual(views.status(self.desk)["alert_failed"], "")
        self.assertNotIn("alert command FAILED", self.hansa("status"))

    def test_alert_batch_uses_the_highest_level_and_current_language(self):
        from hansa import alert, release
        out = self.alert_fake()
        self.with_release("true")
        self.hansa("release", "a")
        write_json(alert.queue_file(self.desk), [])
        release.change(self.desk, 1, lambda r: {"state": "done", "ended": 100, "seconds": 1})
        self.desk.event("release_ended", id=1)
        self.desk.event("disk_low", floor=10, volumes=[])
        self.assertEqual([x["level"] for x in alert.queued(self.desk)], ["passive", "urgent"])
        self.assertTrue(self.page_save(lambda s: s.update(alert_language="zh"))["ok"])
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        sent = self.alerted(out)[-1]
        self.assertEqual((sent["kind"], sent["level"]), ("release_ended,disk", "urgent"))
        self.assertIn("2 条提醒", sent["text"])
        self.assertIn("完成（退出码 0", sent["text"])
        self.assertIn("磁盘空间低于下限", sent["text"])
        text = alert.text_of(self.desk, [{"text": "长" * 1100, "release": 1, "code": "AB3DE9"},
                                         {"text": "另一条"}], held=2)
        self.assertIn("#1 一次性码 AB3DE9", text.splitlines()[0])
        self.assertIn("每小时最多 20 次，2 条提醒因此暂缓", text)
        self.assertEqual(len(text), 1000)
        self.assertTrue(text.splitlines()[1].endswith("…"))
        self.assertEqual(text.splitlines()[2], "- 另一条")

    def test_the_alert_command_is_the_principals_alone(self):
        from hansa import alert
        self.assertEqual(self.desk.settings()["alert"], {"command": ""})
        self.assertIn("no alert command is set", self.hansa("explain"))
        self.assertFalse(alert.add(self.desk, "ask", "nothing set"))  # no command: nothing queued
        self.assertEqual(alert.queued(self.desk), [])
        # no command of the coordinator's sets, changes or clears it
        s = self.desk.settings()
        s["alert"] = {"command": "echo hi"}
        said = self.desk.save_settings(s, by="coordinator")
        self.assertTrue(any("alert" in x and "principal's" in x for x in said), said)
        self.assertEqual(self.desk.settings()["alert"], {"command": ""})
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as e:
            main(["--desk", str(self.desk.root), "lane", "set", "a", "alert", "echo hi"])
        self.assertEqual(e.exception.code, 2)
        with unittest.mock.patch("hansa.cli.cmd_help") as helped:
            main(["help"])
        field = next(x for x in helped.call_args[0][0].lane_commands["set"]._actions if x.dest == "field")
        self.assertNotIn("alert", field.choices)  # lane set has nothing like it
        self.assertIn("alert", err.getvalue())
        # the page's save is the only way, and it records who saved it and when
        before = time.time()
        out = self.alert_fake()
        saved = self.desk.settings()["alert"]
        self.assertEqual(saved["by"], "page")
        self.assertGreaterEqual(saved["at"], before - 1)
        self.assertEqual(json.loads(self.desk.settings_path.read_text())["alert"], saved)
        for change in ({"command": "echo other"}, {"command": ""}):
            s = self.desk.settings()
            s["alert"] = change
            self.assertTrue(self.desk.save_settings(s, by="coordinator"))
            self.assertEqual(self.desk.settings()["alert"], saved)
        # the coordinator's own changes leave it as the page saved it
        self.hansa("lane", "set", "a", "check", "true")
        self.hansa("concurrency", "2")
        self.assertEqual(self.desk.settings()["alert"], saved)
        # a page save of something else leaves who and when as they were; what the page sends for them counts for nothing
        self.assertEqual(self.page_save(lambda s: s.update(cool_minutes=20, alert={**s["alert"], "at": 1, "by": "x"})),
                         {"ok": True, "problems": []})
        self.assertEqual(self.desk.settings()["alert"], saved)
        told = self.hansa("explain")
        self.assertIn("the principal's alert command is set", told)
        self.assertNotIn(str(out), told)
        self.assertIn("You send no alerts and cannot set it", told)
        # one line only, and no key
        self.assertFalse(self.page_save(lambda s: s.update(alert={"command": "echo a\necho b"}))["ok"])
        self.desk.write_key("demo", "sk-demo-alert-123456")
        said = self.page_save(lambda s: s.update(alert={"command": "curl -H 'x: sk-demo-alert-123456' example.org"}))
        self.assertFalse(said["ok"])
        self.assertIn("holds the key of demo", " ".join(said["problems"]))
        # the page has its field and its test button; no hansa command sends an alert
        ui = (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text()
        for x in ("alertCmd:", "alertTest:"):
            self.assertEqual(ui.count(x), 2, x)
        self.assertIn('"/api/alert/test"', ui)
        self.assertNotIn("hansa alert", self.hansa("help", "card"))
        self.assertIn("the coordinator does not send", self.hansa("help", "card"))

    def test_each_kind_of_alert_reaches_the_command_with_its_text(self):
        from hansa import alert, release
        out = self.alert_fake()
        os.environ.update(HANSA_TASK="t0099", ALERT_TEST_MINE="yes")  # hansa's own environment, without a task's mark
        # a request to the principal
        n = self.desk.add_ask("Please renew the deploy login")
        self.assertEqual(alert.send_due(self.desk, gather=0)["ok"], True)
        [a] = self.alerted(out)
        self.assertEqual(a["kind"], "ask")
        self.assertIn(f"to-do #{n} for you: Please renew the deploy login", a["text"])
        self.assertEqual((a["task"], a["mine"]), (None, "yes"))
        self.assertNotEqual(a["cwd"], str(self.desk.root))  # a folder of its own
        os.environ.pop("HANSA_TASK")
        # a release waits for the yes, and ends void
        self.hansa("lane", "target", "a", "default", "true")
        self.hansa("release", "a", "default", "first")
        alert.send_due(self.desk, gather=0)
        self.assertEqual(self.alerted(out)[-1]["kind"], "release_waiting")
        self.assertIn("release #1 (lane a, target default) · code ", self.alerted(out)[-1]["text"])
        self.assertIn("or answer on the page · main at", self.alerted(out)[-1]["text"])
        release.void(self.desk, 1, "the test says so")
        alert.send_due(self.desk, gather=0)
        self.assertEqual(self.alerted(out)[-1]["kind"], "release_ended")
        self.assertIn("void: the test says so", self.alerted(out)[-1]["text"])
        # a release that runs and ends done; one that fails
        d = Dispatcher(self.desk)
        for rid, command, end in ((2, "true", "done"), (3, "exit 4", "FAILED")):
            if command != "true":
                self.hansa("lane", "target", "a", "default", command)
            self.hansa("release", "a")
            r = release.get(self.desk, rid)
            self.assertEqual(release.answer(self.desk, rid, True, "", r["commit"], r["command"]), {"ok": True})
            self.settle_release(d, rid)
            alert.send_due(self.desk, gather=0)
            self.assertEqual(self.alerted(out)[-1]["kind"], "release_ended")
            self.assertIn(f"release #{rid} of lane a, target default (main at", self.alerted(out)[-1]["text"])
            self.assertIn(end, self.alerted(out)[-1]["text"])
        self.assertIn("(exit 4)", self.alerted(out)[-1]["text"])
        # one refused for a forbidden word
        self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["unshippable"])), {"ok": True, "problems": []})
        self.hansa("lane", "target", "a", "default", "echo unshippable")
        self.refused("release", "a")
        alert.send_due(self.desk, gather=0)
        self.assertEqual(self.alerted(out)[-1]["kind"], "release_ended")
        self.assertIn("refused: what goes out holds words", self.alerted(out)[-1]["text"])
        # hansa serve finishing no round for a long time: once, until rounds come again
        write_json(self.desk.state_dir / "heartbeat", time.time() - alert.STUCK_ALERT - 60)
        told = alert.stuck_check(self.desk, 0.0)
        self.assertTrue(told)
        self.assertEqual(alert.stuck_check(self.desk, told), told)
        alert.send_due(self.desk, gather=0)
        self.assertEqual(self.alerted(out)[-1]["kind"], "server_stuck")
        self.assertIn("hansa serve has finished no round for", self.alerted(out)[-1]["text"])
        write_json(self.desk.state_dir / "heartbeat", time.time())
        self.assertEqual(alert.stuck_check(self.desk, told), 0.0)
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.assertIn("finishing rounds again", self.alerted(out)[-1]["text"])
        self.assertEqual(self.alerted(out)[-1]["level"], "passive")
        # the page's test button
        self.assertTrue(alert.test(self.desk)["ok"])
        self.assertEqual(self.alerted(out)[-1]["kind"], "test")
        # ordinary task events are the coordinator's: no alert
        count = len(self.alerted(out))
        tid = self.desk.new_task("Add hello.txt")
        self.settle(d, tid)
        self.assertEqual(alert.queued(self.desk), [])
        self.assertIsNone(alert.send_due(self.desk, gather=0))
        self.assertEqual(len(self.alerted(out)), count)
        self.assertEqual(len(self.events("alert_sent")), count)

    def test_sandbox_alert_repeats_after_a_passing_try(self):
        from hansa import alert, run, run_sandbox
        self.alert_fake()
        tid = self.desk.new_task("Add hello.txt")
        why = "the sandbox could not start: sandbox_apply: Invalid argument"
        run.hold(self.desk, tid, "a", why, kind="worker")
        saved = read_json(self.desk.state_dir / run.SANDBOX_HELD)
        saved["lanes"]["a"]["work"].pop("told", None)  # an active hold saved before per-hold notices
        write_json(self.desk.state_dir / run.SANDBOX_HELD, saved)
        run.hold(self.desk, tid, "a", why, kind="worker")
        self.assertEqual(len([x for x in alert.queued(self.desk) if x["kind"] == "sandbox"]), 1)
        # A changed reason alerts once too, but neither reason repeats until the try passes.
        run.hold(self.desk, tid, "a", why + " again", kind="worker")
        run.hold(self.desk, tid, "a", why, kind="worker")
        self.assertEqual(len([x for x in alert.queued(self.desk) if x["kind"] == "sandbox"]), 2)
        self.assertTrue(run._hold_lane(self.desk, "b", {"why": why}))
        self.assertTrue(run._hold_lane(self.desk, "a", {"why": "repository gone"}, "start"))
        run.sandbox_clear(self.desk, "a", "start")
        with unittest.mock.patch.object(run_sandbox, "try_sandbox", return_value={"ok": True}):
            run.sandbox_guard(self.desk, "a", "worker", {}, self.repo)
        self.assertFalse(run._hold_lane(self.desk, "b", {"why": why}))
        self.assertFalse(run._hold_lane(self.desk, "a", {"why": "repository gone"}, "start"))
        run.hold(self.desk, tid, "a", why, kind="worker")
        self.assertEqual(len([x for x in alert.queued(self.desk)
                              if x["kind"] == "sandbox" and x["level"] == "urgent"]), 3)
        self.assertEqual([e["alert"] for e in self.events("sandbox_held")], [True, False, True, False, True])

    def test_disk_alert_has_one_passive_recovery_in_the_next_batch(self):
        from hansa import alert, disk
        out = self.alert_fake()
        at = 1700000000.0
        clock = lambda t: unittest.mock.patch.object(time, "time", return_value=t)
        with clock(at):
            disk.look(self.desk, self.desk.settings())  # healthy, without an earlier alert
        self.assertEqual(alert.queued(self.desk), [])
        self.free_at = {self.repo: 5 * disk.GB}
        with clock(at):
            disk.look(self.desk, self.desk.settings())
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        with clock(at + 300):
            disk.look(self.desk, self.desk.settings())  # does not move the beginning of the trouble
        self.free_at = {}
        with clock(at + 600):
            desk = Desk(self.desk.root)  # recovery may be recorded by a different process
            disk.look(desk, desk.settings())
            disk.look(desk, desk.settings())
        [item] = alert.queued(self.desk)
        self.assertEqual((item["kind"], item["level"]), ("disk", "passive"))
        self.assertIn("back over the floor", item["text"])
        for t in (at, at + 600):
            self.assertIn(time.strftime("%H:%M", time.localtime(t)), item["text"])
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        sent = self.alerted(out)[-1]
        self.assertEqual((sent["kind"], sent["level"]), ("disk", "passive"))
        self.assertEqual(len(sent["text"].splitlines()), 1)
        self.assertIsNone(alert.send_due(self.desk, gather=0))

    def test_sandbox_alert_has_one_passive_recovery_for_each_lane(self):
        from hansa import alert, run, run_sandbox
        out = self.alert_fake()
        at = 1700000000.0
        tid = self.desk.new_task("Add hello.txt")
        clock = lambda t: unittest.mock.patch.object(time, "time", return_value=t)
        with clock(at):
            run.hold(self.desk, tid, "a", "sandbox refused", kind="worker")
            run.hold(self.desk, tid, "b", "sandbox refused", kind="worker")
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        with clock(at + 300):
            run.hold(self.desk, tid, "a", "another sandbox refusal", kind="worker")
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        with clock(at + 600), unittest.mock.patch.object(run_sandbox, "try_sandbox", return_value={"ok": True}):
            run.sandbox_guard(Desk(self.desk.root), "a", "worker", {}, self.repo)
            run.sandbox_clear(self.desk, "a", "work")
        [item] = alert.queued(self.desk)
        self.assertEqual((item["kind"], item["level"]), ("sandbox", "passive"))
        self.assertIn("lane a", item["text"])
        self.assertIn("sandbox works again", item["text"])
        for t in (at, at + 600):
            self.assertIn(time.strftime("%H:%M", time.localtime(t)), item["text"])
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.assertEqual(self.alerted(out)[-1]["level"], "passive")
        with clock(at + 900):
            run.sandbox_clear(self.desk, "b", "work")
        [item] = alert.queued(self.desk)
        self.assertIn("lane b", item["text"])
        self.assertEqual(item["level"], "passive")

    def test_stuck_server_alert_has_one_passive_recovery_after_rounds_resume(self):
        from hansa import alert
        out = self.alert_fake()
        at = 1700000000.0
        heartbeat = self.desk.state_dir / "heartbeat"
        clock = lambda t: unittest.mock.patch.object(time, "time", return_value=t)
        write_json(heartbeat, at)
        with clock(at + 960):
            told = alert.stuck_check(self.desk, 0.0)
            self.assertEqual(alert.stuck_check(self.desk, told), told)
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        # A clock change without a completed round is not a recovery.
        with clock(at + 100):
            self.assertEqual(alert.stuck_check(self.desk, told), 0.0)
        self.assertEqual(alert.queued(self.desk), [])
        # A new server's lock is not a completed round either; keep the recovery across its restart.
        lock = self.desk.state_dir / "serve.lock"
        lock.write_text("")
        os.utime(lock, (at + 1000, at + 1000))
        with clock(at + 1005):
            told = alert.stuck_check(Desk(self.desk.root), 0.0)
        self.assertEqual(alert.queued(self.desk), [])
        write_json(heartbeat, at + 1200)
        with clock(at + 1205):
            told = alert.stuck_check(self.desk, told)
            self.assertEqual(told, 0.0)
            self.assertEqual(alert.stuck_check(self.desk, told), 0.0)
        [item] = alert.queued(self.desk)
        self.assertEqual((item["kind"], item["level"]), ("server_stuck", "passive"))
        self.assertIn("finishing rounds again", item["text"])
        for t in (at, at + 1200):
            self.assertIn(time.strftime("%H:%M", time.localtime(t)), item["text"])
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.assertEqual(self.alerted(out)[-1]["level"], "passive")
        # Another stretch has its own beginning and all-clear.
        with clock(at + 2160):
            told = alert.stuck_check(self.desk, told)
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        write_json(heartbeat, at + 2400)
        with clock(at + 2405):
            alert.stuck_check(self.desk, told)
        [item] = alert.queued(self.desk)
        self.assertIn(time.strftime("%H:%M", time.localtime(at + 1200)), item["text"])
        self.assertIn(time.strftime("%H:%M", time.localtime(at + 2400)), item["text"])

    def test_recovery_alerts_require_an_alert_and_forget_recovery_with_channels_off(self):
        from hansa import alert
        at = 1700000000.0
        heartbeat = self.desk.state_dir / "heartbeat"

        def problem():
            self.desk.event("disk_low", floor=10, volumes=[])
            self.desk.event("sandbox_held", lane="a", why="refused", alert=True)
            write_json(heartbeat, at)
            with unittest.mock.patch.object(time, "time", return_value=at + 960):
                return alert.stuck_check(self.desk, 0.0)

        def recover(told):
            self.desk.event("disk_ok", floor=10, volumes=[])
            self.desk.event("sandbox_ready", lane="a")
            write_json(heartbeat, at + 1200)
            with unittest.mock.patch.object(time, "time", return_value=at + 1205):
                alert.stuck_check(self.desk, told)

        told = problem()  # no channel: no start alert, so no all-clear after channels are enabled
        out = self.alert_fake()
        recover(told)
        self.assertEqual(alert.queued(self.desk), [])
        told = problem()
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.assertTrue(self.page_save(lambda s: s.update(alert={"command": ""}))["ok"])
        recover(told)  # clearing while disabled must not leave an all-clear for a later healthy look
        self.alert_fake()
        recover(0.0)
        self.assertEqual(alert.queued(self.desk), [])
        self.assertEqual(len(self.alerted(out)), 1)

    def test_recovery_alerts_follow_the_saved_language_and_share_the_next_batch(self):
        from hansa import alert
        out = self.alert_fake()
        self.desk.event("disk_low", floor=10, volumes=[])
        self.desk.event("sandbox_held", lane="a", why="refused", alert=True)
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.desk.event("disk_ok", floor=10, volumes=[])
        self.desk.event("sandbox_ready", lane="a")
        alert.add(self.desk, "test", "next batch", zh="下一批")
        self.assertTrue(self.page_save(lambda s: s.update(alert_language="zh"))["ok"])
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        sent = self.alerted(out)[-1]
        self.assertEqual((sent["kind"], sent["level"]), ("disk,sandbox,test", "active"))
        self.assertIn("磁盘空间已恢复", sent["text"])
        self.assertIn("工作线 a 的沙箱已恢复", sent["text"])
        self.assertEqual(sent["text"].count("此前故障从"), 2)
        self.assertIn("下一批", sent["text"])

    def test_the_stuck_server_alert_counts_awake_time_with_wall_clock_fallbacks(self):
        from hansa import alert
        at = 1700000000.0
        heartbeat = {"at": at, "monotonic": 1000.0}
        for case, record, wall_elapsed, mono, minutes in (
                ("sleep", heartbeat, 16 * 60, 1005.0, None),
                ("awake", heartbeat, 16 * 60, 1960.0, 16),
                ("awake and asleep", heartbeat, 32 * 60, 1960.0, 16),
                ("before reboot", heartbeat, 16 * 60, 100.0, 16),
                ("clock unavailable", heartbeat, 16 * 60, None, 16),
                ("legacy heartbeat", at, 16 * 60, 1005.0, 16)):
            with self.subTest(case=case):
                write_json(self.desk.state_dir / "heartbeat", record)
                with unittest.mock.patch.object(time, "time", return_value=at + wall_elapsed), \
                        unittest.mock.patch.object(time, "clock_gettime", return_value=mono), \
                        unittest.mock.patch.object(alert, "add") as add:
                    told = alert.stuck_check(self.desk, 0.0)
                    if minutes is None:
                        self.assertEqual(told, 0.0)
                        self.assertEqual(alert.stuck_check(self.desk, at), 0.0)
                        add.assert_not_called()
                    else:
                        self.assertEqual(told, at + wall_elapsed)
                        self.assertEqual(alert.stuck_check(self.desk, told), told)
                        add.assert_called_once()
                        self.assertEqual(add.call_args.args[:2], (self.desk, "server_stuck"))
                        self.assertIn(f"no round for {minutes} minutes", add.call_args.args[2])

    def test_an_open_todo_alert_names_the_todo_after_gathering(self):
        from hansa import alert
        out = self.alert_fake()
        n = self.desk.add_ask("Please renew the login")
        [item] = alert.queued(self.desk)
        with unittest.mock.patch.object(alert.time, "time", return_value=item["at"] + alert.GATHER + 1):
            self.assertTrue(alert.send_due(self.desk)["ok"])
        [sent] = self.alerted(out)
        self.assertEqual(sent["kind"], "ask")
        self.assertEqual(sent["text"].split(": ", 1)[1], f"to-do #{n} for you: Please renew the login")
        self.assertEqual(len(sent["text"].splitlines()), 1)

    def test_todos_closed_while_alerts_gather_send_nothing(self):
        from hansa import alert
        out = self.alert_fake()
        for count in (1, 3):
            with self.subTest(count=count):
                ids = [self.desk.add_ask(f"Already handled {i}") for i in range(count)]
                at = max(x["at"] for x in alert.queued(self.desk))
                with unittest.mock.patch.object(alert.time, "time", return_value=at + alert.GATHER - 1):
                    self.assertIsNone(alert.send_due(self.desk))
                    for n in ids:
                        self.desk.close_ask_as_coordinator(n, "Done in the conversation")
                with unittest.mock.patch.object(alert.time, "time", return_value=at + alert.GATHER + 1):
                    self.assertIsNone(alert.send_due(self.desk))
                self.assertEqual(alert.queued(self.desk), [])
                self.assertEqual(self.alerted(out), [])
                self.assertEqual(self.events("alert_sent"), [])
                self.assertFalse(alert.last_file(self.desk).exists())

    def test_closing_a_todo_after_its_alert_sends_no_more(self):
        from hansa import alert
        out = self.alert_fake()
        n = self.desk.add_ask("Please renew the login")
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.desk.close_ask_as_coordinator(n, "Renewed")
        self.assertEqual(alert.queued(self.desk), [])
        self.assertIsNone(alert.send_due(self.desk, gather=0))
        self.assertEqual(len(self.alerted(out)), 1)

    def test_omitting_a_closed_todo_preserves_release_codes_and_other_alerts(self):
        from hansa import alert, release
        out = self.alert_fake()
        n = self.desk.add_ask("Already handled")
        self.hansa("lane", "target", "a", "default", "true")
        self.hansa("release", "a")
        alert.add(self.desk, "disk", "free space warning")
        self.desk.close_ask_as_coordinator(n, "Done")
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        code = self.sent_code(1)
        [sent] = self.alerted(out)
        self.assertEqual(sent["kind"], "release_waiting,disk")
        self.assertIn("2 alerts", sent["text"])
        self.assertIn(f"#1 code {code}", sent["text"])
        self.assertIn(f"release #1 (lane a, target default) · code {code}:", sent["text"])
        self.assertIn("\n- free space warning", sent["text"])
        self.assertNotIn("Already handled", sent["text"])
        self.assertTrue(release.page_rows(self.desk, self.desk.settings())[0]["code_sent"])
        self.assertEqual(alert.queued(self.desk), [])

    def test_a_todo_without_an_id_does_not_block_other_alerts_or_release_codes(self):
        from hansa import alert, release
        out = self.alert_fake()
        n = self.desk.add_ask("Still needed")
        self.hansa("lane", "target", "a", "default", "true")
        self.hansa("release", "a")
        alert.add(self.desk, "disk", "free space warning")
        write_json(self.desk.asks_path, self.desk.asks() + [{"text": "Hand edited", "closed": now()}])
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        code = self.sent_code(1)
        [sent] = self.alerted(out)
        self.assertEqual(sent["kind"], "ask,release_waiting,disk")
        self.assertIn(f"to-do #{n} for you: Still needed", sent["text"])
        self.assertIn(f"#1 code {code}", sent["text"])
        self.assertIn("\n- free space warning", sent["text"])
        self.assertTrue(release.page_rows(self.desk, self.desk.settings())[0]["code_sent"])
        self.assertEqual(alert.queued(self.desk), [])

    def test_alerts_that_come_close_together_go_out_in_one_run_one_run_at_a_time(self):
        from hansa import alert
        out = self.alert_fake()
        self.desk.add_ask("first")
        self.desk.add_ask("second")
        self.assertIsNone(alert.send_due(self.desk))  # the last came just now: it waits for others to gather
        self.assertEqual(len(alert.queued(self.desk)), 2)
        # another run holds the lock: this one sends nothing and leaves them queued
        with open(self.desk.state_dir / "alert.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertIsNone(alert.send_due(self.desk, gather=0))
            fcntl.flock(f, fcntl.LOCK_UN)
        self.assertEqual(len(alert.queued(self.desk)), 2)
        # The oldest came well before gather, the newest within it: only the newest says when the batch may
        # go, so it waits for another alert to gather with it. The margins are wide so a slow machine, which
        # could take seconds between these lines, still measures what the test asks.
        oldest, newest = sorted(alert.queued(self.desk), key=lambda x: x["at"])
        now = time.time()
        write_json(alert.queue_file(self.desk), [{**oldest, "at": now - 100.0}, {**newest, "at": now}])
        self.assertIsNone(alert.send_due(self.desk, gather=30, most_wait=600))
        # once the newest has waited past gather, both go out in one run
        write_json(alert.queue_file(self.desk), [{**x, "at": x["at"] - 35.0} for x in alert.queued(self.desk)])
        self.assertTrue(alert.send_due(self.desk, gather=30, most_wait=600)["ok"])
        [a] = self.alerted(out)
        self.assertEqual(a["kind"], "ask")
        self.assertIn("2 alerts", a["text"])
        self.assertIn("- to-do #1 for you: first\n- to-do #2 for you: second",
                      a["text"])
        self.assertEqual(alert.queued(self.desk), [])
        # alerts that keep coming go out once the first has waited long enough
        q = [{"kind": "ask", "text": "old", "at": time.time() - alert.MOST_WAIT - 1},
             {"kind": "test", "text": "new", "at": time.time()}]
        write_json(alert.queue_file(self.desk), q)
        self.assertTrue(alert.send_due(self.desk)["ok"])
        self.assertEqual(self.alerted(out)[-1]["kind"], "ask,test")

    def test_a_failed_or_timed_out_alert_is_recorded_and_shown_and_not_retried(self):
        from hansa import alert
        self.assertEqual(self.page_save(lambda s: s.update(alert={"command": "echo no phone here; exit 3"})),
                         {"ok": True, "problems": []})
        self.assertEqual(alert.failure_line(self.desk), "")
        self.desk.add_ask("are you there")
        r = alert.send_due(self.desk, gather=0)
        self.assertEqual((r["ok"], r["exit"], r["timed_out"], r["tail"]), (False, 3, False, ["no phone here"]))
        [e] = self.events("alert_failed")
        self.assertEqual((e["exit"], e["kinds"], e["tail"]), (3, "ask", ["no phone here"]))
        shown = self.hansa("status")
        self.assertIn("alert command FAILED", shown)
        self.assertIn("(exit 3): no phone here", shown)
        self.assertEqual(alert.queued(self.desk), [])  # no retry: the next alert tries again
        self.assertIsNone(alert.send_due(self.desk, gather=0))
        # a command that takes too long is stopped
        self.assertEqual(self.page_save(lambda s: s.update(alert={"command": "echo waiting; sleep 30"})),
                         {"ok": True, "problems": []})
        self.desk.add_ask("still there?")
        t0 = time.time()
        r = alert.send_due(self.desk, gather=0, timeout=0.5)
        self.assertLess(time.time() - t0, 20)  # waiting for the thirty-second alert to finish
        self.assertEqual((r["ok"], r["timed_out"]), (False, True))
        self.assertTrue(self.events("alert_failed")[-1]["timed_out"])
        self.assertIn("timed out after", self.hansa("status"))
        # The next that goes out clears the warning; another failure starts a new one.
        self.assertEqual(self.page_save(lambda s: s.update(alert={"command": "true"})), {"ok": True, "problems": []})
        self.assertTrue(alert.test(self.desk)["ok"])
        self.assertNotIn("alert command FAILED", self.hansa("status"))
        self.assertEqual(views.status(self.desk)["alert_failed"], "")
        self.assertEqual(self.page_save(lambda s: s.update(alert={"command": "exit 9"})), {"ok": True, "problems": []})
        self.assertEqual(alert.test(self.desk)["exit"], 9)

    def test_an_alert_has_keys_removed_and_is_short(self):
        from hansa import alert
        out = self.alert_fake()
        self.desk.write_key("demo", "sk-demo-alert-987654")
        self.desk.add_ask("the login is sk-demo-alert-987654, " + "é" * 3000)
        alert.send_due(self.desk, gather=0)
        [a] = self.alerted(out)
        self.assertNotIn("sk-demo-alert", a["text"])
        self.assertIn("[key of demo]", a["text"])
        self.assertLessEqual(len(a["text"]), alert.MOST_TEXT)
        self.assertIn("é", a["text"])  # read as UTF-8
        # a key saved after an alert was queued is removed too, and so is one in what a failed run wrote
        write_json(alert.queue_file(self.desk), [{"kind": "test", "text": "new key sk-later-key-24680", "at": 0}])
        self.desk.write_key("later", "sk-later-key-24680")
        alert.send_due(self.desk, gather=0)
        self.assertIn("new key [key of later]", self.alerted(out)[-1]["text"])
        self.assertEqual(self.page_save(lambda s: s.update(alert={"command": "cat; exit 1"})), {"ok": True, "problems": []})
        write_json(alert.queue_file(self.desk), [{"kind": "test", "text": "sk-later-key-24680", "at": 0}])
        r = alert.send_due(self.desk, gather=0)
        self.assertNotIn("sk-later-key", json.dumps(r) + self.desk.events_path.read_text() + self.hansa("status"))

    def test_an_alert_queue_entry_that_cannot_be_read_is_dropped_once_and_the_others_go(self):
        from hansa import alert
        out = self.alert_fake()
        q = [{"kind": "ask", "text": "first", "at": 0}, {"kind": "ask", "text": "bad time", "at": "soon"},
             {"kind": "ask", "text": "no time"}, "not an entry", {"kind": "ask", "text": "second", "at": 1}]
        alert.queue_file(self.desk).write_text(json.dumps(q))
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.assertIn("- first\n- second", self.alerted(out)[-1]["text"])
        [e] = self.events("alert_dropped")
        self.assertEqual(e["entries"], 3)
        # text that is not UTF-8 loses no alert, and a bad entry is recorded once, not on every look
        raw = b'[{"kind": "ask", "text": "caf\xe9 \xff", "at": 0}, {"kind": "ask", "text": "x", "at": null}]'
        alert.queue_file(self.desk).write_bytes(raw)
        self.desk.add_ask("third")
        self.assertEqual(len(self.events("alert_dropped")), 2)
        self.assertEqual([x["text"] for x in alert.queued(self.desk)][-1], "to-do #1 for you: third")
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.assertIn("caf", self.alerted(out)[-1]["text"])
        self.assertIn("third", self.alerted(out)[-1]["text"])
        for _ in range(3):
            self.assertIsNone(alert.send_due(self.desk, gather=0))
        self.assertEqual(len(self.events("alert_dropped")), 2)
        self.assertEqual(self.events("alert_error"), [])
        # a whole file that is not JSON is dropped, once
        alert.queue_file(self.desk).write_bytes(b"\xff{not json")
        self.assertIsNone(alert.send_due(self.desk, gather=0))
        self.assertIsNone(alert.send_due(self.desk, gather=0))
        self.assertEqual(len(self.events("alert_dropped")), 3)

    def test_an_alert_command_that_exits_leaving_a_child_ends_with_its_own_exit(self):
        from hansa import alert
        mark, gate, gate2 = (self.tmp / x for x in ("child-done", "child-gate", "child-gate-2"))
        # The children wait for gates the test opens only after send_due returned: a send_due that waited for a
        # child could end only at its time limit (30 s here, a hang guard), so timed_out False shows it did not.
        self.addCleanup(lambda: (gate.touch(), gate2.touch()))  # no child outlives the test
        wait = "while [ ! -e {} ]; do sleep 0.05; done"
        cmd = f"({wait.format(shlex.quote(str(gate)))}; touch {shlex.quote(str(mark))}) & echo sent; exit 0"
        self.assertEqual(self.page_save(lambda s: s.update(alert={"command": cmd})), {"ok": True, "problems": []})
        self.desk.add_ask("are you there")
        r = alert.send_due(self.desk, gather=0, timeout=30)
        self.assertEqual((r["ok"], r["exit"], r["timed_out"], r["tail"]), (True, 0, False, ["sent"]))
        self.assertFalse(mark.exists())  # the child still waits at its gate
        self.assertEqual(self.events("alert_failed"), [])
        self.assertNotIn("FAILED", self.hansa("status"))
        # the same, with the child holding stdin and output and the exit code its own
        cmd2 = f"exec 3<&0; ({wait.format(shlex.quote(str(gate2)))}) <&3 & exec 3<&-; echo nope; exit 6"
        self.assertEqual(self.page_save(lambda s: s.update(alert={"command": cmd2})), {"ok": True, "problems": []})
        self.desk.add_ask("again")
        r = alert.send_due(self.desk, gather=0, timeout=30)
        self.assertEqual((r["ok"], r["exit"], r["timed_out"], r["tail"]), (False, 6, False, ["nope"]))
        # the child is left alone: only the time limit kills the group
        gate.touch()
        until(self, mark.exists, 30)

    def test_at_most_twenty_alert_runs_an_hour_and_what_is_held_back_goes_out_together(self):
        from hansa import alert
        out = self.alert_fake()
        t = time.time()
        write_json(alert.last_file(self.desk), {"runs": [t - alert.HOUR - 5] + [t - 3000 + i for i in range(alert.MOST_RUNS - 1)]})
        self.desk.add_ask("one")
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])  # the 20th run of the hour
        self.assertNotIn("held back", self.alerted(out)[-1]["text"])
        self.assertEqual(len(alert._last(self.desk)["runs"]), alert.MOST_RUNS)  # the one over an hour old is gone
        self.desk.add_ask("two")
        self.desk.add_ask("three")
        self.assertIsNone(alert.send_due(self.desk, gather=0))  # the limit holds them
        self.assertIsNone(alert.send_due(self.desk, gather=0))
        self.assertEqual(len(alert.queued(self.desk)), 2)
        self.assertEqual(len(self.events("alert_held")), 1)  # recorded once per hold
        self.assertEqual(len(self.alerted(out)), 1)
        self.desk.add_ask("four")
        # the hour frees a run: what was held goes out in one run, saying how many were held back
        rec = alert._last(self.desk)
        rec["runs"][0] = time.time() - alert.HOUR - 1
        write_json(alert.last_file(self.desk), rec)
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        a = self.alerted(out)[-1]
        self.assertIn("(3 held back by the limit of 20 runs an hour)", a["text"])
        self.assertIn("- to-do #2 for you: two", a["text"])
        self.assertIn("four", a["text"])
        self.assertEqual(alert.queued(self.desk), [])
        self.desk.add_ask("five")
        self.assertIsNone(alert.send_due(self.desk, gather=0))  # full again
        self.assertTrue(alert.test(self.desk)["ok"])  # the principal's own test press is not held
        self.assertIn("five", self.alerted(out)[-1]["text"])

    def test_a_hold_with_only_closed_todos_does_not_mark_the_next_alert_as_held(self):
        from hansa import alert
        out = self.alert_fake()
        t = time.time()
        runs = [t - 60] * alert.MOST_RUNS
        write_json(alert.last_file(self.desk), {"runs": runs})
        ids = [self.desk.add_ask(text) for text in ("Handled first", "Handled second")]
        self.assertIsNone(alert.send_due(self.desk, gather=0))
        self.assertTrue(alert._last(self.desk)["held_since"])
        for n in ids:
            self.desk.close_ask_as_coordinator(n, "Done")
        with unittest.mock.patch.object(alert.time, "time", return_value=t + alert.HOUR + 1):
            self.assertIsNone(alert.send_due(self.desk, gather=0))
            self.assertEqual(self.alerted(out), [])
            self.assertEqual(alert.queued(self.desk), [])
            self.assertEqual(self.events("alert_sent"), [])
            self.assertNotIn("held_since", alert._last(self.desk))
            self.assertEqual(alert._last(self.desk)["runs"], runs)
            alert.add(self.desk, "disk", "later free space warning")
            self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        [sent] = self.alerted(out)
        self.assertEqual(sent["kind"], "disk")
        self.assertIn("later free space warning", sent["text"])
        self.assertNotIn("held back", sent["text"])
        self.assertEqual(len(self.events("alert_sent")), 1)

    def test_release_alerts_name_the_target_and_a_tick_that_no_longer_holds_alerts_like_any_wait(self):
        from hansa import alert, release
        out = self.alert_fake()
        self.with_targets(test="true", prod=("true", {"after": "test"}))
        self.tick_targets("test")
        d = Dispatcher(self.desk)
        # a ticked target goes out without asking: no wait, but its end names it
        self.hansa("release", "a", "test")
        self.assertEqual(self.settle_release(d, 1)["state"], "done")
        alert.send_due(self.desk, gather=0)
        a = self.alerted(out)[-1]
        self.assertEqual(a["kind"], "release_ended")
        self.assertIn("release #1 of lane a, target test (main at", a["text"])
        # an approved release whose tick no longer holds goes back to waiting, and alerts like any wait
        self.hansa("release", "a", "test")
        self.assertEqual(release.get(self.desk, 2)["state"], "approved")
        self.assertEqual(alert.queued(self.desk), [])
        self.tick_targets()  # the page takes the tick away; a changed command would void the request instead
        d.tick()
        self.assertEqual(release.get(self.desk, 2)["state"], "waiting")
        alert.send_due(self.desk, gather=0)
        a = self.alerted(out)[-1]
        self.assertEqual(a["kind"], "release_waiting")
        self.assertIn("release #2 (lane a, target test) · code ", a["text"])
        self.assertIn("or answer on the page · main at", a["text"])
        # a target that was never ticked waits for the yes from the start, named
        self.hansa("release", "a", "prod")
        alert.send_due(self.desk, gather=0)
        a = self.alerted(out)[-1]
        self.assertEqual(a["kind"], "release_waiting")
        self.assertIn("release #3 (lane a, target prod) · code ", a["text"])

    def test_encrypted_bark_only_makes_a_code_in_ciphertext_with_command_wording(self):
        from hansa import alert, release
        entry, http = self.encrypted_bark_fake()
        self.hansa("lane", "target", "a", "staging", "true")
        for rid, lang in enumerate(("en", "zh"), 1):
            with self.subTest(language=lang):
                self.page_save(lambda s: s.update(alert_language=lang))
                self.hansa("release", "a", "staging")
                self.assertNotIn("code", release.get(self.desk, rid))
                self.assertTrue(all(not x.get("code") for x in alert.queued(self.desk)))
                with unittest.mock.patch.object(release, "new_code", wraps=release.new_code) as make:
                    self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
                make.assert_called_once_with(self.desk, rid)
                inside = self.decrypted_bark(http)
                code = re.search(r"(?:code |一次性码 )([A-Z2-9]{6})", inside["body"])[1]
                text = alert._release_text(self.desk, rid, True, code, zh=lang == "zh")
                self.assertEqual(inside["body"], text)
                self.assertEqual(inside["title"], alert.desk_name(self.desk))
                self.assertIn(code, inside["body"][:80])
                self.assertNotIn(code, json.dumps(http.call_args.args[0]))
                r = release.get(self.desk, rid)
                self.assertEqual(r["code"]["hash"], release._code_hash(self.desk, rid, code))
                self.assertTrue(r["code"]["sent_ok"])
                self.assertTrue(views.status(self.desk)["release_codes"])
                self.assertNotIn(code, json.dumps(views.status(self.desk)))
                self.assertEqual(release.answer(self.desk, rid, False, "later", r["commit"], r["command"]), {"ok": True})

    def test_encrypted_bark_disabled_or_plain_pushes_make_no_code(self):
        from hansa import alert, release
        entry, http = self.encrypted_bark_fake()
        alert_push.change(self.desk, [{"id": entry["id"], "on": False},
            {"address": "https://api.day.app/plain-device"},
            {"address": "https://ntfy.sh/fixture-private-topic", "secret": "tk-fixture-auth-token"}], by="page")
        self.with_release("true")
        self.hansa("release", "a")
        with unittest.mock.patch.object(release, "new_code") as make:
            self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        make.assert_not_called()
        self.assertNotIn("code", release.get(self.desk, 1))
        self.assertFalse(views.status(self.desk)["release_codes"])
        for call in http.call_args_list:
            self.assertNotIn("ciphertext", json.dumps(call.args[0]))
            self.assertIn("waits for your yes on the page", json.dumps(call.args[0]))

    def test_encrypted_bark_mixed_pushes_only_encrypting_entries_hold_the_code(self):
        from hansa import alert, release
        entry, http = self.encrypted_bark_fake()
        alert_push.change(self.desk, [{"address": "https://api.day.app/plain-device"},
            {"address": "https://ntfy.sh/fixture-private-topic"}], by="page")
        self.with_release("true")
        self.hansa("release", "a")
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        from tests.test_push_services import decrypt_bark
        payloads = [c.args[0][0] for c in http.call_args_list]
        [encrypted] = [p for p in payloads if "ciphertext" in p.get("json", {})]
        body = json.loads(decrypt_bark(encrypted["json"], "1234567890123456"))["body"]
        match = re.search(r"code ([A-Z2-9]{6})", body)
        self.assertIsNotNone(match, body)
        code = match[1]
        for request in payloads:
            self.assertNotIn(code, json.dumps(request))
            if request is not encrypted:
                self.assertIn("waits for your yes on the page", json.dumps(request))
                self.assertNotIn("code ", json.dumps(request))
        self.assertTrue(release.answer_by_code(self.desk, 1, True, code)["ok"])

    def test_encrypted_bark_and_command_share_one_code_per_release_before_sending(self):
        from hansa import alert, release
        out = self.alert_fake()
        entry, http = self.encrypted_bark_fake()
        alert_push.change(self.desk, [{"address": "https://api.day.app/second-device",
            "secret": "1234567890123456"}], by="page")
        self.with_targets(staging="true", prod="true")
        self.hansa("release", "a", "staging")
        self.hansa("release", "a", "prod")
        q = alert.queued(self.desk)
        write_json(alert.queue_file(self.desk), q + q)
        with unittest.mock.patch.object(release, "new_code", wraps=release.new_code) as make:
            self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.assertEqual(make.call_args_list, [unittest.mock.call(self.desk, 1), unittest.mock.call(self.desk, 2)])
        from tests.test_push_services import decrypt_bark
        for call in http.call_args_list:
            body = json.loads(decrypt_bark(call.args[0][0]["json"], "1234567890123456"))["body"]
            for rid in (1, 2):
                self.assertIn(f"#{rid} code {self.sent_code(rid)}", body)
        for rid in (1, 2):
            self.assertTrue(release.answer_by_code(self.desk, rid, True, self.sent_code(rid))["ok"])

    def test_an_alert_script_outside_secrets_unchanged_since_the_page_saved_it_carries_codes(self):
        from hansa import alert, release
        import hashlib
        out = self.alert_fake()
        script = (self.tmp / "alert.py").resolve()
        saved = self.desk.settings()["alert"]
        self.assertEqual([f for f in saved["outside"] if f["path"] == str(script)],
                         [{"path": str(script), "sha256": hashlib.sha256(script.read_bytes()).hexdigest()}])
        # its paths and fingerprints are part of the alert setting: the history keeps no values of them
        [entry] = [e for e in self.history_entries() if e["path"] == "alert.outside"]
        self.assertTrue(entry.get("redacted"))
        self.assertNotIn("new", entry)
        self.assertNotIn(str(script), (self.desk.state_dir / "settings-history.jsonl").read_text())
        self.with_targets(staging="true", prod="true")
        for rid, target in ((1, "staging"), (2, "prod")):  # run after run, as long as the script is as saved
            self.hansa("release", "a", target)
            self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
            self.assertTrue(release.code_live(release.get(self.desk, rid)))
            self.assertTrue(release.answer_by_code(self.desk, rid, False, self.sent_code(rid))["ok"])
        self.assertEqual(self.events("alert_error"), [])
        self.assertEqual((alert.unbound(self.desk), public_settings(self.desk)["alert_unbound"]), ("", []))
        self.assertTrue(alert.release_codes(self.desk))
        self.assertEqual(len(self.alerted(out)), 2)

    def test_an_alert_script_edited_after_the_save_gets_no_code_and_alert_error_says_why(self):
        from hansa import alert, release
        out = self.alert_fake()
        entry, http = self.encrypted_bark_fake()
        script = self.edit_alert_script().resolve()
        self.with_targets(staging="true")
        self.hansa("release", "a", "staging")
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        [sent] = self.alerted(out)
        self.assertEqual(sent["kind"], "release_waiting")
        self.assertIn("release #1", sent["text"])
        self.assertIn("on the page", sent["text"])
        self.assertIsNone(re.search(r"code [A-Z2-9]{6}", sent["text"]))
        [error] = self.events("alert_error")
        for point in ("no one-time code went through the alert command", str(script), "changed since"):
            self.assertIn(point, error["error"])
        # the Bark entry that encrypts still gets the code, and it answers
        code = re.search(r"code ([A-Z2-9]{6})", self.decrypted_bark(http)["body"])[1]
        self.assertTrue(release.code_live(release.get(self.desk, 1)))
        self.assertTrue(release.answer_by_code(self.desk, 1, True, code)["ok"])
        self.assertTrue(alert.release_codes(self.desk))
        self.assertIn(str(script), alert.unbound(self.desk))

    def test_saving_the_alert_command_again_on_the_page_lets_codes_through_it_again(self):
        from hansa import alert, release
        out = self.alert_fake()
        saved = self.desk.settings()["alert"]
        script = self.edit_alert_script().resolve()
        self.assertIn(str(script), alert.unbound(self.desk))
        # a page save of something else keeps the record as it was
        self.assertTrue(self.page_save(lambda s: s.update(cool_minutes=20))["ok"])
        self.assertEqual(self.desk.settings()["alert"], saved)
        self.assertIn(str(script), alert.unbound(self.desk))
        # the page's button sends the command alone; its Save records the files as they are now
        replies = {"/api/status": views.status(self.desk), "/api/settings": public_settings(self.desk)}
        self.assertEqual(replies["/api/settings"]["alert_unbound"][0], alert.unbound(self.desk))
        harness = self.tmp / "alert-again-page.js"
        harness.write_text(self.PAGE_HARNESS.replace("  const ticks = [];", r"""
  if (ask === "alert-again") {
    let again = null, save = null, text = "";
    walk(ids["#tab-settings"], el => {
      if (el.tag === "button" && el.textContent.startsWith("Save the alert command again")) again = el;
      if (el.tag === "button" && el.className === "primary" && el.textContent === "Save settings") save = el;
    });
    walk(ids["#tab-settings"], el => { if (el.className === "warn") text += el.textContent + "\n"; });
    if (!again || !save) throw new Error("alert again or save button missing");
    again.on.click({target:again}); await save.on.click();
    console.log(JSON.stringify({text, alert:posted.settings.alert})); return;
  }
  const ticks = [];
""", 1))
        got = subprocess.run(["node", str(harness), str(Path(cli.__file__).with_name("ui.html")), "alert-again", "en"],
                             input=json.dumps(replies), capture_output=True, text=True, timeout=60)
        self.assertEqual(got.returncode, 0, got.stderr)
        shown = json.loads(got.stdout)
        self.assertIn("No one-time release code goes through the alert command now", shown["text"])
        self.assertIn(str(script), shown["text"])
        self.assertEqual(shown["alert"], {"command": saved["command"]})
        self.assertEqual(save_from_page(self.desk, {"settings": {**self.desk.settings(), "alert": shown["alert"]}}),
                         {"ok": True, "problems": []})
        again = self.desk.settings()["alert"]
        self.assertGreaterEqual(again["at"], saved["at"])
        self.assertNotEqual(again["outside"], saved["outside"])
        self.assertEqual(alert.unbound(self.desk), "")
        self.with_targets(staging="true")
        self.hansa("release", "a", "staging")
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.assertTrue(release.answer_by_code(self.desk, 1, True, self.sent_code(1))["ok"])
        self.assertEqual(self.events("alert_error"), [])
        self.assertEqual(len(self.alerted(out)), 1)

    def test_an_alert_script_inside_secrets_is_not_recorded_and_changing_it_keeps_codes(self):
        from hansa import alert, release
        out = self.tmp / "alerts.jsonl"
        self.desk.secrets_dir.mkdir(mode=0o700, exist_ok=True)
        script = self.desk.secrets_dir / "alert.sh"
        script.write_text(f"cat >> {shlex.quote(str(out))}\n")
        self.assertTrue(self.page_save(lambda s: s.update(alert={"command": f"sh {shlex.quote(str(script))}"}))["ok"])
        self.assertNotIn("outside", self.desk.settings()["alert"])
        script.write_text(f"cat >> {shlex.quote(str(out))}\necho done >/dev/null\n")
        self.assertEqual((alert.unbound(self.desk), public_settings(self.desk)["alert_unbound"]), ("", []))
        self.with_targets(staging="true")
        self.hansa("release", "a", "staging")
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        code = re.search(r"code ([A-Z2-9]{6})", out.read_text())[1]
        self.assertTrue(release.answer_by_code(self.desk, 1, True, code)["ok"])
        self.assertEqual(self.events("alert_error"), [])

    def test_only_the_page_records_the_files_of_the_alert_command(self):
        self.alert_fake()
        saved = self.desk.settings()["alert"]
        forged = [{"path": str(self.tmp / "alert.py"), "sha256": "0" * 64}]
        for change in ({**saved, "outside": []}, {**saved, "outside": forged}, {k: v for k, v in saved.items() if k != "outside"}):
            s = self.desk.settings()
            s["alert"] = change
            said = self.desk.save_settings(s, by="coordinator")
            self.assertTrue(any("alert" in x and "principal's" in x for x in said), said)
            self.assertEqual(self.desk.settings()["alert"], saved)
        # what the page sends for it counts for nothing while the command is unchanged
        self.assertEqual(self.page_save(lambda s: s["alert"].update(outside=forged)), {"ok": True, "problems": []})
        self.assertEqual(self.desk.settings()["alert"], saved)
        # a record that is not a list of files is refused
        s = self.desk.settings()
        s["alert"] = {**saved, "outside": "not a list"}
        self.assertTrue(any("alert.outside" in str(x) for x in validate(s)))

    def test_status_and_a_code_answer_say_no_code_went_through_an_unbound_alert_command(self):
        from hansa import alert, release
        self.alert_fake()
        script = self.edit_alert_script().resolve()
        self.with_targets(staging="true")
        self.hansa("release", "a", "staging")
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.assertNotIn("code", release.get(self.desk, 1))
        self.assertFalse(alert.release_codes(self.desk))
        self.assertIn(str(script), views.status(self.desk)["alert_unbound"])
        status = self.hansa("status")
        for point in ("answers on the page only", "no code went out through the alert command",
                      "no one-time code goes through the alert command now", str(script)):
            self.assertIn(point, status)
        self.assertNotIn("no alert command is set", status)
        said = release.answer_by_code(self.desk, 1, True, "K7P3QX")
        self.assertFalse(said["ok"])
        for point in ("no code went out through the alert command", str(script), "release #1 is on the page only"):
            self.assertIn(point, said["problems"][0])
        self.assertEqual(release.get(self.desk, 1)["state"], "waiting")
        self.assertIn("No one-time code goes through the alert command now", self.hansa("explain"))

    def test_an_alert_setting_saved_before_its_files_were_recorded_carries_no_code_until_saved_again(self):
        from hansa import alert
        out = self.alert_fake()
        script = (self.tmp / "alert.py").resolve()
        raw = json.loads(self.desk.settings_path.read_text())
        raw["alert"].pop("outside")
        self.desk.settings_path.write_text(json.dumps(raw))
        self.assertIn(f"did not record the file {script}", alert.unbound(self.desk))
        self.with_targets(staging="true")
        self.hansa("release", "a", "staging")
        alert.send_due(self.desk, gather=0)
        self.assertIsNone(re.search(r"code [A-Z2-9]{6}", self.alerted(out)[-1]["text"]))
        self.assertTrue(self.page_save(lambda s: s.update(alert={"command": s["alert"]["command"]}))["ok"])
        self.assertEqual(alert.unbound(self.desk), "")
        self.assertIn(str(script), [f["path"] for f in self.desk.settings()["alert"]["outside"]])

    def test_encrypted_bark_code_creation_failure_sends_whole_batch_without_codes(self):
        from hansa import alert, release
        out = self.alert_fake()
        entry, http = self.encrypted_bark_fake()
        self.with_targets(staging="true", prod="true")
        self.hansa("release", "a", "staging")
        self.hansa("release", "a", "prod")
        queued = alert.queued(self.desk)
        new_code = release.new_code
        for language, fail_at in (("en", 1), ("en", 2), ("zh", 2)):
            with self.subTest(language=language, fail_at=fail_at):
                self.page_save(lambda s: s.update(alert_language=language))
                write_json(alert.queue_file(self.desk), queued)
                made = []

                def fail(desk, rid):
                    if rid == fail_at:
                        raise OSError("fixture releases write failed" + (f": {made[0][1]}" if made else ""))
                    code = new_code(desk, rid)
                    made.append((rid, code))
                    return code

                http.reset_mock()
                before = len(self.alerted(out))
                with unittest.mock.patch.object(release, "new_code", side_effect=fail):
                    self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
                http.assert_called_once()
                self.assertEqual(len(self.alerted(out)), before + 1)
                command = self.alerted(out)[-1]
                self.assertEqual(command["kind"], "release_waiting")
                for text in (command["text"], self.decrypted_bark(http)["body"]):
                    for rid in (1, 2):
                        self.assertIn(f"#{rid}", text)
                    self.assertEqual(text.count("网页上点头" if language == "zh" else
                                                "waits for your yes on the page"), 2)
                    self.assertNotIn("code ", text)
                    self.assertNotIn("一次性码", text)
                    for _, code in made:
                        self.assertNotIn(code, text)
                self.assertEqual(alert.queued(self.desk), [])
                self.assertIsNone(alert.send_due(self.desk, gather=0))
                self.assertIn("fixture releases write failed", self.events("alert_error")[-1]["error"])
                for rid, code in made:
                    r = release.get(self.desk, rid)
                    self.assertNotIn("hash", r["code"])
                    self.assertIn("did not go out", r["code"]["void"])
                    self.assertNotIn(code, json.dumps(self.events("alert_error")))
                    self.assertFalse(release.answer_by_code(self.desk, rid, True, code)["ok"])
                self.assertTrue(all(release.get(self.desk, rid)["state"] == "waiting" for rid in (1, 2)))

    def test_encrypted_bark_delivery_success_survives_failed_or_cut_siblings(self):
        from hansa import alert, release
        self.alert_fake("sys.exit(1)\n")
        entry, http = self.encrypted_bark_fake()
        self.with_release("true")
        for rid, (command_ok, push_ok, cut) in enumerate(((False, True, False), (True, False, False),
                (False, False, False), (False, True, True)), 1):
            with self.subTest(command_ok=command_ok, push_ok=push_ok, cut=cut):
                self.alert_fake("sys.exit(0)\n" if command_ok else "sys.exit(1)\n")
                if cut:
                    alert_push.change(self.desk, [{"address": "https://api.day.app/" + "d" * 3300,
                        "secret": "1234567890123456"}], by="page")
                http.return_value = [{"why": "sent" if push_ok else "network"}]
                self.hansa("release", "a")
                alert.send_due(self.desk, gather=0)
                code = self.sent_code(rid)
                c = release.get(self.desk, rid)["code"]
                self.assertTrue(c.get("sent"))
                self.assertEqual(c["sent_ok"], command_ok or push_ok)
                self.assertIn("hash", c)
                if cut:
                    from tests.test_push_services import decrypt_bark
                    [short] = [json.loads(decrypt_bark(call.args[0][0]["json"], "1234567890123456"))["body"]
                        for call in http.call_args_list if len(call.args[0][0]["json"]["device_key"]) == 3300]
                    self.assertNotIn(code, short)
                http.reset_mock()

    def test_encrypted_bark_failed_code_delivery_is_not_success_when_plain_push_sends(self):
        from hansa import alert, release
        entry, http = self.encrypted_bark_fake()
        alert_push.change(self.desk, [{"address": "https://api.day.app/plain-device"}], by="page")
        self.with_release("true")
        self.hansa("release", "a")
        def sending(requests, **kwargs):
            return [{"why": "network" if "ciphertext" in requests[0]["json"] else "sent"}]
        http.side_effect = sending
        self.assertFalse(alert.send_due(self.desk, gather=0)["ok"])
        c = release.get(self.desk, 1)["code"]
        self.assertTrue(c["sent"])
        self.assertFalse(c["sent_ok"])
        row = release.page_rows(self.desk, self.desk.settings())[0]
        self.assertIn("delivery reported a failure", row["code"])
        self.assertIn("提醒发送报了失败", row["code_zh"])
        self.assertNotIn("alert command", row["code"])

    def test_encrypted_bark_failed_or_cut_push_keeps_no_text_in_results_events_status_or_page(self):
        from hansa import alert, release, web
        entry, http = self.encrypted_bark_fake("network")
        cases = ("failed", "exception", "character_cut", "byte_cut", "too_big")
        self.with_targets(**{case.replace("_", "-"): "true" for case in cases})
        for rid, case in enumerate(cases, 1):
            with self.subTest(case=case):
                length = 3300 if case == "byte_cut" else 3500 if case == "too_big" else 20
                alert_push.change(self.desk, [{"id": entry["id"], "address": "https://api.day.app/" + "d" * length}], by="page")
                self.hansa("release", "a", case.replace("_", "-"))
                if case == "character_cut":
                    release.change(self.desk, rid, lambda r: {"lane": "x" * 1100})
                made = []
                original = release.new_code
                def capture(desk, id):
                    code = original(desk, id)
                    made.append(code)
                    return code
                http.side_effect = RuntimeError("private release text K7P3QX") if case == "exception" else None
                http.return_value = [{"why": "network" if case == "failed" else "sent",
                                      "body": "private release text K7P3QX", "code": "K7P3QX"}]
                # The long lane name (not on the desk, which would void the request) only stands for a long text.
                with unittest.mock.patch.object(release, "new_code", side_effect=capture), \
                        unittest.mock.patch.object(release, "stale_both", return_value=("", "")):
                    result = alert.send_due(self.desk, gather=0)
                self.assertEqual(len(made), 1)
                [code] = made
                c = release.get(self.desk, rid)["code"]
                if "cut" in case or case == "too_big":
                    self.assertNotIn("hash", c)
                    self.assertIn("did not go out", c["void"])
                else:
                    self.assertTrue(c["sent"])
                    self.assertFalse(c["sent_ok"])
                said = json.dumps([result, views.status(self.desk), web._events(self.desk, 200, ""),
                    alert_push.last_result(self.desk, entry["id"])]) + self.hansa("status")
                for private in (code, "private release text", "K7P3QX"):
                    self.assertNotIn(private, said)
                self.assertNotIn("code", alert_push.last_result(self.desk, entry["id"]))
                for f in self.desk.root.rglob("*"):
                    if f.is_file() and self.desk.secrets_dir not in f.parents:
                        self.assertNotIn(code.encode(), f.read_bytes(), f)

    def test_status_says_a_running_release_its_check_after_the_push_and_a_lane_try_are_at_work(self):
        from hansa import release, run
        self.with_targets(github=("true", {"timeout_min": 30}))
        t = time.time()
        commit = "6101f76cf8" + "0" * 30
        one = {"lane": "a", "target": "github", "commit": commit, "base": "main", "asked": t - 3600}
        ended = {**one, "state": "done", "ended": t - 3000, "watch": "./watch.sh", "watch_timeout_min": 120}
        release._write(self.desk, [
            {**one, "id": 1, "state": "running", "started": t - 4 * 60 - 5},
            {**ended, "id": 2, "watch_run": {"state": "running", "started": t - 34 * 60 - 5}},
            # a watch that ended, however it ended, is not at work
            *({**ended, "id": n, "watch_run": {"state": st, "started": t - 3000, "ended": t - 60}}
              for n, st in ((3, "passed"), (4, "failed"), (5, "timed_out"), (6, "stopped")))])
        run.write_try(self.desk, "a", {"phase": "running", "check": "fixture", "started": t - 3 * 60 - 5})
        st = views.status(self.desk)  # what hansa status --json prints and what the page polls (/api/status)
        lane_limit = self.desk.settings()["lanes"]["a"].get("timeout_min", 240)
        self.assertEqual(st["at_work"], [
            {"kind": "release", "id": 1, "lane": "a", "target": "github", "started": t - 4 * 60 - 5, "minutes": 4,
             "limit_min": 30},
            {"kind": "watch", "id": 2, "lane": "a", "target": "github", "started": t - 34 * 60 - 5, "minutes": 34,
             "limit_min": 120},
            {"kind": "try", "id": None, "lane": "a", "target": None, "started": t - 3 * 60 - 5, "minutes": 3,
             "limit_min": lane_limit}])
        self.assertEqual(next(r for r in st["releases"] if r["id"] == 1)["started"], t - 4 * 60 - 5)
        self.assertEqual(release.minutes(self.desk.settings(), release.get(self.desk, 1))[0], 30)
        text = views.status_text(st)
        rows = text.split("releases (hansa release):\n", 1)[1].splitlines()
        first = next(x for x in rows if x.startswith("  #1 "))
        for part in ("lane a target github", "6101f76cf8", "running 4 min (limit 30)"):
            self.assertIn(part, first)
        second = next(x for x in rows if x.startswith("  #2 "))
        for part in ("lane a target github", "6101f76cf8", "sent", "check after the push", "34 min (limit 120)"):
            self.assertIn(part, second)
        for n in (3, 4, 5, 6):
            self.assertFalse(any(x.startswith(f"  #{n} ") for x in rows), text)
        self.assertIn(f"held by a try (hansa lane try), running 3 min (limit {lane_limit})", text)
        # the coordinator's status line: no task runs, yet the desk is at work
        got = plugin.summary(self.desk)
        self.assertEqual(got["running"], 0)
        self.assertEqual(got["at_work"], [{"kind": "release", "id": 1, "lane": "a"},
                                          {"kind": "watch", "id": 2, "lane": "a"},
                                          {"kind": "try", "id": None, "lane": "a"}])
        # a try of the merge check: the merge check's limit
        s = self.desk.settings()
        s["lanes"]["a"]["merge_timeout_min"] = 45
        self.assertEqual(self.desk.save_settings(s, by="page"), [])
        run.write_try(self.desk, "a", {"phase": "running", "merge": True, "started": t})
        self.assertEqual(release.at_work(self.desk, self.desk.settings())[-1]["limit_min"], 45)
        # nothing at work: none listed, and the line's summary is idle again
        release._write(self.desk, [{**ended, "id": 3, "watch_run": {"state": "passed", "started": t - 3000}}])
        run.write_try(self.desk, "a", {"phase": "done", "started": t - 600, "ended": t})
        self.assertEqual(views.status(self.desk)["at_work"], [])
        self.assertEqual(plugin.summary(self.desk)["at_work"], [])
        self.assertNotIn("check after the push", views.status_text(views.status(self.desk)))

    def test_encrypted_bark_code_text_failure_after_the_code_is_made_voids_it(self):
        from hansa import alert, release
        entry, http = self.encrypted_bark_fake()
        self.with_release("true")
        self.hansa("release", "a")
        original = alert._release_text

        def fail_with_code(desk, rid, waiting, code="", zh=False):
            if code:
                raise RuntimeError("fixture text failed")
            return original(desk, rid, waiting, code, zh)
        with unittest.mock.patch.object(alert, "_release_text", side_effect=fail_with_code), \
                unittest.mock.patch.object(release, "new_code", wraps=release.new_code) as make:
            self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        make.assert_called_once_with(self.desk, 1)
        body = self.decrypted_bark(http)["body"]
        self.assertIn("waits for your yes on the page", body)
        self.assertNotIn("code ", body)
        c = release.get(self.desk, 1)["code"]
        self.assertNotIn("hash", c)  # the code the principal never received approves nothing
        self.assertIn("did not go out", c["void"])
        self.assertFalse(release.code_live(release.get(self.desk, 1)))

    def test_encrypted_bark_page_test_push_neither_creates_nor_carries_a_code(self):
        from hansa import alert, release
        entry, http = self.encrypted_bark_fake()
        self.with_release("true")
        self.hansa("release", "a")
        queued = alert.queue_file(self.desk).read_bytes()
        with unittest.mock.patch.object(release, "new_code") as make:
            self.assertEqual(alert_push.test(self.desk, entry["id"]), "sent")
        make.assert_not_called()
        self.assertNotIn("code", self.decrypted_bark(http)["body"])
        self.assertEqual(alert.queue_file(self.desk).read_bytes(), queued)
        alert.send_due(self.desk, gather=0)
        code = re.search(r"code ([A-Z2-9]{6})", self.decrypted_bark(http)["body"])[1]
        before = release.get(self.desk, 1)["code"]
        for language in ("en", "zh"):
            self.page_save(lambda s: s.update(alert_language=language))
            with unittest.mock.patch.object(release, "new_code") as make:
                self.assertEqual(alert_push.test(self.desk, entry["id"]), "sent")
            make.assert_not_called()
            body = self.decrypted_bark(http)["body"]
            self.assertIn("加密测试提醒" if language == "zh" else "an encrypted test alert", body)
            self.assertIn("密钥不同" if language == "zh" else "the two keys differ", body)
            for word in (code, "code ", "一次性码", "K7P3QX"):
                self.assertNotIn(word, body)
            self.assertEqual(release.get(self.desk, 1)["code"], before)

    def test_encrypted_bark_explain_page_flag_and_guidance_describe_both_code_channels(self):
        from hansa import alert
        entry, http = self.encrypted_bark_fake()
        self.assertTrue(views.status(self.desk)["release_codes"])
        explanation = self.hansa("explain")
        self.assertIn("one-time code", explanation.lower())
        self.assertIn("Bark entries that encrypt", explanation)
        self.assertNotIn("no release gets", explanation)
        self.alert_fake()
        self.assertIn("Bark entries that encrypt", self.hansa("explain"))
        self.assertIn("Bark entries that encrypt", self.hansa("help", "alerts"))
        self.assertIn("Bark entries that encrypt", self.hansa("help", "release-flow"))
        root = Path(hansa.__file__).parent.parent
        # the card leaves the channels to those two topics, and points the coordinator to each
        card = " ".join((root / "hansa/card.md").read_text().split())
        self.assertIn("The code is one word (dashes allowed, no spaces). More: `hansa help release-flow`", card)
        self.assertIn("More: `hansa help alerts`", card)
        # releases.md tells which channels carry codes; the service guides point to it
        self.assertIn("Bark entries that encrypt", (root / "docs/releases.md").read_text())
        alert_push.change(self.desk, [{"id": entry["id"], "on": False}], by="page")
        self.assertTrue(views.status(self.desk)["release_codes"])
        self.page_save(lambda s: s.update(alert={"command": ""}))
        self.assertFalse(views.status(self.desk)["release_codes"])

    def test_encrypted_bark_code_keeps_wrong_attempt_void_day_and_page_answer_rules(self):
        from hansa import alert, release
        entry, http = self.encrypted_bark_fake()
        self.with_targets(wrong="true", day="true", changed="true", page="true")
        for rid, target in enumerate(("wrong", "day", "changed", "page"), 1):
            self.hansa("release", "a", target)
            alert.send_due(self.desk, gather=0)
            code = re.search(r"code ([A-Z2-9]{6})", self.decrypted_bark(http)["body"])[1]
            if target == "wrong":
                wrong = "ABCDEF" if code != "ABCDEF" else "ABCDEG"
                for _ in range(3):
                    self.assertFalse(release.answer_by_code(self.desk, rid, True, wrong)["ok"])
                self.assertFalse(release.answer_by_code(self.desk, rid, True, code)["ok"])
                self.assertEqual(release.get(self.desk, rid)["code"]["wrong"], 3)
            elif target == "day":
                with unittest.mock.patch.object(release.time, "time", return_value=time.time() + release.CODE_LIFE + 1):
                    self.assertFalse(release.answer_by_code(self.desk, rid, True, code)["ok"])
            elif target == "changed":
                self.hansa("lane", "target", "a", target, "echo changed")
                self.assertFalse(release.answer_by_code(self.desk, rid, True, code)["ok"])
                self.assertEqual(release.get(self.desk, rid)["state"], "void")
                continue
            r = release.get(self.desk, rid)
            self.assertEqual(r["state"], "waiting")
            self.assertTrue(release.answer(self.desk, rid, True, "", r["commit"], r["command"])["ok"])
            self.assertFalse(release.answer_by_code(self.desk, rid, True, code)["ok"])

    # -- the one-time code of a release's alert --
    def test_duplicate_waiting_alerts_make_only_one_code_per_release_per_run(self):
        from hansa import alert, release
        out = self.alert_fake()
        self.with_targets(test="true", prod="true")
        self.hansa("release", "a", "test")
        self.hansa("release", "a", "prod")
        q = alert.queued(self.desk)
        write_json(alert.queue_file(self.desk), q + q)
        with unittest.mock.patch.object(release, "new_code", wraps=release.new_code) as make:
            self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        self.assertEqual(make.call_args_list, [unittest.mock.call(self.desk, 1), unittest.mock.call(self.desk, 2)])
        text = self.alerted(out)[-1]["text"]
        for rid in (1, 2):
            code = self.sent_code(rid)
            self.assertEqual(text.count(f"#{rid} code {code}"), 1)
            self.assertEqual(text.count(f"· code {code}:"), 1)
            self.assertTrue(release.answer_by_code(self.desk, rid, True, code)["ok"])

    def test_nonwaiting_release_alert_is_omitted_but_its_end_still_sends(self):
        from hansa import alert, release
        out = self.alert_fake()
        _, http = self.bark_fake()
        self.hansa("lane", "target", "a", "default", "true")
        for rid, state in enumerate(("approved", "refused", "void", "stopped"), 1):
            with self.subTest(state=state):
                self.hansa("release", "a")
                [q] = alert.queued(self.desk)
                r = release.get(self.desk, rid)
                if state in ("approved", "refused"):
                    self.assertTrue(release.answer(self.desk, rid, state == "approved",
                                                  commit=r["commit"], command=r["command"])["ok"])
                elif state == "void":
                    release.void(self.desk, rid, "no longer needed")
                else:
                    release.stop_release(self.desk, rid)
                with unittest.mock.patch.object(release, "new_code", wraps=release.new_code) as make:
                    result = alert.send_due(self.desk, gather=0)
                sent = self.alerted(out)[-1] if result else None
                if result:
                    self.assertNotIn(q["text"], http.call_args.args[0][0]["json"]["body"])
                # Clear approved requests before assertions so every subcase can run on the base too.
                release.void(self.desk, rid, "finished this case", states=("approved",))
                alert.send_due(self.desk, gather=0)
                make.assert_not_called()
                if state in ("approved", "refused"):
                    self.assertIsNone(result)
                else:
                    self.assertTrue(result["ok"])
                    self.assertNotIn("release_waiting", sent["kind"])
                    self.assertNotIn(q["text"], sent["text"])
                    self.assertIn(state, sent["text"])
                    self.assertNotIn("· code ", sent["text"])
                self.assertNotIn("code", release.get(self.desk, rid))

    def test_a_stale_alert_cannot_get_a_code_for_a_different_request(self):
        from hansa import alert, release
        out = self.alert_fake()
        self.hansa("lane", "target", "a", "default", "true")
        self.hansa("release", "a", "default", "original")
        release.void(self.desk, 1, "ask again")
        self.hansa("release", "a", "default", "replacement")
        self.assertEqual([r["id"] for r in release.releases(self.desk)], [1, 2])
        with unittest.mock.patch.object(release, "new_code", wraps=release.new_code) as make:
            self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        make.assert_called_once_with(self.desk, 2)
        self.assertNotIn("#1 code ", self.alerted(out)[-1]["text"])
        self.assertNotIn("original", self.alerted(out)[-1]["text"])
        self.assertIn("void: ask again", self.alerted(out)[-1]["text"])
        self.desk.event("release_waits", id=2)
        # Even a record replaced under the same ID cannot lend its code to the old queued request.
        release.change(self.desk, 2, lambda r: {"asked": r["asked"] + 1})
        with unittest.mock.patch.object(release, "new_code", wraps=release.new_code) as make:
            self.assertIsNone(alert.send_due(self.desk, gather=0))
        make.assert_not_called()
        self.assertEqual(alert.queued(self.desk), [])

    def test_a_release_code_comes_within_the_first_80_characters_of_the_alert(self):
        from hansa import alert
        out = self.alert_fake()
        name = f"{self.desk.root.parent.name}/{self.desk.root.name}"
        self.assertLessEqual(len(name), 24)  # short names, as the claim is about them
        self.with_targets(test="true", prod="true")
        # one alert: the code, then what to do with it, right after the desk's name
        self.hansa("release", "a", "test", "a note")
        alert.send_due(self.desk, gather=0)
        code = self.sent_code(1)
        text = self.alerted(out)[-1]["text"]
        self.assertIn(f"code {code}", text[:80])
        self.assertTrue(text.startswith(f"[hansa] desk {name}: release #1 (lane a, target test) · "
                                        f"code {code}: to release it, give this code to the coordinator"), text)
        self.assertIn("; note: a note", text)
        # several in one run, what was held back too: the first line gives each waiting release's number and code
        self.desk.add_ask("y" * 300)
        self.hansa("release", "a", "prod")
        self.hansa("release", "a", "test")
        t = time.time()
        write_json(alert.last_file(self.desk), {"runs": [t - 10] * alert.MOST_RUNS, "held_since": t - 5})
        alert.send_due(self.desk, gather=0, capped=False)
        codes = {rid: self.sent_code(rid) for rid in (2, 3)}
        text = self.alerted(out)[-1]["text"]
        first = text.splitlines()[0]
        self.assertRegex(first, rf"^\[hansa\] desk {re.escape(name)}: \d alerts · #")
        for rid, c in codes.items():
            self.assertIn(f"#{rid} code {c}", text[:80])
            self.assertIn(f"\n- release #{rid} (lane a, target {'prod' if rid == 2 else 'test'}) · code {c}: to release "
                          "it, give this code to the coordinator", text)
        self.assertIn("held back by the limit of 20 runs an hour)", first)
        lines = text.splitlines()[1:]  # those holding a code come first
        self.assertEqual([" · code " in x for x in lines], [True, True] + [False] * (len(lines) - 2))
        self.assertIn("- to-do #", text)

    def test_without_an_alert_command_there_is_no_code_and_the_page_answers(self):
        from hansa import alert, release
        self.hansa("lane", "target", "a", "default", "true")
        self.hansa("release", "a")
        self.assertEqual(alert.queued(self.desk), [])
        self.assertNotIn("code", release.get(self.desk, 1))
        refused = self.code_answer("yes", "1", "ABCDEF")[1]
        self.assertIn("no alert command or enabled Bark entry that encrypts, so no code is sent", refused)
        self.assertIn("approval of release #1 is on the page only", refused)
        self.assertEqual(release.get(self.desk, 1)["state"], "waiting")
        self.assertIn("answers on the page only: no alert command is set", self.hansa("status"))
        self.assertIn("no release gets a one-time code", self.hansa("explain"))
        self.assertIn("pass the code the principal said", self.code_answer("yes", "1")[1])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            main(["release", "--help"])
        self.assertIn("With no alert command or enabled Bark entry that encrypts there is no code",
                      " ".join(out.getvalue().split()))

    def test_an_alert_command_echoing_a_code_in_title_case_after_a_long_prefix_leaves_none_of_it(self):
        from hansa import alert, release, web
        self.alert_fake("print('x' * 190 + text.title()); "
                        "print(text.title().replace(' ', '-')); sys.exit(1)\n")
        self.hansa("lane", "target", "a", "default", "true")
        self.hansa("release", "a")
        result = alert.send_due(self.desk, gather=0)
        code = self.sent_code(1)
        self.assertEqual((result["ok"], result["exit"], result["tail"]), (False, 1, []))
        self.assertIn("not kept, as the alert held a one-time code", result["withheld"])
        [e] = self.events("alert_failed")
        self.assertEqual((e["exit"], e["tail"]), (1, []))
        self.assertIn("one-time code", e["withheld"])
        status = self.hansa("status")
        self.assertIn("alert command FAILED", status)
        self.assertIn("its output was not kept, as the alert held a one-time code", status)
        said = "\n".join([status, json.dumps(views.status(self.desk)), json.dumps(web._events(self.desk, 200, "")),
                          self.desk.events_path.read_text(), alert.last_file(self.desk).read_text()]).lower()
        self.assertNotIn(code.lower(), said)
        self.assertNotIn("xxxxxxxxxx", said)  # nothing of the output at all, so no cut part of a code
        # an alert without a code keeps its output as before
        self.desk.add_ask("hello there")
        result = alert.send_due(self.desk, gather=0)
        self.assertNotIn("withheld", result)
        self.assertIn("Hello-There", " ".join(result["tail"]))
        # where a code passes through text hansa keeps, it is hidden in any case and with spaces or dashes, before
        # any cut
        self.assertEqual(release.hide_codes("say Ab3-d e9 now", ["AB3DE9"]), "say [code] now")

    def test_the_alert_command_runs_in_a_folder_of_its_own_not_the_desk(self):
        from hansa import alert
        cmd = "pwd; echo kept > alert-log.txt; exit 1"
        self.assertEqual(self.page_save(lambda s: s.update(alert={"command": cmd})), {"ok": True, "problems": []})
        result = alert.test(self.desk)
        where = Path(result["tail"][0])
        self.assertNotEqual(where.resolve(), self.desk.root.resolve())
        self.assertEqual(where.resolve().parent, alert.runs_dir(self.desk).resolve())  # in secrets/, closed to agents
        self.assertFalse(where.exists())  # removed afterwards
        self.hansa("lane", "target", "a", "default", "true")
        self.hansa("release", "a")  # with a code too
        alert.send_due(self.desk, gather=0)
        self.assertEqual(list(self.desk.root.rglob("alert-log.txt")), [])

    def test_the_release_guide_and_the_page_say_the_alert_command_must_not_keep_the_alerts_text(self):
        root = Path(__file__).resolve().parent.parent
        guide = " ".join((root / "docs" / "releases.md").read_text().split())
        self.assertIn("alert command must not keep the alert's text anywhere the coordinator can read it (a "
                      "file, a log, a chat history): the code in it approves a release.", guide)
        self.assertIn("must not keep the alert's text anywhere the coordinator can read it",
                      (root / "hansa" / "ui.html").read_text())

    def test_a_killed_servers_alert_folder_is_closed_to_agents_and_swept_at_the_next_start(self):
        from hansa import alert, run
        root = Path(__file__).resolve().parent.parent
        here = self.tmp / "where.txt"
        cmd = f"pwd > {shlex.quote(str(here))}; cat > here.txt; sleep 60"
        child = subprocess.Popen([sys.executable, "-c", "import sys; from hansa import alert; from hansa.desk import Desk; "
                                  "alert.run(Desk(sys.argv[1]), sys.argv[2], 'release_waiting', 'say code AB3DE9')",
                                  str(self.desk.root), cmd], cwd=root, start_new_session=True)
        try:
            for _ in range(200):
                if here.exists() and here.read_text().strip():
                    break
                time.sleep(0.05)
            folder = Path(here.read_text().strip())
            for _ in range(200):
                if (folder / "here.txt").exists() and (folder / "here.txt").read_text():
                    break
                time.sleep(0.05)
        finally:  # the server killed: its alert thread removes nothing
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
        self.assertEqual((folder / "here.txt").read_text(), "say code AB3DE9")
        self.assertEqual(folder.resolve().parent, alert.runs_dir(self.desk).resolve())
        # in secrets/: the coordinator's rules deny reading it, and workers and verifiers too
        self.assertIn(self.desk.secrets_dir.resolve(), folder.resolve().parents)
        self.assertIn(self.desk.secrets_dir, run.desk_private(self.desk))
        self.assertIn(f"Read(//{str(self.desk.root).lstrip('/')}/secrets/**)", cli.permissions(self.desk)["deny"])
        self.assertEqual(stat.S_IMODE(self.desk.secrets_dir.stat().st_mode), 0o700)
        # the next hansa serve sweeps it as it starts
        with unittest.mock.patch("hansa.web.start_web", side_effect=RuntimeError("no page in this test")), \
                self.assertRaises(RuntimeError):
            main(["--desk", str(self.desk.root), "serve", "--port", "0"])
        self.assertFalse(folder.exists())
        self.assertEqual(list(alert.runs_dir(self.desk).iterdir()), [])

    def test_the_page_says_where_the_alert_command_runs(self):
        root = Path(__file__).resolve().parent.parent
        page = (root / "hansa" / "ui.html").read_text()
        self.assertNotIn("in the desk's folder", page)
        self.assertNotIn("在工作台文件夹里运行", page)
        self.assertIn("in a temporary folder of its own under the desk's secrets/alert-runs", page)
        self.assertIn("在工作台 secrets/alert-runs 下它自己的临时文件夹里运行", page)
        self.assertNotIn("in the desk's folder", (root / "hansa" / "alert.py").read_text())

    def test_a_timed_out_alert_names_its_real_time_limit(self):
        from hansa import alert
        self.assertEqual(self.page_save(lambda s: s.update(alert={"command": "sleep 5"})), {"ok": True, "problems": []})
        self.desk.add_ask("hello")
        result = alert.send_due(self.desk, gather=0, timeout=0.5)
        self.assertTrue(result["timed_out"])
        status = self.hansa("status")
        self.assertIn("(timed out after 0.5 s)", status)
        self.assertNotIn(f"after {alert.TIMEOUT} s", status)

    # -- the coordinator alert: what hansa posts cannot reach the coordinator's session (alert.py, notify.Watch) ------
    def test_coordinator_status_polls_without_alerts_or_pending_work(self):
        for command in (False, True):
            with self.subTest(command=command):
                self.coordinator_desk(f"session-status-{command}", command=command)
                self.agents_say({"4242": "busy"})
                start, snapshots, looked, writes = float(int(time.time())), [], [], []
                real_rows, real_write = notify.agents_rows, notify._write_record

                def rows(timeout=15):
                    looked.append(notify.time.time())
                    return real_rows(timeout)

                def write(desk, key, rec):
                    writes.append((notify.time.time(), json.loads(json.dumps(rec.get("coordinator_session")))))
                    real_write(desk, key, rec)

                def capture():
                    with unittest.mock.patch.object(up, "time", notify.time), \
                            unittest.mock.patch.object(notify, "agents_rows", side_effect=AssertionError("status looked")):
                        data = json.loads(self.hansa_out("status", "--json"))
                        self.assertEqual(data["coordinator_session"], views.status(self.desk)["coordinator_session"])
                        text = self.hansa_out("status").splitlines()
                    post = next(i for i, line in enumerate(text) if line.startswith("hansa posts to:"))
                    self.assertIn("coordinator", text[post + 1])
                    self.assertIn("desk-4242", text[post + 1])
                    snapshots.append((data["coordinator_session"], text[post + 1]))

                with unittest.mock.patch.object(notify, "agents_rows", rows), \
                        unittest.mock.patch.object(notify, "_write_record", write), \
                        unittest.mock.patch.object(notify, "_proc_gone", return_value=False):
                    self.follow_on_a_clock(6, start=start, namer=True, at={
                        0.8: capture, 1.5: lambda: self.agents_say({"4242": "waiting"}), 2.8: capture,
                        3.1: lambda: self.agents_say({"4242": "idle"}), 3.8: capture,
                        4.1: lambda: self.agents_say({"4242": "shell"}), 4.8: capture,
                        5.1: lambda: self.agents_say({"4242": "busy"}), 5.8: capture})
                self.assertEqual([s["status"] for s, _ in snapshots], ["busy", "waiting", "idle", "idle", "busy"])
                self.assertEqual([s["since"] - start for s, _ in snapshots], [10, 130, 190, 190, 310])
                for (data, text), what in zip(snapshots, ("at work", "waiting for an answer in its own window",
                                                         "idle", "idle", "at work")):
                    self.assertIn(what, text)
                    self.assertIn(time.strftime("%H:%M", time.localtime(data["since"])), text)
                    self.assertLessEqual(data["since"], data["seen"])
                    self.assertEqual(set(data), {"name", "status", "since", "seen"})
                self.assertTrue(looked and all(b - a >= notify.LOOK_EVERY for a, b in zip(looked, looked[1:])))
                changed = [t for i, (t, s) in enumerate(writes) if s and (not i or s != writes[i - 1][1])]
                self.assertTrue(changed and all(b - a >= notify.LOOK_EVERY for a, b in zip(changed, changed[1:])))
                self.assertEqual(self.coordinator_alerts(), [])

    def test_coordinator_status_shell_is_idle_without_a_review_alert(self):
        at = time.time()
        watch, me = self.coordinator_status_record("busy", at - 300)
        watch.posted(at - 240, ["A task ended"], ["t0001"])
        self.assertEqual(watch.saw(at, "shell", 1, 1), [])
        self.assertEqual(watch.first, 0)
        self.assertEqual(watch.holds(at, {"window": 1, "review": 1}), {})
        notify._write_record(self.desk, me["key"], {**me, "coordinator_session": watch.session()})
        self.assertEqual(views.status(self.desk)["coordinator_session"]["status"], "idle")
        self.assertIn("idle since", self.hansa_out("status"))

    def test_coordinator_status_wait_before_a_post_does_not_advance_the_window_alert(self):
        at = time.time()
        watch, _ = self.coordinator_status_record("waiting", at)
        self.assertEqual(watch.saw(at + 600, "waiting", 2, 0), [])
        watch.posted(at + 610, ["A task ended"])
        self.assertEqual(watch.saw(at + 660, "waiting", 2, 0), [])
        self.assertEqual(watch.session()["since"], at)
        self.assertEqual(watch.saw(at + 720, "waiting", 2, 0), [])
        [(_, alert)] = watch.saw(at + 780, "waiting", 2, 0)
        self.assertEqual(alert["since"], at + 610)
        resumed = notify.Watch(1, watch.state())
        self.assertEqual(resumed.session(), watch.session())
        self.assertEqual(resumed.saw(at + 840, "waiting", 2, 0), [])
        legacy = {k: v for k, v in watch.state().items() if k not in ("window_from", "since", "known")}
        legacy["wait_from"] = at + 610  # before this change, wait_from was only the alert's clock
        upgraded = notify.Watch(1, legacy)
        self.assertEqual(upgraded.saw(at + 840, "waiting", 2, 0), [])
        self.assertEqual(upgraded.holds(at + 840, {"window": 2})["window"], at + 610)

    def test_an_inbox_refusal_alerts_once_and_starts_anew_after_a_success(self):
        self.coordinator_desk("inbox-alert", no_session_min=2, window_min=0, review_min=0)
        snapshots = []

        def snapshot():
            snapshots.append((len(self.coordinator_alerts()), self.hansa_out("status")))

        got = self.follow_with_refusing_inbox(720, lambda t: 330 <= t < 360 or t >= 660, at={
            1: lambda: self.coordinator_task_ended("First refusal"), 120: snapshot, 210: snapshot,
            350: snapshot, 360: lambda: self.coordinator_task_ended("Second refusal"),
            479: snapshot, 610: snapshot, 680: snapshot})
        self.assertEqual([n for n, _ in snapshots], [0, 1, 1, 1, 2, 2])
        alerts = self.coordinator_alerts()
        self.assertEqual(len(alerts), 2)
        for text in alerts:
            self.assertIn("pid 4242 (desk-test)", text)
            self.assertIn("inbox refuses posts", text)
        self.assertIn("inbox refuses posts", snapshots[1][1])
        self.assertNotIn("inbox refuses posts", snapshots[2][1])
        self.assertNotIn("inbox refuses posts", snapshots[-1][1])
        self.assertEqual(len(got["posts"]), 2)

    def test_inbox_refusal_alerts_are_off_with_zero_minutes_or_no_alert_command(self):
        for command, minutes in ((True, 0), (False, 1)):
            with self.subTest(command=command, minutes=minutes):
                self.coordinator_desk(f"inbox-off-{command}", command=command, no_session_min=minutes,
                                      window_min=0, review_min=0)
                self.follow_with_refusing_inbox(240, lambda _: False, at={
                    1: lambda: self.coordinator_task_ended("Refused task")})
                self.assertEqual(self.coordinator_alerts(), [])
                self.assertGreater(self.looked_up(), 0)

    def test_an_inbox_refusal_does_not_hide_a_window_alert_ready_in_the_same_turn(self):
        watch = notify.Watch(4242)
        watch.posted(1, ["Already posted"])
        watch.thread = unittest.mock.Mock(is_alive=lambda: False)
        watch.got = (120, {"status": "waiting"}, "")
        watch.clock.at = 120
        failed = {"failed": True, "since": 1, "at": 61}
        cases = watch.tick(120, True, {"no_session": 1, "window": 1, "review": 0}, last_post=failed)
        self.assertEqual([case for case, _ in cases], ["inbox", "window"])
        self.assertTrue(failed["told"])

    def test_successful_posts_advance_once_without_an_inbox_alert(self):
        self.coordinator_desk("inbox-success", no_session_min=1, window_min=0, review_min=0)
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        self.round_at(0)
        got = self.follow_with_refusing_inbox(180, lambda _: True, at={
            1: lambda: self.coordinator_task_ended("First success"),
            5: lambda: self.coordinator_task_ended("Second success")})
        self.assertEqual(len(got["attempts"]), 2)
        self.assertEqual(len(got["posts"]), 2)
        self.assertIn("First success", got["posts"][0][1])
        self.assertIn("Second success", got["posts"][1][1])
        self.assertEqual(self.coordinator_alerts(), [])
        self.assertEqual(notify.records(self.desk)[0]["pos"], notify.log_end(self.desk))

    def test_status_says_a_gone_inbox_below_the_alert_minutes_and_with_alerts_off(self):
        # Row 2: the failed batch says it long before the alert's minutes, and with no alert channel at all.
        for name, command, minutes in (("below", True, 10), ("off", False, 0)):
            with self.subTest(name):
                self.coordinator_desk(f"inbox-early-{name}", command=command, no_session_min=minutes,
                                      window_min=0, review_min=0)
                statuses = []
                at = {1: lambda: self.coordinator_task_ended("Waiting in a gone inbox"),
                      70: lambda: statuses.append(self.hansa_out("status"))}
                self.follow_with_refusing_inbox(120, lambda _: False, at=at,
                                                error=lambda: FileNotFoundError(2, "No such file or directory"))
                self.assertRegex(statuses[0], r"its inbox fake-inbox is gone \(no such file\) for [01] min")
                self.assertIn("next: hansa notify on, from that session", statuses[0])
                self.assertIn("hansa posts to: pid 4242 (desk-test)", statuses[0])
                self.assertEqual(self.coordinator_alerts(), [])

    def test_a_gone_inbox_alert_says_run_hansa_notify_on_from_that_session(self):
        # Row 3: the missing path reaches the alert's minutes with work waiting: one alert for the stretch, in the
        # alert's language, with the same wording and advice as the status line.
        self.coordinator_desk("inbox-gone-alert", no_session_min=2, window_min=0, review_min=0)
        statuses = []
        at = {1: lambda: self.coordinator_task_ended("Posted to a gone inbox"),
              200: lambda: statuses.append(self.hansa_out("status"))}
        self.follow_with_refusing_inbox(240, lambda t: t >= 230, at=at,
                                        error=lambda: FileNotFoundError(2, "No such file or directory"))
        [entry] = [x for x in alert.queued(self.desk) if x["kind"] == "coordinator"]
        line = (r"the coordinator's session pid 4242 \(desk-test\) cannot be reached: its inbox fake-inbox is gone "
                r"\(no such file\) for \d+ min, as after a restart of the session in place \(Claude Code's /restart "
                r"gives it a new inbox\); hansa keeps the lines · next: hansa notify on, from that session")
        self.assertRegex(entry["translations"]["en"], line)
        self.assertNotIn("inbox refuses posts", entry["translations"]["en"])
        self.assertNotIn("quit that session", entry["translations"]["en"])
        [shown] = [x for x in statuses[0].splitlines() if "cannot be reached" in x]
        normalize = lambda x: re.sub(r"for \d+ min", "for N min", x)
        self.assertEqual(normalize(entry["translations"]["en"]), normalize(shown))
        self.assertRegex(entry["translations"]["zh"],
                         r"协调员会话 pid 4242 \(desk-test\) 的收件箱 fake-inbox 已消失 \d+ 分钟"
                         r"（/restart 会换收件箱）；消息已保留，请在那个会话中运行 hansa notify on")
        self.assertNotIn("请退出那个会话", entry["translations"]["zh"])
        self.assertNotIn("拒收", entry["translations"]["zh"])

    def test_the_principal_is_alerted_when_the_coordinators_session_cannot_be_reached(self):
        """The `coordinator` alert, one row per rule; each row runs in a desk of its own."""
        from hansa import alert

        def posted(sock=None):
            # Count task posts; the new startup server-down notice must not affect these alerts.
            return [text for text in self.posts(sock or str(self.tmp / f"inbox-{self.desk.root.name}.sock"))
                    if "\n- t" in text]
        waits = "the coordinator's session pid 4242 (desk-4242) has waited on its window"

        def row1():
            """no live follower; a task ended N1 minutes ago: one alert naming the count and the oldest"""
            out = self.coordinator_desk(1)
            t = time.time()
            alert.unheard_check(self.desk, t)  # hansa serve's first look: what ends from now on counts
            self.coordinator_task_ended("Add a")
            self.coordinator_task_ended("Add b")
            a = self.events("task_finished")[0]["ts"]  # when the oldest ended
            alert.unheard_check(self.desk, a + 9 * 60)
            self.assertEqual(self.coordinator_alerts(), [])
            alert.unheard_check(self.desk, a + 10 * 60)
            [text] = self.coordinator_alerts()
            self.assertIn("the coordinator's session cannot be reached: no session hears from hansa (none has on this "
                          "desk yet) · 2 thing(s) wait for the coordinator, the oldest for 10 min: t0001 done: Add a",
                          text)
            self.assertIn("no session hears from hansa, so the coordinator's session cannot be reached: 2 thing(s) wait "
                          "for it, the oldest for 20 min (t0001 done: Add a", self.status_at(a + 20 * 60))
            for later in (11, 30, 600):  # none more while still no session hears, whatever else ends
                self.coordinator_task_ended(f"Add more at {later}")
                alert.unheard_check(self.desk, a + later * 60)
            self.assertEqual(len(self.coordinator_alerts()), 1)
            self.assertEqual(alert.send_due(self.desk, gather=0)["ok"], True)
            [sent] = self.alerted(out)
            self.assertEqual(sent["kind"], "coordinator")
            self.assertTrue(sent["text"].startswith(f"[hansa] desk {self.desk.root.parent.name}/desk-1: "
                                                    "the coordinator's session cannot be reached"))

        def row2():
            """then a follower runs and ends, and another task ends and waits N1 minutes: a second alert"""
            self.coordinator_desk(2)
            p, _ = self.session()
            sess = {"pid": p.pid, "start": notify.proc_start(p.pid)}
            me = {"key": notify.key_of(sess), "session": sess, "uid": os.getuid(), "name": "desk-87"}
            t = time.time()
            alert.unheard_check(self.desk, t)
            self.coordinator_task_ended("Add a")
            alert.unheard_check(self.desk, t + 11 * 60)
            self.assertEqual(len(self.coordinator_alerts()), 1)
            notify.handle(self.desk, {"op": "start", "me": me})  # a follower runs: the case begins anew
            alert.unheard_check(self.desk, t + 12 * 60)
            notify.handle(self.desk, {"op": "end", "me": me, "done": notify.log_end(self.desk)})
            p.kill()
            p.wait()
            self.coordinator_task_ended("Add b")
            b = self.events("task_finished")[-1]["ts"]
            alert.unheard_check(self.desk, b + 9 * 60)  # what ended before the follower ran was told: b only
            self.assertEqual(len(self.coordinator_alerts()), 1)
            alert.unheard_check(self.desk, b + 10 * 60)
            self.assertEqual(len(self.coordinator_alerts()), 2)
            self.assertIn(f"(the last was session pid {p.pid} (desk-87), until ", self.coordinator_alerts()[1])
            self.assertIn(": its session ended) · 1 thing(s) wait for the coordinator, the oldest for 10 min: t0002 done: "
                          "Add b", self.coordinator_alerts()[1])

        def row3():
            """a live follower, the same events: no alert of the first case"""
            self.coordinator_desk(3)
            p, _ = self.session()
            self.hearing(p)
            t = time.time()
            alert.unheard_check(self.desk, t)
            self.coordinator_task_ended("Add a")
            self.coordinator_task_ended("Add b")
            for later in (11, 60, 600):
                alert.unheard_check(self.desk, t + later * 60)
            self.assertEqual(self.coordinator_alerts(), [])
            self.assertNotIn("no session hears from hansa", self.status_at(t + 60 * 60))

        def row4():
            """no alert command set: nothing runs, as for other kinds"""
            out = self.coordinator_desk(4, command=False)
            self.agents_say({"4242": "waiting"})
            t = time.time()
            alert.unheard_check(self.desk, t)
            self.coordinator_task_ended("Add a")
            alert.unheard_check(self.desk, t + 60 * 60)
            self.follow_on_a_clock(5, at={0.5: lambda: self.coordinator_task_ended("Add b")})
            self.assertEqual((alert.queued(self.desk), alert.send_due(self.desk, gather=0)), ([], None))
            self.assertFalse(out.exists())
            self.assertGreater(self.looked_up(), 0)  # status is observed even without an alert channel
            self.assertEqual(len(posted()), 1)  # the session is still posted to

        def row5():
            """status waiting for N2 minutes after a post: one alert; none more in that stretch"""
            self.coordinator_desk(5, window_min=2, review_min=0)
            self.agents_say({"4242": "waiting"})
            shown = []
            log = self.follow_on_a_clock(9, at={0.5: lambda: self.coordinator_task_ended("Add a"), 4: lambda: self.coordinator_task_ended("Add b"),
                                               7: lambda: shown.append(self.hansa_out("status"))})[0]
            alerts = self.coordinator_alerts()
            self.assertEqual(len(alerts), 1, (alerts, log))
            self.assertIn(f"{waits} (a permission dialog or a question) for 2 min, so it cannot act on what hansa "
                          "posted to it: 1 thing(s) since ", alerts[0])
            self.assertIn(", the oldest: t0001 done: Add a (no changes) · answer it in that session", alerts[0])
            self.assertIn(f"{waits} for 6 min (a permission dialog or a question)", shown[0])
            self.assertEqual(len(posted()), 2)
            self.assertTrue(3 <= self.looked_up() <= 9, self.looked_up())  # at most once a minute, from the first post

        def row6():
            """status busy, idle, shell or a word hansa does not know, for as long: none"""
            self.coordinator_desk(6, window_min=2, review_min=0)
            for said in ("busy", "idle", "shell", "thinking"):
                self.agents_say({"4242": said})
                self.follow_on_a_clock(6, at={0.5: lambda: self.coordinator_task_ended(f"Add {said}")})
            self.assertEqual(self.coordinator_alerts(), [])
            self.assertGreaterEqual(self.looked_up(), 4 * 4)  # it looked, and saw no window waiting

        def row7():
            """claude agents --json fails or prints garbage: none, and the follower's log says so"""
            self.coordinator_desk(7, window_min=2, review_min=3)
            logs = []
            for said in ("exit 3", "garbage, not JSON"):
                self.agents_say(said)
                logs.append(self.follow_on_a_clock(6, at={0.5: lambda: self.coordinator_task_ended("Add a")})[0])
            self.assertEqual(self.coordinator_alerts(), [])
            self.assertIn("could not look up the session's status for the principal's coordinator alert: claude agents "
                          "--json ended with 3: the sessions cannot be listed", logs[0])
            self.assertIn("could not look up the session's status for the principal's coordinator alert: claude agents "
                          "--json printed what is not JSON: 'garbage, not JSON'", logs[1])

        def row8():
            """a task waits for review N3 minutes, the session idle at a check after that: one alert for it"""
            self.coordinator_desk(8, window_min=0, review_min=3)
            self.agents_say({"4242": "idle"})
            shown = []
            self.follow_on_a_clock(9, at={0.5: lambda: self.coordinator_task_ended("Add a"),
                                          8: lambda: shown.append(self.hansa_out("status"))})
            self.assertEqual(self.coordinator_alerts(), [
                "the coordinator's session pid 4242 (desk-4242) is idle while t0001 has waited for review for 3 min "
                "since hansa posted it there: Add a · next: ask the coordinator in that session to review t0001"])
            self.assertEqual(len(posted()), 1)  # hansa does not post it again
            self.assertIn("waiting for review while the coordinator's session pid 4242 (desk-4242) is idle: t0001 for 7 "
                          "min", shown[0])

        def row9():
            """the same, the session busy at each check: none until a check finds it idle"""
            self.coordinator_desk(9, window_min=0, review_min=3)
            self.agents_say({"4242": "busy"})
            before = []
            self.follow_on_a_clock(10, at={0.5: lambda: self.coordinator_task_ended("Add a"),
                                           6.9: lambda: before.append(list(self.coordinator_alerts())),
                                           7: lambda: self.agents_say({"4242": "idle"})})
            self.assertEqual(before, [[]])
            self.assertEqual(len(self.coordinator_alerts()), 1)
            # Always observing status can find idle one look earlier than the old alert-only schedule.
            self.assertRegex(self.coordinator_alerts()[0], r"is idle while t0001 has waited for review for [67] min\b")
            self.assertIn("Add a", self.coordinator_alerts()[0])

        def row10():
            """the task merged or closed before N3: none; status is still observed"""
            self.coordinator_desk(10, window_min=0, review_min=3)
            self.agents_say({"4242": "idle"})
            tids = []

            def done_with():
                self.desk.update(tids[0], state="merged", merged=time.time())
                self.desk.update(tids[1], state="cancelled", error="closed without merging")
            self.follow_on_a_clock(8, at={0.5: lambda: tids.extend([self.coordinator_task_ended("Add a"), self.coordinator_task_ended("Add b")]),
                                          2: done_with})
            self.assertEqual(self.coordinator_alerts(), [])
            self.assertGreater(self.looked_up(), 0)

        def row11():
            """N1, N2 or N3 set to 0 on the page: that case never alerts"""
            self.coordinator_desk(11, no_session_min=0)
            t = time.time()
            alert.unheard_check(self.desk, t)
            self.coordinator_task_ended("Add a")
            alert.unheard_check(self.desk, t + 2 * 86400)
            self.assertNotIn("no session hears from hansa", self.status_at(t + 2 * 86400))
            for off, said in (({"window_min": 0, "review_min": 3}, "waiting"),
                              ({"window_min": 2, "review_min": 0}, "idle")):
                self.assertEqual(self.page_save(lambda s: s["coordinator_alert"].update(off)),
                                 {"ok": True, "problems": []})
                self.agents_say({"4242": said})
                self.follow_on_a_clock(8, at={0.5: lambda: self.coordinator_task_ended(f"Add {said}")})
            self.assertEqual(self.coordinator_alerts(), [])

        def row12():
            """the page saves -1, 1441 or 2.5: refused, saying why"""
            self.coordinator_desk(12)
            self.assertEqual(self.desk.settings()["coordinator_alert"],
                             {"no_session_min": 10, "window_min": 10, "review_min": 120, "turn_min": 30})
            for k in ("no_session_min", "window_min", "review_min", "turn_min"):
                for bad in (-1, 1441, 2.5):
                    said = self.page_save(lambda s: s["coordinator_alert"].update({k: bad}))
                    self.assertFalse(said["ok"], (k, bad))
                    self.assertEqual([x for x in said["problems"] if x.startswith("coordinator_alert: ")], [
                        f"coordinator_alert: {COORDINATOR_ALERT_WHAT[k]} ({k}) must be a whole number from 0 (off) to "
                        f"1440, not {json.dumps(bad)}"])
            edges = {"no_session_min": 0, "window_min": 1440, "review_min": 1}
            self.assertEqual(self.page_save(lambda s: s.update(coordinator_alert=edges)),
                             {"ok": True, "problems": [], "coordinator_alert_defaults": {"turn_min": 30}})
            s = self.desk.settings()
            s["coordinator_alert"] = {"no_session_min": 5, "window_min": 5, "review_min": 5}
            self.assertEqual(self.desk.save_settings(s, by="coordinator"), [
                "coordinator_alert is the principal's, set only on the web page (Settings); ask with hansa ask"])
            self.assertEqual(self.desk.settings()["coordinator_alert"], edges)
            ui = (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text()
            for k in ("no_session_min", "window_min", "review_min"):
                self.assertIn(f'bind(S.coordinator_alert, "{k}", "number")', ui)

        def row13():
            """a follower restarted on new code after a case-2 alert, the stretch still going: no second alert"""
            self.coordinator_desk(13, window_min=2, review_min=0)
            self.agents_say({"4242": "waiting"})
            _, end, carried = self.follow_on_a_clock(9, at={0.5: lambda: self.coordinator_task_ended("Add a")}, restart_at=4)
            self.assertEqual(len(self.coordinator_alerts()), 1)
            self.assertTrue(carried and carried["watch"]["told"], carried)
            log = self.follow_on_a_clock(8, at={1: lambda: self.coordinator_task_ended("Add b"), 4: lambda: self.coordinator_task_ended("Add c")},
                                         start=end, resume=carried)[0]
            self.assertIn("restarted on hansa's new code", log)
            self.assertEqual(len(self.coordinator_alerts()), 1)
            self.assertEqual(len(posted()), 3)

        def row14():
            """an idle round with nothing waiting: status is observed, without an alert"""
            self.coordinator_desk(14, window_min=2, review_min=3)
            self.agents_say({"4242": "waiting"})
            d = Dispatcher(self.desk)
            d.tick()
            alert.unheard_check(self.desk)
            log = self.follow_on_a_clock(10, at={5: d.tick, 6: lambda: alert.unheard_check(self.desk)})[0]
            d.tick()
            self.assertGreater(self.looked_up(), 0, log)
            self.assertEqual(self.coordinator_alerts(), [], log)

        def row15():
            """a follower starts named, with something waiting and status waiting: no two runs of claude agents --json
            within 60 s, counting the name lookup (also while the Watch's runs fail, so that none names the session)"""
            self.coordinator_desk(15, window_min=1, review_min=0)
            self.agents_say({"4242": "waiting"})
            ran, real = [], notify.agents_rows

            def rows(timeout=15):
                ran.append(notify.time.time())
                return real(timeout)
            with unittest.mock.patch.object(notify, "agents_rows", rows):
                log = self.follow_on_a_clock(8, at={0.1: lambda: self.coordinator_task_ended("Add a"),
                                                     1.5: lambda: self.agents_say("exit 3")}, namer=True)[0]
            gaps = [b - a for a, b in zip(ran, ran[1:])]
            self.assertTrue(ran and min(gaps) >= 60, (ran, log))
            self.assertGreaterEqual(len(ran), 6)  # the Watch looks once a minute, and its runs name the session too
            self.assertEqual(len(self.coordinator_alerts()), 1)

        def row16():
            """a task that records no session waits N3 minutes; two live followers, both sessions idle: one alert in
            all"""
            self.coordinator_desk(16, window_min=0, review_min=3)
            self.agents_say({"4242": "idle", "4343": "idle"})
            log = self.follow_on_a_clock(8, at={0.5: lambda: self.coordinator_task_ended("Add a")}, also=[4343])[0]
            self.assertEqual(len(self.coordinator_alerts()), 1, (self.coordinator_alerts(), log))
            self.assertIn("is idle while t0001 has waited for review for 3 min", self.coordinator_alerts()[0])
            self.assertIn("the principal's coordinator alert (review) went already: this stretch was alerted", log)
            self.assertEqual((len(posted()), len(posted(str(self.tmp / "inbox-desk-16-1.sock")))), (1, 1))

        def row17():
            """after a case-1 alert, a follower starts and ends within 5 s, between two looks; then something waits N1
            minutes with none listening: a second alert"""
            from hansa import desk as desk_module
            self.coordinator_desk(17)
            p, _ = self.session()
            sess = {"pid": p.pid, "start": notify.proc_start(p.pid)}
            me = {"key": notify.key_of(sess), "session": sess, "uid": os.getuid(), "name": "desk-87"}
            t = time.time()
            alert.unheard_check(self.desk, t)
            self.coordinator_task_ended("Add a")
            alert.unheard_check(self.desk, t + 11 * 60)
            self.assertEqual(len(self.coordinator_alerts()), 1)
            with unittest.mock.patch.object(notify, "now", lambda: t + 11 * 60 + 2):  # after one look, before the next
                notify.handle(self.desk, {"op": "start", "me": me})
            with unittest.mock.patch.object(notify, "now", lambda: t + 11 * 60 + 6):
                notify.handle(self.desk, {"op": "end", "me": me, "done": notify.log_end(self.desk)})
            p.kill()
            p.wait()
            with unittest.mock.patch.object(desk_module, "now", lambda: t + 12 * 60):
                self.coordinator_task_ended("Add b")
            alert.unheard_check(self.desk, t + 11 * 60 + 10)
            alert.unheard_check(self.desk, t + 21 * 60)
            self.assertEqual(len(self.coordinator_alerts()), 1)
            alert.unheard_check(self.desk, t + 22 * 60)
            self.assertEqual(len(self.coordinator_alerts()), 2)
            self.assertIn("· 1 thing(s) wait for the coordinator, the oldest for 10 min: t0002 done: Add b",
                          self.coordinator_alerts()[1])

        from hansa.desk import COORDINATOR_ALERT_WHAT
        rows = [row1, row2, row3, row4, row5, row6, row7, row8, row9, row10, row11, row12, row13, row14, row15, row16,
                row17]
        for n, row in enumerate(rows, 1):
            with self.subTest(row=n, rule=row.__doc__):
                row()
        self.assertIn("coordinator", alert.KINDS)
        self.assertIn("`coordinator`", self.hansa_out("help", "alerts"))

    def test_a_session_that_stops_on_a_dialog_while_handling_a_post_alerts_once_it_waited_window_min(self):
        # the post starts a turn (busy), the turn stops on a permission dialog (waiting): the wait counts from the
        # first lookup that saw it, however long it was busy before
        for dialog in (2.5, 5):
            with self.subTest(dialog=dialog):
                self.coordinator_desk(f"dialog-after-busy-{dialog}", window_min=2, review_min=0)
                self.agents_say({"4242": "busy"})
                shown = []
                log = self.follow_on_a_clock(dialog + 5, at={
                    0.5: lambda: self.coordinator_task_ended("Add a"),
                    dialog: lambda: self.agents_say({"4242": "waiting"}),
                    dialog + 4.5: lambda: shown.append(self.hansa_out("status"))})[0]
                alerts = self.coordinator_alerts()
                self.assertEqual(len(alerts), 1, (alerts, log))
                self.assertIn("has waited on its window (a permission dialog or a question) for 2 min, so it cannot "
                              "act on what hansa posted to it: 1 thing(s) since ", alerts[0])
                self.assertIn("the oldest: t0001 done: Add a", alerts[0])
                self.assertIn("pid 4242 (desk-4242) has waited on its window for ", shown[0])
        with self.subTest("handled (idle), then a dialog with nothing new posted: none"):
            self.coordinator_desk("dialog-after-idle", window_min=2, review_min=0)
            self.agents_say({"4242": "busy"})
            self.follow_on_a_clock(9, at={0.5: lambda: self.coordinator_task_ended("Add a"),
                                          2: lambda: self.agents_say({"4242": "idle"}),
                                          3: lambda: self.agents_say({"4242": "waiting"})})
            self.assertEqual(self.coordinator_alerts(), [])

    def test_unreviewed_tasks_alert_once_as_more_pass_the_minutes(self):
        from hansa import alert
        out = self.coordinator_desk("review-stretch", window_min=0, review_min=3)
        self.agents_say({"4242": "idle"})
        self.follow_on_a_clock(12, at={
            0.5: lambda: [self.coordinator_task_ended("Oldest work"), self.coordinator_task_ended("More work")],
            5: lambda: self.coordinator_task_ended("Later work")})
        alerts = self.coordinator_alerts()
        self.assertEqual(len(alerts), 1, alerts)
        self.assertIn("2 tasks have waited for review", alerts[0])
        self.assertIn("the oldest: t0001", alerts[0])
        self.assertIn("since hansa posted it there: Oldest work", alerts[0])
        self.assertNotIn("Later work", alerts[0])
        sent_at = max(x["at"] for x in alert.queued(self.desk)) + 1
        with unittest.mock.patch.object(alert, "time", unittest.mock.Mock(wraps=time, time=lambda: sent_at)):
            self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        [sent] = self.alerted(out)
        self.assertEqual((sent["kind"], sent["level"]), ("coordinator", "urgent"))
        self.assertIn(alerts[0], sent["text"])

    def test_a_done_task_unreviewed_for_long_alerts_from_a_follower_started_afresh(self):
        self.coordinator_desk("review-afresh", window_min=0, review_min=3)
        self.agents_say({"4242": "idle"})
        t0 = float(int(time.time()))
        tid = self.coordinator_task_ended("Add a")
        self.desk.update(tid, finished=t0 - 2 * 3600)  # it ended two hours before this session's follower started
        log = self.follow_on_a_clock(4, start=t0)[0]
        alerts = self.coordinator_alerts()
        self.assertEqual(len(alerts), 1, (alerts, log))
        self.assertIn("is idle while t0001 has waited for review for 12", alerts[0])
        self.assertIn("since it ended: Add a", alerts[0])
        with self.subTest("another follower started afresh: told is told"):
            self.follow_on_a_clock(4, start=t0 + 600)
            self.assertEqual(len(self.coordinator_alerts()), 1)

    def test_review_alert_counts_overdue_tasks_and_names_the_oldest_in_both_languages(self):
        from hansa import alert
        for ended, count in ((False, 1), (True, 1), (False, 2), (True, 2)):
            with self.subTest(ended=ended, count=count):
                self.coordinator_desk(f"review-text-{ended}-{count}", window_min=0, review_min=3)
                at = time.time()
                tids = [self.coordinator_task_ended(title) for title in ("Newer", "Oldest", "Not overdue")]
                watch = notify.Watch(4242)
                for tid, minutes in zip(tids, (4 if count == 2 else 1, 6, 1)):
                    self.desk.update(tid, finished=at - minutes * 60)
                    if ended:
                        watch.restore({tid: at - minutes * 60})
                    else:
                        watch.posted(at - minutes * 60, [tid], [tid])
                [(case, fields)] = watch.saw(at, "idle", 0, 3)
                with unittest.mock.patch.object(alert, "time", unittest.mock.Mock(wraps=time, time=lambda: at)):
                    self.assertEqual(alert.from_follower(self.desk, self.WHO, {"case": case, **fields}), "queued")
                [(en, zh)] = self.queued_texts("coordinator")
                since_en = "it ended" if ended else "hansa posted it there"
                since_zh = "结束" if ended else " Hansa 发到那里"
                expected_en = {
                    1: ("the coordinator's session pid 4242 (desk-4242) is idle while t0002 has waited for review "
                        f"for 6 min since {since_en}: Oldest · next: ask the coordinator in that session to review t0002"),
                    2: ("the coordinator's session pid 4242 (desk-4242) is idle while 2 tasks have waited for review, "
                        f"the oldest: t0002 for 6 min since {since_en}: Oldest · next: ask the coordinator in that "
                        "session to review them"),
                }
                expected_zh = {
                    1: ("协调员的会话 pid 4242 (desk-4242) 空闲，但 t0002 "
                        f"自{since_zh}后已等了 6 分钟待审：「Oldest」 · 下一步：在那个会话里让协调员审阅 t0002"),
                    2: ("协调员的会话 pid 4242 (desk-4242) 空闲，但有 2 个任务待审，最早的 t0002 "
                        f"自{since_zh}后已等了 6 分钟：「Oldest」 · 下一步：在那个会话里让协调员审阅这些任务"),
                }
                self.assertEqual(en, expected_en[count])
                self.assertEqual(zh, expected_zh[count])
                self.assertEqual(zh.count("待审"), 1)
                self.assertNotIn("Not overdue", en)
                self.assertNotIn("Newer", en)
                self.assertEqual(alert.queued(self.desk)[0]["level"], "urgent")

    def test_review_stretch_alerts_again_only_after_all_overdue_work_is_cleared(self):
        for state, error in (("merged", None), ("cancelled", "closed without merging"),
                             ("cancelled", "cancelled"), ("queued", None)):
            with self.subTest(state=state, error=error):
                self.coordinator_desk(f"review-cleared-{state}-{error}", window_min=0, review_min=3)
                self.agents_say({"4242": "idle"})
                tids = []
                self.follow_on_a_clock(13, at={
                    0.5: lambda: tids.append(self.coordinator_task_ended("First stretch")),
                    5: lambda: tids.append(self.coordinator_task_ended("Still under the minutes")),
                    6: lambda: self.desk.update(tids[0], state=state, error=error)})
                alerts = self.coordinator_alerts()
                self.assertEqual(len(alerts), 2, alerts)
                self.assertIn("First stretch", alerts[0])
                self.assertIn("Still under the minutes", alerts[1])

    def test_review_stretch_outlives_the_tasks_that_first_alerted(self):
        self.coordinator_desk("review-replaced", window_min=0, review_min=3)
        self.agents_say({"4242": "idle"})
        tids = []
        self.follow_on_a_clock(19, at={
            0.5: lambda: tids.append(self.coordinator_task_ended("First")),
            5: lambda: tids.append(self.coordinator_task_ended("Second")),
            9: lambda: self.desk.update(tids[0], state="merged"),
            10: lambda: tids.append(self.coordinator_task_ended("Third")),
            14: lambda: self.desk.update(tids[1], state="cancelled")})
        self.assertEqual(len(self.coordinator_alerts()), 1)

    def test_review_stretch_cleared_while_the_follower_was_down_alerts_anew(self):
        self.coordinator_desk("review-down", window_min=0, review_min=3)
        self.agents_say({"4242": "idle"})
        tids = []
        _, end, _ = self.follow_on_a_clock(6, at={
            0.5: lambda: tids.append(self.coordinator_task_ended("Before shutdown"))})
        self.desk.update(tids[0], state="merged")
        tid = self.coordinator_task_ended("After shutdown")
        self.desk.update(tid, finished=end + 60)
        self.follow_on_a_clock(4, start=end + 600)
        alerts = self.coordinator_alerts()
        self.assertEqual(len(alerts), 2, alerts)
        self.assertIn("After shutdown", alerts[1])

    def test_review_after_verification_alerts_only_without_an_open_stretch(self):
        for another in (False, True):
            with self.subTest(another=another):
                self.coordinator_desk(f"review-verdict-{another}", window_min=0, review_min=3)
                self.agents_say({"4242": "idle"})
                tids = []

                def finished():
                    tids.append(self.coordinator_task_ended("Review again"))
                    if another:
                        self.coordinator_task_ended("Still waiting")

                def verify():
                    vid = self.desk.new_task("Verify", kind="verify", parent=tids[0], lane="a")
                    self.desk.update(tids[0], verify=vid)
                    tids.append(vid)

                def verdict():
                    self.desk.update(tids[1], state="done", verdict="holds", finished=time.time())
                    self.desk.event("task_finished", task=tids[1], state="done")

                self.follow_on_a_clock(15, at={0.5: finished, 5: verify,
                                              6: lambda: self.desk.update(tids[1], state="running"), 8: verdict})
                alerts = self.coordinator_alerts()
                self.assertEqual(len(alerts), 1 if another else 2, alerts)
                if not another:
                    self.assertIn("t0001 has waited for review for 3 min", alerts[1])

    # -- the coordinator's turns end with API errors (notify.Turns) --------------------------------------------------
    def test_turns_failures_still_going_turn_min_after_they_began_alert_once(self):
        turns = self.turns_after_a_post()
        fail = lambda m, n: self.turn(self.T0 + m * 60, since=self.T0, last_ok=self.T0 - 200, fails=n)
        self.assertEqual(self.at_minutes(turns, fail(0, 1), [1], status="busy", turn_min=20), [])
        self.assertEqual(self.at_minutes(turns, fail(0, 1), [19.9], status="busy", turn_min=20), [])
        repost, cases = turns.tick(self.T0 + 20 * 60, fail(19, 7), "busy", self.T0 + 1190, 20)
        self.assertEqual((repost, cases), (None, [("turn", {"error": "overloaded", "since": self.T0, "count": 1,
                                                             "fails": 7})]))
        # a new failure while the alert holds: nothing more, neither alert nor repost
        self.assertEqual(self.at_minutes(turns, fail(21, 8), [22, 30, 60, 600], turn_min=20), [])
        self.assertEqual(self.at_minutes(turns, self.turn(self.T0 + 2000, error="billing_error", since=self.T0,
                                                          fails=9), [40, 50]), [])

    def test_turns_a_failure_that_needs_the_principal_alerts_at_once_and_is_not_posted_again(self):
        for error in notify.TURN_PRINCIPAL:
            with self.subTest(error=error):
                turns = self.turns_after_a_post()
                rec = self.turn(self.T0, error=error, last_ok=self.T0 - 200)
                self.assertEqual(self.at_minutes(turns, rec, [0.1, 2, 10, 30, 60]), [(0.1, None, ["turn"])])
                # then a failure waiting may cure, in the same stretch: still no repost until an ok turn
                rec = self.turn(self.T0 + 3600, since=self.T0, fails=2)
                self.assertEqual(self.at_minutes(turns, rec, [61, 70, 90], turn_min=0), [])
                self.assertEqual(self.at_minutes(turns, self.turn(self.T0 + 6000, ok=True), [101]),
                                 [(101, None, ["turn_ok"])])
                turns = self.turns_after_a_post()  # turn_min 0: no alert, and still no repost
                self.assertEqual(self.at_minutes(turns, self.turn(self.T0, error=error, last_ok=self.T0 - 200),
                                                 [0.1, 2, 10, 30], turn_min=0), [])

    def test_turns_authentication_failed_waits_2_minutes_then_posts_again_once_or_alerts(self):
        login = notify.TURN_LOGIN
        with self.subTest("something waits: one repost, and an alert when that turn fails too"):
            turns = self.turns_after_a_post()
            rec = self.turn(self.T0, error=login, last_ok=self.T0 - 200)
            self.assertEqual(self.at_minutes(turns, rec, [0.1, 1, 1.9]), [])
            self.assertEqual(self.at_minutes(turns, rec, [2, 3]), [(2, "login", [])])
            self.assertEqual(self.at_minutes(turns, self.turn(self.T0 + 200, error="overloaded", since=self.T0,
                                                              fails=2), [3.5, 5]), [(3.5, None, ["turn"])])
        with self.subTest("something waits, the repost's turn ends ok: no alert"):
            turns = self.turns_after_a_post()
            self.assertEqual(self.at_minutes(turns, self.turn(self.T0, error=login, last_ok=self.T0 - 200), [2]),
                             [(2, "login", [])])
            self.assertEqual(self.at_minutes(turns, self.turn(self.T0 + 150, ok=True), [3, 60]), [])
        with self.subTest("nothing waits: an alert at 2 minutes"):
            turns = self.turns_after_a_post(posted=-300)  # posted before the last ok turn: handled
            turns.tick(self.T0 - 100, self.turn(self.T0 - 100, ok=True), "idle", self.T0 - 100, 30)
            rec = self.turn(self.T0, error=login, last_ok=self.T0 - 100)
            self.assertEqual(self.at_minutes(turns, rec, [0.1, 1.9, 2, 10]), [(2, None, ["turn"])])
        with self.subTest("nothing waits, an ok turn first: none"):
            turns = notify.Turns()
            self.assertEqual(self.at_minutes(turns, self.turn(self.T0, error=login), [0.1, 1]), [])
            self.assertEqual(self.at_minutes(turns, self.turn(self.T0 + 90, ok=True), [2, 10, 60]), [])

    def test_turns_after_the_third_repost_the_alert_waits_for_that_turn_to_fail_or_not_start(self):
        fail = lambda m, n: self.turn(self.T0 + m * 60, since=self.T0, last_ok=self.T0 - 200, fails=n)

        def through_third():
            turns = self.turns_after_a_post()
            self.assertEqual(self.at_minutes(turns, fail(0, 1), [1, 2]), [(2, "wait", [])])
            self.assertEqual(self.at_minutes(turns, fail(3, 2), [4, 10]), [(10, "wait", [])])
            # turn_min (30) has gone by, but the third repost goes first: no alert in the same tick
            self.assertEqual(self.at_minutes(turns, fail(11, 3), [12, 30]), [(30, "wait", [])])
            return turns
        with self.subTest("the turn the third repost started ends with the error too"):
            turns = through_third()
            self.assertEqual(self.at_minutes(turns, fail(11, 3), [30.5, 31, 35], status="busy"), [])
            self.assertEqual(self.at_minutes(turns, fail(35.5, 4), [36, 40]), [(36, None, ["turn"])])
        with self.subTest("no turn starts within a few minutes"):
            turns = through_third()
            self.assertEqual(self.at_minutes(turns, fail(11, 3), [31, 32, 32.9, 34, 40]), [(34, None, ["turn"])])
        with self.subTest("its turn runs, then ends well: none"):
            turns = through_third()
            self.assertEqual(self.at_minutes(turns, fail(11, 3), [31, 35, 60], status="busy"), [])
            self.assertEqual(self.at_minutes(turns, self.turn(self.T0 + 61 * 60, ok=True), [62, 90]), [])

    def test_turns_an_ok_turn_after_an_alert_says_the_coordinator_works_again(self):
        turns = self.turns_after_a_post()
        turns.posted_lines(self.T0 + 2000, [("z", "posted after the failure")])
        self.assertEqual(self.at_minutes(turns, self.turn(self.T0, error="billing_error", last_ok=self.T0 - 200),
                                         [1]), [(1, None, ["turn"])])
        repost, cases = turns.tick(self.T0 + 2100, self.turn(self.T0 + 1900, ok=True), "idle", self.T0 + 2090, 30)
        self.assertEqual((repost, cases), (None, [("turn_ok", {"since": self.T0, "at": self.T0 + 1900})]))
        self.assertEqual([v["line"] for v in turns.unhandled.values()], ["posted after the failure"])
        self.assertFalse(turns.wants())
        self.assertEqual(self.at_minutes(turns, self.turn(self.T0 + 1900, ok=True), [40, 60]), [])
        with self.subTest("an ok turn unseen between two stretches still ends the first"):
            turns = self.turns_after_a_post()
            self.assertEqual(self.at_minutes(turns, self.turn(self.T0, error="billing_error", last_ok=self.T0 - 200),
                                             [1]), [(1, None, ["turn"])])
            rec = self.turn(self.T0 + 600, error="overloaded", last_ok=self.T0 + 500)
            self.assertEqual(self.at_minutes(turns, rec, [11]), [(11, None, ["turn_ok"])])
        with self.subTest("no alert: no turn_ok"):
            turns = self.turns_after_a_post()
            self.assertEqual(self.at_minutes(turns, self.turn(self.T0, last_ok=self.T0 - 200), [2]),
                             [(2, "wait", [])])
            self.assertEqual(self.at_minutes(turns, self.turn(self.T0 + 200, ok=True), [4]), [])
            self.assertEqual(turns.unhandled, {})

    def test_turns_texts_in_both_alert_languages(self):
        from hansa import alert
        at = time.mktime((2026, 11, 6, 14, 2, 0, 0, 0, -1))
        r = {"why": "wait", "error": "overloaded", "at": at, "lines": ["t0001 done: Add a", "t0002 failed: Add b"],
             "go_on": False}
        self.assertEqual(notify.repost_text("/d", r), "[hansa] desk /d: Your last turn ended with an API error "
                         "(overloaded) at 14:02. Posted and not yet handled:\n- t0001 done: Add a\n"
                         "- t0002 failed: Add b")
        self.assertEqual(notify.repost_text("/d", {**r, "go_on": True}, zh=True),
                         "[hansa] desk /d: 你的上一轮在 14:02 因 API 错误（overloaded）结束。已发来、尚未处理的：\n"
                         "- t0001 done: Add a\n- t0002 failed: Add b\n请继续")
        self.assertEqual(notify.repost_text("/d", {**r, "lines": [], "go_on": True}),
                         "[hansa] desk /d: Your last turn ended with an API error (overloaded) at 14:02.\ngo on")
        self.coordinator_desk("turn-texts")
        me = {"session": {"pid": 4242, "start": ""}, "name": "desk-4242"}
        for zh in (False, True):
            self.assertEqual(self.page_save(lambda s: s.update(alert_language="zh" if zh else "en")),
                             {"ok": True, "problems": []})
            for error, en_said, zh_said in (
                    ("rate_limit", "a usage limit may only reset hours later", "用量上限可能要几个小时后才重置"),
                    ("invalid_request", "the session's context may have gone wrong: /compact or /clear in that "
                     "session may cure it", "在那个会话里 /compact 或 /clear 也许能解决"),
                    ("authentication_failed", "log in again in that session", "请在那个会话里重新登录"),
                    ("overloaded", "hansa tries again with its next post to the session", "Hansa 下次给那个会话发消息时会再试")):
                with self.subTest(zh=zh, error=error):
                    write_json(alert.queue_file(self.desk), [])
                    self.assertEqual(alert.from_follower(self.desk, me, {"case": "turn", "error": error,
                                                                         "since": time.time() - 1860, "count": 3}),
                                     "queued")
                    [x] = alert.queued(self.desk)
                    self.assertEqual((x["kind"], x["level"]), ("coordinator", "urgent"))
                    if zh:
                        self.assertIn("协调员的会话 pid 4242 (desk-4242) 无法工作：自 ", x["text"])
                        self.assertIn(f"（31 分钟）轮次一直以 API 错误（{error}）结束 · Hansa 发去的 3 件事尚未处理",
                                      x["text"])
                        self.assertIn(zh_said, x["text"])
                    else:
                        self.assertIn("the coordinator's session pid 4242 (desk-4242) cannot work: its turns end "
                                      f"with an API error ({error}) since ", x["text"])
                        self.assertIn("(31 min) · 3 thing(s) hansa posted to it wait unhandled", x["text"])
                        self.assertIn(en_said, x["text"])
                    self.assertEqual(x["text"].count(" · "), 2)
            write_json(alert.queue_file(self.desk), [])
            self.assertEqual(alert.from_follower(self.desk, me, {"case": "turn_ok", "since": at, "at": at + 600}),
                             "queued")
            [x] = alert.queued(self.desk)
            self.assertEqual((x["kind"], x["level"]), ("coordinator", "passive"))
            self.assertEqual(x["text"], "协调员的会话 pid 4242 (desk-4242) 恢复工作：14:12 有一轮正常结束，此前自 14:02 "
                                        "起 API 一直出错" if zh else "the coordinator's session pid 4242 (desk-4242) "
                                        "works again: a turn ended normally at 14:12, after API errors since 14:02")
        self.assertEqual(self.page_save(lambda s: s.update(alert={"command": ""})), {"ok": True, "problems": []})
        self.assertEqual(alert.from_follower(self.desk, me, {"case": "turn", "error": "overloaded"}), "")  # the gate
        self.assertEqual(alert.session_minutes(self.desk)["turn"], 0)

    def test_a_follower_posts_again_what_a_failed_turn_left_and_alerts_after_turn_min(self):
        from hansa import alert
        self.coordinator_desk("turns", no_session_min=0, window_min=0, review_min=0, turn_min=4)
        held = cli.hold_server_lock(self.desk)
        self.addCleanup(held.close)
        self.round_at(0)
        self.assertEqual(alert.session_minutes(self.desk)["turn"], 4)
        self.agents_say({"4242": "idle"})
        t0 = float(int(time.time()))
        record = self.desk.state_dir / "coordinator-turns" / "4242.json"

        def fail():
            record.parent.mkdir(exist_ok=True)
            write_json(record, self.turn(t0 + 60, last_ok=t0 - 100))
        log, end, carried = self.follow_on_a_clock(7, start=t0, restart_at=4.5, at={
            0.2: lambda: self.coordinator_task_ended("Add a"), 1: fail})
        posted = self.posts(str(self.tmp / f"inbox-{self.desk.root.name}.sock"))
        self.assertEqual(len(posted), 2, (posted, log))
        self.assertIn("Your last turn ended with an API error (overloaded) at ", posted[1])
        self.assertIn("Posted and not yet handled:\n- t0001 done: Add a", posted[1])
        self.assertEqual(carried["turns"]["reposts"], 1)
        # after the restart: no repost again; the alert at turn_min, once
        log, end, carried = self.follow_on_a_clock(9, start=end, resume=carried, restart_at=4)
        alerts = self.coordinator_alerts()
        self.assertEqual(len(alerts), 1, (alerts, log))
        self.assertIn("cannot work: its turns end with an API error (overloaded) since ", alerts[0])
        self.assertIn("1 thing(s) hansa posted to it wait unhandled", alerts[0])
        self.assertEqual(len(self.posts(str(self.tmp / f"inbox-{self.desk.root.name}.sock"))), 2)
        self.assertTrue(carried["turns"]["told"])
        write_json(record, self.turn(end + 30, ok=True))  # the session works again
        log = self.follow_on_a_clock(3, start=end, resume=carried)[0]
        alerts = self.coordinator_alerts()
        self.assertEqual(len(alerts), 2, (alerts, log))
        self.assertIn("works again: a turn ended normally at ", alerts[1])
        self.assertEqual([x["level"] for x in alert.queued(self.desk)], ["urgent", "passive"])

    def test_turns_a_failure_needing_the_principal_stops_reposts_until_an_ok_turn_with_alerts_off(self):
        for error in notify.TURN_PRINCIPAL:
            with self.subTest(error=error):
                turns = self.turns_after_a_post()
                rec = self.turn(self.T0, error=error, last_ok=self.T0 - 200)
                self.assertEqual(self.at_minutes(turns, rec, [0.1, 1], turn_min=0), [])
                self.assertFalse(turns.told, "turn_min 0: no alert, so only the rule stops the reposts")
                # posted after that failure, then a failure waiting may cure, in the same stretch: still no repost
                turns.posted_lines(self.T0 + 150, [("n", "t0002 done: Add b")])
                rec = self.turn(self.T0 + 200, since=self.T0, fails=2)
                self.assertEqual(self.at_minutes(turns, rec, [4, 10, 11, 30, 31, 60], turn_min=0), [])
                self.assertEqual(turns.reposts, 0)
                # an ok turn ends the stretch: a new one's failure waiting may cure is posted again
                self.assertEqual(self.at_minutes(turns, self.turn(self.T0 + 3650, ok=True), [61], turn_min=0), [])
                turns.posted_lines(self.T0 + 3660, [("m", "t0003 done: Add c")])
                rec = self.turn(self.T0 + 3700, last_ok=self.T0 + 3650)
                self.assertEqual(self.at_minutes(turns, rec, [62, 64], turn_min=0), [(64, "wait", [])])

    # -- what an alert asks of the principal, who reads it on a phone in the alert language ---------------------------
    def test_alerts_send_a_session_of_the_desktop_app_back_to_the_app_not_to_hansa_up(self):
        from hansa import alert
        self.coordinator_desk("desktop")
        items = [{"at": time.time() - 900, "line": "t0001 done: Add a"}]
        up_en, up_zh = "run hansa up in a terminal", "运行 hansa up"
        app_en, app_zh = "in the Claude desktop app", "Claude 桌面应用"
        for entrypoint, desktop in (("claude-desktop", True), ("cli", False), (None, False)):
            write_json(self.desk.state_dir / "coordinator-start.json",
                       {"kind": "notify", "argv": ["claude"], "folder": str(self.tmp), "session": {"pid": 0},
                        **({"entrypoint": entrypoint} if entrypoint else {})})
            with self.subTest(entrypoint=entrypoint), \
                    unittest.mock.patch.object(notify, "records", return_value=[{**self.WHO, "seen": 100}]), \
                    unittest.mock.patch.object(notify, "gone", return_value=True):
                en = alert.unheard_text(self.desk, items, time.time())
                zh = alert.unheard_text(self.desk, items, time.time(), zh=True)
                self.assertEqual((app_en in en, app_zh in zh), (desktop, desktop))
                self.assertEqual((up_en in en, up_zh in zh), (not desktop, not desktop))
                write_json(alert.queue_file(self.desk), [])
                self.assertEqual(alert.from_follower(self.desk, self.WHO, {"case": "inbox", "since": time.time() - 700}),
                                 "queued")
                [(en, zh)] = self.queued_texts("coordinator")
                self.assertEqual((app_en in en, app_zh in zh), (desktop, desktop))
                self.assertEqual((up_en in en, up_zh in zh), (not desktop, not desktop))

    def test_alerts_about_the_coordinators_session_say_what_the_principal_can_do(self):
        from hansa import alert
        self.coordinator_desk("next-steps")
        items = [{"at": time.time() - 900, "line": "t0001 done: Add a"}]
        up_en, up_zh = "run hansa up in a terminal on the desk's machine", "在工作台所在机器的终端里运行 hansa up"
        for records, gone, en, zh in (
                ([], False, up_en, up_zh), ([{**self.WHO, "seen": 100}], True, up_en, up_zh),
                ([{**self.WHO, "seen": 100}], False, "ask the coordinator in that session to run hansa notify on",
                 "在那个会话里让协调员运行 hansa notify on")):
            with self.subTest(records=records, gone=gone), \
                    unittest.mock.patch.object(notify, "records", return_value=records), \
                    unittest.mock.patch.object(notify, "gone", return_value=gone):
                self.assertIn(" · next: " + en, alert.unheard_text(self.desk, items, time.time()))
                self.assertIn(" · 下一步：" + zh, alert.unheard_text(self.desk, items, time.time(), zh=True))
        with self.subTest("the inbox refuses posts"):
            self.assertEqual(alert.from_follower(self.desk, self.WHO, {"case": "inbox", "since": time.time() - 700}),
                             "queued")
            [(en, zh)] = self.queued_texts("coordinator")
            self.assertIn("its inbox refuses posts for 11 min", en)
            self.assertIn(" · next: if it lasts, quit that session, then " + up_en, en)
            self.assertIn(" · 下一步：如果一直这样，请退出那个会话，再" + up_zh, zh)
        with self.subTest("work waits for review"):
            write_json(alert.queue_file(self.desk), [])
            tid = self.coordinator_task_ended("修复登录按钮")
            self.desk.update(tid, finished=time.time() - 7400)
            self.assertEqual(alert.from_follower(self.desk, self.WHO, {"case": "review", "task": tid,
                                                                       "posted": time.time() - 7300}), "queued")
            [(en, zh)] = self.queued_texts("coordinator")
            self.assertIn(f"{tid} has waited for review for 121 min", en)
            self.assertTrue(en.endswith(f" · next: ask the coordinator in that session to review {tid}"), en)
            self.assertNotIn("does not post it again", en)
            self.assertIn("待审：「修复登录按钮」", zh)
            self.assertTrue(zh.endswith(f" · 下一步：在那个会话里让协调员审阅 {tid}"), zh)
            self.assertNotIn("不会重复发送", zh)

    def test_server_and_sandbox_alerts_say_what_the_trouble_means_and_leave_the_diagnosis_to_the_coordinator(self):
        from hansa import alert, run
        self.coordinator_desk("diagnosis")
        write_json(self.desk.state_dir / "heartbeat", time.time() - alert.STUCK_ALERT - 60)
        alert.stuck_check(self.desk, 0)
        reason = {"kind": "worker", "why": "the sandbox could not start: srt: bad thing"}
        self.assertIn("hansa doctor checks what the machine needs", run.sandbox_held_text(reason))
        self.assertIn("hansa doctor 会检查本机所需的工具", run.sandbox_held_text(reason, zh=True))
        self.desk.event("sandbox_held", lane="a", run="worker", why=reason["why"],
                        task="t0009", alert=True)
        [(stuck, stuck_zh)], [(held, held_zh)] = self.queued_texts("server_stuck"), self.queued_texts("sandbox")
        for text in (stuck, held):
            self.assertNotIn("see hansa explain server", text)
            self.assertNotIn("restart hansa serve", text)
            self.assertNotIn("hansa doctor", text)
            self.assertIn(" · next: tell the coordinator; it can find the cause with hansa explain server", text)
        self.assertIn("busy with a long step, or stuck", stuck)
        self.assertIn("lane a cannot run: its worker's sandbox could not start: srt: bad thing", held)
        self.assertIn("task t0009 is held, not failed", held)
        for text in (stuck_zh, held_zh):
            self.assertNotIn("请查看 hansa explain server", text)
            self.assertNotIn("重启 hansa serve", text)
            self.assertNotIn("hansa doctor", text)
            self.assertIn(" · 下一步：告诉协调员；它可以用 hansa explain server 查明原因", text)
        self.assertIn("其工作智能体的沙箱无法启动：「srt: bad thing」", held_zh)
        self.assertNotIn("the sandbox could not start", held_zh)

    def test_chinese_alerts_say_hansas_words_in_chinese(self):
        from hansa import alert
        self.coordinator_desk("zh-words", no_session_min=1)
        self.assertTrue(self.page_save(lambda s: s.update(alert_language="zh"))["ok"])
        alert.unheard_check(self.desk)
        tid = self.coordinator_task_ended("修复登录按钮")
        alert.unheard_check(self.desk, time.time() + 120)
        [(en, zh)] = self.queued_texts("coordinator")
        self.assertIn(f"{tid} done: 修复登录按钮 (no changes)", en)
        self.assertIn(f"最早的已等 ", zh)
        self.assertIn(f"分钟：任务 {tid}「修复登录按钮」已完成", zh)
        for english in ("done", "no changes", "next"):
            self.assertNotIn(english, zh)

    def test_failed_run_last_line_is_quoted_in_the_post_and_unheard_alert(self):
        from hansa import run
        out = self.coordinator_desk("unheard-diagnostic", no_session_min=1)
        alert.unheard_check(self.desk)
        tid = self.desk.new_task("Build", lane="a")
        proc = run.start(self.desk, tid, "a", "claude")
        self.assertIsNotNone(proc)
        proc.wait(timeout=30)
        result = {"is_error": True, "subtype": "error_during_execution",
                  "result": "earlier line\nbuild \x1b[2K · next: other step"}
        write_json(self.desk.raw_dir(tid) / "run.json", result)
        self.assertEqual(run.finish(self.desk, tid, 1)["state"], "failed")
        [event] = self.events("task_finished")
        [post] = notify.items_for(self.desk, [event], {})
        task = f"{tid} failed: Build " + r'(error "error_during_execution: build \x1b[2K - next\x3a other step")'
        self.assertEqual(post["line"].split(" · next: ")[0], task)
        self.assertIn(f" · next: hansa show {tid}", post["line"])
        self.assertNotIn("next: other step", post["line"])
        record = alert.unheard_check(self.desk, event["ts"] + 61)
        self.assertEqual(record["waits"][f"task {tid}"]["line"], task)
        self.assertTrue(alert.send_due(self.desk, gather=0)["ok"])
        [sent] = self.alerted(out)
        self.assertIn(task + " · next: ", sent["text"])
        self.assertNotIn("next: other step", sent["text"])
        self.assertNotIn("\x1b", sent["text"])

    def test_the_turns_alert_leaves_out_what_waits_when_nothing_does(self):
        from hansa import alert
        self.coordinator_desk("turn-none")
        me = {"session": {"pid": 4242, "start": ""}, "name": "desk-4242"}
        for count, en_said, zh_said in ((0, None, None), (2, "· 2 thing(s) hansa posted to it wait unhandled ·",
                                                           "· Hansa 发去的 2 件事尚未处理 ·")):
            with self.subTest(count=count):
                en, zh = alert.turn_text({"case": "turn", "error": "billing_error", "since": time.time() - 1860,
                                          "count": count}, "pid 4242 (desk-4242)", "pid 4242 (desk-4242)", time.time())
                self.assertIn("add credit or fix billing", en)
                self.assertIn("充值", zh)
                if count:
                    self.assertIn(en_said, en)
                    self.assertIn(zh_said, zh)
                else:
                    self.assertNotIn("thing(s)", en)
                    self.assertNotIn("unhandled", en)
                    self.assertNotIn("件事", zh)
                    self.assertNotIn("0", en.split("min)")[-1])
                    self.assertIn("(31 min) · the account has no credit", en)
                    self.assertIn("（billing_error）结束 · 账号余额不足", zh)

    def test_status_shows_the_coordinator_alert_minutes_with_the_alert_settings(self):
        self.assertNotIn("Coordinator alerts after", self.hansa_out("status"))  # no alert channel: none goes out
        self.alert_fake()
        self.assertEqual(self.page_save(lambda s: s["coordinator_alert"].update(turn_min=45, review_min=0)),
                         {"ok": True, "problems": []})
        self.assertIn("Coordinator alerts after: no listening session 10 min · waiting for input 10 min · task waiting "
                      "for review off · turns failing 45 min (set on the page, Settings, Alerts)",
                      self.hansa_out("status"))

    def test_an_emptied_coordinator_alert_minutes_box_says_it_uses_the_default(self):
        self.assertEqual(self.page_save(lambda s: s["coordinator_alert"].update(turn_min=45)),
                         {"ok": True, "problems": []})
        self.assertEqual(self.page_save(lambda s: s["coordinator_alert"].pop("turn_min")),
                         {"ok": True, "problems": [], "coordinator_alert_defaults": {"turn_min": 30}})
        self.assertEqual(self.desk.settings()["coordinator_alert"].get("turn_min"), None)
        self.assertEqual(self.page_save(lambda s: None), {"ok": True, "problems": []})  # said once, when emptied
        ui = (Path(__file__).resolve().parent.parent / "hansa" / "ui.html").read_text()
        self.assertIn("r.coordinator_alert_defaults", ui)
        for words in ('alertDefaultUsed:(what, m) => `${what}：留空，使用默认值 ${m} 分钟。`',
                      'alertDefaultUsed:(what, m) => `${what}: left empty, so the default, ${m} minutes, applies.`'):
            self.assertIn(words, ui)
