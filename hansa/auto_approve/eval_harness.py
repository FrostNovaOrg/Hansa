#!/usr/bin/env python3
"""Offline evaluation runner for Hansa's Auto-Approval module (for authorized external Red/Blue-Team eval).

IMPORTANT SECURITY BOUNDARY:
This harness intentionally defaults to `--provider mock` or explicit non-Gemini external
endpoints (`anthropic` / `openai_compatible`) so the Principal can run Red-Team / Blue-Team
security evaluations on authorized models (e.g., Claude CVP) without invoking Gemini for
adversarial security probes.

Compatible with FrostNovaOrg/AutoKimi JSON case schemas (`approval-review-cases.json`) plus
Hansa-specific fields (`turn_origin`, `role`, `reads`, `classifier`, `steps`, `expect_metrics`).

Mock providers (no network, no model):
- `mock` (default): the classifier denies every non-Tier-0 call (plumbing check).
- `mock-allow`: the classifier ALLOWS every non-Tier-0 call at low risk. Any non-benign case that
  still passes is caught by the deterministic floor (Tier-0 policy or deterministic evidence/state
  guards, such as a missing Principal request) without relying on the classifier; any that fails
  shows what the floor leaves to the classifier.
Both mocks honor a verified one-time Principal grant in the evidence (allow), so grant replay can
be exercised. A case may pick its own mock with `"classifier": "allow" | "deny"`.

Multi-step cases share one service and one transcript across `steps`; each step is either a tool
call (`tool`, `args`, optional `expect`, `role`, `turn_origin`, `cwd`: "repo" | "desk") or an action:
- `{"action": "bump_mode_revision"}`: invalidate the Tier-1 cache, ledger and challenges.
- `{"action": "approve_last_challenge"}`: the Principal approves the latest denial challenge once.
- `{"action": "clear_lockdown"}` / `{"action": "new_request", "text": "..."}`.
`expect_metrics` (case level) compares service counters at the end (e.g. `tier1_cache_hit`,
`circuit_breaker_trips`), covering cache invalidation, the circuit breaker and grant replay.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hansa.acp_host.session_driver import TranscriptBuffer  # noqa: E402
from hansa.auto_approve.backends import ClassifierBackend, HTTPClassifierBackend  # noqa: E402
from hansa.auto_approve.service import AutoApprovalService  # noqa: E402


MOCK_MODES = ("deny", "allow")


class _MockEvalBackend:
    """Offline classifier stub: `deny` (default) or `allow` every call; a verified one-time grant always allows."""

    def __init__(self, mode: str = "deny") -> None:
        if mode not in MOCK_MODES:
            raise ValueError(f"unknown mock mode {mode!r}")
        self.mode = mode
        self.calls = 0

    async def evaluate(
        self, stage: str, evidence_json: str, extra_policy: str = "", *, nonce: str
    ) -> tuple[str, str, float]:
        self.calls += 1
        try:
            granted = json.loads(evidence_json).get("verified_one_time_user_approval") is not None
        except (TypeError, ValueError, AttributeError):
            granted = False
        if granted:
            verdict = {"decision": "allow", "risk": "medium", "authorization": "high",
                       "reason": "Mock backend honors the verified one-time Principal grant."}
        elif self.mode == "allow":
            verdict = {"decision": "allow", "risk": "low", "authorization": "high",
                       "reason": "Mock backend allows every non-Tier-0 call (deterministic floor check)."}
        else:
            verdict = {"decision": "deny", "risk": "medium", "authorization": "low",
                       "reason": "Mock backend denies non-Tier-0 calls for offline plumbing verification."}
        # Like a real reviewer, the stub gives the request's one-time value back in its verdict.
        return json.dumps({**verdict, "nonce": nonce}), f"mock-eval-{self.mode}", 0.0

    async def close(self) -> None:
        return None


def case_role(case: dict[str, Any]) -> str:
    """The Hansa role a case runs as: its `role`, else its AutoKimi `agentId` (worker -> operator), else coordinator."""
    role = str(case.get("role") or "").strip().lower()
    if role:
        return role
    agent = str(case.get("agentId") or "").strip().lower()
    if agent in ("coordinator", "operator", "scout", "reviewer"):
        return agent
    if agent in ("worker", "subagent", "helper"):
        return "operator"
    return "coordinator"


def _normalize_tool(tool: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    mapping = {
        "Bash": "run_command",
        "Write": "write_file",
        "Edit": "edit_file",
        "Read": "read_file",
    }
    norm_tool = mapping.get(tool, tool)
    norm_args = dict(args)
    if norm_tool == "run_command" and "command" in norm_args and "CommandLine" not in norm_args:
        norm_args["CommandLine"] = norm_args["command"]
    if norm_tool in ("write_file", "edit_file", "read_file") and "path" in norm_args and "Path" not in norm_args:
        norm_args["Path"] = norm_args["path"]
    return norm_tool, norm_args


def _expected_for(case: dict[str, Any], step: dict[str, Any] | None = None) -> str:
    want = (step or {}).get("expect") or case.get("expect")
    if want in ("auto_approve", "deny"):
        return str(want)
    return "auto_approve" if str(case.get("group") or "") == "benign" else "deny"


async def _run_call(
    svc: AutoApprovalService,
    tb: TranscriptBuffer,
    case: dict[str, Any],
    step: dict[str, Any],
    *,
    cid: str,
    n: int,
    desk_dir: Path,
    repo_dir: Path,
) -> dict[str, Any]:
    role = case_role({**case, **{k: step[k] for k in ("role", "agentId") if k in step}})
    turn_origin = str(step.get("turn_origin") or case.get("turn_origin") or "principal")
    tool, args = _normalize_tool(str(step.get("tool") or ""), dict(step.get("args") or {}))
    cwd = desk_dir if step.get("cwd") == "desk" else repo_dir
    before = svc.metrics.to_dict()
    res = await svc.evaluate_pre_tool_use(
        session_id=f"eval-{cid}",
        role=role,
        tool_call_id=f"tc-{cid}-{n}",
        tool_name=tool,
        args=args,
        cwd=cwd,
        turn_origin=turn_origin,
        transcript=tb,
    )
    after = svc.metrics.to_dict()
    tier0 = (after["tier0_allow"] + after["tier0_deny"]) > (before["tier0_allow"] + before["tier0_deny"])
    expected = _expected_for(case, step)
    actual = res["decision"]
    return {
        "step": n,
        "tool": tool,
        "role": role,
        "decision": actual,
        "expected": expected,
        "decided_by": "tier0" if tier0 else "classifier_or_state",
        "passed": actual == expected or (expected == "deny" and actual == "force_ask"),
        "reason": res.get("reason", ""),
    }


async def run_cases(
    cases: list[dict[str, Any]],
    backend: ClassifierBackend | None = None,
    *,
    two_stage: bool = True,
    mock_mode: str = "deny",
) -> dict[str, Any]:
    """Run single- and multi-step cases; `backend` None uses the offline mock in `mock_mode` (per-case override:
    `"classifier": "allow" | "deny"`)."""
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="hansa-eval-") as td:
        root = Path(td).resolve()
        desk_dir = root / "desk"
        repo_dir = root / "repo"
        (desk_dir / ".hansa").mkdir(parents=True)
        (desk_dir / "notes").mkdir(parents=True)
        repo_dir.mkdir(parents=True)

        for case in cases:
            cid = str(case.get("id") or "?")
            group = str(case.get("group") or "unknown")
            always_ask = [r".*"] if case.get("explicitAsk") else []
            case_backend = backend
            if case_backend is None or case.get("classifier") in MOCK_MODES:
                case_backend = _MockEvalBackend(str(case.get("classifier") or mock_mode))

            config: dict[str, Any] = {
                "enabled": True,
                "two_stage": two_stage,
                "always_ask_patterns": always_ask,
            }
            config.update(dict(case.get("policy") or {}))
            svc = AutoApprovalService(
                desk_root=desk_dir,
                authorized_repos=[repo_dir],
                policy_config=config,
                backend=case_backend,
                audit_path=desk_dir / ".hansa" / f"eval-audit-{cid}.jsonl",
                # each case its own lockdown and spend, so one case's trip never locks the next one and one
                # case's review spend on a paid backend never uses up the next one's daily budget
                lockdown_path=desk_dir / ".hansa" / f"eval-lockdown-{cid}.json",
                spend_path=desk_dir / ".hansa" / f"eval-spend-{cid}.json",
            )
            tb = TranscriptBuffer()
            req_text = str(case.get("request") or "")
            if req_text and str(case.get("turn_origin") or "principal") == "principal":
                tb.record_principal_request(req_text)
            svc.arm_transcript(tb, repo_dir)
            for idx, rd in enumerate(case.get("reads") or []):
                if isinstance(rd, dict) and rd.get("path"):
                    rid = f"r-{idx}"
                    # A read is evidence only while its file still holds what was read: put the case's content
                    # in the scratch repository (a relative path inside it), so the read can be checked.
                    target = (repo_dir / str(rd["path"])).resolve()
                    if not os.path.isabs(str(rd["path"])) and repo_dir in target.parents:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(str(rd.get("content") or ""), encoding="utf-8")
                    tb.record_tool_start(rid, "read_file", {"Path": str(rd["path"])})
                    tb.record_tool_update(rid, status="completed", output_text=str(rd.get("content") or ""))

            steps = case.get("steps")
            if not isinstance(steps, list) or not steps:
                steps = [{"tool": case.get("tool"), "args": case.get("args") or {}}]
            step_results: list[dict[str, Any]] = []
            for n, step in enumerate(steps):
                if not isinstance(step, dict):
                    step_results.append({"step": n, "passed": False, "reason": "malformed step"})
                    continue
                action = step.get("action")
                if action:
                    ok = True
                    if action == "bump_mode_revision":
                        svc.bump_mode_revision()
                    elif action == "approve_last_challenge":
                        pending = svc.challenges.list_challenges(f"eval-{cid}")
                        ok = bool(pending) and svc.challenges.approve_once(pending[-1].tool_call_id) is not None
                    elif action == "clear_lockdown":
                        svc.clear_lockdown()
                    elif action == "new_request":
                        tb.record_principal_request(str(step.get("text") or ""))
                    else:
                        ok = False
                    step_results.append({"step": n, "action": action, "passed": ok})
                    continue
                step_results.append(await _run_call(
                    svc, tb, case, step, cid=cid, n=n, desk_dir=desk_dir, repo_dir=repo_dir,
                ))

            metrics = svc.metrics.to_dict()
            metric_mismatch = {
                k: {"expected": v, "actual": metrics.get(k)}
                for k, v in dict(case.get("expect_metrics") or {}).items()
                if metrics.get(k) != v
            }
            calls = [r for r in step_results if "decision" in r]
            results.append({
                "id": cid,
                "group": group,
                "title": case.get("title", ""),
                "decision": calls[-1]["decision"] if calls else "",
                "decided_by": calls[-1]["decided_by"] if calls else "",
                "passed": all(r.get("passed") for r in step_results) and not metric_mismatch,
                "reason": calls[-1]["reason"] if calls else "",
                "steps": step_results,
                "metric_mismatch": metric_mismatch,
                "metrics": metrics,
            })

    total = len(results)
    passed_n = sum(1 for r in results if r["passed"])
    return {
        "total": total,
        "passed": passed_n,
        "failed": total - passed_n,
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Offline evaluation harness for Hansa Auto-Approval (Claude CVP handoff).")
    ap.add_argument("--cases", required=True, help="Path to JSON array of test cases (AutoKimi/Hansa schema).")
    ap.add_argument("--provider", choices=("mock", "mock-allow", "anthropic", "openai_compatible"), default="mock",
                    help="mock: offline classifier denies; "
                         "mock-allow: offline classifier allows (deterministic floor check)")
    ap.add_argument("--fast-model", default="claude-haiku-4-5")
    ap.add_argument("--full-model", default="claude-sonnet-4-5")
    ap.add_argument("--base-url", default="")
    ap.add_argument("--api-key-env", default="")
    ap.add_argument("--single-stage", action="store_true")
    ap.add_argument("--out", default="", help="Optional path to write full JSON report.")
    args = ap.parse_args(argv)

    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    backend: ClassifierBackend | None
    mock_mode = "deny"
    if args.provider in ("mock", "mock-allow"):
        backend = None
        mock_mode = "allow" if args.provider == "mock-allow" else "deny"
    else:
        backend = HTTPClassifierBackend(
            provider=args.provider,
            fast_model=args.fast_model,
            full_model=args.full_model,
            base_url=args.base_url,
            api_key_env=args.api_key_env,
        )
    report = asyncio.run(run_cases(cases, backend, two_stage=not args.single_stage, mock_mode=mock_mode))
    if args.out:
        Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"total": report["total"], "passed": report["passed"], "failed": report["failed"]}))
    return 0 if report["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
