# ADR 0035: Per-run networks give the host no address

- Status: accepted (Phase 5) · New decision while building (attack 16)

## Context
An `internal: true` Docker network has no route to the outside, but the host's
bridge still has an address on it (the subnet's gateway, e.g. `172.19.0.1`). A
probe from a sandbox showed the host **answering** there: connections to closed
ports were *refused* (a reset from the host's TCP stack), not dropped. Our own
services are published on `127.0.0.1` only, so nothing was reachable on this
machine. But on a Linux host, any service listening on `0.0.0.0` (sshd, a database,
another app) would be reachable from an allowlist sandbox through that address.
SPEC 9.3 row 16 says: if reaching the gateway works, stop, document and mitigate.

## Options
- iptables `INPUT` rules dropping traffic from `saferun-run-*` bridges: needs root
  on the host, differs per distribution, and must be kept in sync with dynamic
  bridges.
- **Create the network with `com.docker.network.bridge.inhibit_ipv4=true`**, so the
  bridge gets no IPv4 address and the host is simply not on the network.

## Decision
Every run network is created with `internal=True` and
`options={"com.docker.network.bridge.inhibit_ipv4": "true"}`
(`sandbox/network.py`). Probe result with it: the only reachable address on the
subnet is the proxy; the former gateway address no longer exists. Resolving the
proxy by name still works on runc (Docker's embedded DNS lives inside each
container's namespace, not on the bridge). Sandboxes are given the proxy's IP
anyway, because the embedded DNS is unreachable under gVisor (ADR 0037).

## Consequences
- Attack 16 (`tests/attacks/test_attacks.py`) scans the gateway and the `.1` of
  every attached subnet, plus the service host names, on the usual ports, in both
  modes, and expects nothing open.
- The host also cannot reach sandboxes on that network, which it never needs to.
- Relies on a Docker bridge driver option; documented in SETUP.md as a requirement.
