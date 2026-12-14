"""Atomic helpers implemented as Redis Lua scripts.

Why Lua: a rate limiter must *read* the bucket, *refill* it and *take* a token.
Done as three separate commands, two API replicas could read the same state at the
same time and both take "the last" token. Redis runs a Lua script atomically (no
other command runs in between), so read-modify-write is race-free.
"""

from __future__ import annotations

import uuid
from typing import Any

from redis.asyncio import Redis

from saferun.queue import keys

# Token bucket (ADR 0018). Capacity = rate_per_minute tokens; refills continuously
# at rate_per_minute / 60 per second. A request takes one token.
# KEYS[1]=bucket  ARGV[1]=capacity  ARGV[2]=refill per ms  ARGV[3]=now ms ('' = Redis clock)
TOKEN_BUCKET = """
local capacity = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
if not now then
  local t = redis.call('TIME')
  now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
local state = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])
if tokens == nil then
  tokens = capacity
  ts = now
end
tokens = math.min(capacity, tokens + math.max(0, now - ts) * rate)
local allowed = 0
local retry_ms = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
else
  retry_ms = math.ceil((1 - tokens) / rate)
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('PEXPIRE', KEYS[1], math.ceil(capacity / rate) + 1000)
return {allowed, retry_ms}
"""  # noqa: S105 - a Lua script, not a password

# Per-key concurrency: add the run to the key's active set unless it is full.
# KEYS[1]=active set  ARGV[1]=max  ARGV[2]=run id
ACQUIRE_SLOT = """
if redis.call('SISMEMBER', KEYS[1], ARGV[2]) == 1 then return 1 end
if redis.call('SCARD', KEYS[1]) >= tonumber(ARGV[1]) then return 0 end
redis.call('SADD', KEYS[1], ARGV[2])
return 1
"""

# Delete a lock only if we still own it (value matches). Prevents releasing a lock
# that expired and was taken by someone else.
COMPARE_AND_DELETE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end
return 0
"""

# Hold a lock for ``owner``: extend it if we already own it, take it if it is free,
# refuse if someone else holds it. KEYS[1]=lock  ARGV[1]=owner  ARGV[2]=ttl ms
CLAIM_LOCK = """
local v = redis.call('GET', KEYS[1])
if v == ARGV[1] then
  redis.call('PEXPIRE', KEYS[1], ARGV[2])
  return 1
end
if not v then
  redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])
  return 1
end
return 0
"""

# Counting semaphore whose entries expire (crash-safe): members scored by expiry.
# KEYS[1]=zset  ARGV[1]=max  ARGV[2]=member  ARGV[3]=ttl ms
SEMAPHORE_ACQUIRE = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if not redis.call('ZSCORE', KEYS[1], ARGV[2]) and
   redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then
  return 0
end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[3]), ARGV[2])
return 1
"""


class Scripts:
    """Registered scripts for one Redis client (EVALSHA after the first call)."""

    def __init__(self, r: Redis) -> None:
        self.r = r
        self._bucket = r.register_script(TOKEN_BUCKET)
        self._slot = r.register_script(ACQUIRE_SLOT)
        self._cad = r.register_script(COMPARE_AND_DELETE)
        self._claim = r.register_script(CLAIM_LOCK)
        self._sem = r.register_script(SEMAPHORE_ACQUIRE)

    async def take_token(
        self, api_key_id: uuid.UUID | str, rate_per_minute: int, now_ms: int | None = None
    ) -> tuple[bool, int]:
        """Returns (allowed, retry_after_ms)."""
        res: Any = await self._bucket(
            keys=[keys.rate_bucket(api_key_id)],
            args=[rate_per_minute, rate_per_minute / 60_000, "" if now_ms is None else now_ms],
        )
        return bool(int(res[0])), int(res[1])

    async def acquire_slot(
        self, api_key_id: uuid.UUID | str, max_concurrent: int, run_id: uuid.UUID | str
    ) -> bool:
        res: Any = await self._slot(
            keys=[keys.active_runs(api_key_id)], args=[max_concurrent, str(run_id)]
        )
        return bool(int(res))

    async def release_slot(self, api_key_id: uuid.UUID | str, run_id: uuid.UUID | str) -> None:
        await self.r.srem(keys.active_runs(api_key_id), str(run_id))

    async def release_lock(self, key: str, owner: str) -> bool:
        res: Any = await self._cad(keys=[key], args=[owner])
        return bool(int(res))

    async def claim_lock(self, key: str, owner: str, ttl_ms: int) -> bool:
        """Take or extend ``key`` for ``owner``; False if another owner holds it."""
        res: Any = await self._claim(keys=[key], args=[owner, ttl_ms])
        return bool(int(res))

    async def semaphore_acquire(self, key: str, limit: int, member: str, ttl_ms: int) -> bool:
        res: Any = await self._sem(keys=[key], args=[limit, member, ttl_ms])
        return bool(int(res))

    async def semaphore_release(self, key: str, member: str) -> None:
        await self.r.zrem(key, member)
