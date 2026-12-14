# ADR 0014: Network `none` by default, `allowlist` through a proxy

- Status: accepted (Phase 5) · Spec: D14

## Context
Most agent code (data analysis, charts) needs no internet. Some does: mostly
`pip install`. Open internet access turns a sandbox into a launch pad (scanning,
spam, exfiltration, attacks on cloud metadata or internal services).

## Options
- Always give internet access: simplest, unsafe.
- iptables rules per sandbox: fragile, host-specific, needs root on the host.
- TLS-intercepting proxy (mitmproxy): needs a fake CA inside every sandbox.
- A **shared** sandbox network: sandboxes could talk to each other.
- **No network by default; opt-in `allowlist` mode through a forward proxy on a
  network of its own per run.**

## Decision
- `network: "none"` (default): Docker `network_mode=none`. The sandbox only has
  loopback (attack 11 asserts the interface list is `['lo']`).
- `network: "allowlist"`: for each run the worker creates `saferun-run-<id>`
  (`internal=True`, no host address, ADR 0035), connects the proxy to it, and
  creates the sandbox on it with `HTTP(S)_PROXY=http://<proxy IP on that
  network>:3128` (an IP, because DNS does not work inside gVisor, ADR 0037), empty
  `NO_PROXY` and `PYTHONPATH=/workspace/.deps`. Afterwards (also in `finally`, and
  by the reaper as a backstop) the sandbox is destroyed, the proxy disconnected and
  the network removed.
- The proxy sees the domain in the `CONNECT host:443` line, so it can enforce a
  domain allowlist without breaking TLS.
- At most `ALLOWLIST_MAX_CONCURRENT` allowlist runs at once (Redis semaphore whose
  entries expire, so a crashed worker cannot leak a slot). Each run creates a
  network, and Docker has a limited pool of subnets.

## Consequences
- Verified on runc (attacks 12–16): no route out except the proxy; no external DNS
  inside the sandbox (so no DNS exfiltration from it); metadata IP refused;
  non-allowlisted domains refused and logged; `pip install six` works.
- Allowlist runs are always cold (no pool), plus network setup: seconds more
  than a `none` run. It is opt-in.
- Retrying an allowlist run after a worker crash (ADR 0009) may repeat outbound
  requests, but only to allowlisted package hosts.
