"""Tamper-resistant, privacy-safe JSONL audit log for auto-approval decisions.

Ported from FrostNovaOrg/AutoKimi (`approvalReviewService.ts::audit`):
- Opens `<desk>/.hansa/approval-audit.jsonl` with O_WRONLY | O_APPEND | O_CREAT | O_NOFOLLOW
  and mode 0o600.
- Verifies `stat.S_ISREG` and `st_nlink == 1` before writing (rejects symlinks and hardlinks) and
  tightens a pre-existing file to mode 0600.
- Records only metadata, fingerprint, verdict, risk, authorization, model, duration, and cost;
  never writes raw command arguments or untrusted model free text; every other reason is passed
  through secret redaction and capped.
- Raises `AuditError` on failure so callers fail-closed.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import stat
from pathlib import Path
from typing import Any

from .evidence import redact_secrets_text

MAX_REASON_CHARS = 400


class AuditError(OSError):
    """Raised when the tamper-resistant approval audit log cannot be safely written."""


def _truncate_quietly(fd: int, size: int) -> None:
    """Best effort: cut the audit file back to `size` bytes after a failed append (the caller raises anyway)."""
    try:
        os.ftruncate(fd, size)
    except OSError:
        pass


def write_audit_record(audit_path: Path, record: dict[str, Any]) -> None:
    try:
        audit_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(audit_path), flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise AuditError(f"Unsafe approval audit file: {audit_path}")
            if stat.S_IMODE(st.st_mode) != 0o600:
                os.fchmod(fd, 0o600)
            payload = {
                "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
                **record,
            }
            # Never persist raw free-text reasons from model decisions in the audit file
            if payload.get("source") == "model":
                payload["reason"] = "Model decision; see session transcript for reason."
            elif isinstance(payload.get("reason"), str):
                payload["reason"] = redact_secrets_text(payload["reason"])[:MAX_REASON_CHARS]
            line = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            # A failed or short append is rolled back to the prior size, so a partial line never joins the next
            # record and every later append still leaves valid JSONL.
            prior_size = os.fstat(fd).st_size
            try:
                written = os.write(fd, line)
            except OSError:
                _truncate_quietly(fd, prior_size)
                raise
            if written != len(line):
                _truncate_quietly(fd, prior_size)
                raise AuditError(f"Short write to approval audit file: {audit_path}")
        finally:
            os.close(fd)
    except AuditError:
        raise
    except OSError as exc:
        raise AuditError(f"Could not write approval audit record: {exc}") from exc
