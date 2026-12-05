"""TUI-first terminal interface for Hansa's Antigravity ACP Coordinator.

Primary UX: Rich Textual terminal TUI (`HansaCoordinatorApp`) with:
- Live top status bar (desk name, model, thought_level, context %, hansa serve summary,
  active helpers, Auto-Approval Allow/Deny/Ask/Challenges counters).
- Streaming conversation & tool call log with badged `[hansa]` untrusted inbox posts and
  `[helper:scout|reviewer|operator]` activity.
- Escalated permission prompt banner (shows exact tool, args, cwd, role) with keyboard
  approval (`y`/`a` Allow Once, `n`/`d` Deny) whenever `force_ask` or circuit breaker fires.
- Slash commands: `/approval`, `/approve <id>`, `/compact`, `/clear`, `/model <m>`,
  `/effort <low|medium|high|xhigh>`, `/status`, `/cancel`, `/quit`.

Fallback UX: Zero-dependency plain ANSI asyncio CLI (`run_plain_cli`) if `textual` is not
installed or `--plain` is requested.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from .. import plugin
from ..desk import Desk, read_json
from . import pi_tui_available, textual_available
from .runtime import AntigravityCoordinatorHost
from .session_driver import PermissionPromptEvent


def _format_status_line(desk: Desk, snap: dict[str, Any]) -> str:
    used = int(snap.get("context_used") or 0)
    size = max(1, int(snap.get("context_size") or 1_048_576))
    pct = (used / size) * 100.0
    aa = snap.get("auto_approve") or {}
    allow_n = int(aa.get("tier0_allow", 0)) + int(aa.get("tier1_cache_hit", 0)) + int(aa.get("tier2_allow", 0))
    deny_n = int(aa.get("tier0_deny", 0)) + int(aa.get("tier2_deny", 0))
    ask_n = int(aa.get("tier0_ask", 0)) + int(aa.get("circuit_breaker_trips", 0))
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
        f"| auto A:{allow_n} D:{deny_n} Q:{ask_n} ch:{ch_n}{h_str}{stall_flag}"
    )


async def _handle_slash_command(host: AntigravityCoordinatorHost, line: str, emit_fn: Any) -> bool:
    """Handle TUI/CLI slash commands. Returns True if caller should exit."""
    parts = line.strip().split(None, 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/quit", "/exit"):
        return True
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
        snap = host.status_snapshot()
        emit_fn("[status] " + _format_status_line(host.desk, snap))
        emit_fn(json.dumps(snap.get("auto_approve") or {}, ensure_ascii=False))
        return False
    if cmd in ("/approval", "/approve"):
        if not arg:
            challenges = host.auto_approve.challenges.list_challenges() if host.auto_approve else []
            if not challenges:
                emit_fn("[approval] No pending one-time denial challenges.")
            else:
                emit_fn("[approval] Denied actions available for explicit one-time retry (`/approve <tool_call_id>`):")
                for c in challenges:
                    emit_fn(
                        f"  - id={c.tool_call_id} role={c.role} risk={c.risk} tool={c.tool_name} "
                        f"cwd={c.cwd} args={json.dumps(c.args, ensure_ascii=False)[:180]} | why: {c.reason}"
                    )
        else:
            ok = host.approve_challenge_once(arg)
            emit_fn(
                f"[approval] Granted ONE-TIME exact-fingerprint retry for {arg}. Ask the coordinator to retry."
                if ok
                else f"[approval] No active challenge found for {arg!r}."
            )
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
        emit_fn("[keepalive] Usage: /keepalive [on|off|status|now|30m|1h|2h]")
        return False
    emit_fn(
        "[help] Commands: /approval, /approve <id>, /keepalive [on|off|30m|1h|now], /compact, /clear, /model <id>, /effort <level>, /status, /cancel, /quit"
    )
    return False


async def run_plain_cli(
    desk: Desk,
    *,
    provider_name: str = "",
    model: str = "",
    effort: str = "",
    clear_daily: str = "",
) -> int:
    """Zero-dependency plain ANSI asyncio CLI fallback for SSH or headless terminals."""
    loop = asyncio.get_running_loop()

    def write_line(msg: str) -> None:
        sys.stdout.write(msg + "\n")
        sys.stdout.flush()

    async def on_event(ev: dict[str, Any]) -> None:
        etype = ev.get("type")
        if etype == "text_chunk":
            if ev.get("role") == "coordinator":
                sys.stdout.write(str(ev.get("text") or ""))
                sys.stdout.flush()
        elif etype == "turn_end":
            write_line("")
        elif etype == "tool_call":
            write_line(f"\n[{ev.get('role')}] tool: {ev.get('name')} ({ev.get('title')})")
        elif etype == "auto_approve_decision":
            if ev.get("decision") in ("deny", "force_ask"):
                write_line(f"[auto-approve:{ev.get('decision')}] {ev.get('tool_name')}: {ev.get('reason')}")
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

    pending_perms: list[tuple[PermissionPromptEvent, asyncio.Future[str | None]]] = []

    def _resolve_next_permission(ans: str) -> None:
        if not pending_perms:
            return
        ev, fut = pending_perms.pop(0)
        if not fut.done():
            if ans.strip().lower() in ("y", "yes", "a", "allow"):
                opt = next(
                    (o["optionId"] for o in ev.options if "allow" in o["kind"] or o["optionId"] == "allow"),
                    "allow",
                )
                fut.set_result(opt)
            else:
                fut.set_result(None)

    def _cancel_all_permissions() -> None:
        while pending_perms:
            _, fut = pending_perms.pop(0)
            if not fut.done():
                fut.set_result(None)

    async def on_permission(ev: PermissionPromptEvent) -> str | None:
        fut: asyncio.Future[str | None] = loop.create_future()
        pending_perms.append((ev, fut))
        write_line(
            f"\n=== PERMISSION REQUIRED [{ev.role}] ===\n"
            f"Tool: {ev.tool_name}\nTitle: {ev.title}\nArgs: {json.dumps(ev.args, ensure_ascii=False)[:400]}\n"
            "Allow once? Type 'y' to allow or 'n' to deny, then press Enter:"
        )
        return await fut

    host = AntigravityCoordinatorHost(
        desk,
        provider_name=provider_name,
        model_override=model,
        effort_override=effort,
        clear_daily=clear_daily,
        on_event=on_event,
        on_permission=on_permission,
    )
    snap = await host.start()
    write_line(_format_status_line(desk, snap))
    write_line("Type a prompt or /help for commands. Ctrl-D or /quit to exit.")

    # Single serialized stdin reader prevents concurrent input() contention when background
    # [hansa] turns trigger permission prompts while the REPL is waiting for input.
    line_queue: asyncio.Queue[str | None] = asyncio.Queue()
    stop_reading = False

    def _read_stdin_line() -> str | None:
        try:
            raw = sys.stdin.readline()
            return raw if raw != "" else None
        except EOFError:
            return None

    async def _stdin_reader() -> None:
        while not stop_reading:
            raw = await loop.run_in_executor(None, _read_stdin_line)
            await line_queue.put(raw)
            if raw is None:
                return

    reader_task = asyncio.create_task(_stdin_reader())
    active_turn: asyncio.Task[None] | None = None
    queued_prompts: list[str] = []
    eof_seen = False

    async def _run_turn(prompt_text: str) -> None:
        try:
            await host.send_prompt(prompt_text, origin="principal")
        except Exception as exc:  # noqa: BLE001
            write_line(f"[error] {exc}")

    def _print_prompt() -> None:
        if not pending_perms and active_turn is None and not eof_seen:
            sys.stdout.write("\nyou> ")
            sys.stdout.flush()

    try:
        _print_prompt()
        while True:
            if active_turn is None and queued_prompts:
                next_p = queued_prompts.pop(0)
                active_turn = asyncio.create_task(_run_turn(next_p))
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
                    _cancel_all_permissions()
                    if active_turn is None and not queued_prompts:
                        break
                    continue
                text = raw_line.strip()
                if pending_perms:
                    _resolve_next_permission(text)
                    if not pending_perms and active_turn is None:
                        _print_prompt()
                    continue
                if not text:
                    _print_prompt()
                    continue
                if text.startswith("/"):
                    cmd = text.split(None, 1)[0].lower()
                    if active_turn is not None and cmd not in ("/cancel", "/quit", "/exit", "/status", "/approval", "/approve"):
                        queued_prompts.append(text)
                        continue
                    try:
                        should_exit = await _handle_slash_command(host, text, write_line)
                    except Exception as exc:  # noqa: BLE001
                        write_line(f"[error] {exc}")
                        should_exit = False
                    if should_exit:
                        break
                    _print_prompt()
                    continue
                if active_turn is not None:
                    queued_prompts.append(text)
                else:
                    active_turn = asyncio.create_task(_run_turn(text))
    finally:
        stop_reading = True
        _cancel_all_permissions()
        if active_turn is not None and not active_turn.done():
            active_turn.cancel()
            try:
                await active_turn
            except BaseException:
                pass
        if not reader_task.done():
            reader_task.cancel()
        await host.close()
    return 0


def run_textual_tui(
    desk: Desk,
    *,
    provider_name: str = "",
    model: str = "",
    effort: str = "",
    clear_daily: str = "",
) -> int:
    """Launch the rich Textual TUI for Hansa's Antigravity ACP Coordinator."""
    from textual.app import App, ComposeResult
    from textual.containers import Horizontal, Vertical
    from textual.widgets import Button, Footer, Input, RichLog, Static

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
        #perm_box {
            height: auto;
            display: none;
            border: heavy $warning;
            background: $surface;
            padding: 1;
        }
        #perm_box.visible {
            display: block;
        }
        #perm_actions {
            height: auto;
            margin-top: 1;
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
            self._perm_queue: list[tuple[PermissionPromptEvent, asyncio.Future[str | None]]] = []
            self._stream_buf: str = ""

        def compose(self) -> ComposeResult:
            yield Static("Starting Hansa Antigravity ACP Host...", id="status_bar")
            yield RichLog(id="transcript", wrap=True, highlight=True, markup=False)
            with Vertical(id="perm_box"):
                yield Static("", id="perm_text")
                with Horizontal(id="perm_actions"):
                    yield Button("Allow Once", id="btn_allow", variant="success")
                    yield Button("Deny", id="btn_deny", variant="error")
            yield Input(placeholder="Message coordinator, or /approval /compact /clear /model /effort /status /quit", id="prompt_input")
            yield Footer()

        def _log(self, text: str) -> None:
            self.query_one("#transcript", RichLog).write(text)

        def _refresh_status(self) -> None:
            if self.host is None:
                return
            self.query_one("#status_bar", Static).update(_format_status_line(desk, self.host.status_snapshot()))

        async def on_mount(self) -> None:
            self.host = AntigravityCoordinatorHost(
                desk,
                provider_name=provider_name,
                model_override=model,
                effort_override=effort,
                clear_daily=clear_daily,
                on_event=self._on_host_event,
                on_permission=self._on_permission_request,
                on_challenge=lambda ch: self._log(
                    f"[challenge] Denied {ch.tool_name} ({ch.risk}). Run `/approve {ch.tool_call_id}` to grant one exact retry."
                ),
            )
            try:
                await self.host.start()
                self._refresh_status()
                self._log(f"Connected to Antigravity ACP ({self.host.model} / {self.host.thought_level or 'default'}).")
                self.set_interval(5.0, self._refresh_status)
            except Exception as exc:  # noqa: BLE001
                self._log(f"[error] Failed to start ACP coordinator: {exc}")

        async def on_unmount(self) -> None:
            while self._perm_queue:
                _, fut = self._perm_queue.pop(0)
                if not fut.done():
                    fut.set_result(None)
            if self.host is not None:
                await self.host.close()

        async def _on_host_event(self, ev: dict[str, Any]) -> None:
            etype = ev.get("type")
            if etype == "text_chunk" and ev.get("role") == "coordinator":
                self._stream_buf += str(ev.get("text") or "")
                while "\n" in self._stream_buf:
                    line, self._stream_buf = self._stream_buf.split("\n", 1)
                    self._log(line)
            elif etype == "turn_end":
                if self._stream_buf:
                    self._log(self._stream_buf)
                    self._stream_buf = ""
                self._refresh_status()
            elif etype == "tool_call":
                self._log(f"[{ev.get('role')}] -> {ev.get('name')}: {ev.get('title')}")
            elif etype == "auto_approve_decision":
                dec = ev.get("decision")
                if dec in ("deny", "force_ask"):
                    self._log(f"[auto-approve:{dec}] {ev.get('tool_name')} — {ev.get('reason')}")
                self._refresh_status()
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
            elif etype == "usage_update":
                self._refresh_status()

        def _render_active_permission(self) -> None:
            box = self.query_one("#perm_box", Vertical)
            if not self._perm_queue:
                box.remove_class("visible")
                return
            ev, _ = self._perm_queue[0]
            txt = (
                f"PERMISSION ESCALATION [{ev.role}] ({len(self._perm_queue)} pending)\n"
                f"Tool: {ev.tool_name} | {ev.title}\n"
                f"Args: {json.dumps(ev.args, ensure_ascii=False)[:350]}"
            )
            self.query_one("#perm_text", Static).update(txt)
            box.add_class("visible")

        async def _on_permission_request(self, ev: PermissionPromptEvent) -> str | None:
            fut: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
            self._perm_queue.append((ev, fut))
            self._render_active_permission()
            return await fut

        def _resolve_permission(self, allow: bool) -> None:
            if not self._perm_queue:
                return
            ev, fut = self._perm_queue.pop(0)
            if not fut.done():
                if allow:
                    opt_id = next(
                        (o["optionId"] for o in ev.options if "allow" in o["kind"] or o["optionId"] == "allow"),
                        "allow",
                    )
                    fut.set_result(opt_id)
                else:
                    fut.set_result(None)
            self._render_active_permission()
            self._refresh_status()

        def on_button_pressed(self, event: Button.Pressed) -> None:
            if event.button.id == "btn_allow":
                self._resolve_permission(True)
            elif event.button.id == "btn_deny":
                self._resolve_permission(False)

        def on_key(self, event: Any) -> None:
            if not self._perm_queue:
                return
            key = getattr(event, "key", "")
            if key not in ("y", "a", "n", "d"):
                return
            try:
                inp = self.query_one("#prompt_input", Input)
                if inp.has_focus and inp.value:
                    return
            except Exception:
                pass
            event.prevent_default()
            event.stop()
            self._resolve_permission(key in ("y", "a"))

        async def on_input_submitted(self, event: Input.Submitted) -> None:
            text = event.value.strip()
            event.input.value = ""
            if not text or self.host is None:
                return
            if text.startswith("/"):
                try:
                    should_exit = await _handle_slash_command(self.host, text, self._log)
                except Exception as exc:  # noqa: BLE001
                    self._log(f"[error] {exc}")
                    should_exit = False
                self._refresh_status()
                if should_exit:
                    self.exit(0)
                return
            self._log(f"\nyou> {text}")
            asyncio.create_task(self._run_prompt(text))

        async def _run_prompt(self, text: str) -> None:
            assert self.host is not None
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
    code = app.run()
    return int(code or 0)


def launch_tui(
    desk: Desk,
    *,
    provider_name: str = "",
    model: str = "",
    effort: str = "",
    clear_daily: str = "",
    plain: bool = False,
) -> int:
    """Launch the Antigravity coordinator TUI (`@earendil-works/pi-tui` preferred, else Textual, else plain CLI)."""
    pref = os.environ.get("HANSA_ANTIGRAVITY_UI", "").strip().lower()
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    if plain or pref == "plain" or not is_tty:
        return asyncio.run(
            run_plain_cli(
                desk,
                provider_name=provider_name,
                model=model,
                effort=effort,
                clear_daily=clear_daily,
            )
        )
    if pref in ("", "pi", "pi-tui") and pi_tui_available():
        from .ui_bridge import run_pi_tui

        return run_pi_tui(
            desk,
            provider_name=provider_name,
            model=model,
            effort=effort,
            clear_daily=clear_daily,
        )
    if pref in ("", "textual") and textual_available():
        return run_textual_tui(
            desk,
            provider_name=provider_name,
            model=model,
            effort=effort,
            clear_daily=clear_daily,
        )
    return asyncio.run(
        run_plain_cli(
            desk,
            provider_name=provider_name,
            model=model,
            effort=effort,
            clear_daily=clear_daily,
        )
    )
