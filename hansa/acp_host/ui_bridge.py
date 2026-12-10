"""Local AF_UNIX NDJSON bridge and launcher for the MIT `@earendil-works/pi-tui` frontend.

Keeps Python `AntigravityCoordinatorHost` as the single authoritative coordinator process
(preserving `HANSA_COORDINATOR_PID`, `coordinator-status.json`, `notify.follow`, Auto-Approval,
HelperBroker, ContextLifecycleManager, and project-memory) while delegating terminal rendering
and keyboard/IME interaction to `@earendil-works/pi-tui` on the inherited TTY.

F-01/F-18: the bridge socket sits in a verified 0700 folder of this account and serves exactly one client: the
Node frontend this process spawned. That child alone learns a per-launch random token (through a 0600 file it
unlinks once read; never through the environment or the command line), and a connection is served only when the
peer runs as this account and its first frame is `{"type": "auth", "token": ...}` with that token.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import socket
import struct
import sys
from collections import deque
from pathlib import Path
from typing import Any, Awaitable, Callable

from .. import notify, plugin
from ..coord_antigravity import BUSY_SUBMIT_MODES
from ..desk import Desk, read_json
from . import MIN_NODE_VERSION, node_version, pi_tui_available  # noqa: F401  (re-exported)
from .asyncio_compat import LoopEvent, LoopLock
from .hook_rpc import ensure_private_socket_dir, remove_stale_socket, unlink_own_socket
from .runtime import (
    AntigravityCoordinatorHost,
    capture_clipboard_image,
    capture_clipboard_image_async,
    clipboard_has_image_async,
)

PI_TUI_DIR = Path(__file__).resolve().parent / "pi_tui"
PI_TUI_ENTRY = PI_TUI_DIR / "main.mjs"
PI_TUI_PKG = PI_TUI_DIR / "node_modules" / "@earendil-works" / "pi-tui" / "dist" / "index.js"
MAX_UI_LINE_BYTES = 2 * 1024 * 1024
AUTH_TIMEOUT_SEC = 10.0  # a connection must authenticate within this long or it is closed
WRITE_TIMEOUT_SEC = 5.0  # A06: a client that does not drain a frame within this long is closed, never waited on
STATUS_INTERVAL_SEC = 5.0
CLIPBOARD_POLL_INTERVAL_SEC = 2.5
MAX_BACKLOG = 512  # frames kept for the frontend before it connects
MAX_QUEUED_PROMPTS = 64  # A06: principal prompts waiting behind the running turn
MAX_PENDING_SLASH = 16  # A02: slash commands waiting behind the running one
MAX_PENDING_CONTROL = 16  # A02: cancel requests in flight at once (their own set: never crowded out)
MAX_PENDING_LISTS = 16  # A02: list_sessions requests in flight at once
CONNECT_TIMEOUT_SEC = 20.0  # A05: how long the Node frontend has to connect and authenticate
SHUTDOWN_GRACE_SEC = 2.0  # how long the frontend has to exit after "shutdown", then after SIGTERM
UI_SOCKET_LETTER = "u"  # one letter per socket kind in the shared short folder (runtime uses h and i, notify c)
TTY_SUSPEND_TIMEOUT_SEC = 3.0  # /login: how long the frontend has to give the terminal up (tty_suspended)


def _stdio_is_tty() -> bool:
    """Whether this process's stdin and stdout are a terminal an interactive /login can use."""
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError, OSError):
        return False


async def _run_login_process(cmd: list[str], *, env: dict[str, str], cwd: str) -> int:
    """The interactive login on the inherited terminal; its exit code."""
    from .tui import run_login_process

    return await run_login_process(cmd, env=env, cwd=cwd)


class PiTuiStartError(RuntimeError):
    """The pi-tui frontend never connected (Node exited early, or did not authenticate in time)."""

    def __init__(self, message: str, *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def _compact_ui_socket_name(state_dir: Path, pid: int | None = None) -> str:
    """'u' + 4 hex of the desk's state folder + pid + '.sock': at most 17 UTF-8 bytes for any pid up to 7 digits."""
    tag = hashlib.sha256(str(state_dir).encode("utf-8")).hexdigest()[:4]
    return f"{UI_SOCKET_LETTER}{tag}{os.getpid() if pid is None else pid}.sock"


def _safe_ui_socket_path(desk_root: Path) -> Path:
    """A private AF_UNIX path for the UI bridge whose whole length stays within notify.SOCKET_PATH_MAX_BYTES.

    The desk's own state folder when it fits; else the account's verified short socket folder
    (notify.private_socket_dir), chosen for the compact name's real byte length. The server verifies the folder
    again (owner, 0700, not a link) before it binds."""
    state_dir = Path(desk_root) / ".hansa"
    preferred = state_dir / f"ui-{os.getpid()}.sock"
    if len(str(preferred).encode("utf-8")) <= notify.SOCKET_PATH_MAX_BYTES:
        return preferred
    name = _compact_ui_socket_name(state_dir)
    return Path(notify.private_socket_dir(max_filename_bytes=len(name.encode("utf-8")))) / name


def _token_file_path(sock_path: Path) -> Path:
    return Path(sock_path).with_name(Path(sock_path).name + ".tok")


def write_private_token_file(path: Path, token: str) -> Path:
    """Write token to a new 0600 file at path (in an already verified 0700 folder). Never follows a link and never
    reuses a file that is there; never touches the process umask."""
    ensure_private_socket_dir(Path(path).parent)
    try:
        if not os.path.isdir(path) and os.path.lexists(path):
            os.unlink(path)  # a token file left by an earlier process with this pid
    except OSError:
        pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        data = token.encode("utf-8")
        while data:
            written = os.write(fd, data)
            if written <= 0:
                raise OSError("could not write the bridge token file")
            data = data[written:]
        os.fsync(fd)
    except BaseException:
        # F-01: a failed write (ENOSPC, EIO, ...) never leaves a partial token file behind
        try:
            os.close(fd)
        finally:
            remove_token_file(Path(path))
        raise
    os.close(fd)
    return Path(path)


def remove_token_file(path: Path | None) -> None:
    if path is None:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def peer_uid(sock: Any) -> int | None:
    """The uid of the process at the other end of the AF_UNIX socket sock, or None where this OS gives none.
    Raises OSError when the OS has the call but it fails."""
    if sys.platform.startswith("linux") and hasattr(socket, "SO_PEERCRED"):
        fmt = "3i"  # struct ucred {pid_t pid; uid_t uid; gid_t gid}
        raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize(fmt))
        return int(struct.unpack(fmt, raw[: struct.calcsize(fmt)])[1])
    local_peercred = getattr(socket, "LOCAL_PEERCRED", None)
    if local_peercred is not None:
        sol_local = getattr(socket, "SOL_LOCAL", 0)
        fmt = "=IIh2x16I"  # struct xucred {u_int cr_version; uid_t cr_uid; short cr_ngroups; gid_t cr_groups[16]}
        raw = sock.getsockopt(sol_local, local_peercred, struct.calcsize(fmt))
        if len(raw) < 8:
            raise OSError("short LOCAL_PEERCRED answer")
        return int(struct.unpack("=II", raw[:8])[1])
    return None


def _writer_peer_uid(writer: asyncio.StreamWriter) -> int | None:
    sock = writer.get_extra_info("socket")
    if sock is None:
        raise OSError("no socket to ask for the peer's credentials")
    return peer_uid(sock)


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


_STEER_COMMAND = re.compile(r"\A\s*/steer(?:\r?\n|[ \t])?", re.IGNORECASE)
_STEER_CANCEL = re.compile(r"\A\s*--cancel(?:\r?\n|[ \t]|\Z)")
_QUEUE_ADD = re.compile(r"\A\s*/queue\s+add(?:\r?\n|[ \t]|\Z)", re.IGNORECASE)
_QUEUE_USAGE = "用法：/queue [add <text>|clear|drop <n>|edit <n>|top <n>|steer <n>]"


def steer_argument(line: str) -> str:
    """The text of "/steer <text>" as written: only the command and its one separator are removed."""
    return _STEER_COMMAND.sub("", line, count=1)


def one_line_preview(text: str, limit: int) -> str:
    return " ".join(text.split())[:limit]


class UIBridgeServer:
    """Private 0600 AF_UNIX NDJSON server bridging `AntigravityCoordinatorHost` <-> `pi-tui`.

    Serves one authenticated client at a time: the peer must run as this account and its first frame must be
    `{"type": "auth", "token": <token>}`. While that client is connected any other connection is refused at once;
    the live client is never replaced or disconnected by a newcomer."""

    def __init__(
        self,
        socket_path: Path,
        *,
        on_client_message: Any,
        token: str,
        auth_timeout: float = AUTH_TIMEOUT_SEC,
        write_timeout: float = WRITE_TIMEOUT_SEC,
        max_backlog: int = MAX_BACKLOG,
    ) -> None:
        if not isinstance(token, str) or not token:
            raise ValueError("the UI bridge needs a non-empty token")
        self.socket_path = Path(socket_path)
        self._on_client_message = on_client_message
        self._token = token.encode("utf-8")
        self._auth_timeout = float(auth_timeout)
        self._write_timeout = float(write_timeout)
        self._max_backlog = max(1, int(max_backlog))
        self._server: asyncio.AbstractServer | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._backlog: list[dict[str, Any]] = []
        self.backlog_dropped = 0  # frames dropped because the backlog was full
        self._connected = LoopEvent()
        self._closed = False
        self._send_lock = LoopLock()
        self._client_tasks: set[asyncio.Task[Any]] = set()
        self.rejected: list[str] = []  # why each refused connection was refused (newest last, bounded)

    @property
    def connected(self) -> bool:
        return self._writer is not None

    async def start(self) -> None:
        ensure_private_socket_dir(self.socket_path.parent)
        remove_stale_socket(self.socket_path)
        self._server = await asyncio.start_unix_server(
            self._on_connect,
            path=str(self.socket_path),
            limit=MAX_UI_LINE_BYTES,
        )
        try:
            os.chmod(self.socket_path, 0o600)
        except OSError:
            pass

    def _reject(self, why: str) -> None:
        self.rejected.append(why)
        del self.rejected[:-32]

    @staticmethod
    async def _drop(writer: asyncio.StreamWriter) -> None:
        try:
            writer.close()
            await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
        except Exception:  # noqa: BLE001
            pass

    async def _on_connect(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._client_tasks.add(task)
        try:
            await self._handle_client(reader, writer)
        finally:
            if task is not None:
                self._client_tasks.discard(task)

    async def _authenticate(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> str:
        """'' when the connection may be served, else why not."""
        if self._closed:
            return "bridge closed"
        if self._writer is not None:
            return "another client is connected"
        try:
            uid = _writer_peer_uid(writer)
        except OSError as exc:
            return f"peer credentials unavailable: {exc}"
        if uid is None:  # F-01: fail closed where the peer's account cannot be verified
            return "peer credentials unavailable"
        if uid != os.getuid():
            return "peer runs as another account"
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=self._auth_timeout)
        except asyncio.TimeoutError:
            return "no auth frame in time"
        except (ValueError, ConnectionError, OSError):
            return "unreadable auth frame"
        try:
            msg = json.loads(raw.decode("utf-8", errors="strict").strip() or "null")
        except ValueError:
            return "malformed auth frame"
        if not isinstance(msg, dict) or msg.get("type") != "auth":
            return "first frame is not auth"
        given = msg.get("token")
        if not isinstance(given, str) or not given:
            return "auth token missing"
        try:
            given_bytes = given.encode("utf-8")
        except UnicodeEncodeError:  # a lone surrogate (from a JSON \ud800 escape) is never the token
            return "auth token mismatch"
        if not hmac.compare_digest(given_bytes, self._token):
            return "auth token mismatch"
        if self._closed:
            return "bridge closed"
        if self._writer is not None:
            return "another client is connected"
        return ""

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            why = await self._authenticate(reader, writer)
        except asyncio.CancelledError:
            await self._drop(writer)
            raise
        except Exception as exc:  # noqa: BLE001 - an unexpected error refuses the connection, never leaves it open
            why = f"auth failed: {type(exc).__name__}"
        if why:
            self._reject(why)
            await self._drop(writer)
            return
        # Authenticated: become the one live client and flush buffered startup frames in order
        try:
            why = await self._claim_and_flush(writer)
        except BaseException:
            # F-01: cancelled (bridge.close()) or failed while waiting for the send lock or flushing: the pending
            # connection is closed, never left open
            if self._writer is writer:
                self._writer = None
            await self._drop(writer)
            raise
        if why:
            self._reject(why)
            await self._drop(writer)
            return
        await self._serve(reader, writer)

    async def _claim_and_flush(self, writer: asyncio.StreamWriter) -> str:
        """Claim the single client slot for writer and flush the backlog to it: '' when claimed, else why not."""
        why = ""
        async with self._send_lock:
            # F-01: claim the single client slot atomically: another connection may have authenticated meanwhile;
            # the newcomer is refused and the live client is never replaced or disconnected
            if self._closed or self._writer is not None:
                why = "bridge closed" if self._closed else "another client is connected"
            else:
                self._writer = writer
                self._connected.set()
                pending = list(self._backlog)
                self._backlog.clear()
                dropped, self.backlog_dropped = self.backlog_dropped, 0
                if dropped:
                    pending.append({
                        "type": "system_log",
                        "level": "warn",
                        "text": f"前端连接前缓冲已满，已丢弃 {dropped} 条较新的事件。",
                        "overflow": dropped,
                    })
                for payload in pending:
                    if not await self._write_unlocked(writer, payload):
                        break
        return why

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while not self._closed and self._writer is writer:
                try:
                    raw = await reader.readline()
                except ValueError:
                    # Oversized single line: the reader drops it; carry on with the next frame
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
                if isinstance(msg, dict) and msg.get("type") != "auth":
                    try:
                        res = self._on_client_message(msg)
                        if asyncio.iscoroutine(res):
                            await res
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - one bad frame never ends the session
                        pass
        except (ConnectionError, OSError, asyncio.CancelledError):
            pass
        finally:
            if self._writer is writer:
                self._writer = None
            await self._drop(writer)

    async def _write_unlocked(self, writer: asyncio.StreamWriter, payload: dict[str, Any]) -> bool:
        """Write one frame; a client that fails or does not drain within the write timeout is closed (never waited
        on), so a stalled frontend cannot wedge the host. True when the frame went out."""
        try:
            line = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            writer.write(line)
            await asyncio.wait_for(writer.drain(), timeout=self._write_timeout)
            return True
        except (asyncio.TimeoutError, ConnectionError, OSError, RuntimeError):
            if self._writer is writer:
                self._writer = None
            transport = getattr(writer, "transport", None)
            try:
                if transport is not None:
                    transport.abort()
                else:
                    writer.close()
            except Exception:  # noqa: BLE001
                pass
            return False

    async def send(self, payload: dict[str, Any]) -> None:
        if self._closed:
            return
        async with self._send_lock:
            writer = self._writer
            if writer is None:
                if len(self._backlog) < self._max_backlog:
                    self._backlog.append(payload)
                else:
                    self.backlog_dropped += 1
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
            await self._drop(writer)
        server, self._server = self._server, None
        if server is not None:
            server.close()
        for task in list(self._client_tasks):
            if not task.done() and task is not asyncio.current_task():
                task.cancel()
        if server is not None:
            try:
                await asyncio.wait_for(server.wait_closed(), timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
        unlink_own_socket(self.socket_path)


async def _run_pi_tui_async(
    desk: Desk,
    *,
    provider_name: str = "",
    model: str = "",
    effort: str = "",
    clear_daily: str = "",
    resume_session_id: str = "",
    continue_last: bool = False,
    connect_timeout: float = CONNECT_TIMEOUT_SEC,
    is_tty: Any = None,
    login_runner: Any = None,
    clipboard_probe: Callable[[], Awaitable[bool]] | None = None,
    clipboard_poll_interval: float = CLIPBOARD_POLL_INTERVAL_SEC,
) -> int:
    from .runtime import _classify_turn_error
    from .tui import (
        _handle_slash_command,
        refusal_text,
        _turns_held,
        after_turns_released,
        approval_detail,
        auth_error_notice,
        login_command_text,
        reconnect_report_lines,
        reconnect_while_held,
        sigint_to_login_only,
    )

    tty_check = is_tty or _stdio_is_tty
    run_login_cmd = login_runner or _run_login_process
    probe_clipboard = clipboard_probe or clipboard_has_image_async
    node_bin = shutil.which("node")
    if not node_bin:
        raise PiTuiStartError("node is not installed on PATH")

    loop = asyncio.get_running_loop()
    sock_path = _safe_ui_socket_path(desk.root)
    # F-01: per-launch secret only the spawned frontend learns (via a 0600 file it unlinks), never env or argv
    token = secrets.token_urlsafe(32)
    token_path: Path | None = None
    quit_event = asyncio.Event()
    host_ready = asyncio.Event()
    clipboard_has_image = False
    clipboard_lock = asyncio.Lock()
    prompt_queue: deque[dict[str, Any]] = deque()
    queue_ready = asyncio.Event()
    next_prompt_id = 1
    active_turn: asyncio.Event | None = None  # one per turn, set when it can receive cancellation
    helper_tool_call_ids: set[str] = set()
    host: AntigravityCoordinatorHost | None = None
    start_error = ""
    slash_lock = asyncio.Lock()
    slash_tasks: set[asyncio.Task[Any]] = set()
    control_tasks: set[asyncio.Task[Any]] = set()  # cancel and /cancel
    list_tasks: set[asyncio.Task[Any]] = set()  # list_sessions
    detail_tasks: set[asyncio.Task[Any]] = set()  # approval_detail
    paste_tasks: set[asyncio.Task[Any]] = set()
    overflow_tasks: set[asyncio.Task[Any]] = set()  # at most one "too many session lists" answer in flight
    slash_overflow_tasks: set[asyncio.Task[Any]] = set()  # at most one "too many commands" answer in flight
    tty_suspended = asyncio.Event()  # /login: the frontend has stopped drawing and given the terminal up

    def request_quit() -> None:
        quit_event.set()
        queue_ready.set()

    def queued_items() -> list[dict[str, Any]]:
        return [{"id": item["id"], "preview": one_line_preview(item["text"], 120)} for item in prompt_queue]

    async def send_queue_update() -> None:
        await bridge.send({"type": "queue_update", "count": len(prompt_queue), "items": queued_items()})

    def ui_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
        mode = snap.get("busy_submit_mode")
        return {**snap, "busy_submit_mode": mode if mode in BUSY_SUBMIT_MODES else "steer",
                "clipboard_has_image": clipboard_has_image}

    def _status_payload() -> dict[str, Any]:
        snap = ui_snapshot(host.status_snapshot() if host is not None else {})
        return {
            "type": "status",
            # the host follows a web rename live (sync_desk_settings); before it is up, the launch's own name
            "desk_name": live_name if isinstance(live_name := getattr(host, "desk_name", ""), str) and live_name
            else desk_name,
            "snapshot": snap,
            "serve_summary": _serve_summary(desk),
            "models": host.available_models() if host is not None else [],
            "efforts": host.available_efforts() if host is not None else [],
            "queued_prompts": len(prompt_queue),
            "queued_items": queued_items(),
        }

    async def run_login() -> None:
        """/login: the frontend gives the terminal up, agy's sign-in runs on it, the frontend always gets it back;
        a successful sign-in reconnects at once, a failed one leaves the live session as it is."""
        assert host is not None
        cmd_text = login_command_text(host)
        if not tty_check():
            await bridge.send({"type": "system_log", "level": "warn",
                               "text": f"这里不是交互式终端，无法直接登录。请在终端运行：{cmd_text}\n"
                                       "登录完成后在此输入 /reconnect，协调席、分类器和助手进程会切换到新账号"
                                       "（待投递的收件箱通知会保留）。"})
            return
        code: int | None = None
        failure = ""
        res: dict[str, Any] | None = None
        try:
            # no turn, keepalive ping or inbox delivery while the login owns the terminal, nor before its reconnect
            async with _turns_held(host) as held:
                tty_suspended.clear()
                try:
                    await bridge.send({"type": "suspend_tty"})
                    try:
                        await asyncio.wait_for(tty_suspended.wait(), timeout=TTY_SUSPEND_TIMEOUT_SEC)
                    except asyncio.TimeoutError:
                        failure = (f"前端没有交出终端，未运行登录。请在另一个终端运行：{cmd_text}，"
                                   "然后在此输入 /reconnect。")
                    else:
                        try:
                            with sigint_to_login_only():
                                code = int(await run_login_cmd(host.login_command(), env=host.env,
                                                               cwd=str(desk.root)))
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:  # noqa: BLE001
                            failure = f"登录命令未能运行（{exc}），当前会话保持不变。"
                finally:
                    await bridge.send({"type": "resume_tty"})
                if not failure and code == 0:
                    # turns stay held: a prompt or inbox turn queued meanwhile runs only on the reloaded account
                    await bridge.send({"type": "system_log", "text": "登录成功，正在重新连接协调席、分类器和助手进程…"})
                    res = await reconnect_while_held(host, held, try_resume=True)
        finally:
            after_turns_released(host, wake_inbox=bool(res and res.get("ok")))
            await bridge.send(_status_payload())  # busy again false once the hold is released
        if failure:
            await bridge.send({"type": "system_log", "level": "error", "text": failure})
            return
        if code != 0:
            await bridge.send({"type": "system_log", "level": "error",
                               "text": f"登录未完成（退出码 {code}），当前会话保持不变。可再次输入 /login，"
                                       "或在其他终端登录后输入 /reconnect。"})
            return
        await bridge.send({"type": "command_result", "text": "\n".join(reconnect_report_lines(res or {}))})

    async def run_slash(line: str) -> None:
        # A02: one slash command at a time, off the NDJSON reader, so cancel and quit frames are read meanwhile
        async with slash_lock:
            if quit_event.is_set() or host is None:
                return
            lines_out: list[str] = []
            try:
                if line.split(None, 1)[0].lower() == "/login":
                    await run_login()
                    should_exit = False
                else:
                    # pi-tui renders structured resume and handoff events itself.
                    should_exit = await _handle_slash_command(host, line, lines_out.append, resume_recap=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                lines_out.append(f"[error] {exc}")
                should_exit = False
            if lines_out:
                await bridge.send({"type": "command_result", "text": "\n".join(lines_out)})
            await bridge.send(_status_payload())
            if should_exit:
                request_quit()

    def dispatch_slash(line: str) -> asyncio.Task[Any] | None:
        if len(slash_tasks) >= MAX_PENDING_SLASH:
            return None
        task = asyncio.create_task(run_slash(line))
        slash_tasks.add(task)
        task.add_done_callback(slash_tasks.discard)
        return task

    async def cancel_turn(steered_turn: asyncio.Event | None) -> None:
        if host is None:
            return
        if steered_turn is not None:
            # The frontend can steer while its dequeue/turn_start frame is still draining.
            # Let this prompt reach the host before sending its cancel, and never cancel a successor.
            while not steered_turn.is_set():
                await steered_turn.wait()
            if active_turn is not steered_turn:
                return
        try:
            await host.cancel_turn()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            await bridge.send({"type": "system_log", "level": "error", "text": f"取消当前轮次失败：{exc}"})
            return
        text = "已请求中断当前轮次，优先处理新指引。" if steered_turn is not None else "已请求取消当前轮次。"
        await bridge.send({"type": "system_log", "level": "warn", "text": text})

    async def refresh_clipboard_image() -> None:
        nonlocal clipboard_has_image
        async with clipboard_lock:
            if quit_event.is_set():
                return
            try:
                has_image = bool(await probe_clipboard())
            except Exception:  # a failed probe hides the hint and lets polling continue
                has_image = False
            if has_image != clipboard_has_image and not quit_event.is_set():
                clipboard_has_image = has_image
                await bridge.send(_status_payload())

    async def poll_clipboard() -> None:
        await host_ready.wait()
        while not quit_event.is_set():
            await refresh_clipboard_image()
            await asyncio.sleep(clipboard_poll_interval)

    async def paste_image() -> None:
        path, reason = await capture_clipboard_image_async(desk)
        if path is None:
            await bridge.send({"type": "system_log", "level": "warn", "text": reason})
        else:
            await bridge.send({"type": "insert_text", "text": str(path)})
            await bridge.send({"type": "system_log", "text": f"已插入剪贴板图片路径：{path.name}"})
        await refresh_clipboard_image()

    async def send_sessions_list() -> None:
        sessions: list[dict[str, Any]] = []
        if host_ready.is_set() and host is not None:
            try:
                sessions = await host.list_resumable_sessions()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                await bridge.send({"type": "system_log", "level": "warn", "text": f"无法列出会话：{exc}"})
        await bridge.send({"type": "sessions_list", "sessions": sessions})

    async def send_approval_detail(identifier: str) -> None:
        # the approve picker's confirmation view: the text /approval <id> prints, or ok false when no such challenge
        text = approval_detail(host, identifier) if host_ready.is_set() and host is not None else None
        await bridge.send({"type": "approval_detail", "id": identifier, "ok": text is not None, "text": text or ""})

    def spawn_tracked(coro: Any, bucket: set[asyncio.Task[Any]], cap: int) -> asyncio.Task[Any] | None:
        # A02: cancel and list_sessions run off the NDJSON reader as tracked tasks, so a quit frame behind a slow
        # one is read (and sets quit_event) at once; teardown cancels whatever is still running
        if len(bucket) >= cap:
            coro.close()
            return None
        task = asyncio.create_task(coro)
        bucket.add(task)
        task.add_done_callback(bucket.discard)
        return task

    def spawn_cancel(steered_turn: asyncio.Event | None = None) -> asyncio.Task[Any] | None:
        # A02: cancels have their own set, so pending session lists can never crowd one out; with MAX_PENDING_CONTROL
        # cancels already in flight the newest of them stands for this one (cancel_turn is idempotent)
        task = spawn_tracked(cancel_turn(steered_turn), control_tasks, MAX_PENDING_CONTROL)
        if task is None and control_tasks:
            task = next(iter(control_tasks))
        return task

    async def sessions_list_full() -> None:
        await bridge.send({"type": "system_log", "level": "warn",
                           "text": f"会话列表请求过多（{MAX_PENDING_LISTS} 条进行中），请稍后重试。"})
        await bridge.send({"type": "sessions_list", "sessions": []})

    async def slash_queue_full() -> None:
        await bridge.send({
            "type": "system_log",
            "level": "warn",
            "text": f"等待执行的命令已达上限（{MAX_PENDING_SLASH} 条），本条未执行。",
        })

    def new_prompt_item(text: str) -> dict[str, Any]:
        nonlocal next_prompt_id
        item = {"id": next_prompt_id, "text": text}
        next_prompt_id += 1
        return item

    async def enqueue(text: str, *, steer: bool, front: bool = False) -> bool:
        if not text.strip():  # blank: nothing to send; otherwise the text is kept as written
            return False
        if len(prompt_queue) >= MAX_QUEUED_PROMPTS:
            await bridge.send({"type": "system_log", "level": "warn",
                               "text": f"排队的请求已达上限（{MAX_QUEUED_PROMPTS} 条），本条未发送，请稍后重试。"})
            return False
        item = new_prompt_item(text)
        if front or steer:
            prompt_queue.appendleft(item)
        else:
            prompt_queue.append(item)
        if steer and not front and active_turn is not None:
            spawn_cancel(active_turn)
        queue_ready.set()
        await send_queue_update()
        return True

    async def steer_prompt(text: str, *, cancel: bool) -> None:
        if not text.strip():
            return
        if not cancel and active_turn is not None and host is not None:
            queue_steer = getattr(host, "queue_midturn_steer", None)
            res = queue_steer(text) if queue_steer is not None else {}
            if res.get("queued") is True:
                await bridge.send({"type": "steer_pending", "count": res["pending"],
                                   "preview": one_line_preview(text, 120)})
                await bridge.send(_status_payload())
                return
            if res.get("origin") == "hansa_untrusted":
                if await enqueue(text, steer=False, front=True):
                    await bridge.send({"type": "system_log", "text":
                                       "当前正在处理后台通知，已排至队首将在本轮结束后立即执行；如需立即中断请用 /steer --cancel。"})
                return
            if res.get("origin") == "principal":
                await bridge.send({"type": "system_log", "level": "warn", "text": f"未能引导当前轮次：{res['reason']}"})
                return
        await enqueue(text, steer=cancel or active_turn is not None)

    async def busy_submit_command(mode: Any, *, report: bool = False) -> None:
        if not host_ready.is_set() or host is None:
            if not report:
                await bridge.send(_status_payload())
            text = "协调席仍在连接中，请稍候…"
        elif report:
            current = ui_snapshot(host.status_snapshot())["busy_submit_mode"]
            label = "排队" if current == "queue" else "引导"
            text = f"当前输入模式：{label}（{current}）。"
        else:
            res = host.set_busy_submit_mode(mode, persist=True)
            await bridge.send(_status_payload())
            if res["ok"]:
                label = "排队" if res["mode"] == "queue" else "引导"
                text = f"输入模式已切换为{label}（{res['mode']}）。"
                if res["warning"]:
                    text += f" 本次会话已生效，保存失败：{res['warning']}"
            else:
                text = res["error"]
        await bridge.send({"type": "command_result", "text": text})

    async def queue_add(text: str) -> None:
        if text.strip():
            await enqueue(text, steer=False)
        else:
            await bridge.send({"type": "command_result", "text": _QUEUE_USAGE})

    async def clear_queue() -> None:
        prompt_queue.clear()
        await send_queue_update()

    async def change_queued_item(action: str, selector: Any, *, by_id: bool = False, steer: bool = False) -> None:
        position = -1
        if type(selector) is int and selector > 0:
            if by_id:
                position = next((i for i, item in enumerate(prompt_queue) if item["id"] == selector), -1)
            elif selector <= len(prompt_queue):
                position = selector - 1
        if position < 0:
            if by_id:
                error = "找不到指定 ID 对应的排队请求。"
            elif not prompt_queue:
                error = "排队为空，没有可选的编号。"
            else:
                error = f"无效的排队编号：请输入 1 到 {len(prompt_queue)} 之间的整数。"
            await bridge.send({"type": "command_result", "text": error})
            return

        item = prompt_queue[position]
        del prompt_queue[position]
        if action == "top":
            prompt_queue.appendleft(item)
            if steer and active_turn is not None:
                spawn_cancel(active_turn)
        await send_queue_update()
        if action == "edit":
            await bridge.send({"type": "queue_popped", **item})

    async def on_client_message(msg: dict[str, Any]) -> asyncio.Task[Any] | None:
        mtype = str(msg.get("type") or "")
        if mtype == "quit":
            request_quit()
            return None
        if mtype == "tty_suspended":
            tty_suspended.set()  # /login waits for this; set at once, never behind another frame's work
            return None
        if mtype == "cancel":
            return spawn_cancel()
        if mtype == "prompt":
            text = str(msg.get("text") or "")
            if add := _QUEUE_ADD.match(text):
                await queue_add(text[add.end():])
            else:
                await enqueue(text.strip(), steer=False)
            return None
        if mtype == "steer":
            await steer_prompt(str(msg.get("text") or ""), cancel=msg.get("cancel") is True)
            return None
        if mtype == "set_busy_submit_mode":
            await busy_submit_command(msg.get("mode"))
            return None
        if mtype == "pop_queued":
            item = prompt_queue.pop() if prompt_queue else {"id": 0, "text": ""}
            await send_queue_update()
            await bridge.send({"type": "queue_popped", **item})
            return None
        if mtype == "clear_queue":
            await clear_queue()
            return None
        if mtype in ("queue_drop", "queue_edit", "queue_top"):
            by_id = "id" in msg
            await change_queued_item(mtype.removeprefix("queue_"), msg.get("id" if by_id else "index"),
                                     by_id=by_id, steer=msg.get("steer") is True)
            return None
        if mtype == "paste_image":
            return spawn_tracked(paste_image(), paste_tasks, 1)
        if mtype == "list_sessions":
            task = spawn_tracked(send_sessions_list(), list_tasks, MAX_PENDING_LISTS)
            if task is None:
                # A02: the overflow answer is written off the reader too (a stalled write never holds up a buffered
                # cancel or quit); one in flight answers every overflowing request meanwhile
                task = spawn_tracked(sessions_list_full(), overflow_tasks, 1)
                if task is None and overflow_tasks:
                    task = next(iter(overflow_tasks))
            return task
        if mtype == "approval_detail":
            identifier = msg.get("id")
            if not isinstance(identifier, str) or not identifier:
                return None
            # off the reader, like the session list; with MAX_PENDING_LISTS in flight the request is dropped and the
            # picker keeps waiting (it grants nothing without the text)
            return spawn_tracked(send_approval_detail(identifier), detail_tasks, MAX_PENDING_LISTS)
        if mtype == "slash":
            raw_line = str(msg.get("line") or "")
            line = raw_line.strip()
            if not line:
                return None
            parts = line.split(None, 1)
            cmd = parts[0].lower()
            arg = parts[1] if len(parts) > 1 else ""
            if cmd in ("/quit", "/exit"):
                request_quit()
                return None
            if cmd == "/paste-image":
                return spawn_tracked(paste_image(), paste_tasks, 1)
            if cmd == "/mode":
                await busy_submit_command(arg, report=not arg)
                return None
            if cmd == "/steer":
                action, *value = arg.split(None, 1) or [""]
                if action.lower() == "mode":
                    await busy_submit_command(value[0] if value else "", report=not value)
                    return None
                text = steer_argument(raw_line)
                flag = _STEER_CANCEL.match(text)
                await steer_prompt(text[flag.end():] if flag else text, cancel=flag is not None)
                return None
            if cmd == "/queue":
                if add := _QUEUE_ADD.match(raw_line):
                    await queue_add(raw_line[add.end():])
                    return None
                action, *index_arg = arg.lower().split(None, 1) or [""]
                if action == "clear" and not index_arg:
                    await clear_queue()
                elif not action:
                    lines = [f"排队的请求（{len(prompt_queue)} 条）"]
                    lines.extend(f"#{item['id']} {item['preview']}" for item in queued_items())
                    await bridge.send({"type": "command_result", "text": "\n".join(lines)})
                elif action in ("drop", "edit", "top", "steer"):
                    index = None
                    if index_arg and re.fullmatch(r"[+-]?[0-9]+", index_arg[0]):
                        try:
                            index = int(index_arg[0])
                        except ValueError:
                            pass  # larger than Python's integer string conversion limit
                    await change_queued_item("top" if action == "steer" else action, index, steer=action == "steer")
                else:
                    await bridge.send({"type": "command_result", "text": _QUEUE_USAGE})
                return None
            if not host_ready.is_set() or host is None:
                await bridge.send({"type": "system_log", "level": "warn", "text": "协调席仍在连接中，请稍候…"})
                return None
            if cmd == "/cancel":
                return spawn_cancel()
            task = dispatch_slash(line)
            if task is None:
                # t0107.1: the overflow warning is written off the reader too (a stalled write never holds up a
                # buffered cancel or quit); one in flight answers every overflowing command meanwhile
                task = spawn_tracked(slash_queue_full(), slash_overflow_tasks, 1)
                if task is None and slash_overflow_tasks:
                    task = next(iter(slash_overflow_tasks))
            return task
        return None

    bridge = UIBridgeServer(sock_path, on_client_message=on_client_message, token=token)
    await bridge.start()

    desk_settings = desk.settings()
    desk_name = str(desk_settings.get("desk_name") or "").strip() or desk.root.name

    async def on_host_event(ev: dict[str, Any]) -> None:
        nonlocal active_turn
        etype = str(ev.get("type") or "")
        if etype == "status":
            await bridge.send(_status_payload())
            return
        if etype == "turn_start":
            turn = active_turn or asyncio.Event()
            active_turn = turn
            turn.clear()
            try:
                await bridge.send(ev)
            finally:
                turn.set()
            return
        if etype == "turn_end":
            active_turn = None
            helper_tool_call_ids.clear()
            undrained = host.drain_undrained_steers() if host is not None else []
            # These steers were already accepted. Preserve them even if the regular queue is full.
            items = [new_prompt_item(text) for text in undrained]
            prompt_queue.extendleft(reversed(items))
        helper_finished = False
        if ev.get("role") == "coordinator" and (call_id := str(ev.get("tool_call_id") or "")):
            if etype == "tool_call" and "hansa_helper" in str(ev.get("name") or "").lower():
                helper_tool_call_ids.add(call_id)
            elif (
                etype == "tool_call_update"
                and call_id in helper_tool_call_ids
                and ev.get("status") in ("completed", "failed", "error", "cancelled", "canceled")
            ):
                helper_tool_call_ids.discard(call_id)
                helper_finished = True
        await bridge.send(ev)
        if etype == "turn_end":
            if undrained:
                await send_queue_update()
            queue_ready.set()  # a queued prompt may have been waiting behind an inbox turn
        if helper_finished or etype in (
            "turn_end",
            "steer_injected",
            "helper_started",
            "helper_done",
            "usage_update",
            "config_update",
            "auto_approve_decision",
            "approval_alert",
            "approval_challenge",
            "approval_lockdown",
            "stall_warning",
            "stall_timeout",
            "keepalive_update",
            "session_resumed",
            "session_handoff",
            "auth_reloaded",
        ):
            await bridge.send(_status_payload())

    async def prompt_worker() -> None:
        nonlocal active_turn
        await host_ready.wait()
        while not quit_event.is_set():
            if not prompt_queue or active_turn is not None:
                queue_ready.clear()
                await queue_ready.wait()
                continue
            item = prompt_queue.popleft()
            turn = active_turn = asyncio.Event()
            try:
                await send_queue_update()
                if host is None or quit_event.is_set():
                    break
                turn.set()
                await host.send_prompt(item["text"], origin="principal")
            except asyncio.CancelledError:
                if quit_event.is_set():
                    raise
            except Exception as exc:  # noqa: BLE001
                await bridge.send({"type": "system_log", "level": "error", "text": f"请求失败: {exc}"})
                kind = str(getattr(host, "_last_turn_error_kind", "") or "") or _classify_turn_error(exc)
                if notice := auth_error_notice(kind):
                    # quota / sign-in / billing: say how to switch accounts (the frontend shows it once per turn)
                    await bridge.send({"type": "auth_notice", "error_kind": kind, "text": notice})
                await bridge.send(_status_payload())
            finally:
                turn.set()
                if active_turn is turn:
                    active_turn = None

    async def status_pusher() -> None:
        await host_ready.wait()
        assert host is not None
        while not quit_event.is_set():
            await asyncio.sleep(STATUS_INTERVAL_SEC)
            if quit_event.is_set():
                break
            # Web settings take effect live: the host applies what changed (its notices reach the frontend as
            # system_log events) before this tick's status, so the status already shows the result. A busy turn
            # never blocks this: the host queues a model/effort change until the turn ends.
            sync = getattr(host, "sync_desk_settings", None)
            if sync is not None:
                try:
                    await sync()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - a failed sync never stops status updates
                    pass
            await bridge.send(_status_payload())

    async def start_host() -> None:
        nonlocal host, start_error
        try:
            h = AntigravityCoordinatorHost(
                desk,
                provider_name=provider_name,
                model_override=model,
                effort_override=effort,
                clear_daily=clear_daily,
                on_event=on_host_event,
                resume_session_id=resume_session_id,
                continue_last=continue_last,
            )
            host = h
            snap = await h.start()
        except asyncio.CancelledError:
            raise
        except SystemExit as exc:
            # a refused start (policy file, hooks.json, the hook check): its own message, once, on the frontend and
            # on the terminal after it closes, with no traceback; the launch exits 1
            refusal = refusal_text(exc)
            start_error = refusal.removeprefix("hansa: ")
            await bridge.send({"type": "system_log", "level": "error", "text": refusal})
            request_quit()
            return
        except Exception as exc:  # noqa: BLE001
            # A05: a host that cannot start ends the launch (non-zero) and closes the frontend: no live empty pane
            start_error = f"无法启动 Antigravity ACP 协调席：{exc}"
            await bridge.send({"type": "system_log", "level": "error", "text": start_error})
            request_quit()
            return
        host_ready.set()
        await bridge.send({
            "type": "init",
            "desk_name": desk_name,
            "desk_root": str(desk.root),
            "lanes": _desk_lanes_summary(desk),
            "snapshot": ui_snapshot(snap),
            "serve_summary": _serve_summary(desk),
            "models": h.available_models(),
            "efforts": h.available_efforts(),
            # A startup handoff already reached the frontend in its own labeled frame.
            "replayed_messages": [] if getattr(h, "startup_handoff", False) else list(h.replayed_history),
        })

    # Forward SIGTERM / SIGHUP (tmux pane closed) cleanly so the terminal is restored and the host closed
    handled_signals: list[int] = []
    for signum in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
        if signum is None:
            continue
        try:
            loop.add_signal_handler(signum, request_quit)
            handled_signals.append(signum)
        except (NotImplementedError, RuntimeError, ValueError):
            pass

    node_proc: asyncio.subprocess.Process | None = None
    tasks: list[asyncio.Task[Any]] = []
    proc_wait_task: asyncio.Task[Any] | None = None
    exit_code = 0
    try:
        await bridge.send({
            "type": "boot",
            "desk_name": desk_name,
            "desk_root": str(desk.root),
            "lanes": _desk_lanes_summary(desk),
            "serve_summary": _serve_summary(desk),
        })
        token_path = write_private_token_file(_token_file_path(sock_path), token)
        node_proc = await asyncio.create_subprocess_exec(
            node_bin,
            str(PI_TUI_ENTRY),
            "--socket",
            str(sock_path),
            "--token-file",
            str(token_path),
            cwd=str(desk.root),
        )
        proc_wait_task = asyncio.create_task(node_proc.wait())
        quit_wait_task = asyncio.create_task(quit_event.wait())
        connect_task = asyncio.create_task(bridge.wait_connected(timeout=connect_timeout))
        tasks += [proc_wait_task, quit_wait_task, connect_task]

        # A05: the frontend must connect and authenticate before the host starts; early exit or timeout surfaces
        done, _ = await asyncio.wait(
            {proc_wait_task, quit_wait_task, connect_task}, return_when=asyncio.FIRST_COMPLETED
        )
        connected = connect_task.done() and not connect_task.cancelled() and connect_task.result()
        remove_token_file(token_path)  # the frontend has read (and unlinked) it, or never will
        if not connected:
            if proc_wait_task in done:
                code = int(proc_wait_task.result() or 0)
                raise PiTuiStartError(f"pi-tui exited with code {code} before connecting", exit_code=code or 1)
            if connect_task in done:
                raise PiTuiStartError(f"pi-tui did not connect within {connect_timeout:g}s")
            return 0  # SIGTERM / SIGHUP before the frontend came up

        tasks += [
            asyncio.create_task(start_host()),
            asyncio.create_task(prompt_worker()),
            asyncio.create_task(status_pusher()),
        ]
        if clipboard_poll_interval > 0:
            tasks.append(asyncio.create_task(poll_clipboard()))
        done, _ = await asyncio.wait({proc_wait_task, quit_wait_task}, return_when=asyncio.FIRST_COMPLETED)
        if quit_wait_task in done and node_proc.returncode is None:
            await bridge.send({"type": "shutdown"})
            # shield: a timed-out wait must not cancel proc_wait_task, which the terminate fallback awaits again
            wait_exit = asyncio.shield(proc_wait_task)
            try:
                exit_code = int(await asyncio.wait_for(wait_exit, timeout=SHUTDOWN_GRACE_SEC) or 0)
            except asyncio.TimeoutError:
                try:
                    node_proc.terminate()
                except ProcessLookupError:
                    pass
                try:
                    exit_code = int(await asyncio.wait_for(asyncio.shield(proc_wait_task),
                                                           timeout=SHUTDOWN_GRACE_SEC) or 0)
                except asyncio.TimeoutError:
                    try:
                        node_proc.kill()
                    except ProcessLookupError:
                        pass
                    exit_code = 0
        elif proc_wait_task in done:
            exit_code = int(proc_wait_task.result() or 0)
        if start_error:
            exit_code = exit_code or 1
    finally:
        request_quit()
        remove_token_file(token_path)
        pending = [*tasks, *slash_tasks, *control_tasks, *list_tasks, *detail_tasks, *paste_tasks,
                   *overflow_tasks, *slash_overflow_tasks]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if node_proc is not None and node_proc.returncode is None:
            try:
                node_proc.terminate()
                await asyncio.wait_for(node_proc.wait(), timeout=SHUTDOWN_GRACE_SEC)
            except Exception:  # noqa: BLE001
                try:
                    node_proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        await bridge.close()
        if host is not None:
            await host.close()
        for signum in handled_signals:
            try:
                loop.remove_signal_handler(signum)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
    if start_error:
        print(f"hansa: {start_error}", file=sys.stderr)
    return exit_code


def run_pi_tui(
    desk: Desk,
    *,
    provider_name: str = "",
    model: str = "",
    effort: str = "",
    clear_daily: str = "",
    resume_session_id: str = "",
    continue_last: bool = False,
    clipboard_probe: Callable[[], Awaitable[bool]] | None = None,
    clipboard_poll_interval: float = CLIPBOARD_POLL_INTERVAL_SEC,
) -> int:
    """Launch the MIT `@earendil-works/pi-tui` frontend backed by `AntigravityCoordinatorHost`.

    Raises PiTuiStartError when the frontend never connected, so the caller can fall back to another UI."""
    return asyncio.run(
        _run_pi_tui_async(
            desk,
            provider_name=provider_name,
            model=model,
            effort=effort,
            clear_daily=clear_daily,
            resume_session_id=resume_session_id,
            continue_last=continue_last,
            clipboard_probe=clipboard_probe,
            clipboard_poll_interval=clipboard_poll_interval,
        )
    )
