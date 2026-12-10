"""Local 0600 Unix Domain Socket RPC server inside the Hansa ACP Host.

Serves the agent-facing control planes on a per-process private socket:
1. `pre_tool_use`: invoked by `hook_shim.py` from coordinator and helper `agy acp` processes.
   Its socket path is exported to every agent process (and so to their child shells), so it
   only ever answers policy decisions.
   `pre_invocation`: invoked by `hook_shim.py` before every coordinator model call; it only drains mid-turn
   guidance the principal queued in-process (fail-open).
   `memory_checkpoint`: sent by the project-memory Stop hook before it continues a principal turn with a
   checkpoint; the host then judges the rest of that turn as the memory flush. It can only narrow a turn.
2. `helper_call`: invoked by `helper_mcp.py` stdio MCP proxy to dispatch pseudo-subagents. It is
   registered with a per-launch random token that only the helper MCP server's own environment
   carries (never the agent's or its shells'), and a request without that token is rejected.

Principal-only controls (challenge approval, status, challenge listing) are never served here:
the TUI calls the host in-process (`approve_challenge_once`).

Delivery confirmation: while a socket request is being served, `current_delivery()` returns that request's
`Delivery` (its start time on the monotonic clock, and on_sent / on_failed callbacks). The server calls the
on_sent callbacks only after the reply was written, drained and the socket closed without error, and the
on_failed callbacks when the handler raised or the write, drain or close failed (the peer already gave up and
closed). Both run after the socket is closed, so no callback delays the client's EOF. A handler called directly (not over a socket)
sees no Delivery, so it commits at once. HandlerFn keeps its signature.
"""
from __future__ import annotations

import asyncio
import contextvars
import hmac
import json
import os
import stat
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

HandlerFn = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
MAX_RPC_LINE_BYTES = 4 * 1024 * 1024


class Delivery:
    """One socket request's delivery state: when it was accepted, and what to run once the reply is (not) sent."""

    def __init__(self, started: Optional[float] = None) -> None:
        self.started = time.monotonic() if started is None else started
        self._on_sent: list[Callable[[], None]] = []
        self._on_failed: list[Callable[[], None]] = []

    def elapsed(self) -> float:
        return time.monotonic() - self.started

    def on_sent(self, fn: Callable[[], None]) -> None:
        self._on_sent.append(fn)

    def on_failed(self, fn: Callable[[], None]) -> None:
        self._on_failed.append(fn)

    def _run(self, sent: bool) -> None:
        fns = self._on_sent if sent else self._on_failed
        self._on_sent, self._on_failed = [], []  # each request settles once
        for fn in fns:
            try:
                fn()
            except Exception:  # noqa: BLE001 - a callback failure never breaks the server
                pass

    def settle_sent(self) -> None:
        self._run(True)

    def settle_failed(self) -> None:
        self._run(False)


_CURRENT_DELIVERY: contextvars.ContextVar[Optional[Delivery]] = contextvars.ContextVar(
    "hansa_hook_rpc_delivery", default=None)


def current_delivery() -> Optional[Delivery]:
    """The Delivery of the socket request being served in this task, or None (a direct in-process call)."""
    return _CURRENT_DELIVERY.get()


def ensure_private_socket_dir(directory: Path) -> Path:
    """Make (or keep) a socket's folder only this account can open: a real directory (not a symlink) owned by
    this uid with mode 0700. Raises OSError when it is not one and cannot be made one."""
    d = Path(directory)
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    except FileNotFoundError:
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(d)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise OSError(f"socket folder {d} is not a real directory")
    if st.st_uid != os.getuid():
        raise OSError(f"socket folder {d} is not owned by this account")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(d, 0o700)
        st = os.lstat(d)
        if stat.S_IMODE(st.st_mode) != 0o700 or st.st_uid != os.getuid() or not stat.S_ISDIR(st.st_mode):
            raise OSError(f"socket folder {d} could not be made private (0700)")
    return d


def remove_stale_socket(path: Path) -> None:
    """Unlink path only when it is a socket (a stale one of an earlier process); never a file, folder or link.
    Raises FileExistsError when something other than a socket is there."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(st.st_mode):
        raise FileExistsError(f"{path} exists and is not a socket; refusing to replace it")
    os.unlink(path)


def unlink_own_socket(path: Path) -> None:
    """At close: remove path when it is still a socket; anything else put there is left alone."""
    try:
        if stat.S_ISSOCK(os.lstat(path).st_mode):
            os.unlink(path)
    except OSError:
        pass


class HookRPCServer:
    """Asyncio AF_UNIX JSON-line RPC server bound at 0600 in a private (0700, owner-checked) folder."""

    def __init__(self, socket_path: Path) -> None:
        self.socket_path = Path(socket_path)
        self._handlers: dict[str, HandlerFn] = {}
        self._tokens: dict[str, str] = {}
        self._server: asyncio.AbstractServer | None = None

    def register(self, event: str, handler: HandlerFn, *, token: str | None = None) -> None:
        """Serve event with handler. With token, a request must carry exactly that `token` or it is rejected."""
        self._handlers[event] = handler
        if token is not None:
            if not token:
                raise ValueError("an RPC token must not be empty")
            self._tokens[event] = token
        else:
            self._tokens.pop(event, None)

    def _authorized(self, event: str, req: dict[str, Any]) -> bool:
        need = self._tokens.get(event)
        if need is None:
            return True
        given = req.get("token")
        return isinstance(given, str) and hmac.compare_digest(given.encode("utf-8"), need.encode("utf-8"))

    async def start(self) -> Path:
        ensure_private_socket_dir(self.socket_path.parent)
        remove_stale_socket(self.socket_path)
        self._server = await asyncio.start_unix_server(
            self._handle_client,
            path=str(self.socket_path),
            limit=MAX_RPC_LINE_BYTES,
        )
        try:
            os.chmod(self.socket_path, 0o600)
        except OSError:
            pass
        return self.socket_path

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        unlink_own_socket(self.socket_path)

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        delivery = Delivery()
        ctx_token = _CURRENT_DELIVERY.set(delivery)
        handler_ok = False
        try:
            # readline() loops over socket chunks until '\n' or EOF (respecting server limit=MAX_RPC_LINE_BYTES),
            # avoiding macOS AF_UNIX 8 KB partial-read truncation on large payloads.
            raw = await asyncio.wait_for(reader.readline(), timeout=10.0)
            text = raw.decode("utf-8", errors="replace").strip()
            if not text:
                resp: dict[str, Any] = {"error": "empty request"}
            else:
                req = json.loads(text)
                event = str(req.get("event") or "") if isinstance(req, dict) else ""
                handler = self._handlers.get(event)
                if handler is None:
                    resp = {"error": f"unknown event: {event}"}
                elif not self._authorized(event, req):
                    resp = {"ok": False, "error": f"unauthorized: {event} needs the host's token"}
                else:
                    resp = await handler(req)
                    handler_ok = True
        except Exception as exc:  # noqa: BLE001
            resp = {"error": f"{type(exc).__name__}: {exc}"}
        finally:
            _CURRENT_DELIVERY.reset(ctx_token)
        sent = False
        closed = False
        try:
            writer.write((json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
            await writer.drain()
            # drain() returns while up to 64 KiB may still sit in the transport's buffer: only a close that flushes
            # it without a socket error (BrokenPipeError, ConnectionResetError, ...) proves the reply went out
            closed = True
            writer.close()
            await writer.wait_closed()
            sent = True
        except Exception:
            pass
        finally:
            if not closed:
                # close first: the shim sees EOF as soon as the reply is out, so no settle callback (a status-file
                # write, say) can hold the shim past its own deadline
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
            # two-phase delivery, strictly after the socket is closed: on_sent only once the reply was written,
            # drained and closed without error; otherwise (the peer timed out and closed, the handler failed, or
            # this task was cancelled) on_failed
            if sent and handler_ok:
                delivery.settle_sent()
            else:
                delivery.settle_failed()
