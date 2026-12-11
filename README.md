# pf-svc-user

PF user identity, workspace, membership, invitation, and identity-action orchestration
service.

## Overview

This service owns local `USR_` behavior. Identity Platform remains the authentication
authority: the service does not verify Google tokens. `pf-svc-gateway-proxy` verifies
the JWT, calls the private introspection endpoint with trusted identity claims, and
forwards the resulting `X-PF-User-ID` context to the business routes.

Capabilities:

- allowlist-gated just-in-time user provisioning and self-deactivation;
- workspace lifecycle (create, read, archive) with administrators and members;
- single-use, seven-day email invitations (only a SHA-256 token digest is stored);
- emergency disablement as an internal operation (no HTTP endpoint or product CLI);
- an Identity Platform outbox worker (`python -m user_service.job`) run as a Cloud Run
  Job.

Persistence uses the `pf-db` `USR_` schema through an async SQLAlchemy adapter and
`PF_SVC_USER_DATABASE_URL`. Tests may override the repository with an in-memory fake;
production never falls back to memory.

## Quick start

```bash
uv sync --extra dev
uv run uvicorn user_service.api:app --reload
uv run ruff check .
uv run pytest
```

PostgreSQL integration tests run only when `PF_SVC_USER_DATABASE_URL` is set; see
[`docs/test-matrix.md`](docs/test-matrix.md).

## Contribution workflow

Work on a dedicated branch and merge through a pull request to the protected `main`.
See the root [contribution workflow](https://github.com/mrturo-pf/pf-base/blob/main/AGENTS.md#repository-contribution-workflow)
and this repository's [`AGENTS.md`](AGENTS.md).

## Documentation

- [`docs/api.md`](docs/api.md): endpoints, trusted context, error contract, and
  health/probe separation.
- [`docs/deployment.md`](docs/deployment.md): outbox Job, IAM separation, and
  Scheduler shape.
- [`docs/test-matrix.md`](docs/test-matrix.md): test coverage by category and
  reproducible commands.
- [`AGENTS.md`](AGENTS.md): rules for changing this repository.
