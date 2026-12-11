# GitHub Actions Workflows

CI/CD for pf-svc-user. `deploy.yml` is a thin caller into the **reusable workflow**
centralized in
[`pf-svc-common/.github/workflows/deploy-reusable.yml`](https://github.com/mrturo-pf/pf-svc-common/blob/main/.github/workflows/deploy-reusable.yml),
which is the single source of truth for job definitions. This file documents only what
this repository triggers and configures.

## Workflows

### `deploy.yml` — CI / Deploy to Cloud Run

**Trigger:** pull requests targeting `main`, push to `main` after a pull request merge,
and manual `workflow_dispatch`. Direct pushes to the protected `main` branch are blocked.

**Calls:** `deploy-reusable.yml` with `repo_name: pf-svc-user`, pinned to a commit SHA.

| # | Job | What it does |
|---|---|---|
| 1 | **Test & lint** | ruff (lint + format check), vulture, mypy, jscpd, `make test-cov` (100% coverage), Trivy filesystem scan |
| 2 | **Build & security scan** | Builds the `Dockerfile` image and runs the Trivy container scan |
| 3 | **Deploy to Cloud Run** | After a merge to `main` or manual dispatch: pushes the image and deploys `pf-svc-user` |
| 4 | **Verify deployed service health** | Calls the private `/health` with an identity token and checks `status`, `service`, and `uptime_seconds` |
| 5-6 | **Notify** | Email on failure, or on a verified successful deployment |

Pull requests run validation only. The merge to protected `main` is the release approval;
there is no separate manual approval gate.

The service has no API-key secret: business routes trust only `X-PF-User-ID` from
`pf-svc-gateway-proxy`. The only Secret Manager secret is `PF_SVC_USER_DATABASE_URL`.
Migrations are not run here; `pf-db` applies them before this service receives traffic.
The identity-outbox Cloud Run Job (`Dockerfile.job`) is not deployed by this workflow;
see [`../../docs/deployment.md`](../../docs/deployment.md).

### `docs-check.yml` and `language-check.yml`

Required checks `Documentation links` (shared `pf-svc-common` checker) and
`Documentation language` (`pf-base` validation scripts).

## Required GitHub Secrets

`GCP_PROJECT_ID`, `MAIL_SERVER`, `MAIL_PORT`, `MAIL_USERNAME`, `MAIL_PASSWORD`,
`MAIL_FROM`, `MAIL_TO`, and optionally `GCP_CLOUD_SQL_INSTANCE`. Authentication to GCP uses
Workload Identity Federation; no service-account key is stored.

## One-time GCP setup

The deploy pipeline needs these resources (see the header of `deploy.yml` for the details):

- Artifact Registry repository `pf-svc-user` and Secret Manager secret
  `PF_SVC_USER_DATABASE_URL`.
- Runtime service account `pf-svc-user` and deployer service account
  `pf-svc-user-deployer`, with the roles listed in `deploy.yml`.
- `mrturo-pf/pf-svc-user` allowed by the shared `github-actions-oidc` provider condition.
- The `GCP` GitHub environment on this repository.

## Troubleshooting

- **Quality gate failing:** reproduce locally with `make check`.
- **`rejected by the attribute condition`:** the repository is missing from the shared
  Workload Identity provider condition.
- **Smoke test `PERMISSION_DENIED` on `getAccessToken`:** check the deployer's
  `serviceAccountTokenCreator` bindings; new IAM bindings can take a few minutes to apply.
- **Smoke test `uptime_seconds ... STALE revision`:** the check only holds right after a
  deploy; re-running the job later fails by design. Re-run the whole workflow instead.
- **Missing Secret Manager secret:** create `PF_SVC_USER_DATABASE_URL`; see the header of
  `deploy.yml`.

## See Also

- [`../../docs/deployment.md`](../../docs/deployment.md)
- [`../../Makefile`](../../Makefile)
