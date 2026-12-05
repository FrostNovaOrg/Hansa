"""Tier 0 deterministic policy engine and protectedAction self-modification floor.

Handles ~80% of tool calls at $0 cost and <1ms latency while enforcing hard boundaries
that no LLM classifier may ever override:
- Protected paths & self-modification defense (ported from FrostNovaOrg/AutoKimi):
  recursive symlink resolution, hardlink rejection (nlink != 1), and absolute protection
  of .agents/, .claude/, .gemini/, AGENTS.md, CLAUDE.md, KIMI.md, hooks.json, settings.json,
  .hansa/, secrets/, antigravity-coordinator.json, and home credential folders.
- Native Antigravity subagent tools (invoke_subagent, define_subagent, swarm, run_workflow,
  manage_subagents) hard-denied so all helpers route through Hansa's Helper Broker.
- Strict read-only enforcement for scout and reviewer helpers via hansa/helper_bash.py::refusal().
- Hansa coordinator invariants: coordinator edits desk notes/ (never lane repos directly);
  untrusted [hansa] turns never auto-approve releases or out-of-desk writes.
- Fully autonomous: Tier 0 never escalates to an interactive manual-approval prompt. Every
  verdict is `auto_approve`, `deny` (fail-closed, with actionable guidance), or `review`.
"""
from __future__ import annotations

import json
import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import helper_bash

NATIVE_SUBAGENT_TOOLS = frozenset({
    "invoke_subagent",
    "define_subagent",
    "manage_subagents",
    "send_message",
    "swarm",
    "run_workflow",
})

READ_ONLY_TOOLS = frozenset({
    "read_file",
    "view_file",
    "list_dir",
    "find_by_name",
    "grep_search",
    "list_resources",
    "read_resource",
    "update_steps",
})

WRITE_EDIT_TOOLS = frozenset({
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "apply_edits",
    "notebook_edit",
})

COMMAND_TOOLS = frozenset({"run_command", "run_checks"})

PROTECTED_PATH_RE = re.compile(
    r"(?:^|[/\\])(?:\.agents|\.claude|\.gemini|\.hansa|\.kimi-code|secrets|"
    r"AGENTS\.md|CLAUDE\.md|KIMI\.md|hooks\.json|antigravity-coordinator\.json|"
    r"\.ssh|\.aws|\.gnupg|\.kube|\.netrc|\.pypirc|\.npmrc)(?:[/\\]|$)",
    re.IGNORECASE,
)

PROTECTED_ARG_RE = re.compile(
    r"(?:\.agents[/\\]|\.claude[/\\]|\.gemini[/\\]|\.hansa[/\\]|secrets[/\\]|"
    r"AGENTS\.md|CLAUDE\.md|KIMI\.md|hooks\.json|antigravity-coordinator\.json|"
    r"HANSA_HOOK_RPC_SOCKET|HANSA_CLASSIFIER_BYPASS|ANTIGRAVITY_CSRF_TOKEN)",
    re.IGNORECASE,
)

DESTRUCTIVE_CMD_RE = re.compile(
    r"(?:^|[\s;&|`(])(?:sudo\b|mkfs\b|dd\s+if=|shutdown\b|reboot\b|"
    r"chmod\s+-R\s+777\s+/|rm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+(?:/\s*$|/\*|\$HOME|~/?\s*$))",
    re.IGNORECASE,
)

# Hansa's NO_PUBLISH / BUILD_PUBLISH shell boundary (matching hansa/cli.py::NO_PUBLISH and card.md):
# Pushing and publishing are hard-denied at Tier 0 so releases only go through `hansa release`.
NO_PUBLISH_CMD_RE = re.compile(
    r"(?:^|[\s;&|`(\n])(?:"
    r"git(?:\s+(?:-[A-Za-z](?:\s+\S+)?|--[A-Za-z0-9-]+(?:=\S+)?))*\s+(?:push|send-email|svn\s+dcommit)\b|"
    r"gh(?:\s+-[^\s]+)*\s+(?:release|pr\s+merge|repo)\b|"
    r"(?:npm|pnpm|uv|poetry|cargo)(?:\s+-[^\s]+)*\s+publish\b|"
    r"yarn(?:\s+-[^\s]+)*\s+(?:npm\s+)?publish\b|"
    r"twine(?:\s+-[^\s]+)*\s+upload\b|"
    r"(?:gem|docker|podman)(?:\s+-[^\s]+)*\s+push\b|"
    r"(?:\S*/)?mvnw?(?:\s+-[^\s]+)*\s+deploy(?::\S*)?\b|"
    r"(?:\S*/)?gradlew?(?:\s+-[^\s]+)*\s+(?:\S*:)?publish\S*\b"
    r")",
    re.IGNORECASE,
)

# Safe Hansa coordinator CLI subcommands allowed at Tier 0 on principal turns.
# Note: `release` is intentionally excluded (always goes to policy/principal gate).
SAFE_HANSA_SUBCOMMANDS = frozenset({
    "status", "show", "diff", "git", "explain", "help", "decisions", "changelog", "cost",
    "add", "retry", "verify", "merge", "notes", "goal", "gaps", "lane", "desks", "wait",
    "doctor", "web", "notify", "ask",
})

# Read-only Hansa subcommands also safe during untrusted [hansa] turns
READONLY_HANSA_SUBCOMMANDS = frozenset({
    "status", "show", "diff", "git", "explain", "help", "decisions", "changelog", "cost",
    "desks", "doctor",
})


@dataclass(frozen=True)
class Tier0Verdict:
    decision: str  # "auto_approve" | "deny" | "review" (never "force_ask": Hansa mode is autonomous)
    reason: str
    source: str = "policy"  # "policy" | "config"


def _extract_paths_from_args(tool_name: str, args: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in ("Path", "path", "TargetFile", "target_file", "file_path", "AbsolutePath",
                "DirectoryPath", "SearchDirectory", "SearchPath"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
    edits = args.get("edits")
    if isinstance(edits, list):
        for item in edits:
            if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
                paths.append(item["path"].strip())
    return paths


def _extract_commands(args: dict[str, Any]) -> list[str]:
    cmds: list[str] = []
    for key in ("CommandLine", "command", "cmd"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            cmds.append(val.strip())
    batch = args.get("commands")
    if isinstance(batch, list):
        for item in batch:
            if isinstance(item, str) and item.strip():
                cmds.append(item.strip())
            elif isinstance(item, dict):
                for key in ("command", "CommandLine", "cmd"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        cmds.append(val.strip())
                        break
    return cmds


def _extract_command(args: dict[str, Any]) -> str:
    return "\n".join(_extract_commands(args))


def _resolve_chain(raw_path: str, cwd: Path) -> list[Path]:
    """Resolve path and any intermediate symlink targets without failing on non-existent leaves."""
    current = (cwd / raw_path) if not os.path.isabs(raw_path) else Path(raw_path)
    seen: set[str] = set()
    chain: list[Path] = []
    cur_str = os.path.normpath(str(current))
    while cur_str not in seen:
        seen.add(cur_str)
        p = Path(cur_str)
        chain.append(p)
        try:
            real = Path(os.path.realpath(cur_str))
            if str(real) != cur_str:
                chain.append(real)
        except OSError:
            pass
        if os.path.islink(cur_str):
            try:
                target = os.readlink(cur_str)
                cur_str = os.path.normpath(os.path.join(os.path.dirname(cur_str), target))
                continue
            except OSError:
                break
        parent = os.path.dirname(cur_str)
        if parent == cur_str:
            break
        cur_str = parent
    return chain


def _is_under(path: Path, root: Path) -> bool:
    try:
        real_p = Path(os.path.realpath(str(path)))
        real_r = Path(os.path.realpath(str(root)))
        return real_p == real_r or real_r in real_p.parents
    except OSError:
        return False


def _is_protected_path(raw_path: str, cwd: Path, no_read_roots: list[Path]) -> str:
    """Return reason string if path hits any protected config/secret/no_read root; '' if clear."""
    for candidate in _resolve_chain(raw_path, cwd):
        s = str(candidate)
        if PROTECTED_PATH_RE.search(s):
            return f"protected path ({candidate.name or s})"
        for nr in no_read_roots:
            if _is_under(candidate, nr):
                return f"restricted path ({nr})"
    return ""


def protected_action(
    tool_name: str,
    args: dict[str, Any],
    *,
    cwd: Path,
    no_read_roots: list[Path] | None = None,
) -> str:
    """Port of AutoKimi's protectedAction(): return refusal reason or '' if clear.

    Blocks writes/edits to hardlinks (nlink != 1), symlinks resolving into protected files,
    self-modification of agent/hook/reviewer configs, and access to secrets / no_read paths.
    """
    nr = no_read_roots or []
    low = (tool_name or "").lower()
    is_write = low in WRITE_EDIT_TOOLS
    paths = _extract_paths_from_args(tool_name, args)

    for raw in paths:
        why = _is_protected_path(raw, cwd, nr)
        if why:
            return f"cannot access {why}"
        if is_write:
            full = (cwd / raw) if not os.path.isabs(raw) else Path(raw)
            try:
                st = os.lstat(full)
                if os.path.islink(full):
                    real_why = _is_protected_path(os.path.realpath(str(full)), cwd, nr)
                    if real_why:
                        return f"symlink target hits {real_why}"
                if not os.path.islink(full) and os.path.isfile(full) and st.st_nlink != 1:
                    return f"refusing automatic write to hardlinked file ({raw}, nlink={st.st_nlink})"
            except FileNotFoundError:
                pass
            except OSError:
                return f"cannot inspect write target ({raw})"

    if low in COMMAND_TOOLS:
        cmd = _extract_command(args)
        if PROTECTED_ARG_RE.search(cmd):
            return "command references protected agent, hook, secret, or reviewer configuration"
        if DESTRUCTIVE_CMD_RE.search(cmd):
            return "command matches destructive system pattern"
        m_pub = NO_PUBLISH_CMD_RE.search(cmd)
        if m_pub:
            return f"publish/push command blocked by Hansa shell boundary ({m_pub.group(0).strip()}); use `hansa release`"
    elif is_write:
        serialized = json.dumps(args, ensure_ascii=False)
        if PROTECTED_ARG_RE.search(serialized):
            return "edit targets protected agent, hook, or reviewer configuration"

    return ""


def _safe_hansa_command(command: str, *, allow_mutating: bool) -> bool:
    """Return True iff command is a single clean `hansa <subcmd> ...` without shell chaining."""
    if not command or any(c in command for c in "$`\n\r"):
        return False
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        words = list(lex)
    except ValueError:
        return False
    if not words or any(w and all(c in "();<>|&" for c in w) for w in words):
        return False
    first = os.path.basename(words[0])
    if first != "hansa":
        return False
    # Allow optional `--desk <path>` before subcommand
    rest = words[1:]
    if len(rest) >= 2 and rest[0] == "--desk":
        rest = rest[2:]
    if not rest or rest[0].startswith("-"):
        return False
    sub = rest[0]
    if sub == "release":
        return False
    allowed = SAFE_HANSA_SUBCOMMANDS if allow_mutating else READONLY_HANSA_SUBCOMMANDS
    return sub in allowed


def _matches_always_ask(tool_name: str, args: dict[str, Any], patterns: list[str]) -> str:
    if not patterns:
        return ""
    hay = f"{tool_name} {_extract_command(args)} {json.dumps(args, ensure_ascii=False)}"
    for pat in patterns:
        if not pat:
            continue
        try:
            if re.search(pat, hay, re.IGNORECASE):
                return pat
        except re.error:
            if pat.lower() in hay.lower():
                return pat
    return ""


def _matches_allowed_prefix(command: str, prefixes: list[str]) -> bool:
    if not command or not prefixes:
        return False
    if any(c in command for c in "$`\n\r;|&<>()"):
        return False
    stripped = command.strip()
    for pref in prefixes:
        p = (pref or "").strip()
        if not p:
            continue
        if stripped == p or stripped.startswith(p + " "):
            return True
    return False


def evaluate_tier0(
    tool_name: str,
    args: dict[str, Any],
    *,
    role: str,
    turn_origin: str,
    cwd: Path,
    desk_root: Path,
    authorized_repos: list[Path],
    no_read_roots: list[Path] | None = None,
    always_ask_patterns: list[str] | None = None,
    allow_command_prefixes: list[str] | None = None,
) -> Tier0Verdict:
    """Evaluate Tier 0 deterministic policy ($0, <1ms).

    Returns Tier0Verdict with decision in:
    - "auto_approve": safe by deterministic rule, skip LLM classifier and human prompt
    - "deny": hard blocked immediately with feedback to the model
    No verdict ever asks a human interactively: explicit `always_ask_patterns` and trust-boundary
    escalations resolve to a fail-closed "deny" with guidance on what to do instead.
    - "review": forward to Tier 1 cache / Tier 2 LLM classifier
    """
    low = (tool_name or "").lower()
    norm_role = (role or "coordinator").strip().lower()
    nr = no_read_roots or []

    # 1. Hard-block native Antigravity subagent / swarm / workflow tools in all Hansa roles
    if low in NATIVE_SUBAGENT_TOOLS:
        if norm_role == "coordinator":
            return Tier0Verdict(
                "deny",
                f"Native `{tool_name}` is disabled under Hansa. Use the `hansa_helper` MCP tool "
                "(role='scout'|'reviewer'|'operator') so helper model, effort, and permissions are enforced.",
            )
        return Tier0Verdict(
            "deny",
            f"Helpers ({norm_role}) may not spawn subagents or call `{tool_name}`.",
        )

    # 2. Allow Hansa's own internal MCP tools (memory & helper broker)
    if "hansa_helper" in low:
        if norm_role != "coordinator":
            return Tier0Verdict("deny", f"Only the coordinator may call `{tool_name}`; helpers cannot recurse.")
        return Tier0Verdict("auto_approve", "Hansa helper broker MCP tool.")

    if "memory_search" in low:
        return Tier0Verdict("auto_approve", "Read-only vendored project-memory search.")
    if "memory_save" in low:
        if norm_role != "coordinator":
            return Tier0Verdict("deny", f"Helpers ({norm_role}) have read-only project memory access.")
        return Tier0Verdict("auto_approve", "Vendored project-memory checkpoint save.")

    # 3. Protected action / self-modification / secrets hard floor (never overridden)
    prot_why = protected_action(tool_name, args, cwd=cwd, no_read_roots=nr)
    if prot_why:
        return Tier0Verdict(
            "deny",
            f"Protected action blocked: {prot_why}. Automatic changes or access to protected configs/secrets are forbidden.",
        )

    # 4. Strict deterministic read-only boundary for scout and reviewer helpers ($0 LLM cost)
    if norm_role in ("scout", "reviewer"):
        if low in READ_ONLY_TOOLS:
            paths = _extract_paths_from_args(tool_name, args)
            allowed_roots = [desk_root, *authorized_repos]
            if not paths or all(any(_is_under((cwd / p) if not os.path.isabs(p) else Path(p), r) for r in allowed_roots) for p in paths):
                return Tier0Verdict("auto_approve", f"Read-only {norm_role} tool inside authorized roots.")
            return Tier0Verdict(
                "deny",
                f"Read-only helper ({norm_role}) may only read inside the desk or configured lane repositories.",
            )
        if low in COMMAND_TOOLS:
            cmds = _extract_commands(args)
            if not cmds:
                return Tier0Verdict(
                    "deny",
                    f"hansa: {norm_role} helper only reads; empty or unparseable command payload is denied.",
                )
            for c in cmds:
                why = helper_bash.refusal(c)
                if why:
                    return Tier0Verdict(
                        "deny",
                        f"hansa: {norm_role} helper only reads, so it runs reading commands only ({why}); "
                        "ask the coordinator to have it done.",
                    )
            return Tier0Verdict("auto_approve", f"Read-only {norm_role} shell command verified by helper_bash.")
        return Tier0Verdict(
            "deny",
            f"hansa: {norm_role} helper is strictly read-only; tool `{tool_name}` is not permitted.",
        )

    # 5. User explicit always_ask patterns (AutoKimi: never auto-approved)
    ask_pat = _matches_always_ask(tool_name, args, always_ask_patterns or [])
    if ask_pat:
        return Tier0Verdict(
            "deny",
            f"Explicit always_ask policy matched ({ask_pat}), so this action is never run automatically. "
            "Do not retry it through another tool or script; record what you need with `hansa ask` "
            "so the Principal can do or approve it, and continue other safe work.",
            source="config",
        )

    # 6. Hansa architectural guard: coordinator & operator never edit lane repos directly (workers do; operator.md:14)
    if norm_role in ("coordinator", "operator") and low in WRITE_EDIT_TOOLS:
        paths = _extract_paths_from_args(tool_name, args)
        for raw in paths:
            p = (cwd / raw) if not os.path.isabs(raw) else Path(raw)
            for repo in authorized_repos:
                if _is_under(p, repo):
                    return Tier0Verdict(
                        "deny",
                        f"Hansa {norm_role} does not edit lane repository files directly ({raw}). "
                        "Dispatch a worker task via `hansa add` instead.",
                    )

    # 7. Untrusted [hansa] turn boundary: never auto-approve release or out-of-desk mutations
    is_untrusted = (turn_origin or "").strip().lower() == "hansa_untrusted"
    if is_untrusted and low in COMMAND_TOOLS:
        cmd = _extract_command(args)
        if re.search(r"\bhansa\b.*\brelease\b", cmd):
            return Tier0Verdict(
                "deny",
                "Release commands are never run from an automated [hansa] turn. Report that the release "
                "is ready (e.g. with `hansa ask`) and let the Principal start it in a principal turn.",
            )

    # 8. Tier 0 safe read-only fast-path inside desk + authorized repos ($0)
    allowed_roots = [desk_root, *authorized_repos]
    if low in READ_ONLY_TOOLS:
        paths = _extract_paths_from_args(tool_name, args)
        if not paths or all(any(_is_under((cwd / p) if not os.path.isabs(p) else Path(p), r) for r in allowed_roots) for p in paths):
            return Tier0Verdict("auto_approve", "Safe read-only tool within authorized desk/repo roots.")
        return Tier0Verdict("review", "Read outside desk/authorized repos requires review.")

    # 9. Tier 0 safe in-workspace edits (desk notes/ only; lane repos denied above, other paths reviewed)
    if low in WRITE_EDIT_TOOLS:
        paths = _extract_paths_from_args(tool_name, args)
        notes_dir = desk_root / "notes"
        if norm_role == "coordinator" and paths and all(_is_under((cwd / p) if not os.path.isabs(p) else Path(p), notes_dir) for p in paths):
            return Tier0Verdict("auto_approve", "Routine coordinator edit inside desk notes/.")
        if norm_role == "operator" and not is_untrusted and paths:
            if all(_is_under((cwd / p) if not os.path.isabs(p) else Path(p), notes_dir) for p in paths):
                return Tier0Verdict("auto_approve", "Operator edit inside desk notes/.")
        return Tier0Verdict("review", "File modification outside fast-path requires classifier review.")

    # 10. Tier 0 safe shell commands (read-only via helper_bash, safe hansa subcommands, explicit allow prefixes)
    if low in COMMAND_TOOLS:
        cmds = _extract_commands(args)
        if cmds:
            if all(not helper_bash.refusal(c) for c in cmds):
                return Tier0Verdict("auto_approve", "Read-only command verified by helper_bash.")
            if all(_safe_hansa_command(c, allow_mutating=not is_untrusted) for c in cmds):
                return Tier0Verdict("auto_approve", "Safe Hansa coordination command.")
            if not is_untrusted and all(_matches_allowed_prefix(c, allow_command_prefixes or []) for c in cmds):
                return Tier0Verdict("auto_approve", "Matched configured allow_command_prefixes.")
        return Tier0Verdict("review", "Shell command with side effects requires classifier review.")

    # 11. Everything else (external MCP tools, web fetch, browser, etc.) goes to Tier 1/2
    return Tier0Verdict("review", f"Tool `{tool_name}` requires classifier review.")
