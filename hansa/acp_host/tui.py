"""TUI-first terminal interface for Hansa's Antigravity ACP Coordinator.

Primary UX: Rich Textual terminal TUI (`HansaCoordinatorApp`) with:
- Live top status bar (desk name, model, thought_level, context %, hansa serve summary,
  active helpers, auto-approval mode and counters).
- Streaming conversation & tool call log with badged `[hansa]` untrusted inbox posts and
  `[helper:scout|reviewer|operator]` activity.
- Passive notices for denials, retry challenges, Tier-0-only fallback and lockdown.
- Slash commands: `/approval`, `/approval dismiss <id|last>`, `/approve <id>`, `/autoreview`, `/compact`, `/clear`, `/resume [last|id]`, `/handoff [last|id]`, `/model <m>`,
  `/effort <low|medium|high|xhigh>`, `/status`, `/cancel`, `/login`, `/reconnect`, `/quit`.
- `/login` signs the coordinator's agy in on this terminal (pi-tui and the plain CLI hand it the terminal), then
  `/reconnect` runs on its own; `/reconnect` alone reloads the coordinator, classifier and helper `agy acp` processes
  after a login done elsewhere, without restarting the host.

Fallback UX: Zero-dependency plain ANSI asyncio CLI (`run_plain_cli`) if `textual` is not
installed or `--plain` is requested.
"""
from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
import os
import re
import shlex
import signal
import sys
import threading
import time
import unicodedata
from collections import deque
from pathlib import Path
from typing import Any, Callable

from .. import plugin
from ..auto_approve.challenges import escape_hidden_chars, find_challenge, principal_args_view
from ..auto_approve.evidence import REDACT_MAX_DEPTH, redact_secrets_text
from ..desk import Desk, read_json
from . import pi_tui_available, textual_available
from .runtime import (AntigravityCoordinatorHost, capture_clipboard_image_async, check_start_hooks,
                      checked_coordinator_policy)

KEEPALIVE_ARGUMENT_HINT = "[on|off|status|30m|1h|2h|now]"


# Terminal escape sequences, removed whole (as pi-tui's cleanHostText does): CSI (ESC [ or its 8-bit form), the string
# commands OSC, DCS, SOS, PM and APC up to their terminator (BEL or ST), and every other ESC sequence. An unterminated
# string command loses only its introducer; the controls left are removed one by one.
_TERMINAL_ESCAPE_SEQUENCE_RE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|(?:\x1b[\]PX^_]|[\x90\x98\x9d\x9e\x9f])[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"
    r"|\x1b[ -/]*[0-~]"
)
# a subdivision flag (black flag, tag letters, cancel tag): its tag characters are format characters, kept here
_SUBDIVISION_FLAG_RE = re.compile("(\U0001F3F4[\U000E0030-\U000E0039\U000E0061-\U000E007A]{1,7}\U000E007F)")
# what a terminal would not draw as text: controls, format characters (text-direction marks, embeddings, overrides and
# isolates; zero-width spaces; the byte-order mark ...), lone surrogates, line and paragraph separators
_TERMINAL_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


def _drop_hidden_chars(text: str) -> str:
    return "".join(ch for ch in text
                    if ch in "\n\t\u200d" or unicodedata.category(ch) not in _TERMINAL_HIDDEN_CATEGORIES)


def clean_terminal_text(text: Any) -> str:
    """Text from the host or the agent (inbox posts, worker reports, notices, tool titles, the coordinator's own
    words) as plain text for the terminal: escape sequences and the characters a terminal would not draw as text
    removed, line endings made newlines. Kept: newline and tab, U+200D (the joiner inside emoji sequences) and
    subdivision flags. Nothing it holds can move the cursor, clear or restyle the screen, write the clipboard or
    reverse how a line reads. The approval confirmation shows such characters as visible escapes already
    (approval_detail_text), so cleaning leaves it as it is."""
    s = "" if text is None else str(text)
    if s.isprintable():
        return s
    s = _TERMINAL_ESCAPE_SEQUENCE_RE.sub("", s.replace("\r\n", "\n").replace("\r", "\n"))
    parts = _SUBDIVISION_FLAG_RE.split(s)  # the flags at the odd indices
    return "".join(part if i % 2 else _drop_hidden_chars(part) for i, part in enumerate(parts))


def _active_challenges(host: Any) -> list[Any]:
    aa = getattr(host, "auto_approve", None)
    return list(aa.challenges.list_challenges()) if aa else []


# The note line saying some arguments were nested too deep to show. pi-tui's approve confirmation refuses its grant
# key while the text carries it (main.mjs looks for this same prefix at the start of a line).
NESTING_NOTE = "  note: nesting cut:"


def approval_detail_text(ch: Any) -> str:
    """One challenge as the Principal reads it before a grant; `/approval <id>` and the pi-tui approve picker show this
    same text. Every argument, one per line, uncut (principal_args_view: known keys replaced). Control and
    text-direction characters appear as visible \\uXXXX escapes, in every field. The tool name and cwd are JSON
    strings, and a backslash in the other header fields is doubled, so a literal backslash-u there never reads like
    one of those escapes. A note line says each other way the text differs from what is granted: values replaced (and
    how many characters they hid), JSON text shown re-serialised, nesting cut."""
    escaped = 0

    def field(value: Any, *, as_json: bool = False, prose: bool = False) -> str:
        nonlocal escaped
        raw = str(value if value is not None else "")
        if as_json:
            raw = json.dumps(raw, ensure_ascii=False)
        else:
            if prose:
                raw = re.sub(r"[\t\n\r\v\f]+", " ", raw)  # the reviewer's reason reads as one line of prose
            raw = raw.replace("\\", "\\\\")
        text, n = escape_hidden_chars(raw)
        escaped += n
        return text

    args, report, n_args = principal_args_view(ch.args)
    escaped += n_args
    lines = [
        f"[approval] {field(ch.tool_call_id)} · {field(ch.role)} · {field(ch.risk)} · "
        f"{field(ch.tool_name, as_json=True)}",
        f"  cwd: {field(ch.cwd, as_json=True)}",
        f"  why: {field(redact_secrets_text(str(ch.reason or '')), prose=True)}",
        f"  args ({len(args)}):" if args else "  args: none",
        *(f"    {name}: {value}" for name, value in args),
    ]
    if report.replaced:
        lines.append(f"  note: {report.replaced} value(s) in the arguments are replaced by a placeholder "
                     f"(secret-named keys and secret-looking text), hiding {report.hidden_chars} character(s).")
    if report.reserialised:
        lines.append(f"  note: {report.reserialised} argument value(s) written as JSON text are shown "
                     "re-serialised, not as written.")
    if report.nesting_cut:
        lines.append(f"{NESTING_NOTE} {report.nesting_cut} value(s) nested deeper than {REDACT_MAX_DEPTH} levels "
                     "are not shown.")
    if escaped:
        lines.append(f"  note: {escaped} control or text-direction character(s) are shown as \\uXXXX escapes.")
    return "\n".join(lines)


def approval_detail(host: Any, identifier: str) -> str | None:
    """approval_detail_text of the active challenge find_challenge names (its challenge ID first, then a tool call
    ID); None when there is none."""
    ch = find_challenge(_active_challenges(host), identifier)
    return None if ch is None else approval_detail_text(ch)


class ShownChallenges:
    """The approval challenges this screen has announced, oldest first. `/approve last` and `/approval dismiss last`
    name the newest of them, resolved when the line is read (resolve()), so a challenge that arrives while the
    command waits behind others is never the one it approves."""

    def __init__(self, limit: int = 64) -> None:
        self._shown: deque[str] = deque(maxlen=limit)

    def note(self, ev: dict[str, Any]) -> None:
        # only the challenge's own ID: a tool call ID can come back after /clear, so an announcement without one
        # is not kept (and `last` is refused while nothing else was shown)
        ident = ev.get("challenge") if ev.get("type") == "approval_challenge" else None
        if isinstance(ident, str) and ident:
            self._shown.append(ident)

    def resolve(self, line: str) -> tuple[str, str]:
        """(line, "") with a `last` argument replaced by the newest announced challenge's ID (any other line as
        given), or ("", refusal) when the line names `last` and this screen has announced no challenge."""
        parts = line.strip().split(None, 1)
        cmd = parts[0].lower() if parts else ""
        if cmd not in ("/approve", "/approval") or len(parts) < 2:
            return line, ""
        sub = parts[1].split(None, 1)
        dismiss = sub[0].lower() == "dismiss"
        target = (sub[1].strip() if len(sub) > 1 else "") if dismiss else parts[1].strip()
        if target.lower() != "last" or not (dismiss or cmd == "/approve"):
            return line, ""
        if not self._shown:
            label, done = ("approval", "dismissed") if dismiss else ("approve", "approved")
            return "", f"[{label}] No approval challenge has been shown here; nothing {done}. Use {cmd} {'dismiss ' if dismiss else ''}<id>."
        return f"{cmd} {'dismiss ' if dismiss else ''}{self._shown[-1]}", ""


def _format_status_line(desk: Desk, snap: dict[str, Any]) -> str:
    used = int(snap.get("context_used") or 0)
    size = max(1, int(snap.get("context_size") or 1_048_576))
    pct = (used / size) * 100.0
    aa = snap.get("auto_approve") or {}
    allow_n = int(aa.get("tier0_allow", 0)) + int(aa.get("tier1_cache_hit", 0)) + int(aa.get("tier2_allow", 0))
    deny_n = sum(int(aa.get(key, 0)) for key in ("tier0_deny", "tier2_deny", "fallback_denials", "lockdown_denials"))
    ch_n = len(snap.get("challenges") or [])
    helpers = snap.get("active_helpers") or []
    h_str = f" | helpers:{len(helpers)}" if helpers else ""
    serve_summary = read_json(desk.root / plugin.SUMMARY, {})
    serve_tag = ""
    counts_tag = ""
    if isinstance(serve_summary, dict) and serve_summary:
        desk_label = serve_summary.get("desk") or desk.root.name
        serve_tag = f" | {desk_label}"
        c_parts: list[str] = []
        for key, lbl in (("running", "run"), ("review", "rev"), ("releases", "rel"), ("asks", "ask")):
            val = serve_summary.get(key)
            if isinstance(val, int) and val > 0:
                c_parts.append(f"{lbl}:{val}")
        at_ts = serve_summary.get("at")
        if isinstance(at_ts, (int, float)) and time.time() - at_ts > 120:
            c_parts.append("serve:stale")
        if c_parts:
            counts_tag = " | " + " ".join(c_parts)
    else:
        serve_tag = f" | {desk.root.name}"
    ctx_limits = snap.get("context_limits") or {}
    raw_warn = ctx_limits.get("warn_tokens")
    warn_tok = int(raw_warn) if raw_warn is not None else 340_000
    ctx_flag = " [HIGH CTX]" if (warn_tok > 0 and used >= warn_tok) else ""
    stall = snap.get("stall") or {}
    stall_flag = (
        f" | [STALL {int(float(stall.get('elapsed_sec') or 0))}s]"
        if stall.get("stalled")
        else ""
    )
    return (
        f"hansa-acp{serve_tag}{counts_tag} | {snap.get('model') or '?'} ({snap.get('thought_level') or 'default'}) "
        f"| ctx {used:,}/{size:,} ({pct:.1f}%){ctx_flag} "
        f"| auto {aa.get('mode', '…')} A:{allow_n} D:{deny_n} ch:{ch_n}{h_str}{stall_flag}"
    )


def _approval_notice(ev: dict[str, Any]) -> str:
    event_type = ev.get("type")
    if event_type == "auto_approve_decision" and ev.get("decision") == "deny":
        reason = " ".join(ev["reason"].split())
        if len(reason) > 180:
            reason = reason[:177].rstrip() + "…"
        return f"[auto-review denied] {ev.get('tool_name') or 'tool'} ({ev['role']}) — {reason} See /approval."
    if event_type == "approval_challenge":
        return (f"[approval challenge] {ev['tool_name']} ({ev['risk']}) · ID {ev['tool_call_id']}. "
                f"Inspect with /approval {ev['tool_call_id']} or grant one retry with /approve {ev['tool_call_id']}.")
    if event_type == "approval_alert" and ev.get("kind") == "spend_not_saved":  # review goes on: not a fallback
        return f"[auto-review] {ev['message']} See /autoreview."
    if event_type == "approval_alert":
        return f"[auto-review Tier-0 only] {ev['message']} See /autoreview or record what is needed with hansa ask."
    if event_type == "approval_lockdown":
        ids = ev.get("challenge_ids") or []
        challenges = f" Challenge IDs: {', '.join(ids)}." if ids else ""
        reason = str(ev["reason"]).rstrip().rstrip(".")
        return (f"[auto-review LOCKDOWN] coordinator and all helpers, tripped by {ev['role']} ({ev['session_id']}) "
                f"— {reason}.{challenges} Tier 0 remains active. See /approval, /autoreview or hansa ask.")
    return ""


def _lockdown_lines(aa: dict[str, Any]) -> list[str]:
    """The one lockdown (coordinator and all helpers) with its time, the role that tripped it and its reason."""
    lock = aa.get("lockdown") or {}
    if not lock.get("active"):
        return ["Lockdown: inactive"]
    try:
        since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(lock.get("at") or 0)))
    except (TypeError, ValueError, OverflowError, OSError):
        since = "unknown time"
    by = f", tripped by {lock['role']}" if lock.get("role") else ""
    return [f"Lockdown: active for the coordinator and all helpers since {since}{by}",
            f"  Cause: {lock.get('reason') or 'unknown'}"]


def _approval_tier_counts(aa: dict[str, Any]) -> str:
    return (
        f"Tier 0: {aa.get('tier0_allow', 0)} allow, {aa.get('tier0_deny', 0)} deny"
        f" · Tier 1: {aa.get('tier1_cache_hit', 0)} cache hits"
        f" · Tier 2: {aa.get('tier2_allow', 0)} allow, {aa.get('tier2_deny', 0)} deny"
    )


def _show_status(host: AntigravityCoordinatorHost, emit_fn: Callable[[str], None]) -> None:
    snap = host.status_snapshot()
    emit_fn("[status] " + _format_status_line(host.desk, snap))
    aa = snap.get("auto_approve") or {}
    emit_fn(f"  Auto-approval mode: {aa.get('mode') or 'unavailable'}")
    if aa:
        emit_fn(f"  {_approval_tier_counts(aa)}")
        emit_fn(f"  Fallback denials: {aa.get('fallback_denials', 0)} · Lockdown denials: {aa.get('lockdown_denials', 0)}")
    for line in _lockdown_lines(aa):
        emit_fn(f"  {line}")
    emit_fn(f"  Active challenges: {len(snap.get('challenges') or [])} · /approval")
    ka = snap.get("keepalive") or {}
    keepalive = ka.get("state") or "unavailable"
    if ka.get("paused_reason"):
        keepalive += f" ({ka['paused_reason']})"
    emit_fn(f"  Keepalive: {keepalive}")
    helpers = [f"{helper['role']}{' (background)' if helper.get('background') else ''}"
               for helper in snap.get("active_helpers") or []]
    emit_fn(f"  Active helpers ({len(helpers)}): {', '.join(helpers) or 'none'}")


def _review_failures_line(aa: dict[str, Any]) -> str:
    """Failed reviews by kind and the latest one's kind, stage and model (kinds and names only, never commands)."""
    counts = aa.get("review_failures") or {}
    text = ", ".join(f"{kind} {n}" for kind, n in sorted(counts.items())) or "none"
    last = aa.get("last_review_failure") or {}
    if last.get("kind"):
        text += f" · last: {last['kind']} at {last.get('stage') or 'unknown stage'}"
        if last.get("model"):
            text += f" ({last['model']})"
    return f"Review failures: {text}"


def _show_autoreview(host: AntigravityCoordinatorHost, emit_fn: Any) -> None:
    snap = host.status_snapshot()
    aa = snap["auto_approve"]
    emit_fn(f"[autoreview] {aa['mode']} · {aa['circuit_breaker_trips']} trips")
    for line in _lockdown_lines(aa):
        emit_fn(f"  {line}")
    if aa["fallback_reason"]:
        emit_fn(f"  {aa['fallback_reason']}")
    emit_fn(f"  {_approval_tier_counts(aa)}")
    emit_fn(f"  Fallback denials: {aa['fallback_denials']} · Lockdown denials: {aa['lockdown_denials']}")
    emit_fn(f"  Timeouts: {aa['deadline_timeouts']} · Internal errors: {aa['internal_errors']} · Budget: {aa['timeout_ms']} ms")
    emit_fn(f"  Last timeout stage: {aa['last_timeout_stage'] or 'none'}")
    emit_fn(f"  {_review_failures_line(aa)}")
    if aa["cooldown_remaining_sec"]:
        emit_fn(f"  Cooldown: {aa['cooldown_remaining_sec']}s remaining")
    warm = ", ".join(f"{stage} {state}" for stage, state in aa["classifier_warm"].items())
    emit_fn(f"  Warm: {warm or 'n/a'}")
    budget = aa["http_budget"]
    limit = budget["limit_usd"]
    limit_text = f"${limit:.6f} limit" if limit is not None and limit > 0 else "no cap" if budget["active"] else "inactive"
    emit_fn(f"  Daily HTTP budget: ${budget['spent_usd']:.6f} spent / {limit_text}")
    ids = [c["tool_call_id"] for c in snap["challenges"]]
    emit_fn(f"  Active passive challenges ({len(ids)}): {', '.join(ids) or 'none'} · /approval")


def _recap_lines(messages: list[dict[str, Any]], *, limit: int = 6, width: int = 200) -> list[str]:
    """A brief recap of a resumed session's last messages, one line each."""
    out: list[str] = []
    for msg in (messages or [])[-limit:]:
        who = "you" if msg.get("role") == "user" else "coordinator"
        text = " ".join(str(msg.get("text") or "").split())
        if len(text) > width:
            text = text[: width - 1].rstrip() + "…"
        out.append(f"  {who}> {text}")
    return out


def _session_line(s: dict[str, Any]) -> str:
    when = s.get("updated_at") or (
        time.strftime("%Y-%m-%d %H:%M", time.localtime(s["at"])) if isinstance(s.get("at"), (int, float)) and s["at"] else "?"
    )
    title = f" — {s['title']}" if s.get("title") else ""
    tags = " [current]" if s.get("current") else ""
    if s.get("exists_on_agent") is False:
        tags += " [not listed by agy]"
    model = f" · {s['model']}" if s.get("model") else ""
    return f"  {s['session_id']} · {when}{model}{title}{tags}"


def _startup_recap_header(host: AntigravityCoordinatorHost, sid: str) -> str:
    if getattr(host, "startup_handoff", False):
        return f"[handoff] Local context handed off to session {sid} — recent messages:"
    return f"[resume] Resumed session {sid} — recent messages:"


async def _handle_resume_command(host: AntigravityCoordinatorHost, arg: str, emit_fn: Any, *, resume_recap: bool) -> None:
    if not arg:
        sessions = await host.list_resumable_sessions()
        if not sessions:
            emit_fn("[resume] This desk has no earlier coordinator sessions.")
            return
        emit_fn(f"[resume] Coordinator sessions of this desk ({len(sessions)}, newest first) · /resume last · /resume <id-or-prefix>")
        for s in sessions:
            emit_fn(_session_line(s))
        return
    if resume_recap:
        emit_fn(f"[resume] Switching to {arg} …")
    res = await host.switch_session(arg)
    if not res.get("ok"):
        emit_fn(f"[resume] Not switched: {res.get('error')}")
        for sid in res.get("candidates") or []:
            emit_fn(f"  {sid}")
        return
    if resume_recap:
        title = f" — {res['title']}" if res.get("title") else ""
        emit_fn(f"[resume] Resumed session {res['session_id']}{title} ({res.get('replayed_count', 0)} recent messages).")
        for line in _recap_lines(res.get("replayed_messages") or []):
            emit_fn(line)


# turn_end error kinds that switching accounts (/login, /reconnect) can fix
AUTH_ERROR_KINDS = ("rate_limit", "authentication_failed", "billing_error")
_AUTH_ERROR_WHAT = {"rate_limit": "额度或速率已用尽", "authentication_failed": "登录已失效", "billing_error": "计费出现问题"}
_PROCESS_GROUPS = ("coordinator", "classifier", "helpers")
_GROUP_NOT_NEEDED = ("not used", "no agy process")  # a group this host does not run as an agy acp process


def auth_error_notice(kind: str) -> str:
    """The actionable notice for a turn that failed on the account (quota, sign-in, billing); '' for other kinds."""
    if kind not in AUTH_ERROR_KINDS:
        return ""
    return (f"[账号] 当前 Antigravity 账号{_AUTH_ERROR_WHAT[kind]}（{kind}）。请直接在本终端输入 /login 切换账号"
            "（登录成功后自动重连）；若已在其他终端完成 agy 登录，输入 /reconnect。"
            "待投递的收件箱通知均已保留，重连后会自动投递。")


def login_command_text(host: Any) -> str:
    """The exact shell command that signs the coordinator's agy in, with HOME= when it is not this shell's HOME."""
    cmd = shlex.join(str(part) for part in host.login_command())
    home = str((getattr(host, "env", None) or {}).get("HOME") or "")
    if home and home != os.environ.get("HOME"):
        return f"HOME={shlex.quote(home)} {cmd}"
    return cmd


def login_hint_lines(host: Any) -> list[str]:
    return [f"[login] Sign in from a terminal: {login_command_text(host)}",
            "[login] Then type /reconnect to reload the coordinator, classifier and helpers on the new account "
            "(pending inbox notifications are kept)."]


def reconnect_report_lines(res: dict[str, Any]) -> list[str]:
    """What /reconnect did: the three agy acp process groups, the session, and the inbox."""
    groups = res.get("process_groups") or {}
    detail = " · ".join(f"{g} {groups.get(g, 'unknown')}" for g in _PROCESS_GROUPS)
    if not res.get("ok"):
        out = [f"[reconnect] Failed: {res.get('error') or 'unknown error'}"]
        if groups:
            out.append(f"[reconnect] agy acp process groups: {detail}")
        return out
    reloaded = [g for g in _PROCESS_GROUPS if groups.get(g) == "reloaded"]
    problems = [g for g in _PROCESS_GROUPS if g not in reloaded and groups.get(g) not in _GROUP_NOT_NEEDED]
    if len(reloaded) == len(_PROCESS_GROUPS):
        head = "All 3 agy acp process groups reloaded"
    elif problems:
        head = f"NOT all agy acp process groups reloaded ({', '.join(problems)} did not)"
    else:
        head = f"{len(reloaded)} agy acp process group(s) reloaded; the others are not used by this coordinator"
    out = [f"[reconnect] {head}: {detail}."]
    sid, prev = res.get("session_id") or "", res.get("previous_session_id") or ""
    if res.get("resumed"):
        out.append(f"[reconnect] Reattached the previous session {sid}.")
    elif prev:
        why = res.get("resume_error") or "not resumable on this account"
        out.append(f"[reconnect] Could not reattach the previous session {prev} ({why}); opened a fresh session {sid}.")
    else:
        out.append(f"[reconnect] Opened a fresh session {sid}.")
    pending = int(res.get("inbox_pending") or 0)
    out.append(f"[reconnect] Pending inbox notifications: {pending}" + (" (delivery resumes now)." if pending else "."))
    return out


async def run_login_process(cmd: list[str], *, env: dict[str, str], cwd: str) -> int:
    """Run the interactive login on the inherited terminal (stdin, stdout, stderr) and return its exit code.
    Cancelled, it ends the login process before it re-raises."""
    proc = await asyncio.create_subprocess_exec(*cmd, env=env, cwd=cwd)
    try:
        return int(await proc.wait())
    except BaseException:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except BaseException:  # noqa: BLE001
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
        raise


def _ignore_sigint(_signum: int, _frame: Any) -> None:
    return None


@contextlib.contextmanager
def sigint_to_login_only() -> Any:
    """While an interactive login runs in the foreground, Ctrl+C ends the login (a non-zero exit) and never the
    coordinator. A no-op Python handler, not SIG_IGN, which the login process would inherit."""
    try:
        prev = signal.signal(signal.SIGINT, _ignore_sigint)
    except (ValueError, OSError, TypeError):  # not the main thread: nothing to change
        prev = None
    try:
        yield
    finally:
        if prev is not None:
            try:
                signal.signal(signal.SIGINT, prev)
            except (ValueError, OSError, TypeError):
                pass


def _turns_held(host: Any) -> Any:
    """host.hold_turns() (turns held, a TurnHold yielded); a host without it holds nothing and yields None."""
    hold = getattr(host, "hold_turns", None)
    return hold() if callable(hold) else contextlib.nullcontext()


async def reconnect_while_held(host: Any, held: Any, *, try_resume: bool = True) -> dict[str, Any]:
    """Reconnect without releasing the turns held by _turns_held(host) (held: what it yielded), so a queued prompt
    or inbox turn never runs on the old account between a login and the reload. A host without a TurnHold (a
    stand-in) reconnects through its own unlocked or plain reconnect_auth."""
    for target, name in ((held, "reconnect_auth"), (host, "_reconnect_auth_unlocked"), (host, "reconnect_auth")):
        fn = getattr(target, name, None) if target is not None else None
        if callable(fn):
            return await fn(try_resume=try_resume)
    return {"ok": False, "error": "this coordinator cannot reconnect"}


def after_turns_released(host: Any, *, wake_inbox: bool = False) -> None:
    """Once a /login's hold on turns is released: record the coordinator as no longer busy and, only when wake_inbox
    (the login and its reconnect succeeded), wake inbox delivery so a notification waiting behind the login goes
    out on the new account. A failed login leaves a quota/auth/billing pause on the old account as it is."""
    for name in ("_write_status_file", *(("trigger_inbox_retry",) if wake_inbox else ())):
        fn = getattr(host, name, None)
        if callable(fn):
            try:
                fn()
            except Exception:  # noqa: BLE001 - best effort; the next heartbeat or poll catches up
                pass


async def _handle_slash_command(
    host: AntigravityCoordinatorHost, line: str, emit_fn: Any, *, resume_recap: bool = True
) -> bool:
    """Handle TUI/CLI slash commands. Returns True if caller should exit."""
    parts = line.strip().split(None, 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/quit", "/exit"):
        return True
    if cmd == "/paste-image":
        path, reason = await capture_clipboard_image_async(host.desk)
        emit_fn(f"[paste-image] {path or reason}")
        return False
    if cmd == "/reconnect":
        res = await host.reconnect_auth(try_resume=True)
        for out_line in reconnect_report_lines(res):
            emit_fn(out_line)
        return False
    if cmd == "/login":
        # frontends that own the terminal (pi-tui, the plain CLI) run the login themselves; here only the command
        for out_line in login_hint_lines(host):
            emit_fn(out_line)
        return False
    if cmd == "/cancel":
        await host.cancel_turn()
        emit_fn("[system] Cancelled active turn.")
        return False
    if cmd == "/compact":
        await host.compact_with_memory_flush()
        return False
    if cmd == "/clear":
        await host.clear_session_with_memory_flush()
        return False
    if cmd == "/resume":
        await _handle_resume_command(host, arg, emit_fn, resume_recap=resume_recap)
        return False
    if cmd == "/handoff":
        res = await host.handoff_from_session(arg or "last")
        if not res["ok"]:
            emit_fn(f"[handoff] {res['error']}")
            for sid in res.get("candidates", []):
                emit_fn(f"  {sid}")
        elif resume_recap:
            emit_fn(f"[handoff] Local context from {res['from_session_id'][:8]} handed off to "
                    f"new session {res['session_id']} ({res['message_count']} recent messages).")
            for line in _recap_lines(res["replayed_messages"]):
                emit_fn(line)
        return False
    if cmd == "/model":
        if not arg:
            avail = host.available_models()
            avail_str = f" | available: {', '.join(m['value'] for m in avail)}" if avail else ""
            emit_fn(f"[system] Current model: {host.model}{avail_str} (usage: /model <model-id>)")
        else:
            ok = await host.switch_model(arg)
            emit_fn(f"[system] Model -> {host.model}" if ok else f"[system] Model {arg!r} not advertised by agy acp.")
        return False
    if cmd == "/effort":
        if not arg:
            emit_fn(f"[system] Current thought_level: {host.thought_level or 'default'} (low|medium|high|xhigh)")
        else:
            ok = await host.switch_effort(arg)
            emit_fn(f"[system] Thinking level -> {host.thought_level}" if ok else f"[system] Invalid effort {arg!r}.")
        return False
    if cmd == "/status":
        _show_status(host, emit_fn)
        return False
    if cmd == "/autoreview":
        sub = arg.split(None, 1)
        if host.auto_approve is None:
            emit_fn("[autoreview] Auto-approval service unavailable.")
        elif not sub or arg.lower() == "status":
            _show_autoreview(host, emit_fn)
        elif sub[0].lower() == "unlock":
            # one lockdown for the coordinator and all helpers: a session id after `unlock` is not needed
            if host.unlock_auto_review():
                emit_fn("[autoreview] Cleared the lockdown for the coordinator and all helpers.")
            elif host.auto_approve.is_locked_down():
                emit_fn(f"[autoreview] The lockdown stays: {host.auto_approve.lockdown_path} could not be removed.")
            else:
                emit_fn("[autoreview] No active lockdown.")
            _show_autoreview(host, emit_fn)
        else:
            emit_fn("[autoreview] Usage: /autoreview [status|unlock]")
        return False
    if cmd in ("/approval", "/approve"):
        aa = host.auto_approve
        challenges = aa.challenges.list_challenges() if aa else []
        sub = arg.split(None, 1)
        dismiss = bool(sub and sub[0].lower() == "dismiss")
        if dismiss:
            if len(sub) < 2:
                emit_fn("[approval] Usage: /approval dismiss <id|last>")
                return False
            arg = sub[1].strip()
        if (dismiss or cmd == "/approve") and arg.lower() == "last":
            # `last` is the newest challenge the principal's screen showed when the line was read: each frontend
            # turns it into that challenge's ID before the command waits behind others (ShownChallenges, pi-tui).
            # Resolved here, when the command runs, it could name a challenge that arrived in between.
            label, done = ("approval", "dismissed") if dismiss else ("approve", "approved")
            emit_fn(f"[{label}] No approval challenge was shown for `last` to name; nothing {done}. "
                    f"Use {cmd} {'dismiss ' if dismiss else ''}<id>.")
            return False
        if dismiss:
            dismissed = aa.challenges.dismiss(arg) if aa else None
            if dismissed is None:
                emit_fn(f"[approval] No active challenge found for {arg!r}.")
            else:
                host._write_status_file()
                emit_fn(f"[approval] Dismissed challenge {dismissed.tool_call_id}.")
            return False
        if arg:
            ch = find_challenge(challenges, arg)
            if ch is None:
                emit_fn(f"[approval] No active challenge found for {arg!r}.")
            elif cmd == "/approval":
                emit_fn(approval_detail_text(ch))
            elif host.approve_challenge_once(ch.challenge):  # the record shown and checked here, by its own ID
                emit_fn(f"[approval] Granted one exact-fingerprint retry for {ch.tool_call_id}. "
                        "That identical retry is allowed once without another auto-review; "
                        "the hard safety floor still applies.")
                if aa.is_locked_down():
                    emit_fn("[approval] Auto-review is in lockdown: run /autoreview unlock before retrying.")
                else:
                    emit_fn("[approval] Ask the coordinator to retry.")
            return False
        emit_fn(f"[approval] Active passive challenges ({len(challenges)}) · /approval <id> · /approve <id>"
                " · /approval dismiss <id|last>")
        for ch in challenges:
            emit_fn(f"  {ch.tool_call_id} · {ch.role} · {ch.risk} · {ch.tool_name} — {ch.reason}")
        if host.recent_approval_denials:
            emit_fn("[approval] Recent automatic denials (newest first)")
            for ev in reversed(host.recent_approval_denials):
                emit_fn(f"  {ev['tool_call_id'] or '—'} · {ev['role']} · {ev['tool_name'] or 'tool'} — {ev['reason']}")
        return False
    if cmd == "/keepalive":
        from .keepalive import parse_duration_minutes

        ka = host.keepalive
        if ka is None:
            emit_fn("[keepalive] Prompt-cache keepalive is disabled for this session.")
            return False
        sub = arg.strip().lower()
        if not sub or sub == "status":
            emit_fn(f"[keepalive] {ka.summary_text()}")
            return False
        if sub == "on":
            ka.set_enabled(True)
            emit_fn(f"[keepalive] Enabled ({ka.summary_text()})")
            return False
        if sub == "off":
            ka.set_enabled(False)
            emit_fn("[keepalive] Disabled for this session.")
            return False
        if sub == "now":
            res = await ka.ping_now(force=True)
            if res.get("ok"):
                emit_fn(
                    f"[keepalive] Ping OK — cached_read={int(res.get('cached_read_tokens') or 0):,}, "
                    f"in={int(res.get('input_tokens') or 0):,}, out={int(res.get('output_tokens') or 0):,} "
                    f"({ka.summary_text()})"
                )
            else:
                emit_fn(f"[keepalive] Ping failed/skipped: {res.get('error') or 'unknown'}")
            return False
        mins = parse_duration_minutes(sub)
        if mins is not None:
            ka.set_enabled(True, max_idle_minutes=mins)
            emit_fn(f"[keepalive] Enabled for up to {int(mins)}m idle ({ka.summary_text()})")
            return False
        emit_fn(f"[keepalive] Usage: /keepalive {KEEPALIVE_ARGUMENT_HINT}")
        return False
    emit_fn(
        "[help] Commands: /approval [id], /approval dismiss <id|last>, /approve <id|last>, "
        "/approve dismiss <id|last>, /autoreview [status|unlock], "
        f"/keepalive {KEEPALIVE_ARGUMENT_HINT}, /compact, /clear, /resume [id|last], "
        "/handoff [last|<id>] (carry local context into a fresh session), "
        "/model [model-id], /effort [low|medium|high|xhigh], /paste-image, /status, /cancel, "
        "/login (switch the Antigravity account), /reconnect (reload agy after a login elsewhere), /help, /quit"
    )
    return False


# slash commands the plain CLI runs at once, even during a turn or ahead of queued input
# /reconnect too: it ends a running (possibly hung) turn itself instead of waiting behind it
IMMEDIATE_COMMANDS = ("/cancel", "/quit", "/exit", "/status", "/approval", "/approve", "/autoreview", "/reconnect")


def start_stdin_reader(loop: asyncio.AbstractEventLoop, put: Callable[[str | None], None],
                       stream: Any = None) -> Callable[[], None]:
    """A03: feed stream's lines to put() (None once at EOF) without a blocking executor thread, so the plain CLI
    can end (/quit) while stdin stays open. Returns a function that stops reading.

    Prefers the event loop's own reader on the selectable file descriptor (os.read only when it is readable);
    where that is not possible, a daemon thread, which never holds up the interpreter's or asyncio.run's exit."""
    stream = sys.stdin if stream is None else stream
    stopped = False

    def deliver(item: str | None) -> None:
        if not stopped:
            put(item)

    try:
        fd = stream.fileno()
        # the stream's own text encoding and error handling (a Latin-1 terminal stays Latin-1), else UTF-8
        encoding = getattr(stream, "encoding", None) or "utf-8"
        errors = getattr(stream, "errors", None) or "replace"
        if errors == "strict":
            errors = "replace"  # one undecodable byte never stops the reader
        try:
            codecs.lookup(encoding)
            codecs.lookup_error(errors)
        except LookupError:
            encoding, errors = "utf-8", "replace"

        # one persistent incremental decoder: bytes are decoded first (a character split across reads, or a
        # multi-byte encoding such as UTF-16 whose newline is not a lone 0x0A byte, is never mangled) and lines
        # are split in the decoded text
        decoder = codecs.getincrementaldecoder(encoding)(errors)
        pending: list[str] = [""]

        def flush_lines() -> None:
            buf = pending[0]
            while True:
                nl = buf.find("\n")
                if nl < 0:
                    break
                line, buf = buf[: nl + 1], buf[nl + 1:]
                pending[0] = buf
                deliver(line)
            pending[0] = buf

        def on_readable() -> None:
            try:
                chunk = os.read(fd, 65536)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                chunk = b""
            if not chunk:
                try:
                    loop.remove_reader(fd)
                except Exception:  # noqa: BLE001
                    pass
                pending[0] += decoder.decode(b"", final=True)
                flush_lines()
                if pending[0]:
                    deliver(pending[0])
                    pending[0] = ""
                deliver(None)
                return
            pending[0] += decoder.decode(chunk)
            flush_lines()

        loop.add_reader(fd, on_readable)

        def stop_selector() -> None:
            nonlocal stopped
            stopped = True
            try:
                loop.remove_reader(fd)
            except Exception:  # noqa: BLE001
                pass

        # stopping it leaves no read pending on stdin, so another program (an interactive /login) can own the
        # terminal meanwhile; the thread reader below cannot promise that (its readline() may still be blocked)
        stop_selector.pausable = True  # type: ignore[attr-defined]
        return stop_selector
    except (AttributeError, OSError, ValueError, NotImplementedError, RuntimeError):
        pass

    def thread_main() -> None:
        while not stopped:
            try:
                raw = stream.readline()
            except (EOFError, OSError, ValueError):
                raw = ""
            item = raw if raw != "" else None
            try:
                loop.call_soon_threadsafe(deliver, item)
            except RuntimeError:  # the loop is closed: the CLI has ended
                return
            if item is None:
                return

    threading.Thread(target=thread_main, name="hansa-plain-cli-stdin", daemon=True).start()

    def stop_thread() -> None:
        nonlocal stopped
        stopped = True

    return stop_thread


async def run_plain_cli(
    desk: Desk,
    *,
    provider_name: str = "",
    model: str = "",
    effort: str = "",
    clear_daily: str = "",
    resume_session_id: str = "",
    continue_last: bool = False,
    is_tty: Callable[[], bool] | None = None,
    login_runner: Callable[..., Any] | None = None,
) -> int:
    """Zero-dependency plain ANSI asyncio CLI fallback for SSH or headless terminals.

    is_tty and login_runner stand in for the terminal check and the interactive login process (tests)."""
    loop = asyncio.get_running_loop()
    tty_check = is_tty or (lambda: sys.stdin.isatty() and sys.stdout.isatty())
    run_login = login_runner or run_login_process

    # everything from the host or the agent reaches the terminal through these two, cleaned (clean_terminal_text)
    def write_line(msg: str) -> None:
        sys.stdout.write(clean_terminal_text(msg) + "\n")
        sys.stdout.flush()

    shown = ShownChallenges()

    async def on_event(ev: dict[str, Any]) -> None:
        etype = ev.get("type")
        if notice := _approval_notice(ev):
            write_line(notice)
            shown.note(ev)
        elif etype == "text_chunk":
            if ev.get("role") == "coordinator":
                sys.stdout.write(clean_terminal_text(ev.get("text") or ""))
                sys.stdout.flush()
        elif etype in ("turn_end", "session_handoff"):
            write_line("")
            if hint := auth_error_notice(str(ev.get("error_kind") or "")):
                write_line(hint)
        elif etype == "tool_call":
            write_line(f"\n[{ev.get('role')}] tool: {ev.get('name')} ({ev.get('title')})")
        elif etype == "inbox_received":
            write_line(f"\n[inbox:untrusted]\n{ev.get('text')}\n")
        elif etype == "system_log":
            write_line(f"[hansa] {ev.get('text')}")
        elif etype == "stall_warning":
            extra = f" | upstream: {ev.get('last_upstream_error')}" if ev.get("last_upstream_error") else ""
            write_line(
                f"\n[stall] {ev.get('role')} silent waiting for model for {ev.get('elapsed_sec')}s "
                f"(ctx {int(ev.get('context_used') or 0):,}; consider /compact or /cancel){extra}"
            )
        elif etype == "stall_timeout":
            write_line(
                f"\n[stall:abort] {ev.get('role')} exceeded silence limit ({ev.get('elapsed_sec')}s); cancelling turn..."
            )
        elif etype == "upstream_error":
            write_line(
                f"\n[upstream] agy reported hidden error ({ev.get('role')}, ctx {int(ev.get('context_used') or 0):,}): "
                f"{ev.get('message')}"
            )

    host = AntigravityCoordinatorHost(
        desk,
        provider_name=provider_name,
        model_override=model,
        effort_override=effort,
        clear_daily=clear_daily,
        on_event=on_event,
        resume_session_id=resume_session_id,
        continue_last=continue_last,
    )
    snap = await host.start()
    write_line(_format_status_line(desk, snap))
    if host.replayed_history:
        write_line(_startup_recap_header(host, snap.get("session_id", "")))
        for recap in _recap_lines(host.replayed_history):
            write_line(recap)
    write_line("Type a prompt or /help for commands. Ctrl-D or /quit to exit.")

    line_queue: asyncio.Queue[str | None] = asyncio.Queue()

    def put_line(item: str | None) -> None:
        # `/approve last` names the newest challenge printed by the time the line is read, not one that arrives
        # while it waits behind a running command or turn
        if item is not None:
            item, refusal = shown.resolve(item)
            if refusal:
                write_line(refusal)  # an empty line follows: nothing runs, the prompt is shown again
        line_queue.put_nowait(item)

    # A03: no executor thread blocked in readline(): /quit ends the CLI at once even while stdin stays open
    stop_reading = start_stdin_reader(loop, put_line)
    active_turn: asyncio.Task[None] | None = None
    queued_prompts: list[str] = []
    eof_seen = False

    async def _run_turn(prompt_text: str) -> None:
        try:
            await host.send_prompt(prompt_text, origin="principal")
        except Exception as exc:  # noqa: BLE001
            write_line(f"[error] {exc}")

    def _print_prompt() -> None:
        if active_turn is None and not eof_seen:
            sys.stdout.write("\nyou> ")
            sys.stdout.flush()

    async def _login() -> None:
        """/login: hand the terminal to agy's sign-in (the stdin reader paused, turns held), then reconnect."""
        nonlocal stop_reading
        if not (tty_check() and getattr(stop_reading, "pausable", False)):
            for out_line in login_hint_lines(host):
                write_line(out_line)
            return
        code: int | None = None
        res: dict[str, Any] | None = None
        try:
            async with _turns_held(host) as held:
                stop_reading()  # no competing read: the login alone reads the terminal
                write_line(f"[login] Running {login_command_text(host)} — the coordinator waits; "
                           "Ctrl+C ends only the login.")
                try:
                    with sigint_to_login_only():
                        code = int(await run_login(host.login_command(), env=host.env, cwd=str(desk.root)))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    write_line(f"[login] Could not run the login ({exc}); the current session is unchanged.")
                finally:
                    stop_reading = start_stdin_reader(loop, put_line)
                if code == 0:
                    # still holding turns: nothing queued meanwhile runs on the old account before the reload
                    write_line("[login] Signed in; reloading the agy acp processes …")
                    res = await reconnect_while_held(host, held, try_resume=True)
        finally:
            after_turns_released(host, wake_inbox=bool(res and res.get("ok")))
        if code is None:
            return
        if code != 0:
            write_line(f"[login] The login exited with code {code}; the current session is unchanged. "
                       "Try /login again, or /reconnect after signing in elsewhere.")
            return
        for out_line in reconnect_report_lines(res or {}):
            write_line(out_line)

    async def _dispatch_slash(text: str) -> bool:
        try:
            if text.split(None, 1)[0].lower() == "/login":
                await _login()
                return False
            return bool(await _handle_slash_command(host, text, write_line))
        except Exception as exc:  # noqa: BLE001
            write_line(f"[error] {exc}")
            return False

    try:
        _print_prompt()
        while True:
            # Drain what was queued during a turn: slash commands run as commands (never sent to the model
            # as a prompt); the first plain prompt starts the next turn.
            exit_requested = False
            ran_command = False
            while active_turn is None and queued_prompts:
                next_p = queued_prompts.pop(0)
                if next_p.startswith("/"):
                    ran_command = True
                    if await _dispatch_slash(next_p):
                        exit_requested = True
                        break
                    continue
                active_turn = asyncio.create_task(_run_turn(next_p))
            if exit_requested:
                break
            if ran_command and active_turn is None:
                _print_prompt()
            if active_turn is None and eof_seen:
                break

            get_line_task: asyncio.Task[str | None] | None = (
                None if eof_seen else asyncio.create_task(line_queue.get())
            )
            wait_set: set[asyncio.Task[Any]] = set()
            if get_line_task is not None:
                wait_set.add(get_line_task)
            if active_turn is not None:
                wait_set.add(active_turn)
            if not wait_set:
                break

            done, _ = await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)
            if active_turn is not None and active_turn in done:
                try:
                    active_turn.result()
                except BaseException:
                    pass
                active_turn = None
                if get_line_task is not None and get_line_task not in done:
                    get_line_task.cancel()
                    try:
                        await get_line_task
                    except BaseException:
                        pass
                    if not queued_prompts:
                        _print_prompt()
                    continue

            if get_line_task is not None and get_line_task in done:
                raw_line = get_line_task.result()
                if raw_line is None:
                    eof_seen = True
                    if active_turn is None and not queued_prompts:
                        break
                    continue
                text = raw_line.strip()
                if not text:
                    _print_prompt()
                    continue
                # FIFO: while a turn runs or older input still waits (a turn may have ended in this same
                # wakeup), new input queues behind it; only the immediate commands run at once
                busy = active_turn is not None or bool(queued_prompts)
                if text.startswith("/"):
                    cmd = text.split(None, 1)[0].lower()
                    if busy and cmd not in IMMEDIATE_COMMANDS:
                        queued_prompts.append(text)
                        continue
                    should_exit = await _dispatch_slash(text)
                    if should_exit:
                        break
                    _print_prompt()
                    continue
                if busy:
                    queued_prompts.append(text)
                else:
                    active_turn = asyncio.create_task(_run_turn(text))
    finally:
        stop_reading()
        if active_turn is not None and not active_turn.done():
            active_turn.cancel()
            try:
                await active_turn
            except BaseException:
                pass
        await host.close()
    return 0


def refusal_text(exc: SystemExit) -> str:
    """A refused start's message (a SystemExit's code, as hansa raises it: "hansa: ..." on one or more lines)."""
    code = exc.code
    if isinstance(code, str) and code.strip():
        return code.strip()
    return f"hansa: the Antigravity coordinator did not start (exit status {code})"


def run_textual_tui(
    desk: Desk,
    *,
    provider_name: str = "",
    model: str = "",
    effort: str = "",
    clear_daily: str = "",
    resume_session_id: str = "",
    continue_last: bool = False,
) -> int:
    """Launch the rich Textual TUI for Hansa's Antigravity ACP Coordinator."""
    from rich.text import Text
    from textual.app import App, ComposeResult
    from textual.widgets import Footer, Input, RichLog, Static

    class HansaCoordinatorApp(App[int]):
        CSS = """
        #status_bar {
            height: 1;
            background: $primary-darken-2;
            color: $text;
            padding: 0 1;
        }
        #transcript {
            height: 1fr;
            border: solid $primary;
            padding: 0 1;
        }
        #prompt_input {
            dock: bottom;
        }
        """

        BINDINGS = [
            ("ctrl+c", "cancel_or_quit", "Cancel / Quit"),
            ("f2", "show_approvals", "Approvals"),
        ]

        def __init__(self) -> None:
            super().__init__()
            self.host: AntigravityCoordinatorHost | None = None
            self._stream_buf: str = ""
            self._shown = ShownChallenges()
            # slash commands run one at a time off the message loop, so the next line is read (its `last` resolved)
            # at once rather than after the command it waits behind; a prompt waits for the commands typed before it
            self._command_lock: asyncio.Lock | None = None
            self._tasks: set[asyncio.Task[Any]] = set()

        def compose(self) -> ComposeResult:
            yield Static("Starting Hansa Antigravity ACP Host...", id="status_bar")
            yield RichLog(id="transcript", wrap=True, highlight=True, markup=False)
            yield Input(placeholder="Message coordinator, or /help /approval /autoreview /reconnect", id="prompt_input")
            yield Footer()

        def _log(self, text: str | Text) -> None:
            # every line shown comes through here: text is cleaned (clean_terminal_text), a styled Text is built
            # from cleaned text where it is made
            self.query_one("#transcript", RichLog).write(clean_terminal_text(text) if isinstance(text, str) else text)

        def _refresh_status(self) -> None:
            if self.host is None:
                return
            self.query_one("#status_bar", Static).update(
                clean_terminal_text(_format_status_line(desk, self.host.status_snapshot())))

        async def on_mount(self) -> None:
            self.query_one("#prompt_input", Input).focus()
            try:
                self.host = AntigravityCoordinatorHost(
                    desk,
                    provider_name=provider_name,
                    model_override=model,
                    effort_override=effort,
                    clear_daily=clear_daily,
                    on_event=self._on_host_event,
                    resume_session_id=resume_session_id,
                    continue_last=continue_last,
                )
                await self.host.start()
                self._refresh_status()
                self._log(f"Connected to Antigravity ACP ({self.host.model} / {self.host.thought_level or 'default'}).")
                if self.host.replayed_history:
                    sid = self.host.driver.session_id if self.host.driver is not None else ""
                    self._log(_startup_recap_header(self.host, sid))
                    for recap in _recap_lines(self.host.replayed_history):
                        self._log(recap)
                self.set_interval(5.0, self._refresh_status)
            except SystemExit as exc:  # a refused start (policy file, hooks.json, hook check): its message, exit 1
                self.start_refusal = refusal_text(exc)
                self.exit(1)
            except Exception as exc:  # noqa: BLE001
                self._log(f"[error] Failed to start ACP coordinator: {exc}")

        async def on_unmount(self) -> None:
            if self.host is not None:
                await self.host.close()

        async def _on_host_event(self, ev: dict[str, Any]) -> None:
            etype = ev.get("type")
            if notice := clean_terminal_text(_approval_notice(ev)):
                badge_end = notice.index("]") + 1
                color = "bold red" if etype in ("approval_lockdown", "auto_approve_decision") else "bold yellow"
                self._log(Text.assemble((notice[:badge_end], color), notice[badge_end:]))
                self._shown.note(ev)
                self._refresh_status()
            elif etype == "text_chunk" and ev.get("role") == "coordinator":
                self._stream_buf += str(ev.get("text") or "")
                while "\n" in self._stream_buf:
                    line, self._stream_buf = self._stream_buf.split("\n", 1)
                    self._log(line)
            elif etype in ("turn_end", "session_handoff"):
                if self._stream_buf:
                    self._log(self._stream_buf)
                    self._stream_buf = ""
                if hint := auth_error_notice(str(ev.get("error_kind") or "")):
                    self._log(Text(hint, style="bold yellow"))
                self._refresh_status()
            elif etype == "tool_call":
                self._log(f"[{ev.get('role')}] -> {ev.get('name')}: {ev.get('title')}")
            elif etype == "inbox_received":
                self._log(f"[hansa inbox]\n{ev.get('text')}")
            elif etype == "system_log":
                self._log(f"[system] {ev.get('text')}")
            elif etype == "stall_warning":
                extra = f" | upstream: {ev.get('last_upstream_error')}" if ev.get("last_upstream_error") else ""
                self._log(
                    f"[stall] {ev.get('role')} silent waiting for model for {ev.get('elapsed_sec')}s "
                    f"(ctx {int(ev.get('context_used') or 0):,}; consider /compact or Ctrl+C to cancel){extra}"
                )
                self._refresh_status()
            elif etype == "stall_timeout":
                self._log(
                    f"[stall:abort] {ev.get('role')} exceeded silence limit ({ev.get('elapsed_sec')}s); cancelling turn..."
                )
                self._refresh_status()
            elif etype == "upstream_error":
                self._log(
                    f"[upstream] agy hidden retry error ({ev.get('role')}, ctx {int(ev.get('context_used') or 0):,}): "
                    f"{ev.get('message')}"
                )
                self._refresh_status()
            elif etype in ("usage_update", "auto_approve_decision"):
                self._refresh_status()

        async def on_input_submitted(self, event: Input.Submitted) -> None:
            text = event.value.strip()
            event.input.value = ""
            if not text or self.host is None:
                return
            if text.startswith("/"):
                text, refusal = self._shown.resolve(text)
                if refusal:
                    self._log(refusal)
                    return
                self._spawn(self._run_command(text))
                return
            self._log(f"\nyou> {text}")
            self._spawn(self._run_prompt(text))

        def _spawn(self, coro: Any) -> None:
            if self._command_lock is None:
                self._command_lock = asyncio.Lock()
            task = asyncio.create_task(coro)
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

        async def _run_command(self, text: str) -> None:
            assert self.host is not None and self._command_lock is not None
            async with self._command_lock:
                try:
                    should_exit = await _handle_slash_command(self.host, text, self._log)
                except Exception as exc:  # noqa: BLE001
                    self._log(f"[error] {exc}")
                    should_exit = False
                self._refresh_status()
            if should_exit:
                self.exit(0)

        async def _run_prompt(self, text: str) -> None:
            assert self.host is not None and self._command_lock is not None
            async with self._command_lock:
                pass  # after the commands typed before this prompt
            try:
                await self.host.send_prompt(text, origin="principal")
            except Exception as exc:  # noqa: BLE001
                if self._stream_buf:
                    self._log(self._stream_buf)
                    self._stream_buf = ""
                self._log(f"[error] {exc}")
                self._refresh_status()

        async def action_cancel_or_quit(self) -> None:
            if self.host is not None and self.host._turn_lock.locked():
                await self.host.cancel_turn()
                self._log("[system] Cancelled active turn.")
            else:
                self.exit(0)

        async def action_show_approvals(self) -> None:
            if self.host is not None:
                await _handle_slash_command(self.host, "/approval", self._log)

    app = HansaCoordinatorApp()
    app.start_refusal = ""
    code = app.run()
    if app.start_refusal:
        print(app.start_refusal, file=sys.stderr, flush=True)
        return 1
    return int(code or 0)


def launch_tui(
    desk: Desk,
    *,
    provider_name: str = "",
    model: str = "",
    effort: str = "",
    clear_daily: str = "",
    plain: bool = False,
    resume_session_id: str = "",
    continue_last: bool = False,
) -> int:
    """Launch the Antigravity coordinator TUI (`@earendil-works/pi-tui` preferred, else Textual, else plain CLI)."""
    # the host's own policy check, made before any frontend opens: a refusal is a few lines on this terminal
    policy = checked_coordinator_policy(desk)
    # and the hook checks (a hooks.json the host could not merge into, a policy hook that does not deny)
    check_start_hooks(desk, policy, provider_name)
    pref = os.environ.get("HANSA_ANTIGRAVITY_UI", "").strip().lower()
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    forced_pi = pref in ("pi", "pi-tui")
    # A05 decision order: --plain / plain first; a forced pi-tui never opens anything else (missing prerequisites
    # or no interactive terminal end with exit 1); without a TTY the plain CLI; else pi-tui -> Textual -> plain
    if plain or pref == "plain":
        return asyncio.run(
            run_plain_cli(
                desk,
                provider_name=provider_name,
                model=model,
                effort=effort,
                clear_daily=clear_daily,
                resume_session_id=resume_session_id,
                continue_last=continue_last,
            )
        )
    # A05: one availability decision for the whole launch (probed only when pi-tui may open), so a forced pi-tui
    # cannot pass one probe and fail another
    has_pi = pi_tui_available() if forced_pi or (pref == "" and is_tty) else False
    if forced_pi:
        if not has_pi:
            print("hansa: the pi-tui frontend is unavailable: it needs Node 22.19.0 or newer and an installed "
                  "hansa/acp_host/pi_tui/node_modules (npm --prefix hansa/acp_host/pi_tui install); "
                  f"HANSA_ANTIGRAVITY_UI={pref} allows no other frontend", file=sys.stderr)
            return 1
        if not is_tty:
            print("hansa: the pi-tui frontend needs an interactive terminal (stdin and stdout must be a TTY); "
                  f"HANSA_ANTIGRAVITY_UI={pref} allows no other frontend", file=sys.stderr)
            return 1
    if not is_tty:
        return asyncio.run(
            run_plain_cli(
                desk,
                provider_name=provider_name,
                model=model,
                effort=effort,
                clear_daily=clear_daily,
                resume_session_id=resume_session_id,
                continue_last=continue_last,
            )
        )
    if pref in ("", "pi", "pi-tui") and has_pi:
        from .ui_bridge import PiTuiStartError, run_pi_tui

        try:
            return run_pi_tui(
                desk,
                provider_name=provider_name,
                model=model,
                effort=effort,
                clear_daily=clear_daily,
                resume_session_id=resume_session_id,
                continue_last=continue_last,
            )
        except PiTuiStartError as exc:
            # A05: the frontend never came up (Node exited early or never authenticated); the host was not
            # started, so the next frontend starts it afresh
            if pref in ("pi", "pi-tui"):
                # forced by HANSA_ANTIGRAVITY_UI: no other frontend opens, so the message says only what failed
                print(f"hansa: the pi-tui frontend could not start ({exc}); HANSA_ANTIGRAVITY_UI={pref} "
                      "allows no other frontend", file=sys.stderr)
                return exc.exit_code or 1
            other = "Textual" if textual_available() else "the plain CLI"
            print(f"hansa: the pi-tui frontend could not start ({exc}); falling back to {other}", file=sys.stderr)
    if pref in ("", "textual") and textual_available():
        return run_textual_tui(
            desk,
            provider_name=provider_name,
            model=model,
            effort=effort,
            clear_daily=clear_daily,
            resume_session_id=resume_session_id,
            continue_last=continue_last,
        )
    return asyncio.run(
        run_plain_cli(
            desk,
            provider_name=provider_name,
            model=model,
            effort=effort,
            clear_daily=clear_daily,
            resume_session_id=resume_session_id,
            continue_last=continue_last,
        )
    )
