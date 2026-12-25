# `pf-svc-user` test matrix

This matrix is the release evidence. PostgreSQL integration tests use
`PF_SVC_USER_DATABASE_URL` when it is set. Otherwise `tests/conftest.py` starts a disposable
PostgreSQL container (Docker required) and creates the `USR_` schema by replaying the `pf-db`
migrations that own it (0026 and 0030; `PF_DB_PATH`, default `../pf-db`). If neither is available the
integration tests are skipped and `make test-cov` fails its 100% coverage gate.

| Category | Coverage | Test location |
|---|---|---|
| Unit | trusted user-context validation and stable `401` error | `tests/test_unit.py` |
| Repository | JIT lifecycle, workspace CRUD/archival, invitation persistence, outbox retry | `tests/test_persistence_integration.py`, `tests/test_persistence_branches_integration.py` |
| Routes | every route's success body and stable `404`/`403`/`409` error mapping | `tests/test_api_routes.py` |
| Infrastructure | database URL handling, request-scoped sessions, Identity Platform client, outbox job and emergency-disable edge cases | `tests/test_infrastructure_unit.py` |
| API | health, introspection, confirmation, auth-time, deactivation, reactivation absence | `tests/test_api.py` |
| Concurrency | outbox single-claim and concurrent membership changes | `tests/test_persistence_integration.py` |
| Contract | OpenAPI approved paths, no user-search/reactivation, public health response | `tests/test_contract.py` |
| Proxy caller | in-code proxy-identity check (`X-PF-Proxy-Token`): every route rejects missing, invalid, unverified and non-proxy tokens with stable codes and no repository call; invalid configuration returns `503`; `/docs`, `/redoc`, `/openapi.json` and `/health` variants need the token; 10 s clock skew, 5 s bounded certificate fetch, class-name-only verifier-bug log; a forged `X-PF-Auth-Time` deactivation from a non-proxy caller leaves the user `ACTIVE` | `tests/contract/test_proxy_caller_contract.py` |
| Self-deactivation | recent auth, stale auth rejection, member ownership preservation, sole-admin rejection, outbox | `tests/test_api.py`, `tests/test_persistence_integration.py` |
| Admin transfer | successor transfer across multiple workspaces and stable transfer-required rejection | `tests/test_persistence_integration.py` |
| Emergency-disable maps | rejected incomplete, empty, inactive, non-member, departed-member, and unknown-user successor maps roll back every change (user, memberships, workspaces, outbox); extra map entries for unaffected workspaces are ignored; distinct/repeated successors, sole-member archival, idempotent re-disable, and post-operation member/administrator invariants; the target named as its own successor is rejected with `SUCCESSOR_IS_TARGET` and rolls back every change | `tests/test_emergency_maps_integration.py` |
| Workspace cardinality | zero-workspace users (JIT, empty list, self-deactivation, empty-map disable), five-plus workspaces (exact listing, ID order, per-workspace isolation of leave/archive/demote), sole member and sole administrator exits, multi-administrator demote/leave/remove/promote | `tests/test_workspace_cardinality_integration.py` |
| Invitation lifecycle | seven-day expiry, expired-token rejection without membership, accepted-token single use (including after leaving), archived-workspace rejection leaving the row untouched, pending tokens dead after archival, archival revoking `PENDING` invitations (idempotent on repeat), lazy `EXPIRED` marking on acceptance with a response identical to an unknown token, re-invite after `EXPIRED`/`REVOKED`/`ACCEPTED`, supersede of a valid `PENDING` invitation (old token dead, one `PENDING`), and concurrent creates for one pair. Requires `pf-db` migration `0030` | `tests/test_invitation_lifecycle_integration.py` |
| Workspace lifecycle | create, first admin, membership, archive, invitation, leave, promote/demote/remove invariants | `tests/test_persistence_integration.py` |

## Reproducible commands

```bash
make check                                                    # all CI quality gates
make test-cov                                                 # tests with the 100% coverage gate
PF_SVC_USER_DATABASE_URL=postgresql+asyncpg://... make test   # use an existing database
```

The local PostgreSQL validation for the current slice passed all API and integration
scenarios, including self-deactivation and concurrent workspace invariants. The non-PostgreSQL
command remains useful for fast unit/API/contract checks and reports integration skips explicitly;
it is not treated as equivalent to the database-backed run.
