"""One place that builds Redis clients, so every component uses the same timeouts.

redis-py 8 sets a default ``socket_timeout`` of 5 s. A blocking command such as
``XREAD BLOCK 5000`` waits on the socket for up to 5 s, so with that default it
fails with ``TimeoutError`` right when it should simply return "nothing new".
Our longest block is ``MAX_BLOCK_MS``; the socket timeout must stay above it.
"""

from __future__ import annotations

from redis.asyncio import Redis

MAX_BLOCK_MS = 5000  # no XREAD/XREADGROUP in SafeRun blocks longer than this
SOCKET_TIMEOUT_S = 15.0  # > MAX_BLOCK_MS, plus room for a slow Redis
CONNECT_TIMEOUT_S = 5.0


def make_redis(url: str) -> Redis:
    return Redis.from_url(
        url,
        decode_responses=True,
        socket_timeout=SOCKET_TIMEOUT_S,
        socket_connect_timeout=CONNECT_TIMEOUT_S,
        health_check_interval=30,
    )
