# ADR 0030: WebSocket auth by header or first message, never the URL

- Status: accepted (Phase 3) · New decision while building

## Context
`WS /v1/runs/{id}/stream` needs the API key. Browsers cannot set custom headers on
a WebSocket, so many services put the token in the query string. URLs, however,
end up in access logs, proxy logs and browser history.

## Decision
Accept the key either as `Authorization: Bearer <key>` (any non-browser client)
or as the first message, `{"type": "auth", "token": "<key>"}`, within 5 s. A
`?token=` in the URL is ignored. Close codes: `4401` (no or bad key), `4404` (run
not found *or owned by another key*: the same answer, so ids cannot be probed).

## Consequences
- Keys never appear in URLs or logs.
- The socket is accepted before authentication, so an unauthenticated client can
  hold a connection for up to 5 s. That is bounded and cheap.
- Integration tests cover header auth, first-message auth, a wrong key (4401), a
  key in the URL (4401 after the 5 s timeout) and another tenant's key (4404).
