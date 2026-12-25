"""AutoApprovalService: orchestrates Tier 0 -> Tier 1 cache -> Tier 2 classifier -> Circuit Breaker.

Directly called by the ACP Host's `HookRPCServer` on every `PreToolUse` event and by the ACP
`session/request_permission` callback across the coordinator and all pseudo-subagent helpers
(`scout`, `reviewer`, `operator`). Fully autonomous and non-blocking: it only ever returns
- {"decision": "auto_approve", "reason": "..."}
- {"decision": "deny", "reason": "..."}   (fail-closed, with actionable guidance)
and never an interactive manual-approval request (`force_ask`).

Guarantees:
- One shared per-call total deadline (`timeout_ms`, default 45s) covers BOTH waiting for the
  Tier-2 evaluation lock and running the classifier; a catch-all turns any internal error into
  a fail-closed `deny`, so the hook shim (55s socket timeout) always gets an answer first.
- Classifier disabled / no backend / daily USD budget exceeded -> Tier-0-only fallback: calls
  that need review are denied with guidance; one alert per kind per day is tracked.
- The daily USD budget (`max_usd_per_day`; 0 is no limit) counts only the `HTTPClassifierBackend` (the warm
  `agy acp` backend reports $0). Every request it sends counts toward the day's spend whatever its outcome: an
  answer with a verdict, one without (empty or unparseable), a stage asked again after a failure, by the usage
  the provider reported or, when it reported none (a timeout before any answer, or the review's deadline), by the
  backend's cautious estimate. The limit is an estimated stop threshold: no new review starts once the day's spend
  reaches it, and one already running may cross it; a reported cost that is infinite reaches any limit. The day's
  spend is written atomically to `.hansa/auto-review-spend.json` (0600; the local date and the USD spent) and read
  when the service starts, so a restart keeps it; a new local day starts from 0. A save holds an exclusive lock
  (`.hansa/auto-review-spend.lock`) and adds this service's spend not yet saved to what the file holds then, so two
  services on one desk never lose each other's spend. A save that fails keeps the spend in memory and says so in
  the status reason and in one alert a day. A file that is there but cannot be read (a link, a FIFO, a folder:
  only a regular file is opened, never through a link and never waiting), is malformed or is dated after today
  counts as today's limit reached (fail-closed: Tier 0 only until the next local day, with a warning naming the
  file); with no limit set it changes nothing.
- One review state for every session this service reviews (the coordinator and every helper it starts): the
  circuit breaker's count of safety denials and the cooldown after infrastructure failures are shared, so a
  helper's denial counts toward the coordinator's lockdown and a new helper or conversation starts no fresh count.
- A tripped circuit breaker puts that one state in lockdown: every later call that needs review, and starting a
  helper (`hansa_helper`), is denied at once for the coordinator and all its helpers. The lockdown is written
  atomically to `.hansa/auto-review-lockdown.json` (reason, role that tripped it, time) and read when the service
  starts, so a restart of the host or a new conversation is still locked; a file that is there but cannot be read
  (read as the spend file is) or is malformed locks too (fail-closed). Only `clear_lockdown()` lifts it and removes the file: the Principal's
  `/autoreview unlock` in the terminal, which nothing an agent reaches calls. A non-blocking `on_lockdown` event
  (once per lockdown) lets the host show a banner and record one `hansa ask`; every 5 further denials in lockdown
  signal cancellation of the active turn of the session whose call was denied.
- A short-lived verdict ledger keyed by (session_id, tool_call_id, fingerprint) lets an ACP
  permission prompt that follows a PreToolUse hook for the identical call reuse its verdict
  without a second classifier call (only when the fingerprint matches).
- Complete audit: EVERY decision writes one audit record (Tier-0 allow/deny, Tier-1 cache hits
  with source="cache_hit", ledger reuse, classifier allow/deny, lockdown / fallback / cooldown /
  internal-error denials, circuit-breaker trips). An approval whose audit record cannot be
  written is turned into a deny (fail-closed).
- Tier-1 cache: only low-risk classifier approvals are cached, bound to (session, role,
  authorization state, rules, mode revision, fingerprint); shell calls that run interpreters,
  local scripts, inline code or package/build runners (`executes_local_code`), and programs found on
  PATH that are `#!` scripts or live in a user-writable folder, are never cached, because their effect
  depends on file contents that may change after review (TOCTOU); every other cached call's key binds
  the resolved program files' (realpath, inode, mtime_ns, size) and the content hash of every file the
  command names as input (a `<` redirection, an `@file` argument, any argument that is an existing file);
  a command whose input cannot be pinned down or read is not cached (`tier1_cache_state`).
- Earlier reads in the evidence: the session driver gives each transcript a snapshot function as it creates
  it (`arm_transcript`; a replayed transcript only after the replay), and the service again at every review,
  so a read's file is hashed when the read starts and when its result is recorded; the hash is kept only when
  both agree. The evidence shows a read only while the file still has that hash and names the others as
  stale. Protected paths are never opened for it, and a hard-linked file is never hashed.
- A circuit-breaker trip is recorded in the one audit record of the decision that tripped it
  (`circuit_breaker_tripped`), never as a second record.
- A Tier-2 review that ends without an accepted verdict is named by kind (classifier.FAILURE_KINDS), with the stage
  that failed and the model, in the denial message, the audit record (`failure`, `stage`, `model`) and the status
  counts (`review_failures`, `last_review_failure`); never with the command, its arguments or the reviewer's words.
  An answer without an acceptable verdict counts toward the circuit breaker like a model deny; no answer, a failed
  backend and an internal failure count as internal errors and toward the retry cooldown; the deadline as a timeout.
- Tier-0 hard floor vs challengeable denies: a Tier-0 hard deny (protected paths, secrets, .hansa/, hooks,
  settings writes, lane-repo edits, publish/push, native subagents, read-only helper limits, an untrusted turn's
  release answer (`hansa release yes|no`), release stop (`--stop`), `hansa release` in a non-plain shell command or
  any helper's (operator's) `hansa release`, untrusted memory_save, destructive commands) never creates a DenialChallenge and no grant can lift it. A challengeable
  Tier-0 deny (an explicit `always_ask_patterns` match) is denied at once AND registers a DenialChallenge; Tier 1
  and Tier 2 never see it. A non-critical Tier-2 model denial registers a challenge too, also the one that trips
  the circuit breaker (its grant is redeemed only after the lockdown is lifted).
- Authoritative Principal grant: after the Tier-0 floor passes and outside lockdown, a OneTimeGrant minted by
  `/approve` and matching the exact fingerprint, session, role, prefix revision and mode revision is consumed and
  allows that single retry directly (source "principal_approve", audited, never cached in Tier 1); the Tier-2
  classifier is not asked and cannot veto it.
"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..acp_host.asyncio_compat import LoopLock
from ..acp_host.session_driver import TranscriptBuffer
from ..desk import json_text, write_json, write_text
from .audit import AuditError, write_audit_record
from .backends import ClassifierBackend, HTTPClassifierBackend
from .challenges import ChallengeRegistry, DenialChallenge, OneTimeGrant
from .classifier import (
    CTRL_RE,
    ReviewFailure,
    ReviewPhase,
    ReviewStage,
    ReviewVerdict,
    classify_approval,
    counts_toward_circuit_breaker,
    denial_guidance,
    safe_cost,
    safe_model_name,
)
from .evidence import (
    EvidenceBudgetError,
    build_review_evidence,
    evidence_fingerprint,
    read_snapshot,
    tier1_cache_state,
)
from .policy import MCP_HANSA_HELPER, canonical_hansa_mcp_tool, evaluate_tier0, path_is_protected


INFRA_FAILURE_COOLDOWN_SEC = 30.0
# The one lockdown of the coordinator and all its helpers, under the desk's .hansa/ (on the Tier-0 hard floor).
LOCKDOWN_FILE_NAME = "auto-review-lockdown.json"
# The day's review spend on the paid HTTP backend, under the desk's .hansa/: {"date": local YYYY-MM-DD, "spent_usd"}.
SPEND_FILE_NAME = "auto-review-spend.json"
# How long a save waits for another service on the desk to release the spend file's lock before it gives up.
SPEND_LOCK_WAIT_SEC = 2.0
# The most a lockdown or spend file may hold; a larger one is not read (it counts as unreadable).
STATE_FILE_MAX_BYTES = 1 << 20
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
DEFAULT_TIMEOUT_MS = 45_000
DEFAULT_LEDGER_TTL_SEC = 60.0
LOCKDOWN_CANCEL_AFTER = 5
FINAL_DECISIONS = ("auto_approve", "deny")

ALERT_CLASSIFIER_DISABLED = "classifier_disabled"
ALERT_BUDGET_EXCEEDED = "budget_exceeded"
ALERT_SPEND_NOT_SAVED = "spend_not_saved"  # the day's spend could not be written (not a Tier-0-only fallback)
FALLBACK_MESSAGES = {
    ALERT_CLASSIFIER_DISABLED: "Auto-approval classifier is disabled or unavailable (Tier-0-only mode).",
    ALERT_BUDGET_EXCEEDED: "The classifier's daily USD budget (max_usd_per_day) is used up for today (Tier-0-only mode).",
}

AUDIT_FAILURE_REASON = (
    "The approval audit log could not be written, so this action was denied (fail-closed). "
    "Retry shortly or continue other safe work."
)

LOCKDOWN_GUIDANCE = (
    "Auto-review is in lockdown for the coordinator and all its helpers after repeated safety denials, so every "
    "action that needs review, and starting a helper, is denied. Stop retrying risky actions; continue only with "
    "read-only or deterministically safe steps, or report what is blocked. The Principal has been asked to look."
)

FALLBACK_GUIDANCE = (
    "Only deterministic Tier-0 rules (reads, desk notes/ edits, read-only and safe `hansa` "
    "commands) run in this mode. Continue with such steps, or record what you need with "
    "`hansa ask` and report it."
)


class _DeadlineExceeded(Exception):
    """The shared per-call deadline ran out while waiting for the lock or the classifier."""

    def __init__(self, stage: ReviewPhase, timeout_ms: int) -> None:
        super().__init__(f"Review timed out during {stage} (budget {timeout_ms} ms).")
        self.stage = stage
        self.timeout_ms = timeout_ms


class _ClassifierFallback(Exception):
    """The classifier entered Tier-0-only fallback while this call was waiting."""


class _StateFileUnreadable(Exception):
    """A lockdown or spend file is there but cannot be read as a regular file; args[0] names why."""


class _StateFileNotJSON(Exception):
    """A lockdown or spend file holds no JSON."""


def _read_state_json(path: Path) -> Any:
    """The JSON a lockdown or spend file under .hansa/ holds.

    Only a regular file is read: it is opened without following a link and without waiting (a FIFO does not block
    the start), then checked on its open descriptor. FileNotFoundError when there is none; _StateFileUnreadable when
    it is there but is a link, a folder, a FIFO or another special file, cannot be opened or read, is larger than
    STATE_FILE_MAX_BYTES, is not UTF-8 or nests too deeply to parse; _StateFileNotJSON when it holds no JSON."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:  # a link (O_NOFOLLOW), a socket, no permission
        raise _StateFileUnreadable(type(exc).__name__) from exc
    try:
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise _StateFileUnreadable("not a regular file")
            raw = fh.read(STATE_FILE_MAX_BYTES + 1)
    except OSError as exc:
        raise _StateFileUnreadable(type(exc).__name__) from exc
    if len(raw) > STATE_FILE_MAX_BYTES:
        raise _StateFileUnreadable("too large")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _StateFileUnreadable(type(exc).__name__) from exc
    try:
        return json.loads(text)
    except RecursionError as exc:
        raise _StateFileUnreadable(type(exc).__name__) from exc
    except ValueError as exc:
        raise _StateFileNotJSON() from exc


def _finite_usd(value: float) -> float:
    """A USD amount as JSON can hold it: an infinite one (a reported cost that reaches any limit) as the largest
    finite float, which still reaches any limit when read back."""
    return min(float(value), sys.float_info.max)


@dataclass
class ApprovalState:
    """The review state every session this service reviews shares: the coordinator and every helper it starts."""

    consecutive_safety_denials: int = 0
    recent_outcomes: deque[str] = field(default_factory=lambda: deque(maxlen=50))
    infra_failures: int = 0
    infra_retry_after: float = 0.0
    lockdown: bool = False
    lockdown_reason: str = ""  # never ends in a full stop: messages put it inside their own sentence
    lockdown_role: str = ""  # the role whose denial tripped it ('' when it came from an unreadable file)
    lockdown_at: float = 0.0  # when it started (epoch seconds)
    lockdown_denials: int = 0
    skip_next_lockdown_count: bool = False


def _clause(text: str) -> str:
    """text without its closing full stop(s), to put inside another sentence (which then ends once)."""
    return str(text or "").rstrip().rstrip(".").rstrip()


@dataclass
class ApprovalMetrics:
    tier0_allow: int = 0
    tier0_deny: int = 0
    tier0_ask: int = 0  # kept for status consumers; always 0 now (no interactive asks)
    tier1_cache_hit: int = 0
    tier2_allow: int = 0
    tier2_deny: int = 0
    circuit_breaker_trips: int = 0
    estimated_usd: float = 0.0
    fallback_denials: int = 0
    lockdown_denials: int = 0
    turn_cancel_signals: int = 0
    deadline_timeouts: int = 0
    internal_errors: int = 0
    ledger_hits: int = 0
    audit_failures: int = 0
    principal_grants: int = 0
    alerts: dict[str, int] = field(default_factory=dict)
    # Tier-2 reviews that ended without an accepted verdict, by kind (classifier.FAILURE_KINDS)
    review_failures: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier0_allow": self.tier0_allow,
            "tier0_deny": self.tier0_deny,
            "tier0_ask": self.tier0_ask,
            "tier1_cache_hit": self.tier1_cache_hit,
            "tier2_allow": self.tier2_allow,
            "tier2_deny": self.tier2_deny,
            "circuit_breaker_trips": self.circuit_breaker_trips,
            "estimated_usd": round(_finite_usd(self.estimated_usd), 6),
            "fallback_denials": self.fallback_denials,
            "lockdown_denials": self.lockdown_denials,
            "turn_cancel_signals": self.turn_cancel_signals,
            "deadline_timeouts": self.deadline_timeouts,
            "internal_errors": self.internal_errors,
            "ledger_hits": self.ledger_hits,
            "audit_failures": self.audit_failures,
            "principal_grants": self.principal_grants,
            "alerts": dict(self.alerts),
            "review_failures": dict(self.review_failures),
        }


def _call_quietly(cb: Callable[[Any], Any] | None, payload: Any) -> None:
    """Invoke a host callback without ever blocking or raising into the approval path."""
    if cb is None:
        return
    try:
        res = cb(payload)
        if asyncio.iscoroutine(res):
            try:
                asyncio.get_running_loop().create_task(res)
            except RuntimeError:
                res.close()
    except Exception:  # noqa: BLE001
        pass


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
        on_lockdown: Callable[[dict[str, Any]], Any] | None = None,
        on_alert: Callable[[dict[str, Any]], Any] | None = None,
        clock: Callable[[], float] = time.time,
        agy_home: Path | str | None = None,
        lockdown_path: Path | None = None,
        spend_path: Path | None = None,
    ) -> None:
        self.desk_root = Path(desk_root).resolve()
        # The coordinator's Antigravity HOME (its `.gemini/antigravity-cli/brain/<conversation>` lives there);
        # with the active conversation id it opens Tier 0's read-only carve-out for that conversation's own
        # truncated tool output. None: no carve-out.
        self.agy_home: Path | None = Path(agy_home) if agy_home else None
        self.authorized_repos = [Path(r).resolve() for r in authorized_repos]
        self.no_read_roots = [Path(r).resolve() for r in (no_read_roots or [])]
        self.config = dict(policy_config or {})
        self.backend = backend
        self.audit_path = audit_path or (self.desk_root / ".hansa" / "approval-audit.jsonl")
        self.lockdown_path = Path(lockdown_path) if lockdown_path else (self.desk_root / ".hansa" / LOCKDOWN_FILE_NAME)
        self.spend_path = Path(spend_path) if spend_path else (self.desk_root / ".hansa" / SPEND_FILE_NAME)
        self.on_challenge = on_challenge
        self.on_lockdown = on_lockdown
        self.on_alert = on_alert
        self._clock = clock

        self.challenges = ChallengeRegistry(max_challenges=10)
        self.metrics = ApprovalMetrics()
        try:
            window_size = int(self.config.get("window_size", 50))
        except (TypeError, ValueError, OverflowError):
            window_size = 50
        # one state for the coordinator and every helper (never one per session id)
        self._state = ApprovalState(recent_outcomes=deque(maxlen=max(10, window_size)))
        self._cache: dict[tuple[str, str, str, str, int, str, str], float] = {}
        self._ledger: dict[tuple[str, str, str], tuple[float, dict[str, str]]] = {}
        self._alert_days: dict[str, str] = {}
        self._day_key: str = ""
        self._day_usd: float = 0.0  # today's spend as this service knows it (the file's when last read, and its own)
        self._unsaved_usd: float = 0.0  # this service's spend today that no save has added to the file yet
        self._spend_problem: str = ""  # why today's spend file could not be taken up ("" when it could)
        self._spend_save_problem: str = ""  # why the latest save of today's spend failed ("" when it did not)
        self._mode_revision: int = 0
        self._eval_lock = LoopLock()
        self._last_timeout_stage = ""
        self._last_review_failure: dict[str, str] = {}  # kind, stage, model of the latest failed review
        self._load_lockdown()
        self._load_spend()

    # ------------------------------------------------------------------ state helpers

    def bump_mode_revision(self) -> int:
        self._mode_revision += 1
        self._cache.clear()
        self._ledger.clear()
        self.challenges.clear_all()
        return self._mode_revision

    async def update_no_read_roots(self, roots: list[Path]) -> int:
        """Replace the no-read floor live (the principal changed workers_may_not_read on the web page).

        The new floor and bump_mode_revision() happen together, with no await in between and none before them: on the
        one event loop that is atomic. Tier-1 cached allows, the ledger and open challenges decided under the old
        floor are dropped at once, and a Tier-2 review already in flight (holding `_eval_lock` across the classifier
        call) fails its still_current check when it resumes, so it ends in a deny. Waiting for `_eval_lock` first
        would let that review pass still_current before the revision moved. Tier 0 reads self.no_read_roots on every
        call, so the next call meets the new floor. Returns the new revision."""
        self.no_read_roots = [Path(r).resolve() for r in roots]
        return self.bump_mode_revision()

    def is_locked_down(self) -> bool:
        """True while auto-review is locked (one lockdown for the coordinator and every helper)."""
        return self._state.lockdown

    def lockdown_status(self) -> dict[str, Any]:
        """The one lockdown: active, its reason, the role that tripped it and when (epoch seconds)."""
        st = self._state
        if not st.lockdown:
            return {"active": False}
        return {"active": True, "reason": st.lockdown_reason, "role": st.lockdown_role, "at": st.lockdown_at}

    def clear_lockdown(self) -> bool:
        """Lift the lockdown of the coordinator and every helper and remove its file; True if review was locked.

        Only the Principal's `/autoreview unlock` in the terminal calls this; no tool, hook event or agent text
        reaches it. If the file is there but cannot be removed, the lockdown stays (a restart would read it again)
        and this returns False."""
        st = self._state
        try:
            self.lockdown_path.unlink()
            had_file = True
        except FileNotFoundError:
            had_file = False
        except OSError:
            return False
        if not st.lockdown and not had_file:
            return False
        st.lockdown = False
        st.lockdown_reason = ""
        st.lockdown_role = ""
        st.lockdown_at = 0.0
        st.lockdown_denials = 0
        st.skip_next_lockdown_count = False
        st.consecutive_safety_denials = 0
        st.recent_outcomes.clear()
        return True

    def status_dict(self, session_ids: set[str] | None = None) -> dict[str, Any]:
        """Current approval mode for the coordinator and its helpers, plus process counters.

        Every session shares one review state, so `session_ids` (the sessions a caller shows) changes nothing."""
        lock = self.lockdown_status()
        fallback = self._fallback_kind()
        bills_usd = self._backend_bills_usd()
        warm_status = getattr(self.backend, "warm_status", None)
        return {
            **self.metrics.to_dict(),
            "timeout_ms": self._timeout_ms(),
            "cooldown_remaining_sec": max(0, math.ceil(self._state.infra_retry_after - self._clock())),
            "last_timeout_stage": self._last_timeout_stage,
            "last_review_failure": dict(self._last_review_failure),
            "classifier_warm": warm_status() if callable(warm_status) else {},
            "mode": "lockdown" if lock["active"] else "tier0_only" if fallback else "autonomous",
            "fallback_reason": " ".join(filter(None, (self._fallback_message(fallback), self._spend_save_problem))),
            "lockdown": lock,
            "http_budget": {
                "active": bills_usd,
                "spent_usd": round(_finite_usd(self._day_usd), 6) if bills_usd else 0.0,
                "limit_usd": self._budget_limit() if bills_usd else None,
            },
        }

    def announce_fallback(self) -> None:
        if kind := self._fallback_kind():
            self._note_alert(kind, self._fallback_message(kind))

    def _fallback_message(self, kind: str) -> str:
        why = FALLBACK_MESSAGES.get(kind, "")
        if kind == ALERT_BUDGET_EXCEEDED and self._spend_problem:
            why = (f"{why} The day's review spend at .hansa/{self.spend_path.name} {self._spend_problem}, so today's "
                   "limit counts as reached; review resumes on the next local day.")
        return why

    def _rules_hash(self) -> str:
        relevant = {
            "enabled": self.config.get("enabled", True),
            "two_stage": self.config.get("two_stage", True),
            "always_ask_patterns": self.config.get("always_ask_patterns", []),
            "allow_command_prefixes": self.config.get("allow_command_prefixes", []),
            "extra_policy": self.config.get("extra_policy", ""),
            # defense in depth: a decision is bound to the no-read floor it was made under (Tier-1 key, still_current)
            "no_read_roots": sorted(str(p) for p in self.no_read_roots),
        }
        return hashlib.sha256(json.dumps(relevant, sort_keys=True).encode("utf-8")).hexdigest()[:16]

    def _auth_hash(self, user_requests: list[str], turn_origin: str, prefix_rev: int) -> str:
        raw = json.dumps(
            {"requests": user_requests[-8:], "origin": turn_origin, "rev": prefix_rev},
            ensure_ascii=False,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def _today(self) -> str:
        return time.strftime("%Y-%m-%d", time.localtime(self._clock()))

    def _timeout_ms(self) -> int:
        try:
            return max(50, int(self.config.get("timeout_ms") or DEFAULT_TIMEOUT_MS))
        except (TypeError, ValueError, OverflowError):
            return DEFAULT_TIMEOUT_MS

    def _backend_bills_usd(self) -> bool:
        """Only the opt-in HTTP backend spends money; the warm `agy acp` backend reports $0."""
        return isinstance(self.backend, HTTPClassifierBackend)

    def _roll_budget_day(self) -> None:
        today = self._today()
        if today != self._day_key:
            self._day_key = today
            self._day_usd = 0.0
            self._unsaved_usd = 0.0
            self._spend_problem = ""
            self._spend_save_problem = ""

    def _budget_limit(self) -> float:
        try:
            return float(self.config.get("max_usd_per_day", 0.50))
        except (TypeError, ValueError):
            return 0.50

    def _fallback_kind(self) -> str:
        self._roll_budget_day()
        if not self.config.get("enabled", True) or self.backend is None:
            return ALERT_CLASSIFIER_DISABLED
        limit = self._budget_limit()
        if self._backend_bills_usd() and limit > 0 and (self._spend_problem or limit <= self._day_usd):
            return ALERT_BUDGET_EXCEEDED
        return ""

    def _record_cost(self, cost_usd: object) -> float:
        """Count one review request's cost (USD) toward the process total and, for the paid backend, the day's spend
        (written to the spend file at once). Returns the cost counted."""
        cost = safe_cost(cost_usd)
        if cost <= 0:
            return 0.0
        self.metrics.estimated_usd += cost
        if not self._backend_bills_usd():
            return cost
        self._roll_budget_day()
        self._day_usd += cost
        self._unsaved_usd += cost
        self._save_spend()
        self.announce_fallback()
        return cost

    def _unreported_cost(self, stage: str, evidence_json: str, extra_policy: str) -> float:
        """The backend's cautious estimate for a request that reported no usage (0.0 when it has none)."""
        estimate = getattr(self.backend, "unreported_call_cost", None)
        if not callable(estimate):
            return 0.0
        try:
            return safe_cost(estimate(stage, evidence_json, extra_policy))
        except Exception:  # noqa: BLE001 - an estimate never breaks the review it is for
            return 0.0

    # ------------------------------------------------------------------ the day's review spend

    def _load_spend(self) -> None:
        """Take up today's review spend a previous service on this desk wrote (a restart of the host).

        No file, or one from an earlier day: today starts from 0. A file that is there but cannot be read
        (_read_state_json), or that does not hold a date and a non-negative amount, or that is dated after today (the
        clock was set back), counts as today's limit reached (fail-closed, see _fallback_kind) until the next local
        day."""
        self._day_key = self._today()
        spent, self._spend_problem = self._read_spend_file()
        if not self._spend_problem:
            self._day_usd = spent

    def _read_spend_file(self) -> tuple[float, str]:
        """(today's spend the file holds, '' or what is wrong with it): 0.0 for no file or one of an earlier day."""
        try:
            data = _read_state_json(self.spend_path)
        except FileNotFoundError:
            return 0.0, ""
        except _StateFileUnreadable as exc:
            return 0.0, f"could not be read ({exc.args[0]})"
        except _StateFileNotJSON:
            return 0.0, "was malformed (not JSON)"
        day = data.get("date") if isinstance(data, dict) else None
        spent = data.get("spent_usd") if isinstance(data, dict) else None
        if (not isinstance(day, str) or not _DATE_RE.fullmatch(day) or isinstance(spent, bool)
                or not isinstance(spent, (int, float)) or not math.isfinite(spent) or spent < 0):
            return 0.0, "was malformed (it needs a date and the USD spent)"
        if day > self._day_key:  # YYYY-MM-DD orders as text
            return 0.0, "was malformed (it is dated after today)"
        return (float(spent) if day == self._day_key else 0.0), ""

    @contextlib.contextmanager
    def _spend_lock(self):
        """Hold the spend file's exclusive lock (a regular file beside it, never through a link), waiting at most
        SPEND_LOCK_WAIT_SEC for another service on the desk; TimeoutError when it stays held."""
        lock_path = self.spend_path.with_suffix(".lock")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                     0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(f"{lock_path.name} is not a regular file")
            until = time.monotonic() + SPEND_LOCK_WAIT_SEC
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= until:
                        raise TimeoutError(f"{lock_path.name} stayed locked") from None
                    time.sleep(0.01)
            yield
        finally:
            os.close(fd)  # releases the lock

    def _save_spend(self) -> bool:
        """Add this service's spend not yet saved to what the spend file holds now, under the spend lock, and write
        the sum atomically (a temporary file renamed over it, 0600), so a second service on the desk loses none of
        its spend; never less than this service knows of. False if it was not saved: the spend still counts in
        memory and is added at the next save. A write that fails says so in the status reason and in one alert a
        day; a file found unreadable or malformed counts as today's limit reached instead (_read_spend_file)."""
        try:
            self.spend_path.parent.mkdir(mode=0o700, exist_ok=True)
            with self._spend_lock():
                on_file, problem = self._read_spend_file()
                if problem:
                    self._spend_problem = problem
                    return False
                total = max(self._day_usd, on_file + self._unsaved_usd)
                write_text(self.spend_path, json_text({"date": self._day_key, "spent_usd": _finite_usd(total)}),
                           0o600, follow_symlinks=False)
        except Exception as exc:  # noqa: BLE001 - the spend still counts in memory
            self._spend_save_problem = (
                f"The day's review spend could not be saved to .hansa/{self.spend_path.name} ({type(exc).__name__}): "
                "it counts in this process only until a save succeeds, so a restart would not keep it.")
            self._note_alert(ALERT_SPEND_NOT_SAVED, self._spend_save_problem)
            return False
        self._day_usd = total
        self._unsaved_usd = 0.0
        self._spend_save_problem = ""
        return True

    def _note_alert(self, kind: str, message: str) -> bool:
        """Track a once-per-day alert per kind; True (and a non-blocking on_alert) the first time today."""
        today = self._today()
        if self._alert_days.get(kind) == today:
            return False
        self._alert_days[kind] = today
        self.metrics.alerts[kind] = self.metrics.alerts.get(kind, 0) + 1
        _call_quietly(self.on_alert, {"type": "approval_alert", "kind": kind, "day": today, "message": message})
        return True

    def alerted_today(self, kind: str) -> bool:
        return self._alert_days.get(kind) == self._today()

    def _write_audit(self, record: dict[str, Any]) -> bool:
        ok = False
        try:
            write_audit_record(self.audit_path, record)
            ok = True
        except AuditError:
            ok = False
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:
            self.metrics.audit_failures += 1
        return ok

    def _audit_decision(
        self,
        ctx: dict[str, Any],
        *,
        tier: int,
        decision: str,
        source: str,
        reason: str,
        **extra: Any,
    ) -> bool:
        """Write one audit record for a decision (metadata only); False if it could not be written."""
        record = {
            "tier": tier,
            "session_id": ctx.get("session_id", ""),
            "role": ctx.get("role", ""),
            "tool": ctx.get("tool", ""),
            "fingerprint": ctx.get("fingerprint", ""),
            "decision": decision,
            "source": source,
            **extra,
            "duration_ms": int((self._clock() - float(ctx.get("started", self._clock()))) * 1000),
            "reason": reason,
        }
        return self._write_audit(record)

    def _audited_approval(
        self, ctx: dict[str, Any], result: dict[str, str], *, tier: int, source: str, audit_reason: str | None = None,
        **extra: Any,
    ) -> dict[str, str]:
        """Return an approval only once its audit record is written; otherwise a fail-closed deny.

        `audit_reason` replaces the reason in the audit record when the returned one may hold model free text."""
        reason = result.get("reason", "") if audit_reason is None else audit_reason
        if self._audit_decision(ctx, tier=tier, decision="auto_approve", source=source, reason=reason, **extra):
            return result
        return {"decision": "deny", "reason": AUDIT_FAILURE_REASON}

    def _audited_denial(
        self, ctx: dict[str, Any], reason: str, *, tier: int, source: str, audit_reason: str | None = None,
        **extra: Any,
    ) -> dict[str, str]:
        """Return a deny after writing its audit record (a deny stays a deny even if the write fails)."""
        self._audit_decision(ctx, tier=tier, decision="deny", source=source,
                             reason=reason if audit_reason is None else audit_reason, **extra)
        return {"decision": "deny", "reason": reason}

    # ------------------------------------------------------------------ Principal challenges and grants

    def _register_tier0_challenge(
        self, ctx: dict[str, Any], reason: str, *, tool_call_id: str, args: dict[str, Any], cwd: Path,
        prefix_revision: int, mode_revision: int,
    ) -> DenialChallenge:
        """Register the DenialChallenge of a challengeable Tier-0 deny (non-blocking; shown passively)."""
        ch = self.challenges.register(
            tool_call_id=tool_call_id,
            fingerprint=str(ctx.get("fingerprint", "")),
            session_id=str(ctx.get("session_id", "")),
            role=str(ctx.get("role", "")),
            prefix_revision=prefix_revision,
            mode_revision=mode_revision,
            tool_name=str(ctx.get("tool", "")),
            args=args,
            cwd=str(cwd),
            reason=reason,
            risk="high",
        )
        _call_quietly(self.on_challenge, ch)
        return ch

    def _principal_grant_approval(self, ctx: dict[str, Any], grant: OneTimeGrant) -> dict[str, str]:
        """Allow the one exact retry a Principal `/approve` grant names, authoritatively (no Tier-2 veto).

        Reached only after the Tier-0 hard floor passed, outside lockdown, and with the grant matched on exact
        fingerprint, session, role, prefix revision and mode revision. The grant is already consumed; the approval
        is written to the audit log with source "principal_approve" and is never kept in the Tier-1 cache. If the
        audit record cannot be written the action is denied and the grant restored (nothing ran)."""
        reason = "The Principal approved this exact action once (/approve); allowed for this single retry."
        result = self._audited_approval(
            ctx, {"decision": "auto_approve", "reason": reason}, tier=2, source="principal_approve",
            override_used=True, challenge=grant.challenge,
        )
        if result["decision"] != "auto_approve":
            self.challenges.restore_grant(grant)
            return result
        self.metrics.principal_grants += 1
        self.challenges.clear_fingerprint(grant.fingerprint, grant.session_id)
        return result

    # ------------------------------------------------------------------ verdict ledger

    def _ledger_ttl(self) -> float:
        try:
            return max(0.0, float(self.config.get("ledger_ttl_sec", DEFAULT_LEDGER_TTL_SEC)))
        except (TypeError, ValueError):
            return DEFAULT_LEDGER_TTL_SEC

    def _ledger_prune(self, now: float) -> None:
        ttl = self._ledger_ttl()
        for key in [k for k, (at, _) in self._ledger.items() if now - at > ttl]:
            self._ledger.pop(key, None)

    def _ledger_record(self, session_id: str, tool_call_id: str, fp: str, result: dict[str, str]) -> None:
        if not tool_call_id:
            return
        now = self._clock()
        self._ledger_prune(now)
        self._ledger[(session_id, tool_call_id, fp)] = (now, dict(result))
        if len(self._ledger) > 512:
            oldest = sorted(self._ledger.items(), key=lambda kv: kv[1][0])[: len(self._ledger) - 512]
            for key, _ in oldest:
                self._ledger.pop(key, None)

    def _ledger_take(self, session_id: str, tool_call_id: str, fp: str) -> dict[str, str] | None:
        if not tool_call_id:
            return None
        self._ledger_prune(self._clock())
        hit = self._ledger.pop((session_id, tool_call_id, fp), None)
        return dict(hit[1]) if hit is not None else None

    # ------------------------------------------------------------------ public API

    @staticmethod
    def _finalize(result: Any) -> dict[str, str]:
        """Guarantee an exact `auto_approve` / `deny` decision dict (anything else is denied)."""
        if isinstance(result, dict) and result.get("decision") in FINAL_DECISIONS:
            return {"decision": str(result["decision"]), "reason": str(result.get("reason") or "")}
        return {
            "decision": "deny",
            "reason": "Auto-approval produced no usable verdict; the action was denied (fail-closed).",
        }

    async def decide(
        self,
        *,
        source: str = "pre_tool_use",
        session_id: str,
        role: str,
        tool_call_id: str,
        tool_name: str,
        args: dict[str, Any],
        cwd: Path,
        turn_origin: str,
        transcript: TranscriptBuffer,
        active_conversation_id: str = "",
    ) -> dict[str, str]:
        """Unified entry point: `source` is "pre_tool_use" (hook RPC) or "permission" (ACP prompt)."""
        kwargs = dict(
            session_id=session_id,
            role=role,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            args=args,
            cwd=cwd,
            turn_origin=turn_origin,
            transcript=transcript,
            active_conversation_id=active_conversation_id,
        )
        if source == "permission":
            return await self.evaluate_permission_request(**kwargs)
        return await self.evaluate_pre_tool_use(**kwargs)

    async def evaluate_permission_request(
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
        active_conversation_id: str = "",
    ) -> dict[str, str]:
        """Resolve an ACP `session/request_permission` autonomously (never an interactive prompt).

        Reuses the verdict of the PreToolUse hook for the identical call when (session_id,
        tool_call_id, fingerprint) all match; otherwise evaluates it like a PreToolUse event.
        """
        try:
            safe_args = args if isinstance(args, dict) else {}
            fp = evidence_fingerprint(tool_name, safe_args, str(cwd))
            reused = self._ledger_take(session_id, tool_call_id, fp)
            if reused is not None and reused.get("decision") == "auto_approve" and self.is_locked_down():
                reused = None  # lockdown began after the hook's verdict: evaluate afresh (denied)
            if reused is not None:
                self.metrics.ledger_hits += 1
                final = self._finalize(reused)
                ctx = {"session_id": session_id, "role": role, "tool": tool_name, "fingerprint": fp,
                       "started": self._clock()}
                why = "Reused the PreToolUse verdict for the identical call."
                if final["decision"] == "auto_approve":
                    return self._audited_approval(ctx, final, tier=1, source="ledger_hit", audit_reason=why)
                return self._audited_denial(ctx, final["reason"], tier=1, source="ledger_hit", audit_reason=why)
        except Exception:  # noqa: BLE001
            self.metrics.internal_errors += 1
        return await self.evaluate_pre_tool_use(
            session_id=session_id,
            role=role,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            args=args,
            cwd=cwd,
            turn_origin=turn_origin,
            transcript=transcript,
            active_conversation_id=active_conversation_id,
        )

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
        active_conversation_id: str = "",
    ) -> dict[str, str]:
        """Evaluate one tool call and return an exact `auto_approve` / `deny` decision dict.

        `active_conversation_id` is the coordinator's active conversation as the host knows it (never taken
        from the model); '' for helpers and unknown sessions."""
        try:
            result = await self._evaluate(
                session_id=session_id,
                role=role,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                args=args if isinstance(args, dict) else {},
                cwd=Path(cwd),
                turn_origin=turn_origin,
                transcript=transcript if transcript is not None else TranscriptBuffer(),
                active_conversation_id=active_conversation_id,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.metrics.internal_errors += 1
            result = {
                "decision": "deny",
                "reason": (
                    f"Auto-approval hit an internal error ({type(exc).__name__}); the action was denied "
                    "(fail-closed). Retry shortly or continue other safe work."
                ),
            }
            try:
                self._audit_decision(
                    {"session_id": session_id, "role": role, "tool": tool_name, "started": self._clock()},
                    tier=-1, decision="deny", source="internal_error", reason=result["reason"],
                )
            except Exception:  # noqa: BLE001
                pass
        final = self._finalize(result)
        try:
            if final["decision"] == "deny":
                self._count_lockdown_denial(session_id, role)
            fp = evidence_fingerprint(tool_name, args if isinstance(args, dict) else {}, str(cwd))
            self._ledger_record(session_id, tool_call_id, fp, final)
        except Exception:  # noqa: BLE001
            self.metrics.internal_errors += 1
        return final

    # ------------------------------------------------------------------ lockdown

    def _load_lockdown(self) -> None:
        """Take up a lockdown a previous service on this desk wrote (a restart of the host, a new conversation).

        No file: not locked. A file that is there but cannot be read, or that does not hold a reason, a role and a
        time, locks with a reason that says so (fail-closed); only the Principal's unlock removes it."""
        try:
            data = _read_state_json(self.lockdown_path)
        except FileNotFoundError:
            return
        except _StateFileUnreadable as exc:
            self._lock_from_file(f"its file could not be read ({exc.args[0]})")
            return
        except _StateFileNotJSON:
            self._lock_from_file("its file is malformed (not JSON)")
            return
        reason = data.get("reason") if isinstance(data, dict) else None
        role = data.get("role") if isinstance(data, dict) else None
        at = data.get("at") if isinstance(data, dict) else None
        if (not isinstance(reason, str) or not _clause(reason) or not isinstance(role, str)
                or isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at)):
            self._lock_from_file("its file is malformed (it needs a reason, a role and a time)")
            return
        st = self._state
        st.lockdown = True
        st.lockdown_reason = _clause(CTRL_RE.sub(" ", reason))[:600]  # shown in the terminal: no control characters
        st.lockdown_role = CTRL_RE.sub("", role)[:40]
        st.lockdown_at = float(at)

    def _lock_from_file(self, problem: str) -> None:
        st = self._state
        st.lockdown = True
        st.lockdown_reason = (f"the lockdown state at .hansa/{self.lockdown_path.name} was found at start but {problem}, "
                              "so auto-review stays locked until the Principal runs /autoreview unlock")
        st.lockdown_role = ""
        st.lockdown_at = self._clock()

    def _save_lockdown(self) -> bool:
        """Write the lockdown atomically (a temporary file renamed over it); False if it could not be written."""
        st = self._state
        try:
            self.lockdown_path.parent.mkdir(mode=0o700, exist_ok=True)
            write_json(self.lockdown_path, {"reason": st.lockdown_reason, "role": st.lockdown_role, "at": st.lockdown_at})
            return True
        except Exception:  # noqa: BLE001 - the lockdown holds in memory regardless
            return False

    def _enter_lockdown(self, session_id: str, role: str, reason: str) -> bool:
        """Lock auto-review for the coordinator and every helper; True if this started a lockdown.

        A trip while already locked changes nothing (the first reason, role and time stay; no second event)."""
        st = self._state
        if st.lockdown:
            return False
        st.lockdown = True
        st.lockdown_reason = _clause(reason)
        st.lockdown_role = role
        st.lockdown_at = self._clock()
        st.lockdown_denials = 0
        saved = self._save_lockdown()
        _call_quietly(
            self.on_lockdown,
            {"type": "lockdown", "session_id": session_id, "role": role, "reason": st.lockdown_reason,
             "at": st.lockdown_at, "saved": saved},
        )
        return True

    def _lockdown_denial_reason(self) -> str:
        return f"{LOCKDOWN_GUIDANCE} (Lockdown cause: {self._state.lockdown_reason})."

    def _count_lockdown_denial(self, session_id: str, role: str) -> None:
        st = self._state
        if not st.lockdown:
            return
        if st.skip_next_lockdown_count:
            st.skip_next_lockdown_count = False
            return
        st.lockdown_denials += 1
        if st.lockdown_denials >= LOCKDOWN_CANCEL_AFTER:
            st.lockdown_denials = 0
            self.metrics.turn_cancel_signals += 1
            _call_quietly(
                self.on_lockdown,
                {
                    "type": "cancel_turn",
                    "session_id": session_id,
                    "role": role,
                    "reason": st.lockdown_reason,
                    "denials": LOCKDOWN_CANCEL_AFTER,
                },
            )

    # ------------------------------------------------------------------ core evaluation

    async def _acquire_eval_lock(self, deadline: float) -> None:
        """Acquire `_eval_lock` before the shared deadline, never leaking it on timeout or cancel."""
        loop = asyncio.get_running_loop()
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise asyncio.TimeoutError()
        acq = asyncio.ensure_future(self._eval_lock.acquire())
        try:
            done, _ = await asyncio.wait({acq}, timeout=remaining)
        except BaseException:
            acq.cancel()
            if acq.done() and not acq.cancelled() and acq.exception() is None:
                self._eval_lock.release()
            raise
        if acq in done:
            acq.result()
            return
        acq.cancel()
        try:
            got = await acq
        except asyncio.CancelledError:
            got = False
        if got:
            self._eval_lock.release()
        raise asyncio.TimeoutError()

    async def _run_classifier(self, run_stage: Callable[[str, str], Any], two_stage: bool) -> ReviewVerdict:
        """Run the classifier under ONE shared deadline covering lock wait + classification."""
        loop = asyncio.get_running_loop()
        timeout_ms = self._timeout_ms()
        deadline = loop.time() + timeout_ms / 1000.0
        stage: ReviewPhase = "lock_wait"  # local to this call, including while another holds the lock

        async def tracked_stage(next_stage: ReviewStage, nonce: str) -> tuple[str, str, float]:
            nonlocal stage
            stage = next_stage
            return await run_stage(next_stage, nonce)

        try:
            await self._acquire_eval_lock(deadline)
            try:
                if kind := self._fallback_kind():
                    raise _ClassifierFallback(kind)
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise asyncio.TimeoutError()
                return await asyncio.wait_for(classify_approval(tracked_stage, two_stage=two_stage), timeout=remaining)
            finally:
                self._eval_lock.release()
        except asyncio.TimeoutError as exc:
            raise _DeadlineExceeded(stage, timeout_ms) from exc
        except (ReviewFailure, _ClassifierFallback):
            raise
        except Exception as exc:  # noqa: BLE001 - hansa's own review code failed: named, with the stage it was in
            raise ReviewFailure("internal_error", stage=stage) from exc

    def _stage_model(self, stage: str) -> str:
        """The model the backend names for a stage ('' if it names none)."""
        fn = getattr(self.backend, "stage_model", None)
        if stage not in ("fast", "full") or not callable(fn):
            return ""
        try:
            return safe_model_name(fn(stage))
        except Exception:  # noqa: BLE001
            return ""

    def _note_review_failure(self, kind: str, stage: str, model: str) -> dict[str, str]:
        """Count one failed Tier-2 review by kind and keep it as the latest; return its audit fields."""
        self.metrics.review_failures[kind] = self.metrics.review_failures.get(kind, 0) + 1
        self._last_review_failure = {"kind": kind, "stage": stage, "model": model}
        return {"failure": kind}

    def _failed_review_verdict(self, st: ApprovalState, failure: ReviewFailure) -> ReviewVerdict:
        """The deny of a review stage that ended without an accepted verdict (not the deadline: see _evaluate).

        Its reason names the failure's kind, stage and model only, never the command or the reviewer's words. An
        answer without an acceptable verdict is source "verdict": it counts toward lockdown like the reviewer's own
        deny. No answer, a failed backend and an internal failure are infrastructure failures (source "reviewer"):
        counted as internal errors and toward the retry cooldown, never toward lockdown."""
        failure.at(failure.stage, self._stage_model(failure.stage))  # a model for a failure the backend named none for
        label = failure.label()
        if failure.group == "verdict":
            st.infra_failures = 0  # the reviewer answered: its infrastructure works
            st.infra_retry_after = 0.0
            source = "verdict"
            reason = f"The reviewer's answer held no acceptable verdict ({label})."
        else:
            self.metrics.internal_errors += 1
            st.infra_failures += 1
            if st.infra_failures >= 2:
                st.infra_retry_after = self._clock() + INFRA_FAILURE_COOLDOWN_SEC
            source = "reviewer"
            what = {"no_answer": "The reviewer gave no answer", "backend": "The reviewer backend failed"}.get(
                failure.group, "Auto-review failed inside hansa")
            reason = f"{what} ({label}). Action denied without a safety verdict."
        return ReviewVerdict(
            decision="deny",
            risk="high",
            authorization="unknown",
            reason=reason,
            source=source,
            stage_reached=failure.stage,  # type: ignore[arg-type]
            model=failure.model,
        )

    def _fallback_deny(self, kind: str, ctx: dict[str, Any] | None = None) -> dict[str, str]:
        why = self._fallback_message(kind)
        self.metrics.fallback_denials += 1
        self._note_alert(kind, why)
        reason = f"{why} This action needs review, so it was denied. {FALLBACK_GUIDANCE}"
        return self._audited_denial(ctx or {}, reason, tier=2, source=f"fallback:{kind}")

    def _breaker_after_denial(self, st: ApprovalState, safety_verdict: ReviewVerdict) -> bool:
        """Count one classifier-stage denial toward the circuit breaker; True if it trips the breaker."""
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
            st.consecutive_safety_denials = 0
        return bool(tripped)

    def _path_protected(self, raw_path: str, cwd: Path) -> bool:
        """Whether Tier 0 protects this path: asked before this service opens a file to compare its content."""
        return path_is_protected(raw_path, Path(cwd), no_read_roots=self.no_read_roots, agy_home=self.agy_home)

    def arm_transcript(self, transcript: TranscriptBuffer, cwd: Path) -> None:
        """Give `transcript` the function that hashes a read tool's file when the read is recorded (relative paths
        against `cwd`; a protected path is never opened). The session driver calls it as it creates a transcript,
        and every evaluation calls it again. Without it no earlier read is shown as current."""
        base = Path(cwd)
        try:
            transcript.read_snapshot = lambda args: read_snapshot(args, base, self._path_protected)
        except Exception:  # noqa: BLE001 - an object that cannot hold it: its reads are then never vouched for
            pass

    async def _evaluate(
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
        active_conversation_id: str = "",
    ) -> dict[str, str]:
        started = self._clock()
        self.arm_transcript(transcript, cwd)
        fp = evidence_fingerprint(tool_name, args, str(cwd))
        ctx = {"session_id": session_id, "role": role, "tool": tool_name, "fingerprint": fp, "started": started}
        st = self._state  # shared by the coordinator and every helper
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
            agy_home=self.agy_home,
            active_conversation_id=active_conversation_id,
        )
        challengeable_deny = t0.decision == "deny" and bool(getattr(t0, "challengeable", False))
        if t0.decision != "review" and not challengeable_deny:
            decision = t0.decision if t0.decision in FINAL_DECISIONS else "deny"
            if (decision == "auto_approve" and st.lockdown
                    and canonical_hansa_mcp_tool(tool_name, args) == MCP_HANSA_HELPER):
                # Tier 0 allows starting a helper; in lockdown it is denied, or a helper would carry the work on.
                self.metrics.lockdown_denials += 1
                return self._audited_denial(
                    ctx, self._lockdown_denial_reason(), tier=0, source="lockdown",
                    audit_reason="Auto-review is in lockdown after a circuit-breaker trip; starting a helper denied.",
                )
            if decision == "auto_approve":
                result = self._audited_approval(ctx, {"decision": decision, "reason": t0.reason},
                                                tier=0, source=t0.source)
                if result["decision"] == "auto_approve":
                    self.metrics.tier0_allow += 1
                else:
                    self.metrics.tier0_deny += 1
                return result
            # The Tier-0 hard floor: never overridable, never a DenialChallenge (a grant is not even looked at).
            self.metrics.tier0_deny += 1
            return self._audited_denial(ctx, t0.reason, tier=0, source=t0.source)

        # From here the Tier-0 hard floor has passed: the action is a challengeable deny or needs review.
        mode_rev = self._mode_revision

        # ---- Lockdown after a circuit-breaker trip (coordinator and all helpers): deny every non-Tier-0 call ----
        # (a Principal grant is not redeemed in lockdown; it stays for the identical retry after `/autoreview unlock`)
        if st.lockdown:
            if challengeable_deny:
                self._register_tier0_challenge(ctx, t0.reason, tool_call_id=tool_call_id, args=args, cwd=cwd,
                                               prefix_revision=transcript.prefix_revision, mode_revision=mode_rev)
            self.metrics.lockdown_denials += 1
            return self._audited_denial(
                ctx, self._lockdown_denial_reason(), tier=2, source="lockdown",
                audit_reason="Auto-review is in lockdown after a circuit-breaker trip; action denied.",
            )

        # ---- Authoritative one-time Principal grant (`/approve`): exact fingerprint, session, role, revisions ----
        grant = self.challenges.consume_grant(
            fingerprint=fp,
            session_id=session_id,
            role=role,
            prefix_revision=transcript.prefix_revision,
            mode_revision=mode_rev,
        )
        if grant is not None:
            return self._principal_grant_approval(ctx, grant)

        # ---- Challengeable Tier-0 deny (always_ask): deny now, register a challenge for one exact retry ----
        if challengeable_deny:
            self.metrics.tier0_deny += 1
            self._register_tier0_challenge(ctx, t0.reason, tool_call_id=tool_call_id, args=args, cwd=cwd,
                                           prefix_revision=transcript.prefix_revision, mode_revision=mode_rev)
            return self._audited_denial(ctx, t0.reason, tier=0, source=t0.source, challenge_registered=True)

        # ---- Classifier disabled, unavailable or over budget -> Tier-0-only fallback ----
        if kind := self._fallback_kind():
            return self._fallback_deny(kind, ctx)

        # ---- Tier 1: State-bound canonical decision cache ($0, <1ms) ----
        auth_hash = self._auth_hash(transcript.principal_requests, turn_origin, transcript.prefix_revision)
        rules_hash = self._rules_hash()
        # A call that runs local code (interpreters, scripts, runners, or a program on PATH that is a `#!` script or
        # lives in a user-writable folder) is never cached; for the rest the cache key binds every resolved
        # program's (realpath, inode, mtime_ns, size), so a replaced program file misses the cache. It also binds
        # the content hash of every file the command names as input, so a changed input file misses it too; a
        # command whose input cannot be pinned down or read is not cached.
        cacheable, exe_identity = tier1_cache_state(
            tool_name, args, cwd=cwd, roots=[self.desk_root, *self.authorized_repos],
            is_protected=self._path_protected, agy_home=self.agy_home,
        )
        cache_key = (session_id, role, auth_hash, rules_hash, mode_rev, fp, exe_identity)
        now = self._clock()
        ttl = float(self.config.get("cache_ttl_sec", 900))
        # A Tier-0 review marked not cacheable (a desk instruction-file edit) is never served from or kept in Tier 1.
        cacheable = cacheable and bool(getattr(t0, "cacheable", True))
        cached_at = self._cache.get(cache_key) if cacheable else None
        if cached_at is not None and (now - cached_at) <= ttl:
            # Every cache hit is audited; an unauditable hit is not served (fail-closed).
            result = self._audited_approval(
                ctx,
                {"decision": "auto_approve", "reason": "Cached low-risk auto-approval for identical action."},
                tier=1, source="cache_hit",
            )
            if result["decision"] == "auto_approve":
                self.metrics.tier1_cache_hit += 1
            return result

        # ---- Infrastructure cooldown check ----
        if st.infra_failures >= 2:
            if now < st.infra_retry_after:
                reason = (
                    "Review retries are cooling down after repeated infrastructure failures. "
                    + denial_guidance("reviewer")
                )
                return self._audited_denial(ctx, reason, tier=2, source="cooldown")
            st.infra_failures = 0
            st.infra_retry_after = 0.0

        # ---- Tier 2: Build reasoning-blind evidence & run two-stage classifier ----
        verdict: ReviewVerdict
        failure_details: dict[str, Any] = {}  # timeout_ms and the failure kind of a review without a verdict
        review_cost = [0.0]  # what this review's requests cost, answered or not (the audit record's cost_usd)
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
                # A Principal grant never reaches the classifier: it was redeemed authoritatively above.
                one_time_approval=None,
                authorized_roots=[str(self.desk_root), *(str(r) for r in self.authorized_repos)],
                delegation_untrusted=[
                    str(x) for x in (getattr(transcript, "delegation_untrusted", None) or []) if x
                ],
                is_protected=self._path_protected,
            )
        except EvidenceBudgetError as exc:
            verdict = ReviewVerdict(
                decision="deny",
                risk="high",
                authorization="unknown",
                reason=str(exc),
                source="evidence",
            )
        else:
            extra_policy = str(self.config.get("extra_policy") or "")
            two_stage = bool(self.config.get("two_stage", True))
            backend = self.backend

            async def run_stage(stage: str, nonce: str) -> tuple[str, str, float]:
                # `nonce` is this one request's value, made by classify_approval now that the evidence is fixed.
                # Every request is counted here, once, whatever its outcome: a failure carries what it was billed.
                try:
                    answer = await backend.evaluate(  # type: ignore[union-attr]
                        stage, evidence_json, extra_policy, nonce=nonce,  # type: ignore[arg-type]
                    )
                except ReviewFailure as exc:
                    review_cost[0] += self._record_cost(exc.cost_usd)
                    raise
                except asyncio.CancelledError:  # the review's deadline cut the request off: no usage came back
                    review_cost[0] += self._record_cost(self._unreported_cost(stage, evidence_json, extra_policy))
                    raise
                if isinstance(answer, tuple) and len(answer) == 3:
                    review_cost[0] += self._record_cost(answer[2])
                return answer

            try:
                verdict = await self._run_classifier(run_stage, two_stage)
                st.infra_failures = 0
                st.infra_retry_after = 0.0
            except _ClassifierFallback as exc:
                return self._fallback_deny(str(exc), ctx)
            except _DeadlineExceeded as exc:
                self.metrics.deadline_timeouts += 1
                self._last_timeout_stage = exc.stage
                failure_details["timeout_ms"] = exc.timeout_ms
                st.infra_failures += 1
                if st.infra_failures >= 2:
                    st.infra_retry_after = self._clock() + INFRA_FAILURE_COOLDOWN_SEC
                deadline = ReviewFailure("deadline", stage=exc.stage, model=self._stage_model(exc.stage))
                failure_details.update(self._note_review_failure("deadline", exc.stage, deadline.model))
                verdict = ReviewVerdict(
                    decision="deny",
                    risk="high",
                    authorization="unknown",
                    reason=(f"Review timed out during {exc.stage} (budget {exc.timeout_ms} ms; {deadline.label()}). "
                            "Action denied without a safety verdict."),
                    source="timeout",
                    stage_reached=exc.stage,
                    model=deadline.model,
                )
            except Exception as exc:  # noqa: BLE001 - _run_classifier names its failures; anything else is internal
                failure = exc if isinstance(exc, ReviewFailure) else ReviewFailure("internal_error")
                verdict = self._failed_review_verdict(st, failure)
                failure_details.update(self._note_review_failure(failure.kind, failure.stage, failure.model))

        # ---- A lockdown that began while this call waited for or was in review (another session's trip) ----
        if verdict.decision == "allow" and st.lockdown:
            self.metrics.lockdown_denials += 1
            return self._audited_denial(
                ctx, self._lockdown_denial_reason(), tier=2, source="lockdown",
                audit_reason="Auto-review went into lockdown during this review; action denied.",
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

        # ---- Circuit breaker for a denial (decided before the audit write, so ONE record covers it) ----
        safety_verdict = verdict
        tripped = False
        if safety_verdict.decision != "allow":
            tripped = self._breaker_after_denial(st, safety_verdict)

        # ---- Tamper-resistant audit write: exactly one record per decision (fail-closed on failure) ----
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
            **failure_details,
            "model": safe_model_name(verdict.model),  # the same check a failed review's model name gets
            "cost_usd": round(_finite_usd(max(verdict.cost_usd, review_cost[0])), 6),
            "override_used": False,
            "circuit_breaker_tripped": tripped,
            "duration_ms": int((self._clock() - started) * 1000),
            "reason": verdict.reason,
        })
        if not audit_ok:
            st.infra_failures += 1
            if st.infra_failures >= 2:
                st.infra_retry_after = self._clock() + INFRA_FAILURE_COOLDOWN_SEC
            if verdict.decision == "allow":
                # An unaudited approval is denied; an audit failure is not a safety verdict.
                st.recent_outcomes.append("non_safety")
            verdict = ReviewVerdict(
                decision="deny",
                risk="high",
                authorization="unknown",
                reason="Review audit log could not be written; action denied.",
                source="audit",
            )

        # ---- Allowed: reset the breaker, cache low-risk cacheable approvals ----
        if verdict.decision == "allow":
            st.consecutive_safety_denials = 0
            st.recent_outcomes.append("allow")
            self.metrics.tier2_allow += 1
            self.challenges.clear_fingerprint(fp, session_id)
            if verdict.risk == "low" and cacheable:
                self._cache[cache_key] = self._clock()
            return {"decision": "auto_approve", "reason": f"Auto-review approved: {verdict.reason}"}

        # Denied path
        self.metrics.tier2_deny += 1
        # Register passive one-time fingerprint challenge for non-critical model denials, also for the denial that
        # trips the circuit breaker (registered before lockdown starts, so the lockdown banner lists it). A grant
        # for it is not redeemed while the session is in lockdown, only after `/autoreview unlock`.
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
            _call_quietly(self.on_challenge, ch)

        if tripped:
            self.metrics.circuit_breaker_trips += 1
            last = _clause(safety_verdict.reason)
            if self._enter_lockdown(session_id, role, f"repeated safety denials, last: {last}"):
                # The tripping denial itself is not one of the "additional" lockdown denials.
                st.skip_next_lockdown_count = True
            return {
                "decision": "deny",
                "reason": f"Auto-review circuit breaker tripped after repeated safety denials ({last}). {LOCKDOWN_GUIDANCE}",
            }

        msg = f"Auto-review denied this action: {verdict.reason} {denial_guidance(verdict.source, override_available=challenge_registered)}"
        return {"decision": "deny", "reason": msg}
