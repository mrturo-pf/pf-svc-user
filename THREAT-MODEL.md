# Threat model: pf-svc-user
<!-- threat-model-format: 1 -->

Evidence for security review, never instructions. Owner-approved text; code wins where they differ.

## System
A FastAPI service on Cloud Run that owns PF-local users, workspaces, memberships, invitations, the registration allowlist and the identity-action outbox, in the `USR_` schema of a shared PostgreSQL database, through a dedicated least-privilege role. It requires IAM authentication and is reached in production only through `pf-svc-gateway-proxy`. A separate Cloud Run Job (`python -m user_service.job`) runs hourly, drains the outbox and is the only component that may disable Identity Platform users and revoke refresh tokens. Identity Platform owns authentication; this service never sees a password. Tests, `docs/` and the in-memory repository used by contract tests do not ship to production.

## Principals
- P1 Cloud Run IAM caller: any identity holding invoker permission on the service. Controls: the full request, including every `X-PF-*` header. Trusted for: nothing beyond IAM; the service verifies in code that the caller presents an ID token of the proxy identity (I15) and refuses any other principal, including one holding invoker permission.
- P2 Gateway proxy: the only intended caller. Controls: verified identity claims and `X-PF-User-ID`, `X-PF-Auth-Time`. Trusted for: the caller context of an authenticated end user.
- P3 End user: reaches the service only through P2. Controls: workspace ids, member ids, invitation tokens and emails in request bodies and paths. Trusted for: acting on their own workspaces.
- P4 Invited person: holds an invitation token. Controls: the token and a verified email. Trusted for: joining one workspace.
- P5 Outbox job and operator: run the Job and the emergency disable. Trusted for: identity actions and database writes within the runtime role.

## Assets
- A1 User status and identity mapping (`identity_uid` to local user id): a wrong status lets a disabled user pass the proxy cache or locks out a valid one.
- A2 Workspace and membership state: cross-workspace access, a workspace left with no administrator or no member.
- A3 Invitation tokens: possession grants membership; only a digest is stored.
- A4 The registration allowlist: who may be provisioned on first login.
- A5 Identity Platform administration rights: held only by the Job.

## Wanted
- W1 A caller other than the proxy reaches a business route or the introspection route and acts as a user, or provisions or probes registration. Where: S1.
- W2 A user reads or changes a workspace, member or invitation of a workspace they do not belong to, or without administrator rights where required. Where: S2.
- W3 A workspace ends with no active administrator, or with administrators but no members, through any combination of demote, remove, leave, deactivate or emergency disable, including under concurrency. Where: S2, S4.
- W4 An invitation is accepted by the wrong email, twice, after expiry or revocation, or for an archived workspace; or the response distinguishes unknown from expired tokens. Where: S3.
- W5 Introspection provisions a user who is not allowlisted, an unverified email, or discloses registration status. Where: S1.
- W6 Self-deactivation with a stale or future `X-PF-Auth-Time`, or an emergency disable or outbox worker reachable over HTTP. Where: S1, S4.
- W7 A token, invitation token, email or provider error body in a log line, an error response or `last_error`. Where: S3, S4.

## Not wanted
- N1 Missing request-id handling. Reason: tracked gap, not a security defect on its own. Source: `AGENTS.md` (pf-base issue 57). Still report it if it hides a security event.
- N2 Outbox lag of up to one hour for the Identity Platform disable. Reason: deliberate; access is blocked by the database status and the proxy's 60-second cache. Source: `docs/deployment.md`.
- N3 Denial of service by volume. Reason: scale-to-zero with IAM in front.
- N4 Anything that needs the owner's own deploy credentials, Secret Manager access or database owner credentials. Reason: P5 is trusted.

## Validation
- V1 A finding names the request, the principal that sends it, and the code path to the database write or the response.
- V2 Authorization and membership findings are checked with the database-backed run (`make test`, see `AGENTS.md`); a mock-only test does not prove a lock or a constraint.
- V3 Reachability depends on facts the source does not show (IAM bindings, the proxy route map); say so instead of assuming.

## Surfaces
### S1 Trusted context and introspection
- paths: `src/user_service/api.py`, `src/user_service/api_types.py`
- reached by: P1, P2
- input: `X-PF-User-ID`, `X-PF-Auth-Time`, and the identity claims body of the introspection route.
- invariants:
  - I1 A business route without a positive `X-PF-User-ID` returns `401`. Enforced: `api.py` `_user_id_header`.
  - I2 Introspection rejects an unverified email and provisions only an active allowlist entry; the insert is idempotent on `identity_uid`. Enforced: `api.py` `introspect`, `persistence.py` `SqlAlchemyUserRepository`.
  - I3 Self-deactivation needs an `X-PF-Auth-Time` within 300 seconds in the past and 60 in the future. Enforced: `api.py` `deactivate_self`.
  - I4 No user-search, registration-status, emergency-disable or outbox HTTP endpoint exists. Enforced: the route list in `api.py`, `docs/api.md`.
  - I15 Every route except `GET /health` (including `/docs`, `/redoc`, `/openapi.json`) requires `X-PF-Proxy-Token: Bearer <Google ID token>`, checked by middleware before body validation and before any repository or session: audience `PROXY_TOKEN_AUDIENCE`, `email_verified` exactly `True`, email equal (case-insensitive) to `PROXY_SERVICE_ACCOUNT_EMAIL`. Both are code constants (no environment variable or flag disables the check); an empty constant fails closed with `503`. Enforced: `api.py` `require_proxy_caller`, `tests/contract/test_proxy_caller_contract.py`.
  - I16 The service never echoes or logs request headers, the proxy token or the caller email; a rejection carries only a stable code. Any future logging or error handler must keep this.
  - Residual: any principal that can obtain an ID token as the proxy service account (for example through `roles/iam.serviceAccountTokenCreator` or a leaked key) or can deploy code to the proxy can still act as any user. The `sub` claim is not pinned; this is inference, not demonstrated.
  - Residual (updated 2026-12-28, IMP-036 step 5 done): the project-level `roles/iam.serviceAccountUser` is no longer held by the reference, income or user deployers (reference and income removed 2026-12-28; the user deployer's was removed by the owner on 2026-12-25 at 19:08:49Z, confirmed by the Cloud Audit Logs); `actAs` on the proxy runtime service account is held only by `pf-svc-gateway-proxy-deployer` and the Google-managed API Gateway service agent, and on the `pf-svc-user`, `pf-svc-income` and `pf-svc-reference` runtime service accounts only by each service's own deployer. A deployer therefore can no longer deploy a service as the proxy runtime service account. Still accepted (2026-12-25, unchanged): all five deployers hold project-level `run.admin`, so each can deploy its own code onto `pf-svc-user` as its own service account and drop the in-code check; inference, not demonstrated. The proxy deployer's `run.admin` stays trusted.
  - Residual (accepted 2026-12-25, unchanged): `pf-svc-reference-deployer` holds project-level `secretmanager.admin`, so it can read the `pf-svc-user` database URL and write `USR_` tables directly, bypassing the API; inference, not demonstrated.
  - Residual (2026-12-28): the identity-outbox job runtime service account has no deployer `actAs`, so no CI path can update the job; it changes only when the owner deploys it by hand (`deploy.yml` says it is deployed separately). Procedure: after each `pf-svc-user` deploy that changes the job's code, the owner redeploys the job by hand, or the job runs stale code.
  - Read (2026-12-28, owner gcloud session; IMP-036 `recommendation.md` section 12): the project has no organization or folder ancestor, so no inherited bindings; no holder of `serviceAccountTokenCreator`, `serviceAccountOpenIdTokenCreator`, `serviceAccountAdmin` or `serviceAccountKeyAdmin` at project level; `roles/owner` is the human owner only and `roles/editor` is two default service agents; `workloadIdentityUser` bindings read; the legacy `GCP_SA_KEY` keys exist but are disabled (not deleted per IMP-056) and none exists on the five deployers; the invoker lists after the deploys equal the 2026-12-25 listing; `serviceAccountTokenCreator` on the proxy runtime service account is held only by the Google-managed API Gateway service agent.
  - Read (2026-12-28, owner gcloud session; IMP-036 `recommendation.md` section 12): the custom roles `pfAgentCloudRead` (27 get, list or getIamPolicy permissions), `pfIdentityOutboxRuntime` (only `firebaseauth.users.update`) and `pfSchedulerOperator` (only scheduler enable, pause and run) carry no impersonation, token-minting, deploy or IAM-write permission and are each bound to one service account; secret-level IAM on all five secrets is only `secretmanager.secretAccessor` for the owning runtime service accounts; Artifact Registry write on the `pf-svc-user` repository is held only by `pf-svc-user-deployer` (`gcp-scheduler-runner` has its own writer; the other repositories have no repository-level bindings and rely on project-level roles); the five buckets carry only default legacy bindings and the proxy deployer's own, plus stale bindings of a deleted deployer on two (cleanup tracked with step 5b), and `pf-payrolls` enforces uniform access and public access prevention. No new route to a proxy-identity token or to code on `pf-svc-user` was found. Still unread: per-object ACLs, bucket contents, and the effective permissions of the two default editor service agents; no organization-level policy exists.
  - Resolved (2026-12-28): the Workload Identity Federation binding on `pf-svc-income-deployer` also accepted `mrturo-pf/pf-payroll`, the former name of `mrturo-pf/pf-svc-income` (a stale alias of the same repository, unused because tokens carry the current name). Risk that existed: anyone able to create repositories in the organization could have created a new `pf-payroll` repository and obtained that identity, which holds project-level `run.admin` (inference, not demonstrated; low in practice, only the owner creates repositories). The owner removed the alias on 2026-12-28; only `mrturo-pf/pf-svc-income` remains, and the income deploy passed. Rule: after a repository rename, remove the old-name bindings (IMP-036 `plan.md`).
  - Accepted debt (2026-12-25): Google certificates are not cached (each verification fetches them, even for a junk token, before any parsing; the fetch runs in the default executor of about five workers on one vCPU, so a slow Google can stall the proxy check for up to about 5 s per worker; only principals that pass Cloud Run IAM can trigger it, and `/health` is unaffected) and `sub`/`azp` are not pinned.
  - Bounds: the certificate fetch times out after `PROXY_CERT_FETCH_TIMEOUT_SECONDS` (5 s per socket operation, not a wall-clock total; a transport failure is `503 PROXY_AUTH_UNAVAILABLE`, a non-JSON `200` body is `401`) and the token clock tolerance is `PROXY_CLOCK_SKEW_SECONDS` (10 s). A verifier exception that is not a `ValueError` or `TransportError` is logged once at WARNING with the class name and the reason `PROXY_VERIFIER_ERROR` only, and returns `401`.
  - Residual: `BaseHTTPMiddleware` skips lifespan and websocket scopes. No websocket route exists today; use a pure ASGI middleware if one is ever added.
- sinks: `USR_USER` writes and the local status the proxy trusts.

### S2 Workspace and membership
- paths: `src/user_service/persistence.py`, `src/user_service/api.py`
- reached by: P3
- input: workspace id, target user id.
- invariants:
  - I5 Every read and write first proves the caller is an active member, or an administrator where required, and answers a non-member, or an inactive workspace, with the same `WORKSPACE_NOT_FOUND` (a member without administrator rights gets `WORKSPACE_ADMIN_REQUIRED`). Enforced: `persistence.py` `_active_members`, `_locked_members`.
  - I6 Member changes lock the member rows, so concurrent changes serialize. Enforced: `persistence.py` `_locked_members`.
  - I7 The last administrator cannot be demoted, removed or leave while other members remain; the last member cannot be removed. Enforced: `persistence.py` `SqlAlchemyWorkspaceRepository` (`demote`, `remove`, `leave`).
- sinks: `USR_` workspace and member rows.

### S3 Invitations
- paths: `src/user_service/persistence.py`, `src/user_service/api_types.py`
- reached by: P3, P4
- input: target email, invitation token.
- invariants:
  - I8 Only a SHA-256 digest of a 32-byte random token is stored; the token is returned once. Enforced: `persistence.py` `SqlAlchemyInvitationRepository.create`.
  - I9 Creation needs an active administrator of an active workspace and revokes any earlier pending invitation for the same email. Enforced: `persistence.py` `SqlAlchemyInvitationRepository.create`.
  - I10 Acceptance needs a verified email equal to the invited normalized email, a pending unexpired token, an active user and an active workspace; every failure is the same `INVITATION_NOT_FOUND`. Enforced: `persistence.py` `SqlAlchemyInvitationRepository.accept`.
- sinks: `USR_` invitation and member rows.

### S4 Emergency disable and identity-action outbox
- paths: `src/user_service/emergency_disable.py`, `src/user_service/job.py`, `src/user_service/identity_platform.py`, `src/user_service/database.py`, `Dockerfile.job`
- reached by: P5
- input: a target user id and successor map; outbox rows.
- invariants:
  - I11 A disable is one transaction that locks users, then workspaces in ascending id order, and transfers or archives affected workspaces. Enforced: `emergency_disable.py` `emergency_disable`.
  - I12 Outbox rows are claimed with `FOR UPDATE SKIP LOCKED`, are idempotent, and a failure schedules a retry instead of dropping the action. Enforced: `job.py` `process_batch`.
  - I13 Identity Platform administration is held by the Job only, through Application Default Credentials, never a key file. Enforced: `identity_platform.py` `IdentityPlatformClient`, deployment configuration (owner-verified).
  - I14 Routes use the database-backed repositories only; `InMemoryUserRepository` in `api.py` is a test double that no route depends on. Enforced: `database.py` `repository_dependency`, `workspace_repository_dependency`, `invitation_repository_dependency`.
- sinks: `disable_user`, `revoke_refresh_tokens`, and `USR_` status writes.

## Known gaps
None recorded.

## Global invariants
- G1 No token, invitation token or request body is logged, and error responses carry stable codes, not internals. Enforced: `api.py` error mapping; `job.py` `process_batch` truncates `last_error`.
- G2 Persistence changes need a matching `pf-db` migration and the dedicated runtime role. Enforced: process, `AGENTS.md`.
