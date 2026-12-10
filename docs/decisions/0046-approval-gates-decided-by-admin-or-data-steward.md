---
sprint: null
date: 2026-12-10
status: accepted
supersedes: []
superseded_by: null
related: [0045-service-tokens-only-for-configured-clients.md]
---

# Admins and data stewards decide every approval gate, as themselves (#248)

**Problem.** `POST /approvals/{approval_id}/respond` had no role check, and it recorded the reviewer from the request body's `reviewer` field. Any caller who got past the audit middleware could approve or reject any gate under any name. That decision drives the workflow and lands in the approval's audit record (`reviewed_by`).

**Decision.** The owner chose on 2026-12-09.

- **One role set decides every gate type.** Only `admin` and `data_steward` may decide, the same roles that see every request (`ALL_REQUESTS_ROLES`, #282). Any other role gets 403. A per-gate role map was considered, and was deferred until a gate needs one.
- **The reviewer is the signed-in user.** The route records the token's email as `reviewed_by`. `ApprovalResponse` no longer has a `reviewer` field, so a body that names one gets 422.

**Not decided here.**
- Separation of duties: a data steward could decide an approval on a request they submitted.
- The admin dashboard calls the facade in-process with a typed reviewer name and never goes through this route. That gap belongs to #39 (dashboard auth).
- `POST /approvals/scope-change` and `POST /approvals/check-timeouts` take no user dependency, and scope-change takes `requested_by` from the body.
