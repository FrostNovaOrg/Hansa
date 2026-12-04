"""Hansa notify.py compatible Unix Domain Socket inbox bridge for the ACP Host.

Listens on a private 0600 AF_UNIX socket using the exact 1-line NDJSON frame that
`hansa/notify.py::post()` sends:
    {"type": "user", "message": {"role": "user", "content": "[hansa] desk ..."}}

Messages are queued and delivered to the Antigravity coordinator ONLY when the coordinator
is idle and has no pending human permission prompts, and are strictly tagged with
`turn_origin="hansa_untrusted"` so the auto-approval engine never treats untrusted worker
output as Principal authorization.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable


MAX_INBOX_BYTES = 1024 * 1024


@dataclass
class InboxMessage:
    content: str
    received_at: float = field(default_factory=time.time)
    origin: str = "hansa_untrusted"
    raw_type: str = "user"


class InboxBridge:
    """Receives Hansa follower notifications over AF_UNIX and queues them safely for ACP delivery."""

    def __init__(
        self,
        socket_path: Path,
        *,
        on_message: Callable[[InboxMessage], Awaitable[None]] | None = None,
    ) -> None:
        self.socket_path = Path(socket_path)
        self._on_message = on_message
        self._queue: asyncio.Queue[InboxMessage] = asyncio.Queue()
        self._server: asyncio.AbstractServer | None = None
        self.received_count = 0

    @property
    def pending_count(self) -> int:
        return self._queue.qsize()

    def empty(self) -> bool:
        return self._queue.empty()

    async def get(self) -> InboxMessage:
        return await self._queue.get()

    def drain_nowait(self) -> list[InboxMessage]:
        items: list[InboxMessage] = []
        while True:
            try:
                items.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return items

    def coalesce_nowait(self) -> InboxMessage | None:
        """Drain all queued inbox notifications and combine into one untrusted batch message."""
        items = self.drain_nowait()
        if not items:
            return None
        if len(items) == 1:
            return items[0]
        combined = "\n\n".join(item.content for item in items)
        return InboxMessage(content=combined, received_at=items[-1].received_at, origin="hansa_untrusted")

    async def start(self) -> Path:
        self.socket_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(self.socket_path.parent, 0o700)
        except OSError:
            pass
        if self.socket_path.exists() or self.socket_path.is_symlink():
            self.socket_path.unlink()
        self._server = await asyncio.start_unix_server(
            self._handle_conn,
            path=str(self.socket_path),
            limit=MAX_INBOX_BYTES,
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

    async def _handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            # Read complete NDJSON lines across arbitrarily many AF_UNIX chunks (macOS sendspace=8192)
            # up to MAX_INBOX_BYTES and a 10s total connection deadline.
            deadline = time.monotonic() + 10.0
            total_bytes = 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                raw_line = await asyncio.wait_for(reader.readline(), timeout=remaining)
                if not raw_line:
                    break
                total_bytes += len(raw_line)
                if total_bytes > MAX_INBOX_BYTES:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                msg = parse_inbox_line(line)
                if msg is None:
                    continue
                self.received_count += 1
                await self._queue.put(msg)
                if self._on_message is not None:
                    await self._on_message(msg)
        except Exception:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


def parse_inbox_line(line: str) -> InboxMessage | None:
    """Parse one NDJSON frame produced by hansa/notify.py::post()."""
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    msg = obj.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("content"), str):
        content = msg["content"].strip()
    elif isinstance(obj.get("content"), str):
        content = obj["content"].strip()
    else:
        return None
    if not content:
        return None
    return InboxMessage(
        content=content,
        origin="hansa_untrusted",
        raw_type=str(obj.get("type") or "user"),
    )
