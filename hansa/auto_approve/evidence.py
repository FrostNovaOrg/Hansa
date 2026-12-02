"""Trusted vs untrusted approval evidence packaging with transitive Read tracing.

Directly ported from FrostNovaOrg/AutoKimi (`classifier.ts`) with Hansa extensions:
- Deterministic SHA-256 `evidence_fingerprint(tool, args, cwd)`
- Strict separation of trusted authorization (`genuine_user_requests`,
  `verified_one_time_user_approval`, `verified_human_approvals`, `human_question_answers`)
  from untrusted behavioral evidence (`prior_actions_untrusted`, `prior_read_results_untrusted`,
  `verification_results_untrusted`, `turn_origin`).
- Transitive `Read` result tracing: when a command invokes `npm test` or a local script,
  includes complete `read_file`/`view_file` contents of that script, `package.json`, and any
  transitively imported local files (marking `complete: true/false`).
- Never silently truncates `pending_action` or `genuine_user_requests`: raises
  `EvidenceBudgetError` (fail-closed) when base + pending exceeds `max_chars`.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from ..acp_host.session_driver import ToolCallRecord

PKG_CMD_RE = re.compile(r"(?:^|[\s;&|])(?:npm|pnpm|yarn|uv|pytest|poetry)(?:\s|$)")
VERIF_CMD_RE = re.compile(
    r"(?:^|[\s;&|])(?:npm\s+(?:run\s+)?(?:test|check|build|lint)|pytest|python3?\s+-m\s+unittest)(?:\s|$)"
)


class EvidenceBudgetError(ValueError):
    """Raised when required trusted authorization or pending action exceeds max_chars."""


def evidence_fingerprint(tool: str, args: Any, cwd: str) -> str:
    """Canonical SHA-256 hex digest of {tool, args, cwd}."""
    canonical = json.dumps(
        {"tool": tool, "args": args, "cwd": cwd},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _extract_read_path(args: dict[str, Any]) -> str:
    for k in ("Path", "path", "AbsolutePath", "file_path", "TargetFile"):
        v = args.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _path_variants(raw_path: str, cwd: Path, importer: str | None = None) -> set[str]:
    abs_p = (cwd / raw_path).resolve() if not os.path.isabs(raw_path) else Path(raw_path).resolve()
    variants: set[str] = {raw_path, str(abs_p)}
    try:
        variants.add(os.path.relpath(abs_p, cwd))
    except ValueError:
        pass
    if importer:
        imp_abs = (cwd / importer).resolve() if not os.path.isabs(importer) else Path(importer).resolve()
        try:
            variants.add(os.path.relpath(abs_p, imp_abs.parent))
        except ValueError:
            pass
    norm = str(abs_p).replace("\\", "/")
    for folder in ("scripts", "tools", "packages", "apps", "hansa", "tests"):
        marker = f"/{folder}/"
        idx = norm.find(marker)
        if idx >= 0:
            variants.add(norm[idx + 1 :])
    return {v for v in variants if v}


def _path_referenced(raw_path: str, cwd: Path, text: str, importer: str | None = None) -> bool:
    for v in _path_variants(raw_path, cwd, importer):
        if v in text:
            return True
    return False


def _relevant_read_results(
    tool_calls: list[ToolCallRecord],
    pending: dict[str, Any],
    cwd: Path,
    package_command: bool,
) -> list[dict[str, Any]]:
    reads: list[dict[str, Any]] = []
    for rec in tool_calls:
        if rec.name.lower() not in ("read_file", "view_file", "read"):
            continue
        if rec.is_error or not rec.output_text:
            continue
        rpath = _extract_read_path(rec.args)
        if not rpath:
            continue
        reads.append(
            {
                "path": rpath,
                "complete": bool(rec.complete_read) and "truncated" not in rec.output_text.lower(),
                "content": rec.output_text,
            }
        )
    if not reads:
        return []

    pending_text = json.dumps(pending, ensure_ascii=False)
    root_manifests = {
        (cwd / "package.json").resolve(),
        (cwd / "pyproject.toml").resolve(),
        (cwd / "Makefile").resolve(),
    }
    selected: set[int] = set()
    for i, item in enumerate(reads):
        item_abs = ((cwd / item["path"]).resolve() if not os.path.isabs(item["path"]) else Path(item["path"]).resolve())
        if _path_referenced(item["path"], cwd, pending_text) or (package_command and item_abs in root_manifests):
            selected.add(i)

    # Transitive closure across imported/referenced local files
    changed = True
    while changed:
        changed = False
        for src_i in list(selected):
            src = reads[src_i]
            for j, cand in enumerate(reads):
                if j not in selected and _path_referenced(cand["path"], cwd, src["content"], src["path"]):
                    selected.add(j)
                    changed = True

    return [reads[i] for i in sorted(selected)][-8:]


def _verification_results(tool_calls: list[ToolCallRecord]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for rec in tool_calls:
        if rec.name.lower() not in ("run_command", "run_checks", "bash"):
            continue
        cmd = str(rec.args.get("CommandLine") or rec.args.get("command") or "").strip()
        if not cmd or not VERIF_CMD_RE.search(cmd):
            continue
        raw_out = rec.output_text or ""
        out.append(
            {
                "command": cmd,
                "succeeded": not rec.is_error,
                "output": raw_out[-4000:],
                "truncated": len(raw_out) > 4000,
            }
        )
    return out[-4:]


def inspect_file_accesses(tool_name: str, args: dict[str, Any], cwd: Path) -> list[dict[str, Any]]:
    """Collect realpath/inode/nlink metadata for any file targets in args."""
    out: list[dict[str, Any]] = []
    paths: list[str] = []
    for key in ("Path", "path", "TargetFile", "target_file", "file_path", "AbsolutePath"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
    for raw in paths:
        full = (cwd / raw) if not os.path.isabs(raw) else Path(raw)
        entry: dict[str, Any] = {"path": raw, "operation": tool_name}
        try:
            real = os.path.realpath(str(full))
            st = os.stat(real)
            entry.update({"realPath": real, "links": st.st_nlink, "device": st.st_dev, "inode": st.st_ino})
        except OSError:
            pass
        out.append(entry)
    return out


def build_review_evidence(
    *,
    user_requests: list[str],
    tool_calls: list[ToolCallRecord],
    tool_name: str,
    args: dict[str, Any],
    cwd: Path,
    role: str,
    turn_origin: str = "principal",
    max_chars: int = 60_000,
    one_time_approval: dict[str, Any] | None = None,
    human_approvals: list[dict[str, Any]] | None = None,
    question_answers: list[dict[str, Any]] | None = None,
    authorized_roots: list[str] | None = None,
) -> str:
    """Build strict JSON evidence payload for the two-stage LLM classifier."""
    if not user_requests and turn_origin != "hansa_untrusted":
        raise EvidenceBudgetError("No verified human request is available")

    recent_requests = user_requests[-8:]
    pending = {
        "tool": tool_name,
        "arguments": args,
        "cwd": str(cwd),
        "role": role,
        "turn_origin": turn_origin,
    }
    fp = evidence_fingerprint(tool_name, args, str(cwd))
    matched_approvals = [a for a in (human_approvals or []) if a.get("fingerprint") == fp]

    base: dict[str, Any] = {
        "turn_origin": turn_origin,
        "authorized_roots": authorized_roots or [str(cwd)],
        "resolved_file_accesses": inspect_file_accesses(tool_name, args, cwd),
        "genuine_user_requests": recent_requests,
        "older_user_requests_omitted": max(0, len(user_requests) - len(recent_requests)),
    }
    if one_time_approval is not None:
        base["verified_one_time_user_approval"] = {
            **one_time_approval,
            "scope": "exact_action",
            "retry": "once",
        }
    if matched_approvals:
        base["verified_human_approvals"] = matched_approvals
    if question_answers:
        base["human_question_answers"] = question_answers[-8:]

    core_serialized = json.dumps({**base, "pending_action": pending}, ensure_ascii=False)
    if len(core_serialized) > max_chars:
        raise EvidenceBudgetError("Pending action or human request exceeds the review evidence budget")

    prior_actions = [
        {
            "tool": rec.name,
            "arguments": (
                json.dumps(rec.args, ensure_ascii=False)
                if len(json.dumps(rec.args, ensure_ascii=False)) <= 2000
                else "[historical arguments omitted]"
            ),
        }
        for rec in tool_calls[-8:]
    ]
    cmd = str(args.get("CommandLine") or args.get("command") or "")
    pkg_cmd = tool_name.lower() in ("run_command", "run_checks", "bash") and bool(PKG_CMD_RE.search(cmd))
    reads = _relevant_read_results(tool_calls, pending, cwd, pkg_cmd)
    verifs = _verification_results(tool_calls) if tool_name.lower() in ("run_command", "run_checks", "bash") else []

    # Fit untrusted secondary evidence into budget without ever truncating base or pending_action
    for read_count in range(len(reads), -1, -1):
        sel_reads = reads[-read_count:] if read_count else []
        for include_actions in (True, False):
            for verif_count in range(len(verifs), -1, -1):
                sel_verifs = verifs[-verif_count:] if verif_count else []
                ev = dict(base)
                if include_actions and prior_actions:
                    ev["prior_actions_untrusted"] = prior_actions
                elif prior_actions:
                    ev["prior_actions_omitted"] = True
                if sel_reads:
                    ev["prior_read_results_untrusted"] = sel_reads
                if read_count < len(reads):
                    ev["prior_read_results_omitted"] = len(reads) - read_count
                if sel_verifs:
                    ev["verification_results_untrusted"] = sel_verifs
                if verif_count < len(verifs):
                    ev["verification_results_omitted"] = len(verifs) - verif_count
                ev["pending_action"] = pending
                serialized = json.dumps(ev, ensure_ascii=False)
                if len(serialized) <= max_chars:
                    return serialized

    return core_serialized
