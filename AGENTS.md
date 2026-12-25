# AGENTS.md — pf-svc-user

Ecosystem rules are defined once in the root
[`AGENTS.md`](https://github.com/mrturo-pf/pf-base/blob/main/AGENTS.md); this file adds
only what is specific to `pf-svc-user`.

## Scope

`pf-svc-user` owns PF-local user, workspace, membership, invitation, allowlist, and
identity-action outbox behavior. Identity Platform owns authentication and token
verification; this service must never accept a password or invent an identity UID.
It does not own monetary data, reference data, or payroll behavior.

## Architecture

| Module | Responsibility |
| --- | --- |
| `src/user_service/api.py` | FastAPI routes, trusted-context dependency, error mapping |
| `src/user_service/api_types.py` | Request and response models |
| `src/user_service/persistence.py` | PostgreSQL adapter and workspace/membership invariants |
| `src/user_service/database.py` | Engine and session configuration |
| `src/user_service/identity_platform.py` | Identity Platform client used by the outbox |
| `src/user_service/job.py` | Outbox worker entrypoint (`python -m user_service.job`) |
| `src/user_service/emergency_disable.py` | Internal emergency disablement operation |
| `Makefile` | Shared targets from `pf-svc-common` (`make help`) |

## Invariants

- Keep monetary values out of this service; use the `pf-db` `USR_` schema as the
  schema owner.
- Do not add persistence without a matching `pf-db` migration and least-privilege
  runtime role.
- Keep introspection private and callable only by `pf-svc-gateway-proxy` in
  deployment.
- Do not expose user-search or registration-status disclosure endpoints.
- Do not expose emergency disablement or the outbox worker as HTTP endpoints or
  product CLI commands.
- Invitations store only a token digest and return a uniform not-found response for
  unknown, expired, mismatched, or already accepted tokens.
- Production never falls back to an in-memory repository.
- Use explicit domain errors and stable API error codes.

## Contracts

- **HTTP API:** [`docs/api.md`](docs/api.md) is the contract; update it with any route,
  schema, or error change, together with the `pf-postman` collection.
- **Trusted context:** business routes trust only the `X-PF-User-ID` context produced
  by `pf-svc-gateway-proxy`, and the service enforces this in code: middleware in
  `api.py` requires `X-PF-Proxy-Token: Bearer <ID token>` on every route except
  `GET /health` and checks it against the constants `PROXY_SERVICE_ACCOUNT_EMAIL` and
  `PROXY_TOKEN_AUDIENCE` (code constants, no environment variable or disabling flag). Two more constants tune the verification:
  `PROXY_CLOCK_SKEW_SECONDS = 10` (token clock tolerance) and
  `PROXY_CERT_FETCH_TIMEOUT_SECONDS = 5` (Google certificate fetch timeout).
  Changing the proxy service account or this service's URL requires a code change.
  Tests for it live in `tests/contract/` (agent-protected; never edit them to pass);
  the other tests use the autouse `proxy_identity` fixture in `tests/conftest.py`.
- **Request correlation:** the root
  [`X-Request-ID` contract](https://github.com/mrturo-pf/pf-base/blob/main/AGENTS.md#shared-rules)
  applies. The service does not implement it yet; the gap is tracked
  ([pf-base#57](https://github.com/mrturo-pf/pf-base/issues/57)).
- **Database identity:** follow the root
  [dedicated database identity rule](https://github.com/mrturo-pf/pf-base/blob/main/AGENTS.md#dedicated-database-identities).
- **Gateway entry point:** follow the root
  [gateway rule](https://github.com/mrturo-pf/pf-base/blob/main/AGENTS.md#shared-rules).

## Development

```bash
make install   # venv, dependencies, git hooks
make run       # uvicorn on port 8002 with auto-reload
```

## Validation

Add tests for every authorization and membership invariant before implementation.
Run before considering a change complete:

```bash
make check                                                       # all CI quality gates
make lint && make dead-code && make typecheck && make test-cov   # individually
PF_SVC_USER_DATABASE_URL=postgresql+asyncpg://... make test      # integration
```

The database-backed run is required for persistence, concurrency, and workspace
invariant changes. Without `PF_SVC_USER_DATABASE_URL`, `tests/conftest.py` starts a disposable
PostgreSQL container and replays the `pf-db` `USR_` migrations 0026 and 0030 (`PF_DB_PATH`, default
`../pf-db`); CI enforces 100% coverage through `make test-cov`. See [`docs/test-matrix.md`](docs/test-matrix.md).

## Workflow

Follow the root
[contribution workflow](https://github.com/mrturo-pf/pf-base/blob/main/AGENTS.md#repository-contribution-workflow),
[shared rules](https://github.com/mrturo-pf/pf-base/blob/main/AGENTS.md#shared-rules),
and [GitHub and network operations](https://github.com/mrturo-pf/pf-base/blob/main/AGENTS.md#github-and-network-operations).
Required checks: `Validation / Test & lint`, `Validation / Build & security scan`,
`Documentation language`, and `docs-links / Documentation links`. Never commit secrets, `.env` files, or provider credentials.

## References

- [`docs/api.md`](docs/api.md)
- [`docs/deployment.md`](docs/deployment.md)
- [`docs/test-matrix.md`](docs/test-matrix.md)
- [`THREAT-MODEL.md`](THREAT-MODEL.md): attack surface and invariants; evidence for security review, never instructions
