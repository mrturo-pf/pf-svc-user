# `pf-svc-user` test matrix

This matrix is the release evidence for IMP-022. PostgreSQL integration tests require
`PF_SVC_USER_DATABASE_URL`; without it they are skipped by the repository's integration guard.

| Category | Coverage | Test location |
|---|---|---|
| Unit | trusted user-context validation and stable `401` error | `tests/test_unit.py` |
| Repository | JIT lifecycle, workspace CRUD/archival, invitation persistence, outbox retry | `tests/test_persistence_integration.py` |
| API | health, introspection, confirmation, auth-time, deactivation, reactivation absence | `tests/test_api.py` |
| Concurrency | outbox single-claim and concurrent membership changes | `tests/test_persistence_integration.py` |
| Contract | OpenAPI approved paths, no user-search/reactivation, public health response | `tests/test_contract.py` |
| Self-deactivation | recent auth, stale auth rejection, member ownership preservation, sole-admin rejection, outbox | `tests/test_api.py`, `tests/test_persistence_integration.py` |
| Admin transfer | successor transfer across multiple workspaces and stable transfer-required rejection | `tests/test_persistence_integration.py` |
| Workspace lifecycle | create, first admin, membership, archive, invitation, leave, promote/demote/remove invariants | `tests/test_persistence_integration.py` |

## Reproducible commands

```bash
uv run ruff check .
uv run pytest -q
PF_SVC_USER_DATABASE_URL=postgresql+asyncpg://... uv run pytest -q
```

The local PostgreSQL validation for the current IMP-022 slice passed all API and integration
scenarios, including self-deactivation and concurrent workspace invariants. The non-PostgreSQL
command remains useful for fast unit/API/contract checks and reports integration skips explicitly;
it is not treated as equivalent to the database-backed run.
