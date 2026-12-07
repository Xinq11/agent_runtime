"""Single-consumer live streams. Durable status and messages provide recovery."""
from __future__ import annotations

import asyncio

from agent_runtime.framework.core.contracts import SSEEvent


class RunEventStream:
    def __init__(self, run_id):
        self.run_id = run_id
        self.queue = asyncio.Queue(maxsize=512)
        self.closed = False

    def publish(self, event):
        if self.closed:
            return
        event.run_id = self.run_id
        if self.queue.full():
            self.close()
        else:
            self.queue.put_nowait(event)

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.queue.full():
            self.queue.get_nowait()
        self.queue.put_nowait(None)

    async def subscribe(self):
        try:
            while (event := await self.queue.get()) is not None:
                yield event
        finally:
            self.close()


class RunEventBroker:
    def __init__(self):
        self._streams = {}

    def open(self, run_id):
        prev = self._streams.get(run_id)
        stream = RunEventStream(run_id)
        self._streams[run_id] = stream
        if prev is not None:
            prev.close()
        return stream

    def publish(self, event: SSEEvent):
        stream = self._streams.get(event.run_id)
        if stream:
            stream.publish(event)

    def close(self, run_id, stream=None):
        if stream is not None:
            if self._streams.get(run_id) is stream:
                self._streams.pop(run_id, None)
            stream.close()
            return
        active = self._streams.pop(run_id, None)
        if active:
            active.close()
