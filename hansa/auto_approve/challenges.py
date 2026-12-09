"""Non-blocking One-Time Exact-Fingerprint Challenge Authorization.

Ported from FrostNovaOrg/AutoKimi (`approvalReviewService.ts`):
When the classifier denies a non-critical tool call, instead of popping a blocking dialog,
a challenge record bound to `(challenge_uuid, tool_call_id, sha256(tool, args, cwd),
session_id, role, prefix_revision, mode_revision)` is passively listed in the TUI/Web
`/approval` view (capped at 10 recent challenges, deduplicated by fingerprint).

If the Principal inspects the exact arguments and explicitly approves once, a single-use
`OneTimeGrant` is minted and atomically consumed on the exact identical retry (invalidated
immediately on compaction, clear, session reset, or mode switch).

`DenialChallenge.to_public_dict()` feeds JSON status files and the web/TUI views: its `args` are a
redacted, size-capped preview (secret-named keys masked, token/password/key-looking values replaced),
never the raw arguments. Before a grant the Principal sees `principal_args_view()`: the same redaction, nothing
cut, with a RedactionReport of what was replaced, re-serialised or left out.

A challenge is named by its own `challenge` ID; a tool call ID names one only when no challenge has that ID
(`find_challenge`), since an agent's tool call IDs may repeat after `/clear` or look like another challenge's ID.
"""
from __future__ import annotations

import json
import time
import unicodedata
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from .evidence import RedactionReport, redact_secrets_text, redact_value

PUBLIC_ARG_STR_MAX = 600
PUBLIC_ARGS_JSON_MAX = 4000

# never drawn as text: controls (C0, DEL, C1), format characters (text-direction marks, embeddings, overrides and
# isolates; zero-width characters), lone surrogates, and line or paragraph separators
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


def _escape(ch: str) -> str:
    cp = ord(ch)
    return f"\\u{cp:04x}" if cp <= 0xFFFF else f"\\U{cp:08x}"


def escape_hidden_chars(text: str) -> tuple[str, int]:
    """text with each control, format (text-direction included), surrogate and line or paragraph separator
    character shown as a visible \\uXXXX escape (\\UXXXXXXXX beyond the BMP), so two values that differ only by such
    characters never look the same; returns it and how many characters were escaped."""
    text = str(text)
    if text.isprintable():  # nothing of those categories in it
        return text, 0
    out: list[str] = []
    n = 0
    for ch in text:
        if unicodedata.category(ch) in _HIDDEN_CATEGORIES:
            out.append(_escape(ch))
            n += 1
        else:
            out.append(ch)
    return "".join(out), n


def principal_args_view(args: Any) -> tuple[list[tuple[str, str]], RedactionReport, int]:
    """Every argument of a challenge, for the Principal to read before granting it: (name, value) pairs as JSON text,
    the RedactionReport of what redaction replaced, re-serialised or left out, and the number of characters escaped.
    Secret-named keys and secret-looking values are replaced as in public_args_preview, but nothing is cut. Newlines
    and other C0 controls appear as JSON escapes, so one argument is one line; the other control, text-direction and
    separator characters appear as \\uXXXX escapes (escape_hidden_chars)."""
    report = RedactionReport()
    red = redact_value(args if isinstance(args, dict) else {}, report=report)
    escaped = 0
    pairs: list[tuple[str, str]] = []
    for key, value in red.items():
        name, n_key = escape_hidden_chars(json.dumps(str(key), ensure_ascii=False))
        try:
            encoded = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            encoded = json.dumps(str(value), ensure_ascii=False)
        text, n_value = escape_hidden_chars(encoded)
        escaped += n_key + n_value
        pairs.append((name, text))
    return pairs, report, escaped


def find_challenge(challenges: Iterable[Any], identifier: str) -> Any | None:
    """The challenge whose own challenge ID is identifier; failing that, the one with that tool call ID; else None."""
    if not identifier:
        return None
    candidates = list(challenges)
    return (next((c for c in candidates if c.challenge == identifier), None)
            or next((c for c in candidates if c.tool_call_id == identifier), None))


@dataclass
class DenialChallenge:
    challenge: str
    tool_call_id: str
    fingerprint: str
    session_id: str
    role: str
    prefix_revision: int
    mode_revision: int
    tool_name: str
    args: dict[str, Any]
    cwd: str
    reason: str
    risk: str
    created_at: float = field(default_factory=time.time)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "challenge": self.challenge,
            "tool_call_id": self.tool_call_id,
            "fingerprint": self.fingerprint,
            "session_id": self.session_id,
            "role": self.role,
            "tool_name": self.tool_name,
            "args": public_args_preview(self.args),
            "cwd": self.cwd,
            "reason": redact_secrets_text(self.reason),
            "risk": self.risk,
            "created_at": self.created_at,
        }


def public_args_preview(args: Any) -> dict[str, Any]:
    """A redacted, size-capped copy of tool arguments that is safe to show in status files and web views."""
    import json

    red = redact_value(args if isinstance(args, dict) else {}, max_str=PUBLIC_ARG_STR_MAX)
    try:
        size = len(json.dumps(red, ensure_ascii=False))
    except (TypeError, ValueError):
        return {"_preview": "[arguments not serializable]"}
    if size > PUBLIC_ARGS_JSON_MAX:
        text = json.dumps(red, ensure_ascii=False)
        return {"_preview": text[: PUBLIC_ARGS_JSON_MAX - 1] + "…", "_truncated": True}
    return red


@dataclass(frozen=True)
class OneTimeGrant:
    challenge: str
    tool_call_id: str
    fingerprint: str
    session_id: str
    role: str
    prefix_revision: int
    mode_revision: int


class ChallengeRegistry:
    """Bounded FIFO registry of active denial challenges and single-use Principal grants."""

    def __init__(self, max_challenges: int = 10) -> None:
        self.max_challenges = max_challenges
        self._challenges: dict[str, DenialChallenge] = {}
        self._grants: dict[str, OneTimeGrant] = {}
        self.sequence: int = 0

    def register(
        self,
        *,
        tool_call_id: str,
        fingerprint: str,
        session_id: str,
        role: str,
        prefix_revision: int,
        mode_revision: int,
        tool_name: str,
        args: dict[str, Any],
        cwd: str,
        reason: str,
        risk: str,
    ) -> DenialChallenge:
        # Keep only the latest challenge per identical fingerprint
        for existing_id, rec in list(self._challenges.items()):
            if rec.fingerprint == fingerprint and rec.session_id == session_id:
                del self._challenges[existing_id]
        record = DenialChallenge(
            challenge=str(uuid.uuid4()),
            tool_call_id=tool_call_id or str(uuid.uuid4()),
            fingerprint=fingerprint,
            session_id=session_id,
            role=role,
            prefix_revision=prefix_revision,
            mode_revision=mode_revision,
            tool_name=tool_name,
            args=dict(args),
            cwd=cwd,
            reason=reason,
            risk=risk,
        )
        self._challenges[record.tool_call_id] = record
        while len(self._challenges) > self.max_challenges:
            oldest = next(iter(self._challenges))
            del self._challenges[oldest]
        self.sequence += 1
        return record

    def prune(self, *, session_id: str, prefix_revision: int, mode_revision: int) -> None:
        """Invalidate stale challenges and grants after compaction, clear, or mode change."""
        for tid, rec in list(self._challenges.items()):
            if rec.session_id == session_id and (
                rec.prefix_revision != prefix_revision or rec.mode_revision != mode_revision
            ):
                del self._challenges[tid]
        for cid, grant in list(self._grants.items()):
            if grant.session_id == session_id and (
                grant.prefix_revision != prefix_revision or grant.mode_revision != mode_revision
            ):
                del self._grants[cid]

    def clear_all(self) -> None:
        """Clear all active challenges and grants across sessions (e.g. after /clear or driver respawn)."""
        self._challenges.clear()
        self._grants.clear()
        self.sequence += 1

    def restore_grant(self, grant: OneTimeGrant) -> None:
        """Restore a consumed one-time grant when classifier evaluation failed due to infra/timeout."""
        self._grants[grant.challenge] = grant
        self.sequence += 1

    def clear_fingerprint(self, fingerprint: str, session_id: str) -> None:
        for tid, rec in list(self._challenges.items()):
            if rec.fingerprint == fingerprint and rec.session_id == session_id:
                del self._challenges[tid]

    def list_challenges(self, session_id: str | None = None) -> list[DenialChallenge]:
        vals = list(self._challenges.values())
        if session_id is not None:
            vals = [c for c in vals if c.session_id == session_id]
        return vals

    def find(self, identifier: str) -> DenialChallenge | None:
        """The active challenge named by identifier: its challenge UUID first, then a tool_call_id (find_challenge)."""
        return find_challenge(self._challenges.values(), identifier)

    def dismiss(self, identifier: str) -> DenialChallenge | None:
        """Remove a challenge by challenge UUID (or, when no challenge has that UUID, tool_call_id) without granting
        a retry."""
        rec = self.find(identifier)
        if rec is not None:
            del self._challenges[rec.tool_call_id]
            self.sequence += 1
        return rec

    def approve_once(self, identifier: str) -> OneTimeGrant | None:
        """Mint a single-use grant for the challenge find() names; removes the challenge."""
        rec = self.dismiss(identifier)
        if rec is None:
            return None
        grant = OneTimeGrant(
            challenge=rec.challenge,
            tool_call_id=rec.tool_call_id,
            fingerprint=rec.fingerprint,
            session_id=rec.session_id,
            role=rec.role,
            prefix_revision=rec.prefix_revision,
            mode_revision=rec.mode_revision,
        )
        self._grants[grant.challenge] = grant
        return grant

    def consume_grant(
        self,
        *,
        fingerprint: str,
        session_id: str,
        role: str,
        prefix_revision: int,
        mode_revision: int,
    ) -> OneTimeGrant | None:
        """Atomically consume a matching one-time grant for the exact retry."""
        self.prune(session_id=session_id, prefix_revision=prefix_revision, mode_revision=mode_revision)
        for cid, grant in list(self._grants.items()):
            if (
                grant.fingerprint == fingerprint
                and grant.session_id == session_id
                and grant.role == role
                and grant.prefix_revision == prefix_revision
                and grant.mode_revision == mode_revision
            ):
                del self._grants[cid]
                return grant
        return None
