"""Phase 7: the API and every worker replica serve Prometheus metrics (SPEC 8.15)."""

from __future__ import annotations

import socket

import httpx
import pytest

from tests.conftest import API_URL, SafeRunClient, create_key

pytestmark = pytest.mark.integration

WORKER_METRICS_PORT = 9101


def metric_value(text: str, series: str) -> float:
    """Value of one exact series line, e.g. 'x_total{reason="rate"}'; 0 if absent."""
    for line in text.splitlines():
        if line.startswith(series + " "):
            return float(line.split()[-1])
    return 0.0


def test_api_metrics_count_rejections(api_up: None) -> None:
    before = metric_value(
        httpx.get(f"{API_URL}/metrics", timeout=10).text,
        'saferun_rate_limited_total{reason="rate"}',
    )
    client = create_key("metrics-rate", rate_per_minute=1, max_concurrent=5)
    try:
        first = client.post_run("print(1)")
        assert first.status_code == 202, first.text
        second = client.post_run("print(2)")
        assert second.status_code == 429 and second.headers.get("Retry-After"), second.text
    finally:
        client.close()
    r = httpx.get(f"{API_URL}/metrics", timeout=10)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    after = metric_value(r.text, 'saferun_rate_limited_total{reason="rate"}')
    assert after >= before + 1, (before, after)


def test_every_worker_replica_serves_metrics(api: SafeRunClient) -> None:
    run = api.run("print('metrics')")
    assert run["status"] == "succeeded", run
    # Docker's DNS returns one address per replica, which is how Prometheus finds them.
    addrs = {
        ai[4][0]
        for ai in socket.getaddrinfo("worker", WORKER_METRICS_PORT, type=socket.SOCK_STREAM)
    }
    assert len(addrs) >= 2, addrs  # compose runs 2 replicas
    texts = [httpx.get(f"http://{a}:{WORKER_METRICS_PORT}/metrics", timeout=10).text for a in addrs]
    for t in texts:
        assert "saferun_pool_size " in t and "saferun_active_sandboxes " in t
    # The run above finished on one of them. (Label order in the text format is not
    # something to rely on; this client version sorts them.)
    succeeded = [
        line
        for t in texts
        for line in t.splitlines()
        if line.startswith("saferun_runs_total{") and 'status="succeeded"' in line
    ]
    assert succeeded and all(float(line.split()[-1]) >= 1 for line in succeeded), texts[0][:500]
    assert any("saferun_sandbox_start_seconds_bucket{" in t for t in texts)
