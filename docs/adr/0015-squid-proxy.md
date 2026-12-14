# ADR 0015: Squid as the egress proxy

- Status: accepted (Phase 5) · Spec: D15

## Context
Allowlist mode needs a forward proxy that understands `CONNECT`, filters by
domain *and* by resolved IP, and logs what it refuses.

## Options
Write our own (risky: proxies are full of edge cases), Envoy (powerful, heavy
configuration), tinyproxy (thin ACLs), **Squid** (mature, `dstdomain`/`dst` ACLs,
`CONNECT` handling built in).

## Decision
Squid 6.12 on Alpine 3.21 (`proxy/`), running as the unprivileged `squid` user with
a read-only root filesystem, no capabilities and `no-new-privileges`. The config
(`proxy/squid.conf`), evaluated top to bottom:

1. `deny !Safe_ports` (only 80, 443), `deny CONNECT !SSL_ports` (CONNECT only to 443);
2. `deny !allowed_domains`, where `allowed_domains` is `dstdomain -n`: names are
   compared as text, **never resolved**. A name we will not allow is refused before
   any DNS lookup, so the proxy's resolver cannot be used to smuggle data out in
   DNS queries (`secret.attacker.example`). A request by IP address never matches;
3. `deny private_dst`: an allowlisted name that resolves to a private, loopback,
   link-local (metadata `169.254.169.254`), CGNAT or "this network" address is
   refused (DNS rebinding);
4. `allow allowed_domains`, then `deny all`.

The allowlist comes from `SAFERUN_EGRESS_ALLOWLIST` (default
`pypi.org,files.pythonhosted.org`). The entrypoint accepts only entries made of
`a-z 0-9 . -`, so the variable cannot inject Squid directives. Access log goes to
stdout (`docker logs saferun-proxy`); denied requests appear as `TCP_DENIED/403`.
No caching, `via off`, `forwarded_for delete`.

## Consequences
- Smoke test before wiring: `pypi.org` tunnelled (`TCP_TUNNEL/200`), while
  `example.com`, `169.254.169.254`, `pypi.org:8080` and a non-allowlisted name were
  each refused with 403. The attack suite asserts the same through the API and
  checks the log lines.
- "No DNS lookup for refused names" follows from the ACL order and `-n` (Squid's
  documented semantics). It was not verified with a packet capture.
- Squid allows plain HTTP (port 80) to allowlisted domains too. PyPI is HTTPS
  anyway.
