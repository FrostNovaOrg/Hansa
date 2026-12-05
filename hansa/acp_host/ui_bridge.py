"""Local AF_UNIX NDJSON bridge and launcher for the MIT `@earendil-works/pi-tui` frontend.

Keeps Python `AntigravityCoordinatorHost` as the single authoritative coordinator process
(preserving `HANSA_COORDINATOR_PID`, `coordinator-status.json`, `notify.follow`, Auto-Approval,
HelperBroker, ContextLifecycleManager, and project-memory) while delegating terminal rendering
and keyboard/IME interaction to `@earendil-works/pi-tui` on the inherited TTY.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import signal
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from .. import plugin
from ..desk import Desk, read_json
from .runtime import AntigravityCoordinatorHost
from .session_driver import PermissionPromptEvent

PI_TUI_DIR = Path(__file__).resolve().parent / "pi_tui"
PI_TUI_ENTRY = PI_TUI_DIR / "main.mjs"
PI_TUI_PKG = PI_TUI_DIR / "node_modules" / "@earendil-works" / "pi-tui" / "dist" / "index.js"
MAX_UI_LINE_BYTES = 2 * 1024 * 1024


def pi_tui_available() -> bool:
    """Return True when `node` and the local `@earendil-works/pi-tui` frontend are ready."""
    return bool(shutil.which("node") and PI_TUI_ENTRY.is_file() and PI_TUI_PKG.is_file())


def _safe_ui_socket_path(desk_root: Path) -> Path:
    """Build a short (<104 byte on macOS) private AF_UNIX socket path for the UI bridge."""
    preferred = desk_root / ".hansa" / f"ui-{os.getpid()}.sock"
    if len(str(preferred).encode("utf-8")) <= 92:
        return preferred
    digest = hashlib.sha256(str(desk_root.resolve()).encode("utf-8")).hexdigest()[:12]
    tmp_dir = Path(tempfile.gettempdir()) / f"hansa-acp-{os.getuid()}"
    tmp_dir.mkdir(mode=0o700, exist_ok=True)
    return tmp_dir / f"ui-{digest}-{os.getpid()}.sock"


def _desk_lanes_summary(desk: Desk) -> list[dict[str, Any]]:
    lanes = desk.settings().get("lanes") or {}
    out: list[dict[str, Any]] = []
    if isinstance(lanes, dict):
        for name, cfg in sorted(lanes.items()):
            if not isinstance(cfg, dict):
                continue
            provs = cfg.get("providers") or []
            out.append({
                "name": str(name),
                "providers": [str(p) for p in provs if isinstance(p, str)],
                "check": str(cfg.get("check") or ""),
            })
    return out


def _serve_summary(desk: Desk) -> dict[str, Any]:
    raw = read_json(desk.root / plugin.SUMMARY, {})
    return raw if isinstance(raw, dict) else {}


class UIBridgeServer:
    """Private 0600 AF_UNIX NDJSON server bridging `AntigravityCoordinatorHost` <-> `pi-tui`."""

    def __init__(
        self,
        socket_path: Path,
        *,
        on_client_message: Any,
    ) -> None:
        self.socket_path = Path(socket_path)
        self._on_client_message = on_client_message
        self._server: asyncio.AbstractServer | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._backlog: list[dict[str, Any]] = []
        self._connected = asyncio.Event()
        self._closed = False
        self._send_lock = asyncio.Lock()

    async def start(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if self.socket_path.exists() or self.socket_path.is_symlink():
                self.socket_path.unlink()
        except OSError:
            pass
        old_umask = os.umask(0o177)
        try:
            self._server = await asyncio.start_unix_server(
                self._handle_client,
                path=str(self.socket_path),
                limit=MAX_UI_LINE_BYTES,
            )
            os.chmod(self.socket_path, 0o600)
        finally:
            os.umask(old_umask)

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        prev = self._writer
        self._writer = writer
        self._connected.set()
        if prev is not None and prev is not writer:
            try:
                prev.close()
            except Exception:  # noqa: BLE001
                pass
        # Flush buffered startup messages in order
        async with self._send_lock:
            pending = list(self._backlog)
            self._backlog.clear()
            for payload in pending:
                await self._write_unlocked(writer, payload)
        try:
            while not self._closed:
                try:
                    raw = await reader.readline()
                except ValueError:
                    # Oversized single line: discard remainder until newline
                    continue
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    res = self._on_client_message(msg)
                    if asyncio.iscoroutine(res):
                        await res
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        finally:
            if self._writer is writer:
                self._writer = None
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    async def _write_unlocked(self, writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
        try:
            line = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            writer.write(line)
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError, OSError):
            if self._writer is writer:
                self._writer = None

    async def send(self, payload: dict[str, Any]) -> None:
        if self._closed:
            return
        async with self._send_lock:
            writer = self._writer
            if writer is None:
                if len(self._backlog) < 512:
                    self._backlog.append(payload)
                return
            await self._write_unlocked(writer, payload)

    async def wait_connected(self, timeout: float = 5.0) -> bool:
        try:
            await asyncio.wait_for(self._connected.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def close(self) -> None:
        self._closed = True
        writer = self._writer
        self._writer = None
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            self._server = None
        try:
            if self.socket_path.exists() or self.socket_path.is_symlink():
                self.socket_path.unlink()
        except OSError:
            pass


async def _run_pi_tui_async(
    desk: Desk,
    *,
    provider_name: str = "",
    model: str = "",
    effort: str = "",
    clear_daily: str = "",
) -> int:
    from .tui import _handle_slash_command

    loop = asyncio.get_running_loop()
    sock_path = _safe_ui_socket_path(desk.root)
    quit_event = asyncio.Event()
    host_ready = asyncio.Event()
    prompt_queue: asyncio.Queue[str] = asyncio.Queue()
    pending_perms: dict[str, tuple[PermissionPromptEvent, asyncio.Future[str | None]]] = {}
    queued_count = 0
    host: AntigravityCoordinatorHost | None = None

    def _status_payload() -> dict[str, Any]:
        snap = host.status_snapshot() if host is not None else {}
        return {
            "type": "status",
            "snapshot": snap,
            "serve_summary": _serve_summary(desk),
            "models": host.available_models() if host is not None else [],
            "efforts": host.available_efforts() if host is not None else [],
            "queued_prompts": queued_count,
        }

    async def on_client_message(msg: dict[str, Any]) -> None:
        nonlocal queued_count
        mtype = str(msg.get("type") or "")
        if mtype == "quit":
            quit_event.set()
            return
        if mtype == "cancel":
            if host is not None:
                await host.cancel_turn()
                await bridge.send({"type": "system_log", "level": "warn", "text": "已请求取消当前轮次。"})
            return
        if mtype == "permission_response":
            req_id = str(msg.get("req_id") or "")
            entry = pending_perms.pop(req_id, None)
            if entry is not None:
                ev, fut = entry
                if not fut.done():
                    if msg.get("allow"):
                        opt_id = str(msg.get("option_id") or "") or next(
                            (o["optionId"] for o in ev.options if "allow" in o["kind"] or o["optionId"] == "allow"),
                            "allow",
                        )
                        fut.set_result(opt_id)
                    else:
                        fut.set_result(None)
            await bridge.send(_status_payload())
            return
        if mtype == "prompt":
            text = str(msg.get("text") or "").strip()
            if not text:
                return
            queued_count += 1
            await prompt_queue.put(text)
            await bridge.send({"type": "queue_update", "count": queued_count})
            return
        if mtype == "slash":
            line = str(msg.get("line") or "").strip()
            if not line:
                return
            if not host_ready.is_set() or host is None:
                if line.split(None, 1)[0].lower() in ("/quit", "/exit"):
                    quit_event.set()
                    return
                await bridge.send({"type": "system_log", "level": "warn", "text": "协调席仍在连接中，请稍候…"})
                return
            lines_out: list[str] = []
            try:
                should_exit = await _handle_slash_command(host, line, lines_out.append)
            except Exception as exc:  # noqa: BLE001
                lines_out.append(f"[error] {exc}")
                should_exit = False
            if lines_out:
                await bridge.send({"type": "command_result", "text": "\n".join(lines_out)})
            await bridge.send(_status_payload())
            if should_exit:
                quit_event.set()
            return

    bridge = UIBridgeServer(sock_path, on_client_message=on_client_message)
    await bridge.start()

    desk_settings = desk.settings()
    desk_name = str(desk_settings.get("desk_name") or "").strip() or desk.root.name
    await bridge.send({
        "type": "boot",
        "desk_name": desk_name,
        "desk_root": str(desk.root),
        "lanes": _desk_lanes_summary(desk),
        "serve_summary": _serve_summary(desk),
    })

    node_bin = shutil.which("node")
    if not node_bin:
        await bridge.close()
        raise RuntimeError("node is not installed on PATH")

    node_proc = await asyncio.create_subprocess_exec(
        node_bin,
        str(PI_TUI_ENTRY),
        "--socket",
        str(sock_path),
        cwd=str(desk.root),
    )

    async def on_host_event(ev: dict[str, Any]) -> None:
        etype = str(ev.get("type") or "")
        await bridge.send(ev)
        if etype in (
            "turn_end",
            "usage_update",
            "config_update",
            "auto_approve_decision",
            "stall_warning",
            "stall_timeout",
            "keepalive_update",
        ):
            await bridge.send(_status_payload())

    async def on_permission(ev: PermissionPromptEvent) -> str | None:
        req_id = uuid.uuid4().hex[:10]
        fut: asyncio.Future[str | None] = loop.create_future()
        pending_perms[req_id] = (ev, fut)
        await bridge.send({
            "type": "permission_request",
            "req_id": req_id,
            "role": ev.role,
            "tool_call_id": ev.tool_call_id,
            "tool_name": ev.tool_name,
            "title": ev.title,
            "args": ev.args,
            "options": ev.options,
        })
        await bridge.send(_status_payload())
        return await fut

    def on_challenge(ch: Any) -> None:
        asyncio.create_task(
            bridge.send({
                "type": "challenge",
                "challenge": ch.to_public_dict() if hasattr(ch, "to_public_dict") else {},
            })
        )

    async def prompt_worker() -> None:
        nonlocal queued_count
        await host_ready.wait()
        while not quit_event.is_set():
            text = await prompt_queue.get()
            queued_count = max(0, queued_count - 1)
            await bridge.send({"type": "queue_update", "count": queued_count})
            if host is None or quit_event.is_set():
                break
            try:
                await host.send_prompt(text, origin="principal")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                await bridge.send({"type": "system_log", "level": "error", "text": f"请求失败: {exc}"})
                await bridge.send(_status_payload())

    async def status_pusher() -> None:
        await host_ready.wait()
        while not quit_event.is_set():
            await asyncio.sleep(5.0)
            if quit_event.is_set():
                break
            await bridge.send(_status_payload())

    async def start_host() -> None:
        nonlocal host
        h = AntigravityCoordinatorHost(
            desk,
            provider_name=provider_name,
            model_override=model,
            effort_override=effort,
            clear_daily=clear_daily,
            on_event=on_host_event,
            on_permission=on_permission,
            on_challenge=on_challenge,
        )
        host = h
        try:
            snap = await h.start()
            host_ready.set()
            await bridge.send({
                "type": "init",
                "desk_name": desk_name,
                "desk_root": str(desk.root),
                "lanes": _desk_lanes_summary(desk),
                "snapshot": snap,
                "serve_summary": _serve_summary(desk),
                "models": h.available_models(),
                "efforts": h.available_efforts(),
            })
        except Exception as exc:  # noqa: BLE001
            await bridge.send({
                "type": "system_log",
                "level": "error",
                "text": f"无法启动 Antigravity ACP 协调席：{exc}",
            })

    # Forward SIGTERM cleanly so tmux stop / kill restores terminal and closes host
    def _on_term() -> None:
        quit_event.set()

    try:
        loop.add_signal_handler(signal.SIGTERM, _on_term)
    except (NotImplementedError, RuntimeError):
        pass

    start_task = asyncio.create_task(start_host())
    worker_task = asyncio.create_task(prompt_worker())
    status_task = asyncio.create_task(status_pusher())
    proc_wait_task = asyncio.create_task(node_proc.wait())
    quit_wait_task = asyncio.create_task(quit_event.wait())

    exit_code = 0
    try:
        done, _ = await asyncio.wait(
            {proc_wait_task, quit_wait_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if quit_wait_task in done and node_proc.returncode is None:
            await bridge.send({"type": "shutdown"})
            try:
                exit_code = await asyncio.wait_for(proc_wait_task, timeout=2.0)
            except asyncio.TimeoutError:
                try:
                    node_proc.terminate()
                    exit_code = await asyncio.wait_for(proc_wait_task, timeout=2.0)
                except (ProcessLookupError, asyncio.TimeoutError):
                    try:
                        node_proc.kill()
                    except ProcessLookupError:
                        pass
                    exit_code = 0
        elif proc_wait_task in done:
            exit_code = int(proc_wait_task.result() or 0)
            quit_event.set()
    finally:
        quit_event.set()
        for _, fut in list(pending_perms.values()):
            if not fut.done():
                fut.set_result(None)
        pending_perms.clear()
        for task in (worker_task, status_task, start_task, proc_wait_task, quit_wait_task):
            if not task.done():
                task.cancel()
            try:
                await task
            except BaseException:
                pass
        if node_proc.returncode is None:
            try:
                node_proc.terminate()
                await asyncio.wait_for(node_proc.wait(), timeout=2.0)
            except Exception:  # noqa: BLE001
                try:
                    node_proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        await bridge.close()
        if host is not None:
            await host.close()
        try:
            loop.remove_signal_handler(signal.SIGTERM)
        except (NotImplementedError, RuntimeError):
            pass
    return exit_code


def run_pi_tui(
    desk: Desk,
    *,
    provider_name: str = "",
    model: str = "",
    effort: str = "",
    clear_daily: str = "",
) -> int:
    """Launch the MIT `@earendil-works/pi-tui` frontend backed by `AntigravityCoordinatorHost`."""
    return asyncio.run(
        _run_pi_tui_async(
            desk,
            provider_name=provider_name,
            model=model,
            effort=effort,
            clear_daily=clear_daily,
        )
    )
