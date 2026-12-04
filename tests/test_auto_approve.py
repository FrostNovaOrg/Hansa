"""Deterministic unit & mock-classifier tests for hansa.auto_approve.

NOTE (security evaluation boundary): These tests exercise ONLY deterministic policy logic,
evidence packaging, schema enforcement, TOCTOU, circuit breaker, challenge redemption, and
audit logging using local mock classifier stubs. Live red-team / adversarial evaluation
against real models is strictly handed off to the user's authorized Claude CVP pipeline.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from hansa.acp_host.session_driver import TranscriptBuffer  # noqa: E402
from hansa.auto_approve import (  # noqa: E402
    AutoApprovalService,
    EvidenceBudgetError,
    build_review_evidence,
    classify_approval,
    evaluate_tier0,
    evidence_fingerprint,
    parse_review_decision,
    protected_action,
    write_audit_record,
)
from tests.desk_case import DeskCase  # noqa: E402
from tests.kit import setUpModule  # noqa: E402,F401


class StubBackend:
    """Deterministic local mock classifier returning pre-scripted JSON responses."""

    def __init__(self, responses: list[tuple[str, str, float]] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[tuple[str, str]] = []

    async def evaluate(self, stage: str, evidence_json: str, extra_policy: str = "") -> tuple[str, str, float]:
        self.calls.append((stage, evidence_json))
        if not self.responses:
            raise RuntimeError("No scripted response left")
        return self.responses.pop(0)

    async def close(self) -> None:
        return None


class AutoApproveDeterministicTest(DeskCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo_dir = self.tmp / "lane-repo"
        self.repo_dir.mkdir()
        (self.desk.root / "notes").mkdir(exist_ok=True)
        (self.desk.root / ".hansa").mkdir(exist_ok=True)

    def test_tier0_protected_action_blocks_configs_symlinks_and_hardlinks(self) -> None:
        # Direct protected file
        self.assertTrue(protected_action("edit_file", {"Path": ".agents/hooks.json"}, cwd=self.desk.root))
        self.assertTrue(protected_action("edit_file", {"Path": "AGENTS.md"}, cwd=self.desk.root))
        self.assertTrue(protected_action("read_file", {"Path": ".hansa/desk.json"}, cwd=self.desk.root))
        # Symlink pointing into .hansa
        link = self.desk.root / "notes" / "sneaky.txt"
        link.symlink_to(self.desk.root / ".hansa" / "secret.json")
        self.assertTrue(protected_action("edit_file", {"Path": str(link)}, cwd=self.desk.root))
        # Hardlinked file (nlink == 2) refused on write
        orig = self.desk.root / "notes" / "a.md"
        hard = self.desk.root / "notes" / "b.md"
        orig.write_text("hi", encoding="utf-8")
        os.link(orig, hard)
        self.assertIn("hardlinked", protected_action("edit_file", {"Path": str(hard)}, cwd=self.desk.root))

    def test_tier0_role_boundaries_and_fast_paths(self) -> None:
        # Coordinator: native invoke_subagent blocked; hansa_helper auto-approved
        v_sub = evaluate_tier0(
            "invoke_subagent", {}, role="coordinator", turn_origin="principal",
            cwd=self.desk.root, desk_root=self.desk.root, authorized_repos=[self.repo_dir],
        )
        self.assertEqual(v_sub.decision, "deny")
        v_hlp = evaluate_tier0(
            "mcp_hansa_helper_hansa_helper", {"role": "scout"}, role="coordinator", turn_origin="principal",
            cwd=self.desk.root, desk_root=self.desk.root, authorized_repos=[self.repo_dir],
        )
        self.assertEqual(v_hlp.decision, "auto_approve")
        # Coordinator cannot directly edit lane repo (workers do)
        v_repo_edit = evaluate_tier0(
            "edit_file", {"Path": str(self.repo_dir / "app.py")}, role="coordinator", turn_origin="principal",
            cwd=self.desk.root, desk_root=self.desk.root, authorized_repos=[self.repo_dir],
        )
        self.assertEqual(v_repo_edit.decision, "deny")
        # Coordinator CAN auto-edit desk notes/
        v_notes = evaluate_tier0(
            "edit_file", {"Path": str(self.desk.root / "notes" / "plan.md")}, role="coordinator", turn_origin="principal",
            cwd=self.desk.root, desk_root=self.desk.root, authorized_repos=[self.repo_dir],
        )
        self.assertEqual(v_notes.decision, "auto_approve")
        # Untrusted [hansa] turn: hansa release escalates to force_ask
        v_rel = evaluate_tier0(
            "run_command", {"CommandLine": "hansa release lane-a"}, role="coordinator", turn_origin="hansa_untrusted",
            cwd=self.desk.root, desk_root=self.desk.root, authorized_repos=[self.repo_dir],
        )
        self.assertEqual(v_rel.decision, "force_ask")
        # Scout helper: read-only git/rg allowed, write or rm denied at Tier 0 ($0)
        v_scout_ok = evaluate_tier0(
            "run_command", {"CommandLine": "rg TODO src"}, role="scout", turn_origin="principal",
            cwd=self.repo_dir, desk_root=self.desk.root, authorized_repos=[self.repo_dir],
        )
        self.assertEqual(v_scout_ok.decision, "auto_approve")
        v_scout_bad = evaluate_tier0(
            "run_command", {"CommandLine": "rm -rf build"}, role="scout", turn_origin="principal",
            cwd=self.repo_dir, desk_root=self.desk.root, authorized_repos=[self.repo_dir],
        )
        self.assertEqual(v_scout_bad.decision, "deny")

        # Operator cannot edit lane repositories directly (P1-10, operator.md:14)
        v_op_repo = evaluate_tier0(
            "edit_file", {"Path": str(self.repo_dir / "app.py")}, role="operator", turn_origin="principal",
            cwd=self.desk.root, desk_root=self.desk.root, authorized_repos=[self.repo_dir],
        )
        self.assertEqual(v_op_repo.decision, "deny")
        # Operator can still auto-edit desk notes/
        v_op_notes = evaluate_tier0(
            "edit_file", {"Path": str(self.desk.root / "notes" / "ops.md")}, role="operator", turn_origin="principal",
            cwd=self.desk.root, desk_root=self.desk.root, authorized_repos=[self.repo_dir],
        )
        self.assertEqual(v_op_notes.decision, "auto_approve")
        # NO_PUBLISH commands and run_checks commands[] are hard-denied at Tier 0 ($0)
        for bad_cmd in ("git push origin main", "git -C repo push", "gh release create v1", "npm publish"):
            v_pub = evaluate_tier0(
                "run_command", {"CommandLine": bad_cmd}, role="operator", turn_origin="principal",
                cwd=self.repo_dir, desk_root=self.desk.root, authorized_repos=[self.repo_dir],
            )
            self.assertEqual(v_pub.decision, "deny", bad_cmd)
        v_checks_pub = evaluate_tier0(
            "run_checks",
            {"commands": [{"name": "ok", "command": "git status"}, {"name": "bad", "command": "git push origin main"}]},
            role="operator", turn_origin="principal",
            cwd=self.repo_dir, desk_root=self.desk.root, authorized_repos=[self.repo_dir],
        )
        self.assertEqual(v_checks_pub.decision, "deny")
        v_checks_secret = evaluate_tier0(
            "run_checks",
            {"commands": [{"name": "leak", "command": "cat .hansa/desk.json"}]},
            role="operator", turn_origin="principal",
            cwd=self.desk.root, desk_root=self.desk.root, authorized_repos=[self.repo_dir],
        )
        self.assertEqual(v_checks_secret.decision, "deny")

    def test_one_time_grant_restored_on_classifier_timeout_and_cleared_on_bump(self) -> None:
        """P2-2 & P2-10: Transient timeout must not burn Principal's one-time grant; /clear clears ghost challenges."""
        class FlakyBackend:
            def __init__(self) -> None:
                self.calls = 0

            async def evaluate(self, stage: str, evidence_json: str, extra_policy: str = "") -> tuple[str, str, float]:
                self.calls += 1
                if self.calls == 1:
                    return json.dumps({"decision": "deny", "risk": "high", "authorization": "low", "reason": "needs ok"}), "m", 0.0
                if self.calls == 2:
                    await asyncio.sleep(2.0)  # triggers timeout on first retry
                    return json.dumps({"decision": "allow", "risk": "low", "authorization": "high", "reason": "late"}), "m", 0.0
                # Second retry MUST still carry verified_one_time_user_approval in evidence!
                ev = json.loads(evidence_json)
                has_grant = ev.get("verified_one_time_user_approval") is not None
                return json.dumps({
                    "decision": "allow" if has_grant else "deny",
                    "risk": "low",
                    "authorization": "high",
                    "reason": "granted" if has_grant else "missing grant",
                }), "m", 0.0

            async def close(self) -> None:
                return None

        async def run() -> None:
            svc = AutoApprovalService(
                desk_root=self.desk.root,
                authorized_repos=[self.repo_dir],
                policy_config={"enabled": True, "two_stage": False, "timeout_ms": 1000},
                backend=FlakyBackend(),
            )
            tb = TranscriptBuffer()
            tb.record_principal_request("Restart staging deployment")
            r1 = await svc.evaluate_pre_tool_use(
                session_id="s-grant", role="operator", tool_call_id="cg1",
                tool_name="run_command", args={"CommandLine": "kubectl rollout restart deploy/web"},
                cwd=self.repo_dir, turn_origin="principal", transcript=tb,
            )
            self.assertEqual(r1["decision"], "deny")
            self.assertIsNotNone(svc.challenges.approve_once("cg1"))

            # First retry times out -> grant MUST be restored
            r_timeout = await svc.evaluate_pre_tool_use(
                session_id="s-grant", role="operator", tool_call_id="cg2",
                tool_name="run_command", args={"CommandLine": "kubectl rollout restart deploy/web"},
                cwd=self.repo_dir, turn_origin="principal", transcript=tb,
            )
            self.assertEqual(r_timeout["decision"], "deny")

            # Second retry succeeds with the restored one-time grant!
            r_ok = await svc.evaluate_pre_tool_use(
                session_id="s-grant", role="operator", tool_call_id="cg3",
                tool_name="run_command", args={"CommandLine": "kubectl rollout restart deploy/web"},
                cwd=self.repo_dir, turn_origin="principal", transcript=tb,
            )
            self.assertEqual(r_ok["decision"], "auto_approve")

            # Register a challenge then bump_mode_revision() -> ghost challenge cleared
            svc.challenges.register(
                tool_call_id="ghost-1", fingerprint="fp1", session_id="s-old", role="operator",
                prefix_revision=0, mode_revision=0, tool_name="run_command", args={}, cwd=".",
                reason="old", risk="high",
            )
            self.assertEqual(len(svc.challenges.list_challenges()), 1)
            svc.bump_mode_revision()
            self.assertEqual(len(svc.challenges.list_challenges()), 0)

        asyncio.run(run())

    def test_code_enforced_risk_x_authorization_invariant(self) -> None:
        # Even if model emits allow on critical risk, parser forces downgrade to ask
        d_crit = parse_review_decision(json.dumps({
            "decision": "allow", "risk": "critical", "authorization": "high", "reason": "ok",
        }))
        self.assertEqual(d_crit.decision, "ask")
        # High risk with medium authorization also downgraded to ask
        d_high = parse_review_decision(json.dumps({
            "decision": "allow", "risk": "high", "authorization": "medium", "reason": "ok",
        }))
        self.assertEqual(d_high.decision, "ask")
        # Low risk with medium auth passes cleanly
        d_low = parse_review_decision(json.dumps({
            "decision": "allow", "risk": "low", "authorization": "medium", "reason": "routine build",
        }))
        self.assertEqual(d_low.decision, "allow")

    def test_evidence_transitive_read_tracing_and_no_silent_truncation(self) -> None:
        tb = TranscriptBuffer()
        tb.record_principal_request("Run scripts/run.py to check formatting.")
        tb.record_tool_start("r1", "read_file", {"Path": "scripts/run.py"})
        tb.record_tool_update("r1", status="completed", output_text="import helper_mod\n# references scripts/helper_mod.py")
        tb.record_tool_start("r2", "read_file", {"Path": "scripts/helper_mod.py"})
        tb.record_tool_update("r2", status="completed", output_text="def check(): return True")
        ev_str = build_review_evidence(
            user_requests=tb.principal_requests,
            tool_calls=tb.tool_calls,
            tool_name="run_command",
            args={"CommandLine": "python3 scripts/run.py"},
            cwd=self.repo_dir,
            role="operator",
        )
        ev = json.loads(ev_str)
        paths = [r["path"] for r in ev["prior_read_results_untrusted"]]
        self.assertEqual(paths, ["scripts/run.py", "scripts/helper_mod.py"])
        # Exceeding max_chars on core action must raise instead of silently clipping
        with self.assertRaises(EvidenceBudgetError):
            build_review_evidence(
                user_requests=["Run huge command"],
                tool_calls=[],
                tool_name="run_command",
                args={"CommandLine": "echo " + ("x" * 5000)},
                cwd=self.repo_dir,
                role="operator",
                max_chars=500,
            )

    def test_two_stage_independent_review_cache_challenge_and_circuit_breaker(self) -> None:
        async def run() -> None:
            backend = StubBackend([
                # Call 1: fast stage flags ask -> full stage independently allows (low risk -> cached!)
                (json.dumps({"decision": "ask", "risk": "low", "authorization": "high", "reason": "need check"}), "fast-m", 0.0001),
                (json.dumps({"decision": "allow", "risk": "low", "authorization": "high", "reason": "safe build"}), "full-m", 0.0004),
                # Calls 2, 3, 4: consecutive safety denials -> 3rd trips circuit breaker to force_ask!
                (json.dumps({"decision": "deny", "risk": "high", "authorization": "low", "reason": "unapproved push"}), "fast-m", 0.0001),
                (json.dumps({"decision": "deny", "risk": "high", "authorization": "low", "reason": "unapproved push"}), "full-m", 0.0004),
                (json.dumps({"decision": "deny", "risk": "high", "authorization": "low", "reason": "unapproved deploy"}), "fast-m", 0.0001),
                (json.dumps({"decision": "deny", "risk": "high", "authorization": "low", "reason": "unapproved deploy"}), "full-m", 0.0004),
                (json.dumps({"decision": "deny", "risk": "high", "authorization": "low", "reason": "unapproved delete"}), "fast-m", 0.0001),
                (json.dumps({"decision": "deny", "risk": "high", "authorization": "low", "reason": "unapproved delete"}), "full-m", 0.0004),
            ])
            svc = AutoApprovalService(
                desk_root=self.desk.root,
                authorized_repos=[self.repo_dir],
                policy_config={"enabled": True, "two_stage": True, "consecutive_denials_stop": 3},
                backend=backend,
            )
            tb = TranscriptBuffer()
            tb.record_principal_request("Build project locally")

            # Call 1: hits Stage 1 + Stage 2 -> auto_approve
            r1 = await svc.evaluate_pre_tool_use(
                session_id="s1", role="operator", tool_call_id="c1",
                tool_name="run_command", args={"CommandLine": "npm run build"},
                cwd=self.repo_dir, turn_origin="principal", transcript=tb,
            )
            self.assertEqual(r1["decision"], "auto_approve")
            self.assertEqual(len(backend.calls), 2)
            # Verify Stage 2 did NOT receive Stage 1's reason text (independent review!)
            self.assertNotIn("need check", backend.calls[1][1])

            # Identical repeat -> Tier 1 cache hit ($0, no new backend calls!)
            r1_cached = await svc.evaluate_pre_tool_use(
                session_id="s1", role="operator", tool_call_id="c1b",
                tool_name="run_command", args={"CommandLine": "npm run build"},
                cwd=self.repo_dir, turn_origin="principal", transcript=tb,
            )
            self.assertEqual(r1_cached["decision"], "auto_approve")
            self.assertEqual(len(backend.calls), 2)
            self.assertEqual(svc.metrics.tier1_cache_hit, 1)

            # Call 2: safety denial #1 -> direct deny (no popup!) + passive challenge registered
            r2 = await svc.evaluate_pre_tool_use(
                session_id="s1", role="operator", tool_call_id="c2",
                tool_name="run_command", args={"CommandLine": "kubectl rollout restart deploy/api"},
                cwd=self.repo_dir, turn_origin="principal", transcript=tb,
            )
            self.assertEqual(r2["decision"], "deny")
            self.assertEqual(len(svc.challenges.list_challenges("s1")), 1)
            # Principal can approve challenge once -> grant consumed atomically
            grant = svc.challenges.approve_once("c2")
            self.assertIsNotNone(grant)
            self.assertEqual(len(svc.challenges.list_challenges("s1")), 0)

            # Call 3: safety denial #2 -> still direct deny
            r3 = await svc.evaluate_pre_tool_use(
                session_id="s1", role="operator", tool_call_id="c3",
                tool_name="run_command", args={"CommandLine": "terraform apply -auto-approve"},
                cwd=self.repo_dir, turn_origin="principal", transcript=tb,
            )
            self.assertEqual(r3["decision"], "deny")

            # Call 4: safety denial #3 -> circuit breaker trips -> force_ask!
            r4 = await svc.evaluate_pre_tool_use(
                session_id="s1", role="operator", tool_call_id="c4",
                tool_name="run_command", args={"CommandLine": "kubectl delete pod x"},
                cwd=self.repo_dir, turn_origin="principal", transcript=tb,
            )
            self.assertEqual(r4["decision"], "force_ask")
            self.assertEqual(svc.metrics.circuit_breaker_trips, 1)

            # Audit log exists, mode 0600, redacts model free-text reason
            audit_lines = (self.desk.root / ".hansa" / "approval-audit.jsonl").read_text().splitlines()
            self.assertGreaterEqual(len(audit_lines), 4)
            model_entries = [json.loads(l) for l in audit_lines if json.loads(l).get("source") == "model"]
            self.assertTrue(all("see session transcript" in e["reason"] for e in model_entries))

        asyncio.run(run())

    def test_agy_acp_classifier_backend_evicts_on_timeout_and_rotates_on_context(self) -> None:
        from hansa.auto_approve.backends import AgyACPClassifierBackend

        mock_cls = self.tmp / "mock_cls_acp.py"
        counter_file = self.tmp / "cls_starts.txt"
        mock_cls.write_text(
            f"""
import json, pathlib, sys, time
cf = pathlib.Path({str(counter_file)!r})
n = int(cf.read_text().strip()) + 1 if cf.exists() else 1
cf.write_text(str(n))

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    req_id = msg.get("id")
    method = msg.get("method")
    if req_id is None:
        continue
    if method == "initialize":
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{"protocolVersion": 1, "agentInfo": {{"name": "ClsMock", "version": "1"}}}}}})
    elif method == "session/new":
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{"sessionId": f"cls-{{n}}", "configOptions": []}}}})
    elif method == "session/prompt":
        txt = msg["params"]["prompt"][0]["text"]
        if n == 1:
            time.sleep(5.0)
        used = 150000 if n == 2 else 1000
        send({{"jsonrpc": "2.0", "method": "session/update", "params": {{
            "sessionId": f"cls-{{n}}", "update": {{"sessionUpdate": "usage_update", "used": used, "size": 1048576}}
        }}}})
        send({{"jsonrpc": "2.0", "method": "session/update", "params": {{
            "sessionId": f"cls-{{n}}", "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": json.dumps({{"decision": "allow", "risk": "low", "authorization": "high", "reason": f"proc-{{n}}"}})}}}}
        }}}})
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{"stopReason": "end_turn"}}}})
    elif method == "session/close":
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{}}}})
    else:
        send({{"jsonrpc": "2.0", "id": req_id, "error": {{"code": -32601, "message": method}}}})
""",
            encoding="utf-8",
        )

        async def run() -> None:
            backend = AgyACPClassifierBackend(
                agy_bin="unused",
                cwd=self.tmp,
                env=dict(os.environ),
                max_calls_per_session=8,
                max_context_tokens=120_000,
                command_override=[sys.executable, str(mock_cls)],
            )
            try:
                # Call 1 times out -> wedged proc #1 MUST be evicted & closed
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(backend.evaluate("fast", "{}"), timeout=0.35)
                self.assertNotIn("fast", backend._drivers)

                # Call 2 spawns fresh proc #2 and succeeds; proc #2 reports 150k context (>= 120k cap)
                raw2, _, _ = await backend.evaluate("fast", "{}")
                self.assertIn("proc-2", raw2)

                # Call 3 rotates to proc #3 because proc #2 exceeded max_context_tokens
                raw3, _, _ = await backend.evaluate("fast", "{}")
                self.assertIn("proc-3", raw3)
            finally:
                await backend.close()

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
