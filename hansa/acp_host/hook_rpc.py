"""Local 0600 Unix Domain Socket RPC server inside the Hansa ACP Host.

Serves the agent-facing control planes on a per-process private socket:
1. `pre_tool_use`: invoked by `hook_shim.py` from coordinator and helper `agy acp` processes.
   Its socket path is exported to every agent process (and so to their child shells), so it
   only ever answers policy decisions.
2. `helper_call`: invoked by `helper_mcp.py` stdio MCP proxy to dispatch pseudo-subagents. It is
   registered with a per-launch random token that only the helper MCP server's own environment
   carries (never the agent's or its shells'), and a request without that token is rejected.

Principal-only controls (challenge approval, status, challenge listing) are never served here:
the TUI calls the host in-process (`approve_challenge_once`).
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import stat
from pathlib import Path
from typing import Any, Awaitable, Callable

HandlerFn = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
MAX_RPC_LINE_BYTES = 4 * 1024 * 1024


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
        except Exception as exc:  # noqa: BLE001
            resp = {"error": f"{type(exc).__name__}: {exc}"}
        try:
            writer.write((json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
