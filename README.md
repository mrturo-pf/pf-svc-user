# pf-svc-user

PF user identity, workspace, membership, invitation, and identity-action orchestration service.

## Initial boundary

This service owns local `USR_` behavior. Identity Platform remains the authentication authority;
the service does not verify Google tokens. `pf-svc-gateway-proxy` verifies the JWT and calls the
private introspection/JIT endpoint with trusted identity claims.

The service includes the PostgreSQL persistence adapter, allowlist-gated JIT provisioning, workspace
lifecycle, invitations, and identity-action orchestration. Deployment authorization, Cloud Run/IAM
integration, and production rollout use the `pf-db` `USR_` schema and the documented runtime
contracts in [`docs/api.md`](docs/api.md) and [`docs-deployment.md`](docs-deployment.md).

## API and operational contract

See [`docs/api.md`](docs/api.md) for the endpoint reference, stable error matrix, correlation
contract, and health/probe separation. `GET /health` is liveness only; it is not a database
readiness check.

## Local development

```bash
uv sync --extra dev
uv run uvicorn user_service.api:app --reload
uv run pytest
```

## Endpoints

- `GET /health`: public liveness only.
- `POST /internal/v1/identity/introspect`: private proxy-to-user contract. It is not intended for
  API Gateway publication; deployment must restrict invocation to the gateway proxy identity.
- `POST /workspaces`: create a workspace; the trusted caller becomes its first member/admin.
- `POST /me/deactivate`: confirmed self-deactivation with recent authentication; admin transfer is required when applicable.
- `GET /workspaces` and `GET /workspaces/{id}`: list/read caller-visible workspaces.
- `PATCH /workspaces/{id}/archive`: archive an owned workspace; physical deletion is absent.
- `POST /workspaces/{id}/invitations`: create a seven-day normalized-email invitation.
- `POST /invitations/accept`: accept a single-use invitation with a verified matching email.
- `GET /workspaces/{id}/members`: list members for an administrator.
- `POST /workspaces/{id}/members/{user_id}/promote` and `/demote`: change admin status.
- `DELETE /workspaces/{id}/members/{user_id}`: remove a member.
- `POST /workspaces/{id}/members/leave`: leave or archive a sole-member workspace.

Invitation routes store only a SHA-256 token digest and return generic not-found responses for
unknown, expired, mismatched, or already accepted invitations. Workspace routes currently consume
the private `X-PF-User-ID` context produced by the proxy.

Emergency disablement is an internal operation for the future Cloud Run Job, implemented in
`user_service.emergency_disable`. It is not exposed as an HTTP endpoint or product CLI; it locks
affected workspaces in ascending order, transfers administration or archives sole-member
workspaces, disables the local user, and enqueues idempotent Identity Platform actions.

The outbox worker entrypoint is `python -m user_service.job`; deployment, IAM, and Scheduler
shape are documented in [`docs-deployment.md`](docs-deployment.md). They
must not be exposed directly to untrusted callers.

The private endpoint requires `PF_SVC_USER_DATABASE_URL` in runtime environments and uses the
`USR_USER` PostgreSQL table through an async SQLAlchemy adapter. Tests may explicitly override the
repository with an in-memory fake; production never falls back to memory.
