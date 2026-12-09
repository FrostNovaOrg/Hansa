"""The tests of goals and decisions (hansa goal, hansa decide), moved out of tests/test_hansa.py's DeskTest."""
import contextlib
import io
import json
import os
import shlex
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
from hansa import cost, views  # noqa: E402
from hansa.cli import main  # noqa: E402
from hansa.desk import Desk, write_json  # noqa: E402
from hansa.run import Dispatcher  # noqa: E402
from tests.kit import setUpModule  # noqa: E402,F401 - unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402


class GoalTest(DeskCase):
    def test_goal_evidence_checked_verified_merged_and_released(self):
        from hansa import release
        self.hansa("goal", "add", "Export reports")
        tid = self.goal_evidence_task()
        write_json(release.releases_file(self.desk), [self.goal_evidence_release([tid])])
        shown = self.hansa("goal", "show", "g1")
        self.assertIn("check: passed", shown)
        self.assertIn("verification: holds", shown)
        self.assertIn("merge: merged after its merge check", shown)
        self.assertIn("release #1: production · done", shown)
        self.assertIn("missing: nothing", shown)
        data = json.loads(self.hansa("goal", "show", "g1", "--json"))
        self.assertEqual(len(data["chains"]), 1)
        chain = data["chains"][0]
        self.assertEqual(chain["id"], tid)
        self.assertEqual(chain["missing"], [])
        self.assertEqual(chain["releases"][0]["target"], "production")
        self.assertEqual(data["rounds"], 1)
        listed = json.loads(self.hansa("goal", "list", "--json"))[0]
        self.assertEqual([listed["counts"][k] for k in ("merged", "missing", "released")], [1, 0, 1])
        self.assertIn("1 merged, 0 merged missing evidence, 1 released", self.hansa("goal", "list"))

    def test_goal_evidence_missing_uses_the_merge_note_and_text_exemption(self):
        from hansa.run import unverified_note
        self.hansa("goal", "add", "Export")
        tid = self.goal_evidence_task(verdict=None)
        note = unverified_note(self.desk, self.desk.meta(tid))
        self.assertIn("no verification of it holds", note)
        self.assertIn("missing: " + note, self.hansa("goal", "show", "g1"))
        # Once merged, keep exactly what the merge recorded, even if a verdict arrives later.
        self.desk.update(tid, unverified=note)
        vid = self.desk.new_task("Verify", goal="g1", kind="verify", parent=tid)
        self.desk.update(vid, state="done", verdict="holds")
        self.desk.update(tid, verify=vid)
        self.assertIn("missing: " + note, self.hansa("goal", "show", "g1"))
        docs = self.goal_evidence_task(verdict=None)
        self.desk.update(docs, files=["docs/export.md"], merge_check_result=None)
        self.desk.event("task_merged", task=docs)
        data = json.loads(self.hansa("goal", "show", "g1", "--json"))
        self.assertEqual(data["chains"][1]["missing"], [])
        self.assertEqual(data["chains"][1]["merge"], "merged without one")
        self.assertIn("2 merged, 1 merged missing evidence, 0 released", self.hansa("goal", "list"))

    def test_goal_evidence_merge_override_marks_are_missing(self):
        self.hansa("goal", "add", "Export")
        for check, verdict, unchecked, want in (
                ({"ok": False}, "holds", False, "merged despite a failed check or verdict"),
                ({"ok": True}, "does not hold", False, "merged despite a failed check or verdict"),
                ({"ok": False, "could_not_run": True}, "holds", False, "merged despite a failed check or verdict"),
                ({"ok": True}, "holds", True, "merged without one"),
                ({"ok": False}, "holds", True, "merged despite a failed check or verdict")):
            with self.subTest(check=check, verdict=verdict, unchecked=unchecked):
                tid = self.goal_evidence_task(check=check, verdict=verdict)
                # An earlier merge-check result must not overrule the actual merge event.
                self.desk.event("task_merged", task=tid, despite_check=True, merge_not_checked=unchecked)
                chain = json.loads(self.hansa("goal", "show", "g1", "--json"))["chains"][-1]
                self.assertEqual(chain["merge"], want)
                self.assertTrue(chain["despite_check"])
                self.assertEqual(chain["merge_not_checked"], unchecked)
                self.assertIn("merge not checked" if unchecked else want, chain["missing"])
        self.assertIn("missing: merged despite a failed check or verdict", self.hansa("goal", "show", "g1"))
        self.assertIn("5 merged missing evidence", self.hansa("goal", "list"))

    def test_goal_evidence_pending_task_and_all_check_and_verdict_states(self):
        self.hansa("goal", "add", "Export")
        tid = self.goal_evidence_task()
        vid = self.desk.meta(tid)["verify"]
        self.desk.update(tid, state="done", merge_commit=None)
        self.desk.update(vid, state="running", verdict="")
        shown = self.hansa("goal", "show", "g1")
        self.assertIn(tid + " done · 1 round", shown)
        self.assertIn("check: passed", shown)
        self.assertIn("verification: running", shown)
        self.assertIn("merge: not merged", shown)
        self.assertNotIn("missing:", shown)
        for check, expected in ((None, "none"), ({"ok": False}, "failed"),
                                ({"ok": False, "could_not_run": True}, "could not run"), ({"ok": True}, "passed")):
            with self.subTest(check=check):
                self.desk.update(tid, check=check)
                data = json.loads(self.hansa("goal", "show", "g1", "--json"))
                self.assertEqual(data["chains"][0]["check"], expected)
                self.assertIsNone(data["chains"][0]["missing"])
                self.assertIn("check: " + expected, self.hansa("goal", "show", "g1"))
        for state, verdict, expected in (("done", "holds", "holds"), ("done", "holds, with notes", "holds, with notes"),
                                         ("done", "does not hold", "does not hold"), ("done", "unsure", "unsure"),
                                         ("queued", "", "running"), ("failed", "", "none")):
            with self.subTest(state=state, verdict=verdict):
                self.desk.update(vid, state=state, verdict=verdict)
                chain = json.loads(self.hansa("goal", "show", "g1", "--json"))["chains"][0]
                self.assertEqual(chain["verification"], expected)
        self.desk.update(tid, verify="t9999")
        self.assertIn("verification: none", self.hansa("goal", "show", "g1"))

    def test_goal_evidence_two_retries_use_latest_task_and_three_rounds(self):
        from hansa.run import unverified_note
        self.hansa("goal", "add", "Export")
        first = self.goal_evidence_task()
        self.desk.update(first, state="done", merge_commit=None)
        second = self.hansa("retry", first, "Include refunds").split()[0]
        self.desk.update(second, state="done", check={"ok": False})
        last = self.hansa("retry", second, "Fix refunds").split()[0]
        self.desk.update(last, state="merged", files=["refund.py"], check={"ok": True}, merge_check_result={"ok": True})
        shown = self.hansa("goal", "show", "g1")
        self.assertIn(last + " merged · 3 rounds", shown)
        self.assertNotRegex(shown, rf"(?m)^(?:{first}|{second}) ")
        self.assertIn("check: passed", shown)
        note = unverified_note(self.desk, self.desk.meta(last))
        self.assertIn("not this one", note)
        self.assertIn("missing: " + note, shown)
        data = json.loads(self.hansa("goal", "show", "g1", "--json"))
        self.assertEqual(data["rounds"], 3)
        self.assertEqual([c["id"] for c in data["chains"]], [last])
        self.assertEqual(data["chains"][0]["rounds"], 3)

    def test_goal_evidence_one_release_carries_two_chains_and_counts_done_only(self):
        from hansa import release
        self.hansa("goal", "add", "Export")
        first, second, pending = [self.goal_evidence_task() for _ in range(3)]
        records = [self.goal_evidence_release([first, second]),
                   self.goal_evidence_release([first, second], rid=2, target="preview", state="failed"),
                   self.goal_evidence_release([pending], rid=3, state="running"),
                   self.goal_evidence_release([], rid=4, repo=str(self.tmp / "other")),
                   self.goal_evidence_release([second], rid=5, lane="b", base="stable")]
        write_json(release.releases_file(self.desk), records)
        chains = json.loads(self.hansa("goal", "show", "g1", "--json"))["chains"]
        self.assertEqual([[r["id"] for r in c["releases"]] for c in chains], [[1, 2], [1, 2, 5], [3]])
        shown = self.hansa("goal", "show", "g1")
        self.assertEqual(shown.count("release #1: production · done"), 2)
        self.assertEqual(shown.count("release #2: preview · failed"), 2)
        self.assertIn("3 merged, 0 merged missing evidence, 2 released", self.hansa("goal", "list"))

    def test_goal_evidence_truncated_release_uses_recorded_range(self):
        from hansa import release
        self.hansa("goal", "add", "Export")
        tid = self.goal_evidence_task()
        sha = hansa.run.git("rev-parse", "HEAD", cwd=self.repo)
        self.desk.update(tid, merge_commit=sha)
        r = self.goal_evidence_release([], commit=sha, count=2)
        write_json(release.releases_file(self.desk), [r])
        self.assertIn("release #1", self.hansa("goal", "show", "g1"))
        write_json(release.releases_file(self.desk), [{**r, "since": sha}])
        self.assertNotIn("release #1", self.hansa("goal", "show", "g1"))
        write_json(release.releases_file(self.desk), [{**r, "commit": "missing"}])
        self.assertNotIn("release #1", self.hansa("goal", "show", "g1"))

    def test_goal_cost_counts_followups_verifications_and_every_run(self):
        self.hansa("goal", "add", "Export")
        first = self.goal_evidence_task()
        vid = self.desk.meta(first)["verify"]
        self.desk.update(first, state="done", merge_commit=None)
        last = self.hansa("retry", first, "Include refunds").split()[0]
        s = self.desk.settings()
        s["prices"]["goal-model"] = {"in": 10, "out": 20}
        self.desk.save_settings(s)
        usage = {"goal-model": {"in": 1000, "out": 100}}
        for tid in (first, last, vid):
            self.desk.update(tid, finished=time.time(), usage=usage)
        self.desk.update(first, attempts=[{"ended": time.time() - 20 * 86400, "usage": usage}],
                         earlier_runs=[{"ended": time.time(), "usage": usage}])
        data = json.loads(self.hansa("goal", "show", "g1", "--json"))
        self.assertEqual([c["id"] for c in data["chains"]], [last])
        self.assertEqual(data["rounds"], 2)
        self.assertEqual(data["cost"]["tokens"], 5500)
        self.assertEqual(data["cost"]["usd"], .06)
        self.assertEqual(data["cost"]["runs"], 5)
        self.assertIn("cost: 5,500 tokens · $0.060000 worth", self.hansa("goal", "show", "g1"))
        recent = json.loads(self.hansa("cost", "--by", "goal", "--days", "7", "--json"))["by"]["goal"]
        self.assertEqual(recent["g1"]["tokens"], 4400)
        whole = json.loads(self.hansa("cost", "--by", "goal", "--days", "30", "--json"))["by"]["goal"]
        self.assertEqual(whole["g1"], data["cost"])

    def test_cost_by_goal_totals_match_with_two_goals_no_goal_and_coordinator(self):
        for title in ("Export", "Import"):
            self.hansa("goal", "add", title)
        for gid in ("g1", "g2", ""):
            tid = self.desk.new_task("Work", goal=gid)
            self.desk.update(tid, finished=time.time(), provider="claude",
                             usage={"claude-x": {"in": 100, "claude_code_usd": .02}, "unpriced-model": {"out": 5}})
        coordinator = {"rows": [{"day": "2026-11-04", "seat": "coordinator", "lane": "", "task": "",
                                "model": "claude-x", "provider": "claude", "in": 10, "out": 0,
                                "cache_read": 0, "cache_write": 0, "usd": .01}], "turns": []}
        with unittest.mock.patch("hansa.cost.scan", return_value=coordinator):
            for window in (("--days", "1"), ("--since", "2020-01-01 00:00")):
                with self.subTest(window=window):
                    grouped = json.loads(self.hansa("cost", "--by", "goal", "--json", *window))
                    total = json.loads(self.hansa("cost", "--json", *window))["total"]
                    rows = grouped["by"]["goal"]
                    self.assertEqual(set(rows), {"g1", "g2", "(no goal)"})
                    self.assertEqual(rows["(no goal)"]["tokens"], 115)
                    self.assertEqual(rows["g1"]["unpriced_tokens"], 5)
                    for field in ("tokens", "usd", "runs", "turns"):
                        self.assertAlmostEqual(sum(r[field] for r in rows.values()), total[field])
                    self.assertIn("(no goal)", self.hansa("cost", "--by", "goal", *window))

    def test_goal_evidence_empty_goal_and_json_and_help(self):
        self.hansa("goal", "add", "Export")
        data = json.loads(self.hansa("goal", "show", "g1", "--json"))
        self.assertEqual(data["chains"], [])
        self.assertEqual(data["verifications"], [])
        self.assertEqual(data["rounds"], 0)
        self.assertEqual(data["cost"]["usd"], 0)
        self.assertIn("cost: 0 tokens · $0.000000 worth", self.hansa("goal", "show", "g1"))
        self.assertIn("0 merged, 0 merged missing evidence, 0 released", self.hansa("goal", "list"))
        self.hansa("goal", "done", "g1", "No work needed")
        self.assertEqual(json.loads(self.hansa("goal", "list", "--json")), [])
        self.assertEqual(json.loads(self.hansa("goal", "list", "--all", "--json"))[0]["state"], "done")
        for command, words in ((["goal", "show"], ("missing", "cost", "rounds", "--json")),
                               (["goal", "list"], ("missing evidence", "released", "--json")),
                               (["cost"], ("goal", "(no goal)", "--days", "--since"))):
            with contextlib.redirect_stdout(out := io.StringIO()), self.assertRaises(SystemExit) as ended:
                main([*command, "--help"])
            self.assertEqual(ended.exception.code, 0)
            for word in words:
                self.assertIn(word, " ".join(out.getvalue().split()))

    def test_cost_by_goal_without_goals_and_empty_goal_list(self):
        self.assertEqual(self.hansa("goal", "list"), "\n")
        self.assertEqual(json.loads(self.hansa("goal", "list", "--json")), [])
        empty = json.loads(self.hansa("cost", "--by", "goal", "--json"))["by"]["goal"]
        self.assertEqual(set(empty), {"(no goal)"})
        self.assertEqual(empty["(no goal)"]["tokens"], 0)
        tid = self.desk.new_task("Work")
        self.desk.update(tid, finished=time.time(), usage={"unknown": {"in": 10}})
        data = json.loads(self.hansa("cost", "--by", "goal", "--json"))
        self.assertEqual(set(data["by"]["goal"]), {"(no goal)"})
        self.assertEqual(data["by"]["goal"]["(no goal)"]["tokens"], data["total"]["tokens"])
        self.assertIn("(no goal)", self.hansa("cost", "--by", "goal"))

    def test_goal_add_list_status_and_hansa_supplied_time_and_session(self):
        from hansa import goals
        session = {"pid": 12345, "start": "test-session"}
        # The desk clock rounds to milliseconds; raw time.time() bounds can exclude a correct timestamp.
        # Fix the clock on either side of the rounding boundary rather than relying on command timing.
        with unittest.mock.patch("hansa.notify.session_here", return_value=session), \
                unittest.mock.patch("hansa.desk.time.time", return_value=1700000000.1234):
            added = self.hansa("goal", "add", "Export reports", "--why", "I want my orders")
        self.assertEqual(added.split()[0], "g1")
        self.assertIn("Export reports", added)
        self.assertIn("I want my orders", added)
        g = goals.records(self.desk)[0]["g1"]
        self.assertEqual(g["created"], 1700000000.123)
        self.assertEqual(g["session"], session)
        self.assertEqual(g["why"], "I want my orders")
        summary = "g1 Export reports: 0 queued/running, 0 waiting for review, 0 merged, 0 failed, 0 open to-dos"
        self.assertEqual(self.hansa("goal", "list"), summary.replace("0 merged, ",
                         "0 merged, 0 merged missing evidence, 0 released, ") + "\n")
        self.assertIn(summary, self.hansa("status"))
        self.assertIn("why: I want my orders", self.hansa("goal", "show", "g1"))
        with unittest.mock.patch("hansa.desk.time.time", return_value=1700000000.1236):
            added = self.hansa("goal", "add", "Another goal")
        self.assertEqual(added.split()[0], "g2")
        self.assertIn("why: (none)", added)
        self.assertEqual(goals.records(self.desk)[0]["g2"]["created"], 1700000000.124)
        self.hansa("goal", "add", "  Keep\nthese words  ")
        self.assertEqual(goals.records(self.desk)[0]["g3"]["title"], "  Keep\nthese words  ")
        self.assertEqual(len(self.hansa("goal", "list").splitlines()), 3)
        self.assertIn("g3 Keep these words:", self.hansa("goal", "list"))

    def test_goal_decision_replacement_is_append_only_and_refuses_second_replacement(self):
        from hansa import goals
        self.hansa("goal", "add", "Export reports")
        self.hansa("add", "Build the export", "--goal", "g1")
        session = {"pid": 12345, "start": "decision-session"}
        text = "Only the shop's own orders"
        with unittest.mock.patch("hansa.notify.session_here", return_value=session):
            decided = self.hansa("decide", text, "--why", "the principal asked", "--by", "principal",
                                 "--goal", "g1", "--task", "t0001")
        self.assertEqual(decided.split()[0], "d1")
        for expected in (text, "principal", "g1", "Export reports"):
            self.assertIn(expected, decided)
        shown = self.hansa("goal", "show", "g1")
        local = time.strftime("%Y-%m-%d %H:%M", time.localtime(goals.records(self.desk)[1]["d1"]["created"]))
        for expected in (text, "why: the principal asked", "by: principal", local, "task: t0001"):
            self.assertIn(expected, shown)
        files = {p: p.read_bytes() for p in (self.desk.state_dir / "intent").glob("*.json")}
        confirmation = self.hansa("decide", "Include the refund column", "--why", "Show refunds",
                                  "--goal", "g1", "--replaces", "d1")
        self.assertEqual(confirmation.split()[0], "d2")
        self.assertTrue(confirmation.rstrip().endswith(" · replaces d1"))
        for p, original in files.items():
            self.assertEqual(p.read_bytes(), original)
        d1, d2 = goals.records(self.desk)[1].values()
        self.assertEqual((d1["text"], d1["replaced_by"], d1["session"]), (text, "d2", session))
        self.assertEqual(d2["replaces"], "d1")
        self.assertEqual(d2["by"], "coordinator")
        shown = self.hansa("goal", "show", "g1")
        current, replaced = shown.split("replaced decisions:\n")
        self.assertIn("d2 Include the refund column", current)
        self.assertIn("why: Show refunds", current)
        self.assertIn("by: coordinator", current)
        self.assertNotIn("UTC", current)
        self.assertIn(f"d1 {text} · replaced by d2", replaced)
        all_decisions = self.hansa("decisions", "--all")
        self.assertIn("why: the principal asked", all_decisions)
        self.assertIn("by: principal", all_decisions)
        self.assertIn("task: t0001", all_decisions)
        before = goals.entries(self.desk)
        with self.assertRaises(SystemExit) as e:
            self.hansa("decide", "Change again", "--why", "A reason", "--replaces", "d1")
        self.assertIn("d2", str(e.exception))
        self.assertEqual(goals.entries(self.desk), before)

    def test_decide_replaces_several_current_decisions_with_one_entry(self):
        self.hansa("goal", "add", "Export reports")
        self.hansa("decide", "Use CSV", "--why", "Original format", "--goal", "g1")
        self.hansa("decide", "Export orders only", "--why", "Original scope", "--goal", "g1")
        self.hansa("decide", "Keep dates", "--why", "For sorting", "--goal", "g1")
        intent = self.desk.state_dir / "intent"
        before = {p: p.read_bytes() for p in intent.glob("*.json")}
        confirmation = self.hansa("decide", "Export orders and refunds as JSON", "--why", "Include nested totals",
                                  "--replaces", "d1", "--replaces", "d2")
        self.assertEqual(confirmation.split()[0], "d4")
        self.assertTrue(confirmation.rstrip().endswith(" · replaces d1, d2"))
        self.assertEqual(len(list(intent.glob("*.json"))), len(before) + 1)
        self.assertEqual({p: p.read_bytes() for p in before}, before)

        shown = self.hansa("goal", "show", "g1")
        current, replaced = shown.split("replaced decisions:\n")
        listed = self.hansa("decisions")
        all_decisions = self.hansa("decisions", "--all")
        for view in (current, listed, all_decisions):
            self.assertIn("d4 Export orders and refunds as JSON", view)
            self.assertIn(" · replaces d1, d2\n", view)
            self.assertLess(view.index("d4 Export"), view.index("d3 Keep dates"))
        for did, original in (("d1", "Use CSV"), ("d2", "Export orders only")):
            self.assertNotIn(original, current)
            self.assertNotIn(original, listed)
            self.assertIn(f"{did} {original} · replaced by d4", replaced)
            self.assertRegex(all_decisions, rf"{did} {original}\n[^\n]*\n[^\n]* · replaced by d4\n")
        decisions = json.loads(self.hansa("goal", "show", "g1", "--json"))["decisions"]
        self.assertEqual(decisions[0]["replaces"], ["d1", "d2"])

    def test_decide_counts_duplicate_replacement_ids_once(self):
        from hansa import goals
        self.hansa("decide", "Old format", "--why", "Requested")
        self.hansa("decide", "Old scope", "--why", "Requested")
        confirmation = self.hansa("decide", "New format and scope", "--why", "New request",
                                  "--replaces", "d2", "--replaces", "d1", "--replaces", "d2")
        self.assertTrue(confirmation.rstrip().endswith(" · replaces d2, d1"))
        d1, d2, d3 = goals.records(self.desk)[1].values()
        self.assertEqual(d3["replaces"], ["d2", "d1"])
        self.assertEqual((d1["replaced_by"], d2["replaced_by"]), ("d3", "d3"))

    def test_decide_refuses_unknown_or_replaced_id_without_replacing_any(self):
        from hansa import goals
        self.hansa("decide", "Old format", "--why", "Requested")
        self.hansa("decide", "Old scope", "--why", "Requested")
        self.hansa("decide", "New scope", "--why", "New request", "--replaces", "d2")
        before = goals.entries(self.desk)
        # Every id given is checked, not only the last one: a bad id first must be refused too.
        for ids, reason in (
            (("d1", "d99"), "no decision d99"),
            (("d99", "d1"), "no decision d99"),
            (("d1", "d2"), "d2 was already replaced by d3"),
            (("d2", "d1"), "d2 was already replaced by d3"),
        ):
            with self.subTest(replaces=ids):
                args = ["decide", "New format", "--why", "New request"]
                for did in ids:
                    args += ["--replaces", did]
                with self.assertRaisesRegex(SystemExit, reason):
                    self.hansa(*args)
                self.assertEqual(goals.entries(self.desk), before)
                self.assertIn("d1 Old format", self.hansa("decisions"))

    def test_decide_inherits_replaced_decisions_shared_goal_or_no_goal(self):
        from hansa import goals
        self.hansa("goal", "add", "Export reports")
        for goal, (first, second, new) in (("g1", ("d1", "d2", "d3")), ("", ("d4", "d5", "d6"))):
            with self.subTest(goal=goal):
                flag = ("--goal", goal) if goal else ()
                self.hansa("decide", "Use CSV", "--why", "Original format", *flag)
                self.hansa("decide", "Export orders only", "--why", "Original scope", *flag)
                if goal:
                    self.hansa("goal", "done", goal, "Reports delivered")
                output = self.hansa("decide", "Export orders and refunds as JSON", "--why", "Include nested totals",
                                    "--replaces", first, "--replaces", second)
                self.assertIn("tied to goal g1" if goal else "tied to no goal", output)
                self.assertEqual(goals.records(self.desk)[1][new]["goal"], goal)

    def test_decide_rejects_mixed_goals_and_uses_an_explicit_goal(self):
        from hansa import goals
        for title in ("Export reports", "Invoices", "Accounting"):
            self.hansa("goal", "add", title)
        self.hansa("decide", "Use CSV", "--why", "Original format", "--goal", "g1")
        self.hansa("decide", "Export orders only", "--why", "Original scope", "--goal", "g2")
        self.hansa("decide", "Keep dates", "--why", "For sorting")
        before = goals.entries(self.desk)
        args = ("decide", "Unify export rules", "--why", "One format", "--replaces", "d1", "--replaces")
        for other in ("d2", "d3"):
            with self.subTest(other=other):
                with self.assertRaisesRegex(SystemExit, "give --goal G"):
                    self.hansa(*args, other)
                self.assertEqual(goals.entries(self.desk), before)
        output = self.hansa(*args, "d2", "--replaces", "d3", "--goal", "g3")
        self.assertIn("tied to goal g3", output)
        decisions = goals.records(self.desk)[1]
        self.assertEqual(decisions["d4"]["goal"], "g3")
        self.assertEqual([decisions[did]["replaced_by"] for did in ("d1", "d2", "d3")], ["d4"] * 3)

    def test_goal_show_says_a_check_has_not_run_yet_and_none_only_for_a_lane_without_one(self):
        self.hansa("goal", "add", "Export")
        tid = self.desk.new_task("Build the export", goal="g1", lane="a")
        for state in ("queued", "running"):
            with self.subTest(state=state):
                self.desk.update(tid, state=state)
                self.assertIn("check: not run yet", self.hansa("goal", "show", "g1"))
                self.assertEqual(json.loads(self.hansa("goal", "show", "g1", "--json"))["chains"][0]["check"],
                                 "not run yet")
        self.desk.update(tid, state="done")
        self.assertIn("check: none", self.hansa("goal", "show", "g1"))
        self.hansa("lane", "set", "a", "check", "python3 tests.py")
        self.assertNotIn("check: none", self.hansa("goal", "show", "g1"))
        self.assertIn("check: not run", self.hansa("goal", "show", "g1"))
        self.desk.update(tid, check={"ok": True})
        self.assertIn("check: passed", self.hansa("goal", "show", "g1"))

    def test_goal_show_times_are_local_in_the_form_status_uses(self):
        self.hansa("goal", "add", "Export")
        self.hansa("decide", "Choice", "--why", "Reason", "--goal", "g1")
        from hansa import goals
        created = goals.records(self.desk)[0]["g1"]["created"]
        try:  # a zone away from UTC, so that UTC would not pass for local time
            with unittest.mock.patch.dict(os.environ, {"TZ": "Asia/Tokyo"}):
                time.tzset()
                shown = self.hansa("goal", "show", "g1")
                local = time.strftime("%Y-%m-%d %H:%M", time.localtime(created))
        finally:
            time.tzset()
        self.assertIn("created: " + local, shown)
        self.assertIn("· " + local, shown)
        self.assertNotIn("UTC", shown)

    def test_goal_show_marks_closed_tasks_and_verifications(self):
        self.hansa("goal", "add", "Export")
        for state in ("failed", "done"):
            with self.subTest(state=state):
                tid = self.desk.new_task("Build the export", goal="g1", lane="a")
                vid = self.desk.new_task("Verify the export", kind="verify", parent=tid, goal="g1", lane="a")
                self.desk.update(tid, state=state, verify=vid)
                self.desk.update(vid, state=state, error="error: no" if state == "failed" else "")
                shown = self.hansa("goal", "show", "g1")
                self.assertIn(f"{tid} {state} ·", shown)
                self.assertIn(f"{vid} {state} ·", shown)
                self.hansa("close", vid)
                shown = self.hansa("goal", "show", "g1")
                self.assertIn(f"{vid} {state} (closed) ·", shown)
                self.assertIn(f"verification of {tid}", shown)
                self.assertIn(f"{tid} {state} ·", shown)
                self.assertEqual(self.desk.meta(vid)["state"], state)
                self.hansa("close", tid)
                shown = self.hansa("goal", "show", "g1")
                self.assertIn(f"{tid} cancelled (closed) ·", shown)
                self.assertIn(f"{vid} {state} (closed) ·", shown)
        cancelled = self.desk.new_task("Stop before starting", goal="g1", lane="a")
        self.hansa("cancel", cancelled)
        self.assertIn(f"{cancelled} cancelled ·", self.hansa("goal", "show", "g1"))

    def test_goal_show_lists_newest_first_and_counts_old_settled_tasks_with_all_listing_them(self):
        self.hansa("goal", "add", "Export")
        tids = [self.desk.new_task(f"Part {n}", goal="g1", lane="a") for n in range(25)]
        for tid in tids[:3]:
            self.desk.update(tid, state="merged")
        self.desk.update(tids[3], state="cancelled", closed="closed: closed with hansa close")
        self.desk.update(tids[4], state="failed")  # old but not merged or closed: still listed
        shown = self.hansa("goal", "show", "g1")
        self.assertLess(shown.index(tids[-1] + " "), shown.index(tids[-2] + " "))
        for tid in tids[:4]:
            self.assertNotRegex(shown, rf"(?m)^{tid} ")
        self.assertRegex(shown, rf"(?m)^{tids[4]} failed")
        folded = [line for line in shown.splitlines() if "--all" in line]
        self.assertEqual(len(folded), 1)
        self.assertIn("4 ", folded[0])
        self.assertIn("goal show g1 --all", folded[0])
        everything = self.hansa("goal", "show", "g1", "--all")
        for tid in tids:
            self.assertRegex(everything, rf"(?m)^{tid} ")
        self.assertNotIn("goal show g1 --all", everything)
        self.assertLess(everything.index(tids[1] + " "), everything.index(tids[0] + " "))

    def test_decide_says_the_goal_it_is_tied_to_and_a_replacement_keeps_its_goal(self):
        from hansa import goals
        self.hansa("goal", "add", "Export reports")
        self.hansa("goal", "add", "Invoices")
        alone = self.hansa("decide", "Standalone choice", "--why", "No goal needed")
        self.assertEqual(alone.split()[0], "d1")
        self.assertIn("Standalone choice", alone)
        self.assertIn("coordinator", alone)
        self.assertIn("no goal", alone)
        self.hansa("decide", "Old rule", "--why", "Old request", "--goal", "g1", "--by", "principal")
        self.hansa("goal", "done", "g1", "shipped")
        kept = self.hansa("decide", "New rule", "--why", "New request", "--replaces", "d2")
        self.assertEqual(kept.split()[0], "d3")
        self.assertIn("g1", kept)
        self.assertEqual(goals.records(self.desk)[1]["d3"]["goal"], "g1")
        self.assertIn("d3 New rule", self.hansa("goal", "show", "g1"))
        moved = self.hansa("decide", "Newer rule", "--why", "Moved", "--replaces", "d3", "--goal", "g2")
        self.assertIn("g2", moved)
        self.assertEqual(goals.records(self.desk)[1]["d4"]["goal"], "g2")
        self.hansa("decide", "Free rule", "--why", "x", "--replaces", "d1")
        self.assertEqual(goals.records(self.desk)[1]["d5"]["goal"], "")

    def test_goal_decisions_filter_text_reason_case_and_current_newest_first(self):
        self.hansa("goal", "add", "Export")
        self.hansa("goal", "add", "Invoices")
        self.hansa("decide", "Old refund rule", "--why", "Old request", "--goal", "g1")
        self.hansa("decide", "Include the refund column", "--why", "New request", "--goal", "g1", "--replaces", "d1")
        self.hansa("decide", "Show tax", "--why", "Refund accounting", "--goal", "g2", "--by", "assumption")
        self.hansa("decide", "Standalone choice", "--why", "No goal needed")
        filtered = self.hansa("decisions", "--grep", "REFUND")
        self.assertIn("d2 Include", filtered)
        self.assertIn("d3 Show tax", filtered)
        self.assertIn("by: assumption", filtered)
        self.assertNotIn("d1 ", filtered)
        self.assertNotIn("d4 ", filtered)
        self.assertLess(filtered.index("d3 "), filtered.index("d2 "))
        self.assertIn("d1 Old refund rule", self.hansa("decisions", "--grep", "refund", "--all"))
        self.assertNotIn("d3 ", self.hansa("decisions", "--goal", "g1", "--grep", "refund", "--all"))
        self.assertEqual(self.hansa("decisions", "--grep", "missing"), "\n")
        self.hansa("decide", "Latest choice", "--why", "A reason", "--goal", "g1")
        shown = self.hansa("goal", "show", "g1")
        self.assertLess(shown.index("d5 "), shown.index("d2 "))

    def test_goal_missing_references_refuse_without_recording(self):
        from hansa import goals
        self.hansa("goal", "add", "Export")
        original = goals.entries(self.desk)
        calls = [("decide", "Choice", "--why", "Reason", flag, missing)
                 for flag, missing in (("--goal", "g99"), ("--task", "t9999"), ("--replaces", "d99"))]
        calls += [("add", "Work", "--goal", "g99"), ("ask", "Help", "--goal", "g99"),
                  ("goal", "done", "g99", "Finished"), ("goal", "drop", "g99", "No longer needed")]
        for args in calls:
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.hansa(*args)
            self.assertEqual(goals.entries(self.desk), original)
            self.assertEqual(self.desk.tasks(), [])
            self.assertEqual(self.desk.asks(), [])
        for args in (("goal", "show", "g99"), ("decisions", "--goal", "g99")):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.hansa(*args)
        for args in (("add", "Work", "--goal", ""), ("ask", "Help", "--goal", " "),
                     ("decide", "Choice", "--why", "Reason", "--goal", ""),
                     ("decide", "Choice", "--why", "Reason", "--task", ""),
                     ("decide", "Choice", "--why", "Reason", "--replaces", "")):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.hansa(*args)
            self.assertEqual(goals.entries(self.desk), original)

    def test_goal_end_done_drop_outcomes_and_closed_references(self):
        from hansa import goals
        for gid, action, state in (("g1", "done", "done"), ("g2", "drop", "dropped")):
            self.hansa("goal", "add", "Export " + gid)
            self.hansa("decide", "Choice " + gid, "--why", "Reason", "--goal", gid)
            files = {p: p.read_bytes() for p in (self.desk.state_dir / "intent").glob("*.json")}
            session = {"pid": 12345, "start": "ending-session"}
            with unittest.mock.patch("hansa.notify.session_here", return_value=session):
                self.hansa("goal", action, gid, "shipped" if action == "done" else "Plans changed")
            for p, original in files.items():
                self.assertEqual(p.read_bytes(), original)
            self.assertEqual(goals.entries(self.desk)[-1]["session"], session)
            self.assertEqual(self.hansa("goal", "list"), "\n")
            self.assertNotIn(gid + " Export", self.hansa("status"))
            self.assertIn(state + ": " + ("shipped" if action == "done" else "Plans changed"), self.hansa("goal", "list", "--all"))
            self.assertIn("[" + state + "]", self.hansa("goal", "show", gid))
            self.assertIn("Choice " + gid, self.hansa("decisions", "--goal", gid))
            before = goals.entries(self.desk)
            for args in (("add", "Work", "--goal", gid), ("ask", "Help", "--goal", gid),
                         ("decide", "Choice", "--why", "Reason", "--goal", gid), ("goal", action, gid, "Again")):
                with self.subTest(args=args), self.assertRaises(SystemExit) as e:
                    self.hansa(*args)
                self.assertIn(state, str(e.exception))
                self.assertEqual(goals.entries(self.desk), before)

    def test_goal_retry_and_verification_keep_goal_and_show_latest_round_only(self):
        self.hansa("goal", "add", "Export")
        self.hansa("add", "Build the export", "--lane", "a", "--goal", "g1")
        self.assertIn("t0001 queued", self.hansa("goal", "show", "g1"))
        self.desk.update("t0001", state="done")
        self.hansa("retry", "t0001", "Include refunds")
        self.assertEqual(self.desk.meta("t0002")["goal"], "g1")
        shown = self.hansa("goal", "show", "g1")
        self.assertIn("t0002 queued · 2 rounds", shown)
        self.assertNotRegex(shown, r"(?m)^t0001 ")
        # Use the real task runner and git branch so verify follows the ordinary command path.
        self.settle(Dispatcher(self.desk), "t0002")
        self.hansa("verify", "t0002")
        verification = self.desk.meta(self.desk.meta("t0002")["verify"])
        self.assertEqual(verification["goal"], "g1")
        self.assertIn("verification of t0002", self.hansa("goal", "show", "g1"))
        self.assertIn("1 waiting for review", self.hansa("goal", "list"))
        self.assertIn("0 queued/running", self.hansa("goal", "list"))

    def test_goal_reopen_records_why_and_keeps_the_end_on_record(self):
        from hansa import goals
        self.hansa("goal", "add", "Export")
        with self.assertRaises(SystemExit) as e:
            self.hansa("goal", "reopen", "g1", "Not ended yet")
        self.assertIn("open", str(e.exception))
        self.hansa("goal", "done", "g1", "shipped")
        files = {p: p.read_bytes() for p in (self.desk.state_dir / "intent").glob("*.json")}
        for why in ("", "   "):
            with self.subTest(why=why), self.assertRaises(SystemExit):
                self.hansa("goal", "reopen", "g1", why)
        out = self.hansa("goal", "reopen", "g1", "Refunds are missing")
        self.assertEqual(out.split()[0], "g1")
        for part in ("reopened", "done", "shipped", "Refunds are missing"):
            self.assertIn(part, out)
        for p, original in files.items():  # append-only: the end is kept as it was
            self.assertEqual(p.read_bytes(), original)
        last = goals.entries(self.desk)[-1]
        self.assertEqual((last["event"], last["id"], last["why"]), ("goal_reopened", "g1", "Refunds are missing"))
        self.assertIn("g1 Export", self.hansa("goal", "list"))
        self.hansa("add", "Add refunds", "--goal", "g1")  # an open goal takes new work again
        shown = self.hansa("goal", "show", "g1")
        self.assertIn("[open]", shown)
        history = shown[shown.index("history:"):shown.index("current decisions:")]
        self.assertIn("done: shipped", history)
        self.assertIn("reopened", history)
        self.assertIn("Refunds are missing", history)
        self.assertLess(history.index("shipped"), history.index("Refunds"))
        self.hansa("goal", "drop", "g1", "Plans changed")
        self.assertIn("reopened", self.hansa("goal", "reopen", "g1", "Back on"))
        with self.assertRaises(SystemExit):
            self.hansa("goal", "reopen", "g99", "No such goal")

    def test_goal_tie_ties_tasks_and_todos_in_any_state_moving_them_from_another_goal(self):
        from hansa import goals
        self.hansa("goal", "add", "Export")
        self.hansa("goal", "add", "Invoices")
        first = self.desk.new_task("Build the export", lane="a")
        self.desk.update(first, state="done")
        retry = self.desk.new_task("Build the export again", lane="a", parent=first)
        merged = self.desk.new_task("Old work", lane="a", goal="g1")
        self.desk.update(merged, state="merged")
        n = self.desk.add_ask("Sign the contract")
        other = self.desk.add_ask("Pick a name", goal="g1")
        files = {p: p.read_bytes() for p in (self.desk.state_dir / "intent").glob("*.json")}
        out = self.hansa("goal", "tie", "g2", retry, merged, f"#{n}", str(other), retry)
        self.assertEqual(out.split()[0], "g2")
        # The chain line names only the asked task whose chain holds it, once.
        line = next(x for x in out.splitlines() if x.strip().startswith(f"{first}:"))
        self.assertEqual(line.split("retry chain of", 1)[1].strip(), retry)
        for item in (first, retry, merged, f"#{n}", f"#{other}"):
            self.assertIn(item, out)
        self.assertIn("from g1", out)
        for p, original in files.items():
            self.assertEqual(p.read_bytes(), original)
        self.assertEqual([self.desk.meta(t)["goal"] for t in (first, retry, merged)], ["g2"] * 3)
        self.assertEqual({a["id"]: a.get("goal") for a in self.desk.asks()}, {n: "g2", other: "g2"})
        last = goals.entries(self.desk)[-1]
        self.assertEqual((last["event"], last["id"]), ("goal_tied", "g2"))
        self.assertEqual(last["from"][merged], "g1")
        shown = self.hansa("goal", "show", "g2")
        self.assertRegex(shown, rf"(?m)^{retry} queued · 2 rounds")
        self.assertRegex(shown, rf"(?m)^{merged} merged")
        self.assertIn(f"#{n} Sign the contract", shown)
        self.assertIn("history:", shown)
        self.assertIn(f"{merged} (from g1)", shown)
        left = self.hansa("goal", "show", "g1")
        self.assertNotRegex(left, rf"(?m)^{merged} ")
        self.assertNotIn("Pick a name", left)
        self.assertIn("moved to g2", left)
        self.assertIn("1 queued/running", self.hansa("goal", "list"))
        # Tying it again changes and records nothing; a retry keeps the goal it was tied to.
        before = goals.entries(self.desk)
        self.assertIn("already", self.hansa("goal", "tie", "g2", retry))
        self.assertEqual(goals.entries(self.desk), before)
        self.desk.update(retry, state="done")
        self.assertEqual(self.desk.meta(self.hansa("retry", retry, "More").split()[0])["goal"], "g2")
        # Unknown ids, a word, or an ended goal refuse the whole tie.
        self.hansa("goal", "done", "g1", "shipped")
        for args in (("g2", "t9999"), ("g2", merged, "#99"), ("g2", "export"), ("g1", merged), ("g99", merged)):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.hansa("goal", "tie", *args)
            self.assertEqual(goals.entries(self.desk)[-1]["event"], "goal_ended")
            self.assertEqual(self.desk.meta(merged)["goal"], "g2")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.hansa("goal", "tie", "g2")

    def test_goal_tie_invalid_reference_explains_tasks_and_todos(self):
        from hansa import goals
        self.hansa("goal", "add", "Export")
        tid = self.desk.new_task("Build the export", lane="a")
        before = goals.entries(self.desk), self.desk.tasks(), self.desk.asks()
        for ref in ("bogus", "T0001", "t1", "t0001/"):
            with self.subTest(ref=ref):
                refused = self.refused("goal", "tie", "g1", tid, ref)
                for part in ("no task", ref, "lowercase t", "digits", "to-do", "#1 or 1", "nothing was tied"):
                    self.assertIn(part, refused)
                self.assertEqual((goals.entries(self.desk), self.desk.tasks(), self.desk.asks()), before)

    def test_goal_tie_moves_followups_and_verifications_with_the_chain(self):
        self.hansa("goal", "add", "Export")
        self.hansa("goal", "add", "Invoices")
        first = self.desk.new_task("Build the export", lane="a", goal="g1")
        self.desk.update(first, state="done")
        follow = self.desk.new_task("Follow up on the export", lane="a", parent=first)
        vid = self.desk.new_task("Verify the export", kind="verify", parent=first, lane="a")
        other = self.desk.new_task("Unrelated", lane="a", goal="g1")
        out = self.hansa("goal", "tie", "g2", follow)
        self.assertEqual([self.desk.meta(t)["goal"] for t in (first, follow, vid, other)], ["g2", "g2", "g2", "g1"])
        for tid in (first, vid):
            line = next(x for x in out.splitlines() if x.strip().startswith(f"{tid}:"))
            self.assertIn("from g1", line)
            self.assertEqual(line.split("retry chain of", 1)[1].strip(), follow)
        self.assertNotIn(other, out)

    def test_goal_done_with_open_work_ends_it_and_lists_what_is_open(self):
        self.hansa("goal", "add", "Export")
        queued = self.desk.new_task("Queued part", goal="g1")
        running = self.desk.new_task("Running part", goal="g1")
        review = self.desk.new_task("Review part", goal="g1")
        settled = self.desk.new_task("Merged part", goal="g1")
        self.desk.update(running, state="running")
        self.desk.update(review, state="done")
        self.desk.update(settled, state="merged")
        n = self.desk.add_ask("Approve the layout", goal="g1")
        out = self.hansa("goal", "done", "g1", "shipped")
        self.assertEqual(out.split()[:2], ["g1", "done;"])
        self.assertIn("still open", out)
        for tid, state in ((queued, "queued"), (running, "running"), (review, "waiting for review")):
            self.assertRegex(out, rf"(?m)^\s*{tid} {state}")
        self.assertRegex(out, rf"(?m)^\s*#{n} .*Approve the layout")
        self.assertNotIn(settled, out)
        self.assertIn("[done]", self.hansa("goal", "show", "g1"))
        self.hansa("goal", "add", "Quiet")
        self.assertEqual(self.hansa("goal", "done", "g2", "nothing left"), "g2 done\n")

    def test_goal_help_names_reopen_and_tie(self):
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
            main(["goal", "--help"])
        for word in ("reopen", "tie"):
            self.assertIn(word, out.getvalue())
        topic = self.hansa("help", "intent-records")
        self.assertIn("hansa goal reopen", topic)
        self.assertIn("hansa goal tie", topic)

    def test_decide_help_explains_repeating_replacements(self):
        self.assertIn("Repeat for several decisions.", " ".join(self.hansa("help", "decide").split()))
        topic = self.hansa("help", "intent-records")
        self.assertIn("--replaces d5 --replaces d7", topic)
        self.assertIn("Give `--goal G` if their goals differ", topic)

    def test_goal_automatic_verification_inherits_goal(self):
        self.hansa("goal", "add", "Export")
        self.hansa("add", "Add hello.txt", "--lane", "a", "--goal", "g1", "--verify")
        d = Dispatcher(self.desk)
        self.settle(d, "t0001")
        d.tick()
        verification = self.desk.meta(self.desk.meta("t0001")["verify"])
        self.assertEqual(verification["goal"], "g1")
        self.settle(d, verification["id"])

    def test_goal_retry_keeps_ended_goal_and_shows_latest_round_only(self):
        for action in ("done", "drop"):
            with self.subTest(action=action):
                gid = self.hansa("goal", "add", "Export").split()[0]
                tid = self.hansa("add", "Build the export", "--lane", "a", "--goal", gid).split()[0]
                self.desk.update(tid, state="done")
                self.hansa("goal", action, gid, "Plans settled")
                retry = self.hansa("retry", tid, "Include refunds").split()[0]
                m = self.desk.meta(retry)
                self.assertEqual((m["state"], m["goal"], m["parent"]), ("queued", gid, tid))
                shown = self.hansa("goal", "show", gid)
                self.assertIn(f"{retry} queued · 2 rounds", shown)
                self.assertNotRegex(shown, rf"(?m)^{tid} ")

    def test_goal_manual_verification_keeps_ended_goal(self):
        d = Dispatcher(self.desk)
        for action in ("done", "drop"):
            with self.subTest(action=action):
                gid = self.hansa("goal", "add", "Export").split()[0]
                tid = self.hansa("add", "Add hello.txt", "--lane", "a", "--goal", gid).split()[0]
                self.assertEqual(self.settle(d, tid)["state"], "done")
                self.hansa("goal", action, gid, "Plans settled")
                self.hansa("verify", tid)
                verification = self.desk.meta(self.desk.meta(tid)["verify"])
                self.assertEqual((verification["state"], verification["goal"], verification["parent"]),
                                 ("queued", gid, tid))
                shown = self.hansa("goal", "show", gid)
                self.assertIn(f"{verification['id']} queued", shown)
                self.assertIn(f"verification of {tid}", shown)
                self.settle(d, verification["id"])

    def test_goal_automatic_verification_keeps_goal_ended_during_check(self):
        ready, release = self.tmp / "check-ready", self.tmp / "check-release"
        gate = self.tmp / "check.py"
        gate.write_text("from pathlib import Path\nimport time\n"
                        f"Path({str(ready)!r}).touch()\n"
                        "deadline = time.monotonic() + 90\n"
                        f"while not Path({str(release)!r}).exists():\n"
                        "    if time.monotonic() >= deadline: raise SystemExit('check was not released')\n"
                        "    time.sleep(.05)\n")
        self.addCleanup(release.touch)
        s = self.desk.settings()
        s["lanes"]["a"]["check"] = f"{shlex.quote(sys.executable)} {shlex.quote(str(gate))}"
        self.assertEqual(self.desk.save_settings(s), [])
        self.hansa("goal", "add", "Export")
        self.hansa("add", "Add hello.txt", "--lane", "a", "--goal", "g1", "--verify")
        d = Dispatcher(self.desk)
        try:
            deadline = time.monotonic() + 60
            while not ready.exists() and time.monotonic() < deadline:
                d.tick()
                time.sleep(.05)
            self.assertTrue(ready.exists(), self.desk.meta("t0001"))
            self.assertEqual(self.desk.meta("t0001")["phase"], "checking")
            self.assertNotIn("verify", self.desk.meta("t0001"))
            self.hansa("goal", "done", "g1", "shipped")
            self.desk.pause("Keep the verification queued so its state can be checked")
        finally:
            release.touch()
            parent = self.settle(d, "t0001")
        d.tick()
        self.assertTrue(parent["check"]["ok"], parent)
        parent = self.desk.meta("t0001")
        self.assertNotIn("verify_after_error", parent, parent)
        verification = self.desk.meta(parent["verify"])
        self.assertEqual((verification["state"], verification["goal"], verification["parent"]),
                         ("queued", "g1", "t0001"))
        self.assertIn("verification of t0001", self.hansa("goal", "show", "g1"))

    def test_goal_ask_open_todos_counts_and_closing(self):
        self.hansa("goal", "add", "Export")
        self.hansa("ask", "Which fields?", "--goal", "g1")
        self.hansa("ask", "Unrelated")
        self.assertIn("#1 Which fields?", self.hansa("goal", "show", "g1"))
        self.assertNotIn("Unrelated", self.hansa("goal", "show", "g1"))
        self.assertIn("1 open to-dos", self.hansa("goal", "list"))
        self.assertIn("1 open to-dos", self.hansa("status"))
        with self.assertRaises(SystemExit):
            self.hansa("ask", "Close", "--close", "1", "--goal", "g1")
        self.hansa("ask", "Orders and refunds", "--close", "1")
        self.assertNotIn("Which fields?", self.hansa("goal", "show", "g1"))
        self.assertIn("0 open to-dos", self.hansa("goal", "list"))
        self.assertEqual(self.desk.asks()[0]["goal"], "g1")

    def test_linked_todo_records_and_lists_the_task(self):
        self.hansa("goal", "add", "Export")
        tid = self.desk.new_task("Export reports", lane="a")
        out = self.hansa("ask", "Review the sample", "--holds", "--task", tid, "--why", "Choose the fields",
                         "--goal", "g1")
        self.assertIn("#1", out)
        until = "until the principal has answered and you close it with their answer"
        self.assertIn(f"It holds the merge of {tid} {until}", out)
        self.assertIn("prevent T and its retry chain from merging " + until,
                      " ".join(self.hansa("help", "ask").split()))
        [a] = self.desk.asks()
        self.assertEqual((a["holds_task"], a["holds"], a["why"], a["goal"]), (tid, True, "Choose the fields", "g1"))
        self.assertNotIn("task", a)
        self.assertIn(f"holds the merge of {tid}", self.hansa("ask").splitlines()[1])
        status = self.hansa("status").splitlines()
        self.assertTrue(any(tid in line and "merge held by #1" in line for line in status))
        self.assertTrue(any("#1" in line and f"holds the merge of {tid}" in line for line in status))
        self.hansa("ask", "--close", "1", "Sample approved")
        closed = self.hansa("ask", "--closed")
        self.assertIn(f"held the merge of {tid}", closed.splitlines()[1])
        self.assertIn("outcome: Sample approved", closed)

    def test_linked_todo_requires_holds_and_a_valid_work_task(self):
        tid = self.desk.new_task("Export reports", lane="a", state="done")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            self.hansa("ask", "Approve", "--task", tid)
        self.assertIn("--task goes with --holds", err.getvalue())
        for args in (("--task", ""), ("--task", tid, "--close", "1"), ("--task", tid, "--closed")):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.hansa("ask", "Approve", "--holds", *args)
        vid = self.desk.new_task("Verify reports", kind="verify", parent=tid)
        merged = self.desk.new_task("Already landed", state="merged")
        self.hansa("close", tid)
        for target, why in ((tid, "closed without merging"), (vid, "verification"), (merged, "already merged"),
                            ("t9999", "no task")):
            with self.subTest(target=target):
                out = self.refused("ask", "Approve", "--holds", "--task", target)
                self.assertIn(target, out)
                self.assertIn(why, out)
        self.assertEqual(self.desk.asks(), [])
        self.hansa("retry", tid, "--fresh")
        self.hansa("ask", "Approve", "--holds", "--task", tid)
        self.assertIn(f"holds the merge of {tid} and its retries", self.hansa("ask"))

    def test_closed_parent_can_be_linked_after_an_interrupted_retry(self):
        tid = self.desk.new_task("Review reports", lane="a", state="done")
        self.hansa("close", tid)
        retry = self.desk.new_task("Revise reports", lane="a", parent=tid, fresh=True)
        self.desk.update(retry, created=None)  # its parent link identifies it even without a creation time
        self.hansa("ask", "Approve the revision", "--holds", "--task", tid)
        self.assertIn(f"holds the merge of {tid} and its retries", self.hansa("ask"))
        self.assertIn("#1", self.desk.merge_hold(retry)[0])

    def test_adding_a_todo_preserves_an_unreadable_record(self):
        self.desk.asks_path.write_text("[")
        refused = self.refused("ask", "Another question")
        self.assertIn("could not be read", refused)
        self.assertIn(str(self.desk.asks_path), refused)
        self.assertEqual(self.desk.asks_path.read_text(), "[")
        task = self.desk.new_task("Review")
        path = self.desk.tasks_dir / task / "meta.json"
        path.write_text("{")
        self.assertIn(str(path), self.refused("ask", "Another question", "--holds", "--task", task))

    def test_status_reports_unreadable_todos_with_the_path(self):
        self.hansa("goal", "add", "Reports")
        for content in (b'{"requests": []}', b"[null]", b"\xff"):
            with self.subTest(content=content):
                self.desk.asks_path.write_bytes(content)
                if content == b"\xff":
                    with self.assertRaises(UnicodeDecodeError):
                        self.desk.asks()
                else:
                    self.assertEqual(self.desk.asks(), json.loads(content))
                shown = self.hansa("status")
                [warning] = [line for line in shown.splitlines() if str(self.desk.asks_path) in line]
                for words in ("cannot be read", "to-dos are not shown", "hold nothing"):
                    self.assertIn(words, warning)
                self.assertIn("Reports", shown)

    def test_closing_a_linked_todo_needs_only_the_principals_answer(self):
        tid = self.desk.new_task("Export reports", lane="a")
        self.hansa("ask", "Approve reports", "--holds", "--task", tid)
        with unittest.mock.patch.object(Desk, "tasks", side_effect=AssertionError("listed all tasks")):
            self.assertIn(f"holds the merge of {tid} and its retries", self.hansa("ask"))
            self.hansa("ask", "--close", "1", "Reviewed")
            self.assertIn(f"held the merge of {tid} and its retries", self.hansa("ask", "--closed"))

    def test_task_close_and_cancel_leave_linked_todos_open(self):
        for n, (state, command) in enumerate((("done", "close"), ("queued", "cancel")), 1):
            tid = self.desk.new_task("Export reports", lane="a", state=state)
            self.hansa("ask", "Approve reports", "--holds", "--task", tid)
            self.hansa(command, tid)
            self.assertEqual(self.desk.meta(tid)["state"], "cancelled")
            self.assertIsNone(self.desk.asks()[n - 1]["closed"])

    def test_goal_counts_states_and_status_limit(self):
        from hansa import goals
        for n in range(1, 8):
            self.hansa("goal", "add", f"Export {n}")
        for state in ("queued", "running", "done", "merging", "merged", "failed", "cancelled"):
            tid = self.desk.new_task(state, goal="g1")
            self.desk.update(tid, state=state)
        self.desk.new_task("Unrelated", state="failed")
        self.assertEqual(goals.summaries(self.desk)[0]["counts"],
                         {"active": 2, "review": 2, "merged": 1, "failed": 1, "todos": 0})
        # Status's goal rendering is independent of the synthetic running task's process metadata.
        st = views.status(self.desk)
        shown = views.status_text(st)
        for n in range(1, 6):
            self.assertIn(f"g{n} Export {n}:", shown)
        self.assertNotIn("g6 Export 6:", shown)
        self.assertIn("and 2 more: hansa goal list", shown)
        self.assertEqual(len(self.hansa("goal", "list").splitlines()), 7)

    def test_goal_and_decision_known_keys_refused_and_no_release_word_scan(self):
        from hansa import goals
        secret = "sk-fixture-goal-records-000000001"
        self.desk.write_key("fixture", secret)
        self.hansa("goal", "add", "Export")
        original = goals.entries(self.desk)
        for args in (("goal", "add", secret), ("goal", "add", "Safe", "--why", secret),
                     ("decide", secret, "--why", "Reason"), ("decide", "Safe", "--why", secret),
                     ("goal", "done", "g1", secret), ("goal", "drop", "g1", secret)):
            with self.subTest(args=args), self.assertRaises(SystemExit) as e:
                self.hansa(*args)
            self.assertIn("key", str(e.exception))
            self.assertNotIn(secret, str(e.exception))
            self.assertEqual(goals.entries(self.desk), original)
        self.assertEqual(self.page_save(lambda s: s.update(release_forbidden=["refund"])), {"ok": True, "problems": []})
        self.assertEqual(self.hansa("goal", "add", "refund").split()[0], "g2")
        self.assertEqual(self.hansa("decide", "refund", "--why", "refund").split()[0], "d1")

    def test_goal_empty_text_refused_without_entries(self):
        from hansa import goals
        self.hansa("goal", "add", "Export")
        before = goals.entries(self.desk)
        for args in (("goal", "add", " "), ("decide", " ", "--why", "Reason"),
                     ("decide", "Choice", "--why", " "), ("goal", "done", "g1", " "),
                     ("goal", "drop", "g1", " ")):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.hansa(*args)
            self.assertEqual(goals.entries(self.desk), before)
        for args in (("decide", "Choice"), ("decide", "Choice", "--why", "Reason", "--by", "worker")):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.hansa(*args)
            self.assertEqual(goals.entries(self.desk), before)

    def test_goal_simultaneous_decisions_have_distinct_ids_and_keep_both(self):
        from hansa import goals
        self.hansa("goal", "add", "Export")
        argv = [sys.executable, "-m", "hansa", "--desk", str(self.desk.root), "decide"]
        processes = []
        with self.desk.lock():
            for text in ("Include orders", "Include refunds"):
                processes.append(subprocess.Popen(argv + [text, "--why", "Requested", "--goal", "g1"],
                                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        try:
            outputs = [p.communicate(timeout=60) for p in processes]
        finally:
            for p in processes:
                p.wait(timeout=60)
        self.assertEqual([p.returncode for p in processes], [0, 0], outputs)
        self.assertEqual({out.split()[0] for out, err in outputs}, {"d1", "d2"})
        self.assertEqual({d["text"] for d in goals.records(self.desk)[1].values()}, {"Include orders", "Include refunds"})

    def test_goal_records_survive_server_restart_and_fresh_commands(self):
        from hansa import goals
        self.hansa("goal", "add", "Export", "--why", "As the principal said")
        self.hansa("decide", "Orders", "--why", "First request", "--goal", "g1")
        self.hansa("decide", "Refunds too", "--why", "Next request", "--goal", "g1", "--replaces", "d1")
        self.hansa("goal", "done", "g1", "shipped")
        expected = self.hansa("goal", "show", "g1")
        files = {p: p.read_bytes() for p in (self.desk.state_dir / "intent").glob("*.json")}
        self.desk.pause("Keep this persistence test from starting work")
        Dispatcher(self.desk).tick()
        restarted = Desk(self.desk.root)
        Dispatcher(restarted).tick()
        self.assertEqual(goals.records(self.desk), goals.records(restarted))
        result = subprocess.run([sys.executable, "-m", "hansa", "--desk", str(self.desk.root), "goal", "show", "g1"],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, expected)
        for p, original in files.items():
            self.assertEqual(p.read_bytes(), original)
        self.assertEqual(self.hansa("goal", "add", "Next").split()[0], "g2")
        self.assertEqual(self.hansa("decide", "Next choice", "--why", "Next request").split()[0], "d3")

    def test_goal_empty_desk_keeps_existing_commands_and_documents_help(self):
        self.assertEqual(self.hansa("goal", "list"), "\n")
        self.assertEqual(self.hansa("goal", "list", "--all"), "\n")
        self.assertEqual(self.hansa("decisions"), "\n")
        self.assertNotIn("queued/running", self.hansa("status"))
        self.hansa("add", "Ordinary task")
        self.desk.update("t0001", state="done")
        self.hansa("retry", "t0001", "Follow up")
        self.assertNotIn("goal", self.desk.meta("t0002"))
        self.hansa("ask", "Ordinary question")
        self.assertNotIn("goal", self.desk.asks()[0])
        for args in (("goal",), ("goal", "add"), ("goal", "list"), ("goal", "show"), ("goal", "done"),
                     ("goal", "drop"), ("decide",), ("decisions",), ("add",), ("ask",)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
                main([*args, "--help"])
            self.assertEqual(e.exception.code, 0)
            self.assertIn("goal", out.getvalue())
            if args[0] == "goal" and len(args) == 2:
                self.assertEqual(self.hansa("help", *args), out.getvalue())
        self.assertIn("Goals and product decisions", self.hansa("help", "intent-records"))

    # -- hansa hide: the coordinator adds to what workers may not read; only the principal removes ----------------
    def test_cost_counts_a_blocked_runs_usage_and_goals_count_it(self):
        from hansa import goals
        self.hansa("goal", "add", "Export reports")
        m, _, _ = self.blocked_run(Dispatcher(self.desk), "work", "start", self.SAFETY_SHAPES[0][1])
        self.assertEqual(m["usage"]["mimo-x"]["in"], 30)
        self.assertEqual(sum(r["in"] for r in cost.report(self.desk, 1)["rows"] if r["task"] == m["id"]), 30)
        self.desk.update(m["id"], goal="g1")
        [g] = goals.summaries(self.desk)
        self.assertEqual((g["counts"]["blocked"], g["counts"]["failed"]), (1, 0))
        self.assertIn("1 blocked", goals.summary_text(g))

    def test_a_blocked_todo_is_in_the_alerts_language_and_tied_to_the_goal(self):
        self.hansa("goal", "add", "Export reports")
        s = self.desk.settings()
        s["alert_language"] = "zh"
        self.assertEqual(self.desk.save_settings(s, by="page"), [])
        f = self.safety_lane("start", {})
        f.write_text(json.dumps({"at": "start", "shape": self.SAFETY_SHAPES[0][1], "mark": "MARKzh"}))
        tid = self.desk.new_task("Build the export", goal="g1", lane="a")
        m = self.settle(Dispatcher(self.desk), tid)
        [todo] = [a for a in self.desk.asks() if a.get("task") == tid]
        self.assertEqual((todo["goal"], todo["holds"], todo["by"]), ("g1", True, "hansa"))
        self.assertIn("安全检查", todo["text"])
        self.assertIn(f".hansa/blocked/{tid}/", todo["text"])
        self.assertEqual(m["blocked"]["todo"], todo["id"])

    def test_a_closed_failed_task_no_longer_counts_failed_in_its_goal(self):
        self.hansa("goal", "add", "Export")
        tid = self.desk.new_task("Build the export", goal="g1", lane="a")
        self.desk.update(tid, state="failed", error="error: no")
        self.assertIn("1 failed", self.hansa("goal", "list"))
        self.assertEqual(views.status(self.desk)["goals"][0]["counts"]["failed"], 1)
        self.hansa("close", tid)
        closed = self.desk.new_task("Closed without merging", goal="g1", lane="a")
        self.desk.update(closed, state="done")
        self.hansa("close", closed)  # as a task closed from review is counted
        self.assertIn("0 failed", self.hansa("goal", "list"))
        [listed] = json.loads(self.hansa("goal", "list", "--json"))
        self.assertEqual((listed["counts"]["failed"], views.status(self.desk)["goals"][0]["counts"]["failed"]), (0, 0))
        shown = self.hansa("goal", "show", "g1")
        self.assertIn(f"{tid} cancelled", shown)
        self.assertIn(f"{closed} cancelled", shown)

    def test_retry_records_goal_keeps_merged_release_and_evidence(self):
        from hansa import goals, release
        self.hansa("goal", "add", "Export reports")
        first = self.goal_evidence_task(unverified="Recorded missing evidence")
        write_json(release.releases_file(self.desk), [self.goal_evidence_release([first])])
        original = goals.show(self.desk, "g1")["chains"][0]
        follow = self.hansa("retry", first, "More on top").split()[0]
        for state in ("queued", "cancelled"):
            with self.subTest(state=state):
                if state == "cancelled":
                    self.hansa("cancel", follow)
                shown = json.loads(self.hansa("goal", "show", "g1", "--json"))
                chains = {m["id"]: m for m in shown["chains"]}
                self.assertIn(first, chains)
                self.assertEqual(chains[first], original)
                self.assertEqual(chains[follow]["state"], state)
                self.assertIn(f"retry of {first}", chains[follow]["title"])
                self.assertEqual((chains[follow]["rounds"], shown["rounds"]), (1, 2))
                self.assertIn("1 merged, 1 merged missing evidence, 1 released", self.hansa("goal", "list"))
                text = self.hansa("goal", "show", "g1")
                for word in (first + " merged", follow + " " + state, "release #1", "Recorded missing evidence"):
                    self.assertIn(word, text)
                [page] = goals.page_list(self.desk)
                self.assertEqual([page["counts"][k] for k in ("merged", "missing", "released")], [1, 1, 1])
                self.assertEqual(page["chains"], shown["chains"])

    def test_the_one_place_that_decides_says_why_a_follow_up_starts_anew(self):
        from hansa import run
        tid = self.continued_parent()
        new, _ = self.follow_up(tid, "Make the badge bold")  # queued, not started
        p = self.desk.settings()["providers"]["mimo"]
        m = self.desk.meta(new)
        decide = lambda m, p=p: run.continuation(self.desk, m, "a", "mimo", p, "mimo-x")
        self.assertEqual(decide(m)["from"], tid)
        self.assertIn("Codex", decide(m, {**p, "kind": "codex"})["new"])
        self.assertIn("left no conversation record", decide({**m, "attempts": [{"kind": "network"}]})["new"])
        self.assertIsNone(run.continuation(self.desk, self.desk.meta(tid), "a", "mimo", p, "mimo-x"))  # no follow-up
        self.desk.update(tid, conversation={"from": "t0000", "own": self.desk.meta(tid)["session_id"],
                                            "before": {"mimo-x": {"in": 5, "out": 1}}})
        went = decide(m)  # a follow-up of one that went on goes on too, from its own (forked) session
        self.assertEqual((went["from"], went["session"]), (tid, self.desk.meta(tid)["session_id"]))
        self.assertEqual(went["before"]["mimo-x"]["in"], 300 + 5)  # its answer counts the whole chain in
        self.desk.update(tid, conversation=None)
        home = run.config_home(self.desk, "mimo", p)
        for f in home.glob(f"projects/*/{self.desk.meta(tid)['session_id']}.jsonl"):
            f.unlink()  # removed by age, say
        self.assertIn("record is not on this machine", decide(m)["new"])

    def test_the_one_place_that_decides_says_why_a_restarted_try_starts_anew(self):
        from hansa import run
        self.restart_lane("econnreset")
        p = self.desk.settings()["providers"]["mimo"]
        tid = self.desk.new_task("Fix the badge")
        proc = run.start(self.desk, tid, "a", "mimo")
        self.assertEqual(proc.wait(timeout=60), 1)
        m = run.finish(self.desk, tid, 1)
        self.assertEqual(m["state"], "queued", m)
        decide = lambda m, p=p, lane="a": run.continuation(self.desk, m, lane, "mimo", p, "mimo-x")
        self.assertEqual(decide(m)["from"], tid)
        self.assertEqual(decide(m)["session"], m["attempts"][0]["launch"])
        self.assertIn("Codex", decide(m, {**p, "kind": "codex"})["new"])
        self.assertIn("lane b, not on a", decide(m, lane="b")["new"])
        refused = {**m["attempts"][0], "kind": "refused", "error": "mimo: refused the request (refusal)"}
        self.assertIn("not cut off: mimo: refused", decide({**m, "attempts": [refused]})["new"])
        held = {**m, "earlier_runs": [{"launch": m["launch"], "why": "stopped: the sandbox could not start"}]}
        self.assertIn("did not end on its own: stopped: the sandbox", decide(held)["new"])
        unsafe = {**m, "restart": {**m["restart"], "source": "base", "why": "the interrupted run's commits hold a key"}}
        self.assertIn("hold a key", decide(unsafe)["new"])
        self.assertIn("left no conversation record", decide({**m, "attempts": [{"kind": "network"}]})["new"])

    def test_the_one_place_that_decides_says_why_a_verification_starts_anew(self):
        from hansa import run
        tid = self.continued_parent()
        self.desk.update(tid, commits=1)
        v1 = self.verified(tid)
        self.hansa("verify", tid)  # queued, not started
        v2 = self.desk.meta(tid)["verify"]
        p = self.desk.settings()["providers"]["mimo"]
        decide = lambda m, p=p: run.continuation(self.desk, m, "a", "mimo", p, "mimo-x")
        m = self.desk.meta(v2)
        self.assertEqual((decide(m)["from"], decide(m)["session"]), (v1["id"], v1["session_id"]))
        for ended in ({"verdict": "holds"}, {"state": "done", "verdict": "", "timed_out": True},
                      {"state": "done", "verdict": "unsure", "timed_out": True, "wrap_up": {"wrote": True}},
                      {"state": "failed", "error": "API Error: 500"}, {"state": "cancelled", "cancel": True},
                      {"closed": f"closed: {v2} verifies {tid} again"}):
            with self.subTest(ended=ended):  # however it ended, it is gone on from
                self.desk.update(v1["id"], **ended)
                self.assertEqual(decide(self.desk.meta(v2))["from"], v1["id"])
        self.assertIn("Codex", decide(m, {**p, "kind": "codex"})["new"])
        self.assertIn("left no conversation record", decide({**m, "attempts": [{"kind": "network"}]})["new"])
        self.assertIn("lane b", run.continuation(self.desk, m, "b", "mimo", p, "mimo-x")["new"])
        for f in run.config_home(self.desk, "mimo", p).glob(f"projects/*/{v1['session_id']}.jsonl"):
            f.unlink()  # removed by age, say
        self.assertIn("record is not on this machine", decide(m)["new"])
        # never a worker's: a verification of a task never verified before has nothing to go on from
        self.assertIsNone(decide({**m, "id": v1["id"]}))

    def test_standing_verdict_drives_page_goal_override_rounds_and_followup_report(self):
        from hansa.run import rethink_text, rounds_line
        self.hansa("goal", "add", "Hold the merge")
        d, tid, first = self.task_with_verdict("does not hold", verify_report="The verifier found hello.py missing.")
        self.desk.update(tid, goal="g1")
        self.later_verification(d, tid, "cancelled")
        row = next(r for r in views.task_list(self.desk)["rows"] if r["id"] == tid)
        self.assertEqual(row["verdict"], "does not hold")
        self.assertIn(f"does not hold ({first})", self.hansa("goal", "show", "g1"))
        new = self.hansa("retry", tid, "fix the verdict").split()[0]
        text = (self.desk.tasks_dir / new / "task.md").read_text()
        report = (self.desk.tasks_dir / first / "result.md").read_text().strip()
        self.assertNotIn(report, (self.desk.tasks_dir / tid / "result.md").read_text())
        section = text[text.index(f"The report of {first},"):]
        self.assertIn("its verdict: does not hold", section.split("\n", 1)[0])
        self.assertIn("The verifier found hello.py missing.", section)
        self.assertIn(report, section)
        self.assertIn("judged 1", rounds_line(self.desk, self.desk.meta(new)))
        self.hansa("lane", "set", "a", "env", "FAKE_VERDICT=does not hold", "FAKE_HELLO=next.py")
        self.settle(d, new)
        self.hansa("verify", new)
        second = self.desk.meta(new)["verify"]
        self.settle(d, second)
        self.later_verification(d, new, "unsure")
        self.assertIn("has not held 2 times", rethink_text(self.desk, self.desk.meta(new)))
        self.assertIn("has not held 2 times", self.hansa("show", new))
        self.assertIn("merged into main", self.hansa("merge", new, "--despite-check"))
        self.assertTrue(self.events("task_merged")[-1]["despite_check"])
        self.assertIn("merged despite a failed check or verdict", self.hansa("goal", "show", "g1"))

    def test_goals_page_empty_explains_how_to_record_goals_in_both_languages(self):
        for language in ("en", "zh"):
            with self.subTest(language=language):
                self.assertTrue(self.goals_page([], language=language)["ok"])

    def test_web_goals_route_reuses_commands_authenticates_compresses_and_revalidates(self):
        import gzip
        from hansa import goals
        token = self.desk.web_token()
        for headers, query in (({}, ""), ({}, "?t=" + token), ({"Cookie": "hansa_t=" + token}, ""),
                               ({"Authorization": "Bearer wrong"}, "")):
            with unittest.mock.patch.object(goals, "page_list") as reader:
                self.assertEqual(self.web_request("/api/goals" + query, headers=headers)[0], 403)
                reader.assert_not_called()
        auth = {"Authorization": "Bearer " + token}
        self.assertEqual(self.web_request("/api/goals", headers=auth)[:2], (200, []))
        self.web_goal_records()
        expected = [{**g, **json.loads(self.hansa("goal", "show", g["id"], "--json"))}
                    for g in json.loads(self.hansa("goal", "list", "--all", "--json"))]
        protected = [*self.desk.state_dir.joinpath("intent").glob("*.json"),
                     *self.desk.tasks_dir.glob("*/meta.json"), self.desk.events_path]
        before = {p: p.read_bytes() for p in protected}
        with unittest.mock.patch.object(goals, "evidence_records", wraps=goals.evidence_records) as evidence:
            code, body, headers = self.web_request("/api/goals", headers={**auth, "Accept-Encoding": "gzip"}, raw=True)
            evidence.assert_called_once_with(self.desk)
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Encoding"], "gzip")
        self.assertEqual(len(body), int(headers["Content-Length"]))
        self.assertEqual(json.loads(gzip.decompress(body)), expected)
        self.assertEqual(headers["Cache-Control"], "no-store")
        tag = headers["ETag"]
        for encoding in ("", "gzip"):
            code, body, checked = self.web_request("/api/goals", headers={**auth, "If-None-Match": tag,
                                                                          "Accept-Encoding": encoding}, raw=True)
            self.assertEqual((code, body), (304, b""))
            self.assertNotIn("Content-Length", checked)
        self.assertEqual(self.web_request("/api/goals", headers={"If-None-Match": tag})[0], 403)
        self.assertEqual(self.web_request("/api/goals", method="POST", headers={**auth, "X-Hansa": "1"},
                                         data=b"{}")[0], 404)
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        goals.decide(self.desk, "Keep the source currency", "Avoid conversion", gid="g1")
        code, body, changed = self.web_request("/api/goals", headers={**auth, "If-None-Match": tag})
        self.assertEqual(code, 200)
        self.assertNotEqual(changed["ETag"], tag)
        self.assertEqual(body[0]["decisions"][0]["text"], "Keep the source currency")

    def test_goals_page_counts_outcomes_decisions_evidence_cost_and_phone_styles(self):
        from hansa import goals
        self.web_goal_records()
        rows = goals.page_list(self.desk)
        self.assertEqual(rows[0]["counts"], {"active": 2, "review": 2, "merged": 2, "failed": 1,
                                             "todos": 1, "missing": 1, "released": 1})
        self.assertNotIn("Earlier round", [c["title"] for c in rows[0]["chains"]])
        self.assertEqual(next(c["rounds"] for c in rows[0]["chains"] if c["state"] == "queued"), 2)
        for language in ("en", "zh"):
            with self.subTest(language=language):
                output = self.goals_page(rows, language=language)
                self.assertTrue(output["ok"])
                self.assertIn(rows[0]["chains"][0]["missing"][0], output["example"])
                self.assertRegex(output["css"], r"\.scroll\s*\{[^}]*overflow-x:auto;[^}]*max-width:100%")
                self.assertRegex(output["css"], r"@media \(max-width:640px\)[^}]*\} \.grid, \.facts \{ grid-template-columns:minmax\(0, 1fr\)")

    def test_goals_page_cost_matches_work_and_cost_in_both_languages(self):
        from hansa import goals
        self.web_goal_records()
        for language in ("en", "zh"):
            with self.subTest(language=language):
                self.assertTrue(self.goals_page(goals.page_list(self.desk), scenario="goals-cost",
                                                language=language)["ok"])

    def test_goals_page_release_label_uses_singular_and_plural_in_both_languages(self):
        from hansa import goals
        self.web_goal_records()
        for language in ("en", "zh"):
            with self.subTest(language=language):
                self.assertTrue(self.goals_page(goals.page_list(self.desk), scenario="goals-releases",
                                                language=language)["ok"])

    def test_goals_page_minute_polling_backoff_visibility_and_revalidation(self):
        from hansa import goals
        self.web_goal_records()
        for language in ("en", "zh"):
            with self.subTest(language=language):
                output = self.goals_page(goals.page_list(self.desk), scenario="goals-polls", language=language)
                self.assertEqual(output["delays"], [60000, 120000, 240000, 480000, 600000, 600000])
                self.assertTrue(output["ok"])

    # -- fixed targets, and the forbidden-word scan without the desk lock -------------------------------------------
    def test_goals_tab_is_restored_on_reload(self):
        output = self.page_preferences(actions=[{"tab": "goals"}, {"reload": True}])
        self.assertEqual([s["tab"] for s in output["snapshots"]], ["status", "goals", "goals"])
        self.assertEqual(output["snapshots"][-1]["session"]["hansa.tab"], "goals")

    def test_coordinator_save_distinguishes_next_start_from_idle_decision(self):
        self.run_settings_fix_scenario("saved-coordinator")

    def test_coordinator_save_says_from_its_answer_when_each_setting_reaches_the_session(self):
        self.run_settings_fix_scenario("saved-reach")
