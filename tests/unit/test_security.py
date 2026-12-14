"""API key generation/hashing, auth cache, blob store keys."""

from __future__ import annotations

import time
import uuid
from pathlib import Path

import pytest

from saferun.api.auth import parse_bearer
from saferun.api.auth_cache import AuthCache, KeyInfo
from saferun.security import display_prefix, generate_api_key, hash_api_key, tokens_equal
from saferun.storage.blobstore import LocalBlobStore, new_blob_key


def test_keys_are_random_prefixed_and_hashed() -> None:
    a, b = generate_api_key(), generate_api_key()
    assert a != b and a.startswith("sr_") and len(a) > 40
    assert hash_api_key(a) == hash_api_key(a) != hash_api_key(b)
    assert len(hash_api_key(a)) == 64  # sha256 hex
    assert display_prefix(a) == a[:8]
    assert a not in hash_api_key(a)


def test_tokens_equal() -> None:
    assert tokens_equal("abc", "abc") and not tokens_equal("abc", "abd")


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("Bearer sr_x", "sr_x"),
        ("bearer  sr_y ", "sr_y"),
        ("Basic abc", None),
        ("Bearer ", None),
        (None, None),
    ],
)
def test_parse_bearer(header: str | None, expected: str | None) -> None:
    assert parse_bearer(header) == expected


def test_auth_cache_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = AuthCache(ttl_seconds=30)
    info = KeyInfo(id=uuid.uuid4(), name="n", prefix="p", rate_per_minute=1, max_concurrent=1)
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now)
    cache.put("h", info)
    assert cache.get("h") == info
    monkeypatch.setattr(time, "monotonic", lambda: now + 31)
    assert cache.get("h") is None


async def test_blobstore_roundtrip(tmp_path: Path) -> None:
    store = LocalBlobStore(str(tmp_path))
    run_id = uuid.uuid4()
    key = new_blob_key(run_id, "out")
    await store.put(key, b"hello" * 100_000)
    assert await store.get(key) == b"hello" * 100_000
    streamed = b"".join([c async for c in store.stream(key)])
    assert streamed == b"hello" * 100_000
    await store.delete_prefix(f"runs/{run_id}")
    assert not (tmp_path / "runs" / str(run_id)).exists()


@pytest.mark.parametrize("key", ["../etc/passwd", "/abs", "runs/../../x", "UPPER", ""])
async def test_blobstore_rejects_bad_keys(tmp_path: Path, key: str) -> None:
    with pytest.raises(ValueError):
        await LocalBlobStore(str(tmp_path)).put(key, b"x")
