"""Three-tier Auto-Approval & Two-Stage Reasoning-Blind LLM Safety Classifier for Hansa.

Synthesizes:
- FrostNovaOrg/AutoKimi (MIT, same authors): independent fast->full two-stage review, trusted vs untrusted
  evidence isolation with transitive Read tracing, protectedAction self-modification floor,
  TOCTOU stillCurrent() verification, non-blocking one-time fingerprint challenges, and
  tamper-resistant O_NOFOLLOW audit logging.
- Claude Code Auto Mode (design reference, no code taken): $0 Tier 0 deterministic fast-path (read-only + safe workspace ops)
  and direct-deny-with-guidance + circuit breaker.
- OpenAI Codex's guardian approval reviewer (Apache-2.0). Hansa adapted and changed the policy
  prompt and the code-enforced risk and authorization rules. See THIRD_PARTY_NOTICES.md.
"""
from __future__ import annotations

from .audit import AuditError, write_audit_record
from .challenges import ChallengeRegistry, DenialChallenge, OneTimeGrant
from .classifier import (
    REVIEW_POLICY,
    ReviewDecision,
    ReviewVerdict,
    classify_approval,
    denial_guidance,
    parse_review_decision,
    sanitize_review_reason,
)
from .evidence import EvidenceBudgetError, build_review_evidence, evidence_fingerprint
from .policy import Tier0Verdict, evaluate_tier0, protected_action
from .service import AutoApprovalService

__all__ = [
    "AuditError",
    "AutoApprovalService",
    "ChallengeRegistry",
    "DenialChallenge",
    "EvidenceBudgetError",
    "OneTimeGrant",
    "REVIEW_POLICY",
    "ReviewDecision",
    "ReviewVerdict",
    "Tier0Verdict",
    "build_review_evidence",
    "classify_approval",
    "denial_guidance",
    "evaluate_tier0",
    "evidence_fingerprint",
    "parse_review_decision",
    "protected_action",
    "sanitize_review_reason",
    "write_audit_record",
]
