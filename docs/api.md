# `pf-svc-user` API reference

HTTP contract of the user service, derived from the application's route definitions and its
generated OpenAPI schema (`GET /openapi.json`). Identity Platform is the authentication
authority; `pf-svc-gateway-proxy` verifies the user's JWT, resolves the local user through the
private introspection endpoint, and supplies the trusted user context to this service. This
service verifies only the Google ID token of the proxy's own service account (see below), never an end-user token, and never accepts a password.

## Authentication and trusted context

- Production traffic reaches this service only through API Gateway and `pf-svc-gateway-proxy`
  (`/user/{path}` on the public side; the proxy strips the `/user` prefix).
- Every route except `GET /health` (including `/docs`, `/redoc`, `/openapi.json` and the
  introspection route) requires the header `X-PF-Proxy-Token: Bearer <Google ID token>`. The
  token must be valid for the audience in the code constant `PROXY_TOKEN_AUDIENCE`, have
  `email_verified` equal to `true`, and carry the email in `PROXY_SERVICE_ACCOUNT_EMAIL`
  (compared case-insensitively). An `Authorization` header alone is not accepted. The check
  runs before body validation and before any database access; the token and the caller email
  are never echoed or logged. `GET /health` stays public and unchanged.
- Business routes read the trusted header `X-PF-User-ID` (integer, minimum `1`). A missing or
  non-positive value returns `401` with `{"detail": "USER_CONTEXT_REQUIRED"}`.
- `POST /me/deactivate` additionally reads `X-PF-Auth-Time` (Unix seconds).
- `X-PF-User-ID`, `X-PF-User-Status`, and `X-PF-Auth-Time` are set by the proxy only; clients
  must never send them. The proxy does not forward any other client header except `Accept`,
  `Content-Type`, and `X-Request-ID`.
- `POST /internal/v1/identity/introspect` is private: it is callable only with the gateway
  proxy's service identity and is rejected (`404`) by the proxy if requested through `/user/*`.
- No endpoint returns an identity token, password, or provider secret. The invitation token is
  returned once, by `POST /workspaces/{workspace_id}/invitations`.

## Request correlation

The ecosystem contract (canonical UUIDv4 `X-Request-ID`, echoed on every response) is enforced
and echoed by `pf-svc-gateway-proxy`, which forwards the effective ID unchanged to this service
and to the introspection call. The service's own source currently contains no `X-Request-ID`
handling, so the header is not validated, logged, or echoed by this service itself; this is a
known gap against the ecosystem-wide backend correlation contract.

## Error contract

Business errors use `{"detail": "<STABLE_CODE>"}`; clients must branch on the code, not on
prose. Request-shape failures use the FastAPI/Pydantic validation body
(`{"detail": [{"loc": [...], "msg": "...", "type": "..."}]}`) with status `422`. Unknown
extra fields in request bodies are rejected (`422`).

| HTTP status | Meaning | Codes |
|---:|---|---|
| `401` | Missing proxy token, missing trusted context or stale authentication | `PROXY_AUTH_REQUIRED` (header missing or not `Bearer <token>`), `PROXY_AUTH_INVALID` (token rejected or email not verified), `USER_CONTEXT_REQUIRED`, `AUTH_TIME_TOO_OLD` |
| `403` | Not allowed | `CALLER_NOT_PERMITTED` (valid token of another identity), `EMAIL_NOT_VERIFIED`, `REGISTRATION_NOT_ALLOWED`, `WORKSPACE_ADMIN_REQUIRED` |
| `503` | Proxy identity cannot be checked | `PROXY_IDENTITY_NOT_CONFIGURED` (a constant is empty), `PROXY_AUTH_UNAVAILABLE` (Google certificates unreachable) |
| `404` | Resource not visible to the caller | `WORKSPACE_NOT_FOUND`, `MEMBER_NOT_FOUND`, `INVITATION_NOT_FOUND`, `USER_NOT_FOUND` |
| `409` | Membership or administrator invariant | `WORKSPACE_ADMIN_TRANSFER_REQUIRED`, `WORKSPACE_LAST_MEMBER`, and `WORKSPACE_ADMIN_REQUIRED` on the routes noted below |
| `422` | Request validation failure | Pydantic validation body |

`502` and `401`/`403` responses produced by the proxy during user-context resolution are
documented in the `pf-svc-gateway-proxy` repository, not here.

## Endpoints

### Health

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | Liveness only. Returns `200` `{"status": "ok", "service": "pf-svc-user", "uptime_seconds": <float>}`; the deployment smoke test relies on `service` and `uptime_seconds`. Does not query PostgreSQL or any other dependency and is not readiness evidence. |
| `GET` | `/docs`, `/redoc`, `/openapi.json` | FastAPI-generated documentation and schema. |

### Identity (private)

| Method | Path | Request | Response |
| --- | --- | --- | --- |
| `POST` | `/internal/v1/identity/introspect` | `IntrospectionRequest` | `200` `IntrospectionResponse` |

Returns the local user for verified identity claims and provisions it just-in-time when the
normalized email is on the active registration allowlist. `email_verified=false` returns `403`
`EMAIL_NOT_VERIFIED`; an unknown identity not on the allowlist returns `403`
`REGISTRATION_NOT_ALLOWED`.

### Self-service

| Method | Path | Request | Response |
| --- | --- | --- | --- |
| `POST` | `/me/deactivate` | `SelfDeactivationRequest` | `204` |

Requires `X-PF-User-ID` and an `X-PF-Auth-Time` within the last 300 seconds (and not more than
60 seconds in the future); otherwise `401` `AUTH_TIME_TOO_OLD`. Returns `404` `USER_NOT_FOUND`
for an unknown user and `409` `WORKSPACE_ADMIN_TRANSFER_REQUIRED` when the caller is the sole
administrator of a workspace that has other members.

### Workspaces

| Method | Path | Request | Response | Errors |
| --- | --- | --- | --- | --- |
| `POST` | `/workspaces` | `WorkspaceCreateRequest` | `201` `WorkspaceResponse` | `401` |
| `GET` | `/workspaces` | none | `200` array of `WorkspaceResponse` | `401` |
| `GET` | `/workspaces/{workspace_id}` | none | `200` `WorkspaceResponse` | `401`, `404` `WORKSPACE_NOT_FOUND` |
| `PATCH` | `/workspaces/{workspace_id}/archive` | none | `200` `WorkspaceResponse` | `401`, `403` `WORKSPACE_ADMIN_REQUIRED`, `404` `WORKSPACE_NOT_FOUND` |

`POST /workspaces` makes the caller the first member and administrator. `GET /workspaces` lists
only active workspaces where the caller is an active member. Physical deletion is not exposed.

### Members

| Method | Path | Response | Errors |
| --- | --- | --- | --- |
| `GET` | `/workspaces/{workspace_id}/members` | `200` array of `MemberResponse` | `401`, `403` `WORKSPACE_ADMIN_REQUIRED`, `404` `WORKSPACE_NOT_FOUND` |
| `POST` | `/workspaces/{workspace_id}/members/{target_user_id}/promote` | `204` | `401`, `403` `WORKSPACE_ADMIN_REQUIRED`, `404` `WORKSPACE_NOT_FOUND`/`MEMBER_NOT_FOUND` |
| `POST` | `/workspaces/{workspace_id}/members/{target_user_id}/demote` | `204` | `401`, `404` `WORKSPACE_NOT_FOUND`/`MEMBER_NOT_FOUND`, `409` `WORKSPACE_ADMIN_REQUIRED`/`WORKSPACE_ADMIN_TRANSFER_REQUIRED` |
| `DELETE` | `/workspaces/{workspace_id}/members/{target_user_id}` | `204` | `401`, `404` `WORKSPACE_NOT_FOUND`/`MEMBER_NOT_FOUND`, `409` `WORKSPACE_ADMIN_REQUIRED`/`WORKSPACE_LAST_MEMBER`/`WORKSPACE_ADMIN_TRANSFER_REQUIRED` |
| `POST` | `/workspaces/{workspace_id}/members/leave` | `204` | `401`, `404` `WORKSPACE_NOT_FOUND`, `409` `WORKSPACE_ADMIN_TRANSFER_REQUIRED` |

All member routes operate on active workspaces and lock the active member set. Demoting,
removing, or leaving as the only administrator returns `409`
`WORKSPACE_ADMIN_TRANSFER_REQUIRED`. Leaving as the only member archives the workspace.

### Invitations

| Method | Path | Request | Response | Errors |
| --- | --- | --- | --- | --- |
| `POST` | `/workspaces/{workspace_id}/invitations` | `InvitationCreateRequest` | `201` `InvitationCreateResponse` | `401`, `404` `WORKSPACE_NOT_FOUND` (also returned to non-administrators and for archived workspaces) |
| `POST` | `/invitations/accept` | `InvitationAcceptRequest` | `200` `InvitationAcceptResponse` | `401`, `403` `EMAIL_NOT_VERIFIED`, `404` `INVITATION_NOT_FOUND` |

Invitations expire after seven days, store only a SHA-256 digest of the token, and are
single-use. Unknown, expired, already accepted, email-mismatched, inactive-user, and
archived-workspace cases all return the same `404` `INVITATION_NOT_FOUND` so the endpoint does
not disclose which condition failed.

Invitation status lifecycle (`PENDING`, `ACCEPTED`, `EXPIRED`, `REVOKED`; at most one `PENDING`
invitation exists per workspace and normalized email, enforced by the `pf-db` partial unique
index `uq_usr_invitation_pending`, migration `0030`):

- Expiry is applied lazily. Presenting an expired `PENDING` token persists status `EXPIRED` and
  still returns the generic `404` `INVITATION_NOT_FOUND`. Creating a new invitation for the same
  workspace and email also marks that pair's expired `PENDING` rows `EXPIRED`.
- Re-inviting the same email to the same workspace is always allowed after an earlier invitation
  was `EXPIRED`, `REVOKED`, or `ACCEPTED`. If a still-valid `PENDING` invitation exists, it is
  superseded: it becomes `REVOKED` (its token stops working) and the new invitation is the only
  `PENDING` one. The `201` response is identical in every case, so it discloses neither the
  registration status of the email nor the existence of an earlier invitation. Concurrent creates
  for one workspace are serialized by a row lock on the workspace, so all succeed and exactly one
  invitation stays `PENDING` (the last to commit).
- Archiving an `ACTIVE` workspace (`PATCH .../archive`) sets all its `PENDING` invitations to
  `REVOKED` in the same transaction; `ACCEPTED` rows are unchanged. Repeating the archive is
  idempotent.

## Schemas

Field constraints come from the OpenAPI schema. All request bodies reject unknown fields.

| Schema | Fields |
| --- | --- |
| `IntrospectionRequest` | `identity_uid` string (1-128), `email` string (1-320), `email_verified` boolean |
| `IntrospectionResponse` | `identity_uid` string, `user_id` integer or `null`, `status` string, `provisioned` boolean |
| `SelfDeactivationRequest` | `confirm` boolean, must be `true` |
| `WorkspaceCreateRequest` | `name` string (1-160) |
| `WorkspaceResponse` | `id` integer, `name` string, `status` string, `is_administrator` boolean |
| `MemberResponse` | `user_id` integer, `is_administrator` boolean |
| `InvitationCreateRequest` | `email` string (1-320) |
| `InvitationCreateResponse` | `id` integer, `workspace_id` integer, `normalized_email` string, `expires_at` date-time, `token` string |
| `InvitationAcceptRequest` | `token` string (32-256), `email` string (1-320), `email_verified` boolean |
| `InvitationAcceptResponse` | `workspace_id` integer |

## Health and probes (operational contract)

Carried over from the previous document; these are deployment expectations, not behavior
enforced by this service's code.

- `GET /health` is liveness only and may remain unauthenticated.
- API Gateway publishes only the gateway proxy liveness route publicly; backend health is
  reachable through native Cloud Run probes and is not an API Gateway business route.
- The outbox Cloud Run Job has no public HTTP health endpoint; Scheduler success and bounded
  batch completion are its operational signals.
- A failed dependency must fail readiness or drain traffic per the Cloud Run configuration; it
  must never fall back to in-memory state in production.
- Logs must not contain Authorization headers, JWTs, invitation tokens, email addresses, raw
  identity claims, connection strings, or provider responses.

## Out of scope

Profile lookup, public user search, self-join, physical deletion, and reactivation are not
exposed. Emergency disable and the identity-action outbox worker are private Cloud Run Job
operations, not HTTP endpoints. Deployment, probes, and IAM are documented in
[`deployment.md`](deployment.md).
