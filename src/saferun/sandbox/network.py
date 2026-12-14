"""Per-run networks for ``allowlist`` mode (SPEC 8.11, ADRs 0014, 0032, 0035).

Each allowlist run gets its own Docker network, so sandboxes never share one
(no sandbox-to-sandbox traffic, even within one tenant). The network is:

* ``internal=True``: Docker adds no route out of it; the only way out is the
  proxy, which is connected to it as a second network;
* created with ``com.docker.network.bridge.inhibit_ipv4``: the host's bridge gets
  **no IP address** on it, so a sandbox cannot reach services on the host
  through the gateway address (attack 16, ADR 0035);
* labelled ``saferun=1`` so the reaper can find leftovers.

Lifecycle: create network -> connect proxy -> create sandbox on it -> run ->
destroy sandbox -> disconnect proxy -> remove network. The last two also happen in
``finally`` and, as a backstop, in the reaper.

Sandboxes get the proxy's **IP address** on their network, not its name. Docker's
embedded DNS (127.0.0.11) works through iptables rules in the container's network
namespace, which gVisor's own network stack does not use, so under ``runsc`` the
name did not resolve and allowlist runs had no way out at all. With the address,
the sandbox needs no DNS: the proxy resolves the allowed names itself.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from dataclasses import dataclass
from typing import Any

import anyio
import docker
from docker.errors import APIError, NotFound

from saferun.logging import get_logger
from saferun.sandbox.runtime import SandboxError

log = get_logger(__name__)

NETWORK_PREFIX = "saferun-run-"
NETWORK_OPTIONS = {"com.docker.network.bridge.inhibit_ipv4": "true"}


def network_name(run_id: uuid.UUID) -> str:
    return f"{NETWORK_PREFIX}{run_id.hex[:12]}"


@dataclass(frozen=True)
class RunNetwork:
    name: str
    proxy_ip: str  # the proxy's address on this network (sandboxes use it directly)


def proxy_ip_on(network_attrs: dict[str, Any], proxy_container: str) -> str | None:
    """The proxy's IPv4 address in a network's inspect data, or None."""
    for entry in (network_attrs.get("Containers") or {}).values():
        if entry.get("Name") == proxy_container:
            addr = str(entry.get("IPv4Address") or "").split("/")[0]
            return addr or None
    return None


def proxy_env(proxy_url: str) -> dict[str, str]:
    """Environment that sends a sandbox's HTTP(S) traffic through the proxy.

    Both spellings, because tools disagree (curl reads lower case, others upper).
    ``NO_PROXY`` is empty: nothing may bypass the proxy. ``PYTHONPATH`` lets code
    import packages installed with ``pip install --target /workspace/.deps``.
    """
    return {
        "HTTP_PROXY": proxy_url,
        "HTTPS_PROXY": proxy_url,
        "http_proxy": proxy_url,
        "https_proxy": proxy_url,
        "NO_PROXY": "",
        "no_proxy": "",
        "PYTHONPATH": "/workspace/.deps",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_NO_CACHE_DIR": "1",
    }


class NetworkManager:
    def __init__(self, client: docker.DockerClient, proxy_container: str) -> None:
        self.client = client
        self.proxy_container = proxy_container

    # --------------------------------------------------------------- per run
    def _create_sync(self, name: str, labels: dict[str, str]) -> str:
        net = self.client.networks.create(
            name,
            driver="bridge",
            internal=True,
            options=NETWORK_OPTIONS,
            labels={"saferun": "1", **labels},
        )
        try:
            net.connect(self.proxy_container)
            net.reload()
            ip = proxy_ip_on(net.attrs, self.proxy_container)
            if ip is None:
                raise SandboxError("network_setup_failed", "the proxy got no address on " + name)
        except Exception:
            with contextlib.suppress(NotFound, APIError):
                net.disconnect(self.proxy_container, force=True)
            net.remove()
            raise
        return ip

    async def create(self, run_id: uuid.UUID, worker_id: str) -> RunNetwork:
        name = network_name(run_id)
        labels = {
            "saferun.kind": "run-network",
            "saferun.run_id": str(run_id),
            "saferun.worker": worker_id,
            "saferun.created_at": str(int(time.time())),
        }
        try:
            ip = await anyio.to_thread.run_sync(self._create_sync, name, labels)
        except NotFound as exc:
            raise SandboxError(
                "proxy_unavailable", f"egress proxy {self.proxy_container!r} not found"
            ) from exc
        except APIError as exc:
            raise SandboxError("network_setup_failed", str(exc)[:500]) from exc
        return RunNetwork(name=name, proxy_ip=ip)

    def _remove_sync(self, name: str) -> None:
        try:
            net = self.client.networks.get(name)
        except NotFound:
            return
        net.reload()
        for cid in list((net.attrs.get("Containers") or {}).keys()):
            with contextlib.suppress(NotFound, APIError):
                net.disconnect(cid, force=True)
        with contextlib.suppress(NotFound):
            net.remove()

    async def remove(self, name: str) -> None:
        """Disconnect everything (the proxy) and remove the network. Never raises."""
        try:
            await anyio.to_thread.run_sync(self._remove_sync, name)
        except Exception as exc:  # the reaper retries
            log.warning("network_remove_failed", network=name, error=str(exc))

    # ------------------------------------------------------------- inventory
    def _list_sync(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for net in self.client.networks.list(filters={"label": "saferun=1"}):
            net.reload()  # list() does not include attached containers
            if (net.name or "").startswith(NETWORK_PREFIX):
                out.append(net.attrs)
        return out

    async def list_run_networks(self) -> list[dict[str, Any]]:
        return await anyio.to_thread.run_sync(self._list_sync)
