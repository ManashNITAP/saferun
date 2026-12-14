# ADR 0017: API keys are random 32-byte tokens stored as SHA-256

- Status: accepted (Phase 2) · Spec: D17

## Context
Clients are programs (agents), not people. They need a simple credential that can
be revoked. A database leak must not reveal usable keys.

## Options considered
- JWTs: self-contained, but hard to revoke before expiry; unnecessary here.
- OAuth: built for delegating user consent; overkill.
- Hashing with bcrypt/argon2: deliberately slow, built for low-entropy passwords.
- **Random 256-bit keys, stored as SHA-256.**

## Decision
`sr_` + 32 random bytes (URL-safe base64). Store `sha256(key)` and the first 8
characters (to recognise a key in a list). The full key is shown once, at creation.
Lookups are cached in memory for 30 s per API process.

## Consequences
- A leaked database gives only hashes; guessing a 2^256 key is impossible, so a
  fast hash is enough and keeps every request cheap.
- Revocation takes effect immediately in the API process that handled it, and
  within 30 s everywhere else (cache TTL); documented.
- The admin API is disabled (503) until `SAFERUN_ADMIN_TOKEN` is set to something
  other than the `change-me` placeholder. Admin tokens are compared in constant time.
