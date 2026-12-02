# AGENTS.md — pf-svc-user

## Scope

`pf-svc-user` owns PF-local user, workspace, membership, invitation, allowlist, and identity-action
outbox behavior. Identity Platform owns authentication and token verification; this service must
never accept a password or invent an identity UID.

## Rules

- Keep monetary values out of this service; use the `pf-db` `USR_` schema as the schema owner.
- Do not add persistence without a matching `pf-db` migration and least-privilege runtime role.
- Keep introspection private and callable only by `pf-svc-gateway-proxy` in deployment.
- Do not expose user-search or registration-status disclosure endpoints.
- Use explicit domain errors and stable API error codes.
- Add tests for every authorization and membership invariant before implementation.
- Do not commit secrets, `.env` files, or provider credentials.

## Validation

```bash
uv run ruff check .
uv run pytest
```
