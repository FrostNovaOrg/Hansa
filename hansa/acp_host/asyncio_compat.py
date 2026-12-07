"""Defer asyncio primitives that require a current event loop at construction on Python 3.9."""
from __future__ import annotations

import asyncio


class LoopLock:
    """Use one asyncio lock at a time, creating it on the loop that first acquires it."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock: asyncio.Lock | None = None

    async def acquire(self) -> bool:
        loop = asyncio.get_running_loop()
        lock = self._lock
        if lock is None or self._loop is not loop:
            self._lock = lock = asyncio.Lock()
            self._loop = loop
        return await lock.acquire()

    def release(self) -> None:
        if self._lock is None:
            raise RuntimeError("Lock is not acquired")
        self._lock.release()

    def locked(self) -> bool:
        lock = self._lock
        loop = self._loop
        return lock is not None and loop is not None and not loop.is_closed() and lock.locked()

    def can_acquire_immediately(self) -> bool:
        """Follow asyncio.Lock's fast path, including waiters that have already been woken."""
        if self.locked():
            return False
        if self._loop is None or self._loop.is_closed():
            return True
        waiters = getattr(self._lock, "_waiters", None)
        return not waiters or all(waiter.cancelled() for waiter in waiters)

    async def __aenter__(self) -> None:
        await self.acquire()

    async def __aexit__(self, *exc_info: object) -> None:
        self.release()


class LoopEvent:
    """An asyncio event whose flag can be set or cleared before entering a loop."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._event: asyncio.Event | None = None
        self._set = False

    def is_set(self) -> bool:
        return self._set

    def set(self) -> None:
        self._set = True
        event = self._event
        loop = self._loop
        if event is not None and loop is not None and not loop.is_closed():
            event.set()

    def clear(self) -> None:
        self._set = False
        if self._event is not None:
            self._event.clear()

    async def wait(self) -> bool:
        loop = asyncio.get_running_loop()
        event = self._event
        if event is None or self._loop is not loop:
            self._event = event = asyncio.Event()
            self._loop = loop
            if self._set:
                event.set()
        return await event.wait()
