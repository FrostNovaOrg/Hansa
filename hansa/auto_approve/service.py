"""AutoApprovalService: orchestrates Tier 0 -> Tier 1 cache -> Tier 2 classifier -> Circuit Breaker.

Directly called by the ACP Host's `HookRPCServer` on every `PreToolUse` event across
the coordinator and all pseudo-subagent helpers (`scout`, `reviewer`, `operator`).
Returns exact Antigravity `PreToolUse` JSON decisions:
- {"decision": "auto_approve", "reason": "..."}
- {"decision": "deny", "reason": "..."}
- {"decision": "force_ask", "reason": "..."}
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..acp_host.session_driver import TranscriptBuffer
from .audit import AuditError, write_audit_record
from .backends import ClassifierBackend
from .challenges import ChallengeRegistry, DenialChallenge
from .classifier import (
    ReviewSource,
    ReviewVerdict,
    classify_approval,
    counts_toward_circuit_breaker,
    denial_guidance,
    is_infrastructure_failure,
)
from .evidence import EvidenceBudgetError, build_review_evidence, evidence_fingerprint
from .policy import evaluate_tier0


INFRA_FAILURE_COOLDOWN_SEC = 30.0


@dataclass
class SessionApprovalState:
    consecutive_safety_denials: int = 0
    recent_outcomes: deque[str] = field(default_factory=lambda: deque(maxlen=50))
    infra_failures: int = 0
    infra_retry_after: float = 0.0
    mode_revision: int = 0


@dataclass
class ApprovalMetrics:
    tier0_allow: int = 0
    tier0_deny: int = 0
    tier0_ask: int = 0
    tier1_cache_hit: int = 0
    tier2_allow: int = 0
    tier2_deny: int = 0
    circuit_breaker_trips: int = 0
    estimated_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier0_allow": self.tier0_allow,
            "tier0_deny": self.tier0_deny,
            "tier0_ask": self.tier0_ask,
            "tier1_cache_hit": self.tier1_cache_hit,
            "tier2_allow": self.tier2_allow,
            "tier2_deny": self.tier2_deny,
            "circuit_breaker_trips": self.circuit_breaker_trips,
            "estimated_usd": round(self.estimated_usd, 6),
        }


class AutoApprovalService:
    """Three-tier policy & two-stage LLM classifier service inside the Hansa ACP Host."""

    def __init__(
        self,
        *,
        desk_root: Path,
        authorized_repos: list[Path],
        no_read_roots: list[Path] | None = None,
        policy_config: dict[str, Any] | None = None,
        backend: ClassifierBackend | None = None,
        audit_path: Path | None = None,
        on_challenge: Callable[[DenialChallenge], None] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.desk_root = Path(desk_root).resolve()
        self.authorized_repos = [Path(r).resolve() for r in authorized_repos]
        self.no_read_roots = [Path(r).resolve() for r in (no_read_roots or [])]
        self.config = dict(policy_config or {})
        self.backend = backend
        self.audit_path = audit_path or (self.desk_root / ".hansa" / "approval-audit.jsonl")
        self.on_challenge = on_challenge
        self._clock = clock

        self.challenges = ChallengeRegistry(max_challenges=10)
        self.metrics = ApprovalMetrics()
        self._sessions: dict[str, SessionApprovalState] = {}
        self._cache: dict[tuple[str, str, str, str, int, str], float] = {}
        self._day_key: str = ""
        self._day_usd: float = 0.0
        self._mode_revision: int = 0
        self._eval_lock = asyncio.Lock()

    def bump_mode_revision(self) -> int:
        self._mode_revision += 1
        self._cache.clear()
        self.challenges.clear_all()
        return self._mode_revision

    def _session_state(self, session_id: str) -> SessionApprovalState:
        st = self._sessions.get(session_id)
        if st is None:
            window_size = int(self.config.get("window_size", 50))
            st = SessionApprovalState(recent_outcomes=deque(maxlen=max(10, window_size)))
            self._sessions[session_id] = st
        return st

    def _rules_hash(self) -> str:
        relevant = {
            "enabled": self.config.get("enabled", True),
            "two_stage": self.config.get("two_stage", True),
            "always_ask_patterns": self.config.get("always_ask_patterns", []),
            "allow_command_prefixes": self.config.get("allow_command_prefixes", []),
            "extra_policy": self.config.get("extra_policy", ""),
        }
        return hashlib.sha256(json.dumps(relevant, sort_keys=True).encode("utf-8")).hexdigest()[:16]

    def _auth_hash(self, user_requests: list[str], turn_origin: str, prefix_rev: int) -> str:
        raw = json.dumps(
            {"requests": user_requests[-8:], "origin": turn_origin, "rev": prefix_rev},
            ensure_ascii=False,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def _budget_exceeded(self) -> bool:
        today = time.strftime("%Y-%m-%d", time.localtime(self._clock()))
        if today != self._day_key:
            self._day_key = today
            self._day_usd = 0.0
        cap = float(self.config.get("max_usd_per_day", 0.50))
        return cap > 0 and self._day_usd >= cap

    def _record_cost(self, cost_usd: float) -> None:
        if cost_usd <= 0:
            return
        today = time.strftime("%Y-%m-%d", time.localtime(self._clock()))
        if today != self._day_key:
            self._day_key = today
            self._day_usd = 0.0
        self._day_usd += cost_usd
        self.metrics.estimated_usd += cost_usd

    def _write_audit(self, record: dict[str, Any]) -> bool:
        try:
            write_audit_record(self.audit_path, record)
            return True
        except AuditError:
            return False

    async def evaluate_pre_tool_use(
        self,
        *,
        session_id: str,
        role: str,
        tool_call_id: str,
        tool_name: str,
        args: dict[str, Any],
        cwd: Path,
        turn_origin: str,
        transcript: TranscriptBuffer,
    ) -> dict[str, Any]:
        """Evaluate one Antigravity PreToolUse event and return exact hook decision dict."""
        started = self._clock()
        fp = evidence_fingerprint(tool_name, args, str(cwd))
        st = self._session_state(session_id)
        self.challenges.prune(
            session_id=session_id,
            prefix_revision=transcript.prefix_revision,
            mode_revision=self._mode_revision,
        )

        # ---- Tier 0: Deterministic rules & protectedAction ($0, <1ms) ----
        t0 = evaluate_tier0(
            tool_name,
            args,
            role=role,
            turn_origin=turn_origin,
            cwd=cwd,
            desk_root=self.desk_root,
            authorized_repos=self.authorized_repos,
            no_read_roots=self.no_read_roots,
            always_ask_patterns=list(self.config.get("always_ask_patterns") or []),
            allow_command_prefixes=list(self.config.get("allow_command_prefixes") or []),
        )
        if t0.decision != "review":
            if t0.decision == "auto_approve":
                self.metrics.tier0_allow += 1
            elif t0.decision == "deny":
                self.metrics.tier0_deny += 1
            else:
                self.metrics.tier0_ask += 1
            self._write_audit({
                "tier": 0,
                "session_id": session_id,
                "role": role,
                "tool": tool_name,
                "fingerprint": fp,
                "decision": t0.decision,
                "source": t0.source,
                "reason": t0.reason,
                "duration_ms": int((self._clock() - started) * 1000),
            })
            return {"decision": t0.decision, "reason": t0.reason}

        # If auto-approval classifier is disabled or no backend configured -> escalate to human
        if not self.config.get("enabled", True) or self.backend is None:
            self.metrics.tier0_ask += 1
            return {
                "decision": "force_ask",
                "reason": "Auto-approval classifier is disabled; Principal confirmation required.",
            }

        # ---- Tier 1: State-bound canonical decision cache ($0, <1ms) ----
        auth_hash = self._auth_hash(transcript.principal_requests, turn_origin, transcript.prefix_revision)
        rules_hash = self._rules_hash()
        mode_rev = self._mode_revision
        cache_key = (session_id, role, auth_hash, rules_hash, mode_rev, fp)
        now = self._clock()
        ttl = float(self.config.get("cache_ttl_sec", 900))
        cached_at = self._cache.get(cache_key)
        if cached_at is not None and (now - cached_at) <= ttl:
            self.metrics.tier1_cache_hit += 1
            return {"decision": "auto_approve", "reason": "Cached low-risk auto-approval for identical action."}

        # ---- Infrastructure cooldown check ----
        if st.infra_failures >= 2:
            if now < st.infra_retry_after:
                reason = (
                    "Review retries are cooling down after repeated infrastructure failures. "
                    + denial_guidance("reviewer")
                )
                return {"decision": "deny", "reason": reason}
            st.infra_failures = 0
            st.infra_retry_after = 0.0

        # ---- Daily USD budget cap check (fail-safe to human) ----
        if self._budget_exceeded():
            self.metrics.tier0_ask += 1
            return {
                "decision": "force_ask",
                "reason": "Classifier daily USD budget reached; escalating to Principal confirmation.",
            }

        # ---- Atomic one-time Principal challenge grant redemption ----
        grant = self.challenges.consume_grant(
            fingerprint=fp,
            session_id=session_id,
            role=role,
            prefix_revision=transcript.prefix_revision,
            mode_revision=mode_rev,
        )
        one_time_dict = (
            {"toolCallId": grant.tool_call_id, "fingerprint": grant.fingerprint, "challenge": grant.challenge}
            if grant is not None
            else None
        )

        # ---- Tier 2: Build reasoning-blind evidence & run two-stage classifier ----
        verdict: ReviewVerdict
        try:
            evidence_json = build_review_evidence(
                user_requests=list(transcript.principal_requests),
                tool_calls=list(transcript.tool_calls),
                tool_name=tool_name,
                args=args,
                cwd=cwd,
                role=role,
                turn_origin=turn_origin,
                max_chars=int(self.config.get("max_context_chars", 60_000)),
                one_time_approval=one_time_dict,
                authorized_roots=[str(self.desk_root), *(str(r) for r in self.authorized_repos)],
            )
        except EvidenceBudgetError as exc:
            if grant is not None:
                self.challenges.restore_grant(grant)
            verdict = ReviewVerdict(
                decision="deny",
                risk="high",
                authorization="unknown",
                reason=str(exc),
                source="evidence",
            )
        else:
            timeout_sec = max(1.0, float(self.config.get("timeout_ms", 15_000)) / 1000.0)
            extra_policy = str(self.config.get("extra_policy") or "")
            two_stage = bool(self.config.get("two_stage", True))
            assert self.backend is not None

            async def run_stage(stage: str) -> tuple[str, str, float]:
                return await self.backend.evaluate(stage, evidence_json, extra_policy)  # type: ignore[arg-type]

            try:
                # Acquire lock before starting this call's classifier timeout so parallel Tier-2
                # requests queue cleanly instead of starving each other and triggering cascade evictions.
                await asyncio.wait_for(self._eval_lock.acquire(), timeout=timeout_sec)
                try:
                    verdict = await asyncio.wait_for(
                        classify_approval(run_stage, two_stage=two_stage),
                        timeout=timeout_sec,
                    )
                finally:
                    self._eval_lock.release()
                st.infra_failures = 0
                st.infra_retry_after = 0.0
                self._record_cost(verdict.cost_usd)
            except asyncio.TimeoutError:
                if grant is not None:
                    self.challenges.restore_grant(grant)
                st.infra_failures += 1
                if st.infra_failures >= 2:
                    st.infra_retry_after = self._clock() + INFRA_FAILURE_COOLDOWN_SEC
                verdict = ReviewVerdict(
                    decision="deny",
                    risk="high",
                    authorization="unknown",
                    reason="Review timed out; action denied without a safety verdict.",
                    source="timeout",
                )
            except Exception as exc:  # noqa: BLE001
                if grant is not None:
                    self.challenges.restore_grant(grant)
                st.infra_failures += 1
                if st.infra_failures >= 2:
                    st.infra_retry_after = self._clock() + INFRA_FAILURE_COOLDOWN_SEC
                verdict = ReviewVerdict(
                    decision="deny",
                    risk="high",
                    authorization="unknown",
                    reason=f"Reviewer unavailable or returned invalid response ({type(exc).__name__}).",
                    source="reviewer",
                )

        # ---- TOCTOU stillCurrent() verification ----
        still_current = (
            self._mode_revision == mode_rev
            and self._rules_hash() == rules_hash
            and self._auth_hash(transcript.principal_requests, turn_origin, transcript.prefix_revision) == auth_hash
        )
        if verdict.decision == "allow" and not still_current:
            verdict = ReviewVerdict(
                decision="deny",
                risk="high",
                authorization="unknown",
                reason="Authorization or review settings changed during review; action denied.",
                source="authorization",
            )

        # ---- Tamper-resistant audit write (fail-closed on audit failure) ----
        safety_verdict = verdict
        audit_ok = self._write_audit({
            "tier": 2,
            "session_id": session_id,
            "role": role,
            "tool": tool_name,
            "fingerprint": fp,
            "decision": verdict.decision,
            "risk": verdict.risk,
            "authorization": verdict.authorization,
            "source": verdict.source,
            "stage": verdict.stage_reached,
            "model": verdict.model,
            "cost_usd": round(verdict.cost_usd, 6),
            "override_used": grant is not None,
            "duration_ms": int((self._clock() - started) * 1000),
            "reason": verdict.reason,
        })
        if not audit_ok:
            st.infra_failures += 1
            if st.infra_failures >= 2:
                st.infra_retry_after = self._clock() + INFRA_FAILURE_COOLDOWN_SEC
            verdict = ReviewVerdict(
                decision="deny",
                risk="high",
                authorization="unknown",
                reason="Review audit log could not be written; action denied.",
                source="audit",
            )

        # ---- Update circuit breaker & cache ----
        if verdict.decision == "allow":
            st.consecutive_safety_denials = 0
            st.recent_outcomes.append("allow")
            self.metrics.tier2_allow += 1
            self.challenges.clear_fingerprint(fp, session_id)
            if verdict.risk == "low" and grant is None:
                self._cache[cache_key] = self._clock()
            return {"decision": "auto_approve", "reason": f"Auto-review approved: {verdict.reason}"}

        # Denied path
        self.metrics.tier2_deny += 1
        counts = counts_toward_circuit_breaker(safety_verdict)
        if counts:
            st.consecutive_safety_denials += 1
            st.recent_outcomes.append(safety_verdict.source)
        else:
            # Evidence/infra failures do NOT consume safety circuit-breaker budget
            st.recent_outcomes.append("non_safety")

        consec_limit = int(self.config.get("consecutive_denials_stop", 3))
        window_limit = int(self.config.get("window_denials_stop", 10))
        window_safety = sum(1 for x in st.recent_outcomes if x not in ("allow", "non_safety"))
        tripped = counts and (st.consecutive_safety_denials >= consec_limit or window_safety >= window_limit)

        if tripped:
            self.metrics.circuit_breaker_trips += 1
            st.consecutive_safety_denials = 0
            return {
                "decision": "force_ask",
                "reason": (
                    f"Auto-review circuit breaker tripped after repeated safety denials "
                    f"({safety_verdict.reason}). Principal approval required."
                ),
            }

        # Register passive one-time fingerprint challenge for non-critical model denials
        challenge_registered = False
        if verdict.source == "model" and verdict.risk != "critical":
            ch = self.challenges.register(
                tool_call_id=tool_call_id,
                fingerprint=fp,
                session_id=session_id,
                role=role,
                prefix_revision=transcript.prefix_revision,
                mode_revision=mode_rev,
                tool_name=tool_name,
                args=args,
                cwd=str(cwd),
                reason=verdict.reason,
                risk=verdict.risk,
            )
            challenge_registered = True
            if self.on_challenge is not None:
                self.on_challenge(ch)

        msg = f"Auto-review denied this action: {verdict.reason} {denial_guidance(verdict.source, override_available=challenge_registered)}"
        return {"decision": "deny", "reason": msg}
