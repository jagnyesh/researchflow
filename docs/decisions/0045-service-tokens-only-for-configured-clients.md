---
sprint: null
date: 2026-12-09
status: accepted
supersedes: []
superseded_by: null
related: [0009-sprint-6-1-split-human-agent-auth.md]
---

# Service tokens go only to configured clients, and production needs a real signing secret (#233)

**Problem.** [ADR 0009](0009-sprint-6-1-split-human-agent-auth.md) gave agent routes (`/a2a`, `/mcp`) their own service token, issued by `POST /a2a/token`. That endpoint accepted any caller whose `client_id` equaled its `client_secret`, a demo check, and it needs no login. Any network caller could mint a service token and read or write `/mcp/context`. The signing secret also fell back to `devsecret`, and nothing refused that default in production.

**Decision.** The owner chose this over unmounting `/a2a` and `/mcp` on 2026-12-09.

- **Clients come from configuration.** `A2A_CLIENTS` lists `client_id:client_secret` pairs, comma-separated. A secret may contain `:`, and if an id is listed twice the last entry wins. `/a2a/token` issues a token only for a listed pair, compared in constant time. With the variable unset, every caller gets a 401. Nothing in `app/` or `scripts/` calls `/a2a/token` today, so no deployment needs a client until one is added.
- **Production refuses a weak signing secret.** With `ENVIRONMENT=production`, signing or verifying a service token raises when `A2A_JWT_SECRET` is unset or `devsecret`. The check runs on every sign and verify, so every entry point is gated, and the FastAPI lifespan also runs it at startup. This is the #279 pattern for `JWT_SECRET_KEY`.
- **A token needs a usable `sub` and an `exp`.** `verify_service_token` returns `None` for a token whose `sub` is missing, blank or not a string, whose `exp` is missing, or whose `exp`, `nbf` or `iat` is null.

**Not decided here.** Per-client scopes, secret rotation and hashed secrets at rest. A token stays valid until its `exp` (one hour) even after its client leaves `A2A_CLIENTS`, because verification checks the signature, not the current client list. ADR 0009's split of human and agent auth is unchanged.
