"""Publish live output of a run to a Redis Stream ``run:{id}:log`` (ADR 0016).

Why a stream and not Pub/Sub: Pub/Sub forgets messages nobody is listening to,
so a client that connects late would miss the beginning. A stream *stores* the
chunks (bounded by MAXLEN and a TTL), so a WebSocket can replay from the start and
then follow new chunks.
"""

from __future__ import annotations

import codecs
import uuid

from redis.asyncio import Redis

from saferun.queue import keys
from saferun.sandbox.runtime import StreamName

LOG_MAXLEN = 5000
# Until a run ends, its log carries this safety TTL (longer than any run), so a log
# whose ``end`` event never gets written still disappears eventually.
OPEN_LOG_TTL_S = 3600


class LiveLog:
    """Appends decoded output chunks, then a terminal ``end`` event."""

    def __init__(self, r: Redis, run_id: uuid.UUID, ttl_seconds: int) -> None:
        self.r = r
        self.key = keys.run_log(run_id)
        self.ttl = ttl_seconds
        # Incremental decoders: a multi-byte UTF-8 character split across two
        # chunks is decoded correctly instead of turning into garbage.
        self._decoders = {
            "stdout": codecs.getincrementaldecoder("utf-8")(errors="replace"),
            "stderr": codecs.getincrementaldecoder("utf-8")(errors="replace"),
        }
        self._ttl_set = False

    async def _add(self, fields: dict[str, str]) -> None:
        await self.r.xadd(self.key, fields, maxlen=LOG_MAXLEN, approximate=True)  # type: ignore[arg-type]
        if not self._ttl_set:
            await self.r.expire(self.key, max(OPEN_LOG_TTL_S, self.ttl))
            self._ttl_set = True

    async def chunk(self, stream: StreamName, data: bytes) -> None:
        """``on_chunk`` callback for ``SandboxRuntime.exec``."""
        text = self._decoders[stream].decode(data)
        if text:
            await self._add({"type": stream, "data": text})

    async def end(self, status: str, exit_code: int | None) -> None:
        """Flush decoders, append the terminal event, and start the TTL."""
        for stream, dec in self._decoders.items():
            rest = dec.decode(b"", final=True)
            if rest:
                await self._add({"type": stream, "data": rest})
        await publish_end(self.r, self.key, status, exit_code, self.ttl)


async def publish_end(r: Redis, log_key: str, status: str, exit_code: int | None, ttl: int) -> None:
    """Append ``{"type": "end", ...}`` and expire the log after ``ttl`` seconds."""
    fields = {
        "type": "end",
        "status": status,
        "exit_code": "" if exit_code is None else str(exit_code),
    }
    await r.xadd(log_key, fields, maxlen=LOG_MAXLEN, approximate=True)  # type: ignore[arg-type]
    await r.expire(log_key, ttl)
