"""Process-local admission for expensive runtime work."""

import asyncio
import os
from contextlib import asynccontextmanager


class CapacityExceeded(RuntimeError):
    """The runtime has no free slot for this operation."""


class WorkCapacity:
    def __init__(self, setting: str, default: int, label: str):
        limit = int(os.getenv(setting, str(default)))
        if limit < 1:
            raise ValueError(f"{setting} must be a positive integer")
        self.limit = limit
        self._slots = asyncio.BoundedSemaphore(limit)
        self._message = f"{label}已满，请稍后重试"

    @asynccontextmanager
    async def slot(self, *, wait: bool = False):
        # Only already-accepted recovery work waits. Live callers never enqueue.
        if not wait and self._slots.locked():
            raise CapacityExceeded(self._message)
        await self._slots.acquire()
        transferred = False

        def hold_until_done(task):
            # An SSE response can return (or disconnect) before its worker exits.
            nonlocal transferred
            task.add_done_callback(lambda _: self._slots.release())
            transferred = True

        try:
            yield hold_until_done
        finally:
            if not transferred:
                self._slots.release()
