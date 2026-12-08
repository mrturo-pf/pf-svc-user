# `pf-svc-user` API and operational contract

This document is the HTTP contract for the user service. Identity Platform is the authentication
authority; the gateway proxy validates the JWT and supplies the trusted user context.

## Common rules

- JSON errors use `{"detail": "STABLE_CODE"}`; clients must branch on the stable code, not prose.
- `X-Request-ID` is the correlation handle. The gateway accepts a UUID-like value up to 128
  characters, generates one when absent, rejects invalid values with `400`, and returns the value
  on every response. It is forwarded unchanged to the backend and private introspection call.
- `X-PF-User-ID`, `X-PF-User-Status`, and `X-PF-Auth-Time` are trusted proxy-to-backend headers.
  Clients must never set them directly; API Gateway exposes the proxy, not this service.
- Business routes require an active authenticated context. The service does not verify Google JWTs.
- No endpoint accepts or returns an identity token, invitation token, password, or provider secret.

## Endpoints

| Method and path | Auth/context | Success | Stable errors |
|---|---|---:|---|
| `GET /health` | Public liveness | `200` | none |
| `POST /internal/v1/identity/introspect` | Private gateway service identity; verified claims | `200` | `EMAIL_NOT_VERIFIED`, `REGISTRATION_NOT_ALLOWED` |
| `POST /workspaces` | Active user | `201` | `USER_CONTEXT_REQUIRED`, `WORKSPACE_NAME_INVALID` |
| `GET /workspaces` | Active user | `200` | `USER_CONTEXT_REQUIRED` |
| `GET /workspaces/{id}` | Active member | `200` | `USER_CONTEXT_REQUIRED`, `WORKSPACE_NOT_FOUND` |
| `PATCH /workspaces/{id}/archive` | Workspace administrator | `200` | `WORKSPACE_NOT_FOUND`, `WORKSPACE_ADMIN_REQUIRED` |
| `POST /me/deactivate` | Active user; `confirm=true`; recent `auth_time` | `204` | `USER_CONTEXT_REQUIRED`, `AUTH_TIME_TOO_OLD`, `WORKSPACE_ADMIN_TRANSFER_REQUIRED` |
| `POST /workspaces/{id}/invitations` | Workspace administrator | `201` | `WORKSPACE_NOT_FOUND`, `WORKSPACE_ADMIN_REQUIRED`, validation errors |
| `POST /invitations/accept` | Active user; verified email matches invitation | `200` | `INVITATION_NOT_FOUND`, `INVITATION_EXPIRED`, `INVITATION_EMAIL_MISMATCH`, `INVITATION_ALREADY_ACCEPTED` |
| `GET /workspaces/{id}/members` | Workspace administrator | `200` | `WORKSPACE_NOT_FOUND`, `WORKSPACE_ADMIN_REQUIRED` |
| `POST /workspaces/{id}/members/{user_id}/promote` | Workspace administrator | `204` | `WORKSPACE_NOT_FOUND`, `MEMBER_NOT_FOUND`, `WORKSPACE_ADMIN_REQUIRED` |
| `POST /workspaces/{id}/members/{user_id}/demote` | Workspace administrator | `204` | `WORKSPACE_NOT_FOUND`, `MEMBER_NOT_FOUND`, `WORKSPACE_ADMIN_REQUIRED`, `WORKSPACE_ADMIN_TRANSFER_REQUIRED` |
| `DELETE /workspaces/{id}/members/{user_id}` | Workspace administrator | `204` | `WORKSPACE_NOT_FOUND`, `MEMBER_NOT_FOUND`, `WORKSPACE_ADMIN_REQUIRED`, `WORKSPACE_LAST_MEMBER`, `WORKSPACE_ADMIN_TRANSFER_REQUIRED` |
| `POST /workspaces/{id}/members/leave` | Active member | `204` | `WORKSPACE_NOT_FOUND`, `MEMBER_NOT_FOUND`, `WORKSPACE_ADMIN_TRANSFER_REQUIRED` |

Profile lookup, public user search, self-join, physical deletion, and reactivation are not part of
this release. Emergency disable is a private Job operation, not an HTTP endpoint.

## Error matrix

| HTTP status | Meaning | Client action |
|---:|---|---|
| `400` | Invalid correlation/request input or malformed business value | Fix request; retain returned `X-Request-ID` for support |
| `401` | Missing trusted context or stale/future authentication time | Re-authenticate; do not retry unchanged |
| `403` | User/provider/registration or administrator authorization rejected | Do not disclose resource existence; do not retry unchanged |
| `404` | Resource or invitation is not visible to caller | Treat as not found; do not enumerate |
| `409` | Invariant or lifecycle conflict, including admin transfer | Refresh membership state and perform the required transfer |
| `422` | Pydantic/request validation failure | Fix request shape and values |
| `502` (gateway) | Backend or private introspection unavailable | Retry with bounded backoff and same request ID only when safe |
| `5xx` | Unexpected service failure | Retry only idempotent operations; escalate with request ID |

## Health and probes

`GET /health` is liveness only. It does not query PostgreSQL, Identity Platform, Neon, or another
backend and must not be used as readiness evidence. It returns a minimal status response and may
remain unauthenticated.

- API Gateway publishes only the gateway proxy liveness route publicly.
- Backend service health is reachable only through native Cloud Run startup/readiness/liveness
  probes and is not an API Gateway business route.
- Business routes remain authentication-required even when liveness is healthy.
- The outbox Cloud Run Job has no public HTTP health endpoint; Scheduler success and bounded batch
  completion are its operational signals.
- A failed dependency must make readiness fail or traffic drain according to the Cloud Run
  deployment configuration; it must never silently fall back to in-memory state in production.

## Correlation and logging

The gateway emits structured events with `request_id`, service, path, outcome, and bounded latency.
The user service and private introspection call receive the same `X-Request-ID`. Logs must not
contain Authorization headers, JWTs, invitation tokens, email addresses, raw identity claims,
connection strings, payroll values, or provider responses. Error details are stable codes and
bounded error classes. Support investigations use the returned request ID plus deployment/job
execution metadata.
