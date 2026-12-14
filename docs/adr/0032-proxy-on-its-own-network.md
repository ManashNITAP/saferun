# ADR 0032: Egress proxy on its own network

- Status: accepted (Phase 5) · New decision while building

## Context
The proxy must reach the internet, and allowlist sandboxes must reach the proxy.
The simplest compose setup would put the proxy on the same `backend` network as
Postgres, Redis and the API.

## Decision
The proxy (`container_name: saferun-proxy`) joins only a dedicated `egress` bridge
network. It is never on `backend`. Workers connect it to a run's internal network
for the duration of that run, and disconnect it afterwards.

## Consequences
- A sandbox can reach exactly one other container: the proxy. Even if the proxy
  had a bug that let a client choose any destination, Postgres, Redis and the API
  are not on any network the proxy is attached to (and private addresses are
  refused by its ACLs anyway).
- Sandboxes on different runs never share a network. The proxy is attached to
  several run networks at once, but sandboxes have no route between subnets (no
  default gateway on internal networks).
- The fixed container name means one SafeRun stack per Docker host (fine for this
  project; documented).
