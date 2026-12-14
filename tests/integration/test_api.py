"""End-to-end API flows against a running stack (Phase 2 acceptance)."""

from __future__ import annotations

import hashlib
import uuid

import httpx
import pytest

from tests.conftest import API_URL, SafeRunClient, b64, create_key, revoke_key

pytestmark = pytest.mark.integration


def test_hello_world_wait_true(api: SafeRunClient) -> None:
    r = api.post_run("print('hello api')", wait=True)
    assert r.status_code == 200, r.text
    run = r.json()
    assert run["status"] == "succeeded" and run["exit_code"] == 0
    assert run["stdout"] == "hello api\n"
    assert run["runtime"] in ("runc", "runsc") and run["network"] == "none"
    t = run["timings_ms"]
    assert t["total"] >= t["exec"] > 0 and t["queue_wait"] is not None
    assert run["start_kind"] in ("warm", "cold")


def test_wait_false_returns_202_then_poll(api: SafeRunClient) -> None:
    r = api.post_run("import time\ntime.sleep(1)\nprint('done')")
    assert r.status_code == 202
    body = r.json()
    assert body["status"] == "queued" and set(body) == {"run_id", "status"}
    final = api.wait(body["run_id"])
    assert final["status"] == "succeeded" and final["stdout"] == "done\n"


def test_input_and_output_files_and_download(api: SafeRunClient) -> None:
    code = (
        "import pandas as pd, matplotlib.pyplot as plt\n"
        "df = pd.read_csv('data/sales.csv')\n"
        "df.plot(x='month', y='revenue'); plt.savefig('out/chart.png')\n"
        "df.to_csv('out/copy.csv', index=False)\n"
        "print(int(df.revenue.sum()))\n"
    )
    csv = b"month,revenue\n1,10\n2,20\n3,30\n"
    run = api.run(code, files={"data/sales.csv": csv}, timeout_s=30)
    assert run["status"] == "succeeded", run["stderr"]
    assert run["stdout"].strip() == "60"
    files = {f["path"]: f for f in run["output_files"]}
    assert set(files) == {"chart.png", "copy.csv"}

    r = api.http.get(f"/v1/runs/{run['run_id']}/files/chart.png")
    assert r.status_code == 200
    assert r.content.startswith(b"\x89PNG")
    assert hashlib.sha256(r.content).hexdigest() == files["chart.png"]["sha256"]
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"].startswith("attachment;")
    assert r.headers["x-content-type-options"] == "nosniff"

    assert api.http.get(f"/v1/runs/{run['run_id']}/files/missing.txt").status_code == 404
    bad = api.http.get(f"/v1/runs/{run['run_id']}/files/..%2F..%2Fetc%2Fpasswd")
    assert bad.status_code in (400, 404)


def test_idempotency_key_returns_same_run(api: SafeRunClient) -> None:
    idem = f"idem-{uuid.uuid4()}"
    r1 = api.post_run("print('once')", wait=True, headers={"Idempotency-Key": idem})
    r2 = api.post_run("print('once')", wait=True, headers={"Idempotency-Key": idem})
    assert r1.json()["run_id"] == r2.json()["run_id"]
    assert r2.headers.get("idempotent-replayed") == "true"
    assert r2.json()["attempt"] == 1  # executed exactly once


def test_idempotency_key_reuse_with_other_code_is_409(api: SafeRunClient) -> None:
    idem = f"idem-{uuid.uuid4()}"
    assert api.post_run("print(1)", headers={"Idempotency-Key": idem}).status_code == 202
    r = api.post_run("print(2)", headers={"Idempotency-Key": idem})
    assert r.status_code == 409 and r.json()["error"]["code"] == "idempotency_key_reused"


def test_other_tenant_cannot_see_run(api: SafeRunClient, other_api: SafeRunClient) -> None:
    run = api.run("open('out/secret.txt','w').write('tenant A')")
    rid = run["run_id"]
    assert other_api.http.get(f"/v1/runs/{rid}").status_code == 404
    assert other_api.http.get(f"/v1/runs/{rid}/files/secret.txt").status_code == 404
    assert other_api.http.post(f"/v1/runs/{rid}/cancel").status_code == 404


def test_revoked_key_is_rejected(api_up: None) -> None:
    c = create_key("to-revoke")
    assert c.http.get(f"/v1/runs/{uuid.uuid4()}").status_code == 404  # key works
    assert revoke_key(c.key_id).status_code == 200
    r = c.http.get(f"/v1/runs/{uuid.uuid4()}")
    assert r.status_code == 401  # this API process cleared its cache on revoke
    c.close()


def test_path_traversal_rejected(api: SafeRunClient) -> None:
    """Attack 20 through the live API."""
    r = api.post_run("print(1)", files=[{"path": "../../etc/x", "content_b64": b64(b"x")}])
    assert r.status_code == 400 and r.json()["error"]["code"] == "validation_error"


def test_huge_input_rejected(api: SafeRunClient) -> None:
    """Attack 21 through the live API: 50 MB body."""
    payload = (
        b'{"code":"print(1)","files":[{"path":"a","content_b64":"'
        + b"A" * (50 * 1024 * 1024)
        + b'"}]}'
    )
    r = api.http.post("/v1/runs", content=payload, headers={"content-type": "application/json"})
    assert r.status_code == 413


def test_docs_and_health(api_up: None) -> None:
    assert httpx.get(f"{API_URL}/docs").status_code == 200
    spec = httpx.get(f"{API_URL}/openapi.json").json()
    assert "/v1/runs" in spec["paths"] and "/v1/runs/{run_id}/files/{path}" in spec["paths"]
    assert httpx.get(f"{API_URL}/healthz").json() == {"status": "ok"}
    ready = httpx.get(f"{API_URL}/readyz").json()
    assert ready["status"] == "ready"
