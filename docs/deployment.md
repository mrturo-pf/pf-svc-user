# Deployment

## Service (Cloud Run)

`pf-svc-user` deploys automatically to Cloud Run from `.github/workflows/deploy.yml`
after a pull request is merged into protected `main` (see
[`.github/workflows/README.md`](../.github/workflows/README.md)). It runs scale-to-zero
(`--min-instances=0`), requires IAM authentication, and reads `PF_SVC_USER_DATABASE_URL`
from Secret Manager. Its runtime database role is the dedicated `USR_`-scoped role, never
an owner credential. Production traffic reaches it only through `pf-svc-gateway-proxy`.

## Job and Scheduler deployment

This document defines the deployment shape for the Identity Platform outbox worker. It is
operational guidance, not an instruction to deploy from a developer checkout.

## Runtime boundary

- Cloud Run Job: `pf-svc-user-identity-outbox`
- Container entrypoint: `python -m user_service.job`
- Database: Neon PostgreSQL through `PF_SVC_USER_DATABASE_URL`
- Identity Platform project: `GOOGLE_CLOUD_PROJECT`
- Batch size: `PF_SVC_USER_OUTBOX_BATCH_SIZE` (default `50`)
- Authentication: Application Default Credentials; no service-account key files.

The Job is the only component that receives the minimum Identity Platform administration
permission needed to disable users and revoke refresh tokens. `pf-svc-user` runtime does not
receive that permission.

## Proxy-token enforcement and rollback

- `pf-svc-gateway-proxy` must keep sending `X-PF-Proxy-Token`; without it every route
  except `GET /health` returns `401`.
- `pf-svc-user` needs egress to `www.googleapis.com` to fetch Google certificates; if it
  is blocked, routes return `503 PROXY_AUTH_UNAVAILABLE`.
- Rollback: shift Cloud Run traffic to the previous `pf-svc-user` revision, then revert
  the pull request.

## IAM separation

Use separate service identities:

| Identity | Required access |
| --- | --- |
| Job runtime | Neon runtime role for `USR_USER`/`USR_IDENTITY_ACTION_OUTBOX`; project-scoped Identity Platform administration role after validating the exact required permissions |
| Scheduler caller | Permission to execute this Cloud Run Job only; do not grant it Identity Platform administration |
| Manual operator | Validated override permission to execute the Job; no database credentials and no service invoker role on `pf-svc-user` |

The service also verifies in code that each request carries an ID token (`X-PF-Proxy-Token`)
of the proxy service account for this service's URL (constants `PROXY_SERVICE_ACCOUNT_EMAIL`
and `PROXY_TOKEN_AUDIENCE` in `api.py`); changing either requires a code change and a
coordinated proxy deployment. The proxy must send that header before this change is deployed.

Before deployment, confirm the provider's current role-to-permission mapping for the Identity
Platform API and Cloud Run Job execution. Do not broaden roles to make a failed deployment pass.

## Scheduler shape

The Scheduler target invokes the Cloud Run Job **once per hour** (`0 * * * *`, time zone
`America/Santiago`) and supplies no user data. The Job processes a bounded batch and exits.
Retries are safe because outbox rows are claimed with `FOR UPDATE SKIP LOCKED`, actions have
idempotency keys, and failed rows receive a future `available_at` time.

The hourly cadence is deliberate: the user base is tiny and identity actions are rare, so a
per-minute run mostly started the Job to find an empty outbox at a continuous Cloud Run cost. The
cadence only bounds how long the Identity Platform disable and refresh-token revocation can lag
behind an emergency disable or self-deactivation (up to one hour). It does not delay access
blocking: the status is written to the database first and the gateway proxy honors it within its
60-second cache. To process the outbox immediately, run the Job by hand:

```bash
gcloud run jobs execute pf-svc-user-identity-outbox --region REGION
```

Revisit the cadence if the user base or the volume of identity actions grows. The Scheduler name
keeps the historical `-minute` suffix; renaming it would require recreating the resource.

Illustrative commands, to be reviewed with project-specific service accounts and secret wiring:

```bash
gcloud run jobs deploy pf-svc-user-identity-outbox \
  --image REGION-docker.pkg.dev/PROJECT/pf-svc-user:TAG \
  --region REGION \
  --service-account JOB_RUNTIME_SERVICE_ACCOUNT \
  --set-env-vars GOOGLE_CLOUD_PROJECT=PROJECT \
  --set-env-vars PF_SVC_USER_OUTBOX_BATCH_SIZE=50 \
  --set-secrets PF_SVC_USER_DATABASE_URL=SECRET_NAME:VERSION

gcloud scheduler jobs create http pf-svc-user-identity-outbox-minute \
  --schedule='0 * * * *' \
  --time-zone='America/Santiago' \
  --uri='https://run.googleapis.com/apis/run.googleapis.com/v1/namespaces/PROJECT/jobs/pf-svc-user-identity-outbox:run' \
  --oauth-service-account-email SCHEDULER_SERVICE_ACCOUNT \
  --oauth-token-scope='https://www.googleapis.com/auth/cloud-platform' \
  --location REGION
```

Replace placeholders only during an approved deployment change. Do not put database URLs,
service-account keys, or personal identity data in this repository.
