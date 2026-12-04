"""Local 0600 Unix Domain Socket RPC server inside the Hansa ACP Host.

Serves three internal control planes on a single per-process private socket:
1. `pre_tool_use`: invoked by `hook_shim.py` from coordinator and helper `agy acp` processes.
2. `helper_call`: invoked by `helper_mcp.py` stdio MCP proxy to dispatch pseudo-subagents.
3. `status` / `challenges` / `approve_challenge`: read-only monitoring & explicit Principal
   one-time challenge approvals for CLI/Web surfaces.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any, Awaitable, Callable

HandlerFn = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
MAX_RPC_LINE_BYTES = 4 * 1024 * 1024


class HookRPCServer:
    """Asyncio AF_UNIX JSON-line RPC server bound at 0600 inside <desk>/.hansa/."""

    def __init__(self, socket_path: Path) -> None:
        self.socket_path = Path(socket_path)
        self._handlers: dict[str, HandlerFn] = {}
        self._server: asyncio.AbstractServer | None = None

    def register(self, event: str, handler: HandlerFn) -> None:
        self._handlers[event] = handler

    async def start(self) -> Path:
        self.socket_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(self.socket_path.parent, 0o700)
        except OSError:
            pass
        if self.socket_path.exists() or self.socket_path.is_symlink():
            self.socket_path.unlink()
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
        try:
            if self.socket_path.exists() or self.socket_path.is_symlink():
                self.socket_path.unlink()
        except OSError:
            pass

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
