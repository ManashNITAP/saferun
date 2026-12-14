"""Allowlist networks: sandboxes get the proxy's address, never its name."""

from __future__ import annotations

from saferun.sandbox.network import proxy_env, proxy_ip_on

ATTRS = {
    "Containers": {
        "a1": {"Name": "saferun-run-sandbox", "IPv4Address": "172.20.0.3/16"},
        "b2": {"Name": "saferun-proxy", "IPv4Address": "172.20.0.2/16"},
    }
}


def test_proxy_ip_is_read_from_the_network() -> None:
    assert proxy_ip_on(ATTRS, "saferun-proxy") == "172.20.0.2"


def test_missing_proxy_or_address_gives_none() -> None:
    assert proxy_ip_on(ATTRS, "other-proxy") is None
    assert proxy_ip_on({"Containers": None}, "saferun-proxy") is None
    no_addr = {"Containers": {"b2": {"Name": "saferun-proxy", "IPv4Address": ""}}}
    assert proxy_ip_on(no_addr, "saferun-proxy") is None


def test_proxy_env_points_everything_at_the_proxy() -> None:
    env = proxy_env("http://172.20.0.2:3128")
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        assert env[var] == "http://172.20.0.2:3128"
    assert env["NO_PROXY"] == "" and env["no_proxy"] == ""
