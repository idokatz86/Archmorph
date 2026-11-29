# Archmorph Release Checklist

Use this checklist before promoting a build to production or enabling scaffolded capabilities for a tenant.

## 1. Branch And Version

- Release branch is `main` for production. Archmorph does not maintain a separate staging environment.
- Root [VERSION](../VERSION) contains the intended stable semantic version.
- `python3 scripts/sync_version.py --check` confirms backend, frontend, package, badge, PRD, OpenAPI, diagram, and changelog version signals match it.
- `python3 scripts/lint_public_metadata.py` confirms public files contain placeholders rather than environment inventory.
- [CHANGELOG.md](../CHANGELOG.md) has an `[Unreleased]` entry describing the release.
- Documentation reflects the actual feature maturity: `Live`, `Beta`, `Scaffold`, or `Planned`.

## 2. Required GitHub Secrets

All secrets must be stored in GitHub Actions secrets or environment secrets. Do not commit values in source files, `.env`, `terraform.tfvars`, workflow logs, or documentation examples.

Core deployment secrets:

- `API_URL`
- `FRONTEND_URL`
- `SWA_DEPLOYMENT_TOKEN`
- `AZURE_SUBSCRIPTION_ID`
- `AZURE_TENANT_ID`
- `AZURE_CLIENT_ID`
- `AZURE_RESOURCE_GROUP`
- `ACR_NAME`
- `ACR_LOGIN_SERVER`
- `CONTAINER_APP_NAME`
- `CONTAINER_APP_ENV`
- `MIGRATION_JOB_NAME`
- `MIGRATION_IDENTITY_NAME`
- `MIGRATION_KEY_VAULT_NAME`
- `MIGRATION_DATABASE_SECRET_NAME`
- `MIGRATION_TFSTATE_KEY`
- `MONITORING_TFSTATE_KEY` -- distinct monitoring state in the existing private migration-state container
- `RELEASE_MANIFEST_HMAC_KEY` — at least 32 bytes; signs final release evidence
	and migration recovery state
- `APPLICATIONINSIGHTS_CONNECTION_STRING` — provides the instrumentation key for secret-free migration lifecycle evidence

Required production repository variables before any Terraform apply:

- `TF_ENABLE_PRODUCTION_INFRA_HARDENING=true`
- `TF_KEY_VAULT_RBAC_AUTHORIZATION_ENABLED=true`
- `TF_BACKEND_CONTAINER_IMAGE`
- `ARCHMORPH_API_KEY`
- `ADMIN_KEY`

Application secrets:

- `AZURE_OPENAI_API_KEY`
- `AZURE_OPENAI_ENDPOINT`
- `ACS_CONNECTION_STRING`
- `ACS_SENDER_EMAIL`
- `LOG_ANALYTICS_WORKSPACE_ID`
- `DATABASE_URL` — PostgreSQL connection string for production
- `REDIS_HOST` or `REDIS_URL` — Redis-backed session/cache store for scaled deployments
- `VISION_CACHE_MAXSIZE` — maximum vision analysis cache entries; default `500`
- `VISION_CACHE_TTL_SECONDS` — vision analysis cache TTL; default `3600`
- `CONTAINER_APP_REPLICA_COUNT` or `CONTAINER_APP_MIN_REPLICAS` — declare intentional multi-replica runtime to the health gate

Production guard env vars:

- `ENFORCE_POSTGRES=true`
- `REQUIRE_REDIS=true`

## 3. Required Quality Gates

Before production promotion, run the local production-parity guard mode at least once after configuration changes:

```bash
docker compose -f docker-compose.yml -f docker-compose.parity.yml up --build
```

The backend must start with PostgreSQL, Redis, `ENFORCE_POSTGRES=true`, and `REQUIRE_REDIS=true`; the admin release gate should report no database/session blockers.

The `CI/CD` workflow must pass before release:

- The separate `Terraform Production` plan uses the primary `infra` root.
  Its AzureRM provider disables automatic provider registration, so a plan
  cannot silently register Azure namespaces before review; if a namespace is
  missing, stop and resolve that prerequisite through an approved process.
- Production deployment is manual: dispatch `CI/CD` from protected `main` and
  set `confirm_production_deploy` to `true` only for the reviewed source SHA.
  Pushes to `main` run CI only; they do not publish release images or start
  production mutation jobs. `review_mode` defaults to `independent`; the
  confirmed dispatch runs the hosted build/scan/attestation and production
  release stages.
- Before a release build, `release-ready` aggregates the required CI jobs and
  the latest successful security, Playwright, backend performance, and
  full-spine SLO runs for the exact `main` commit. It writes an immutable
  decision artifact bound to the repository, source SHA, and workflow run
  attempt. Both production jobs verify its digest and identity before Azure
  login; missing, stale, failed, or mismatched evidence blocks the release.
- `migration-bootstrap-plan` runs on the dedicated private runner before the
  deployment job. It validates the isolated backend tuple, uses Terraform import
  blocks (never `terraform import`) for adoption, and rejects any create, update,
  replacement, or deletion of infrastructure. State adoption must still be
  reviewed in the saved plan. Any infrastructure change requires a separately
  reviewed plan and workflow change. The job binds the plan to both state
  identities, the provider lockfile, exact Terraform version, source SHA, and
  producing workflow run attempt, and uploads only the encrypted saved plan.
  Provider auto-registration is disabled in this Terraform root so planning
  cannot silently register Azure namespaces.
  Review the complete plan summary and exact source SHA before approval.
  In independent mode, configure the `production` environment with at least
  one independent named reviewer, prevent self-review, and disable
  administrator bypass. Its first approval authorizes read-only planning; a
  separate approval after the plan is visible authorizes the exact saved plan.
  Both workflow jobs verify the selected review policy before Azure OIDC login.
  A branch policy alone is not an approval gate.
  An independent-mode retry of only failed jobs reuses the successful plan job's
  recorded attempt; if that artifact has expired, generate and review a new plan.
- For a one-person, personally owned repository only, the owner may explicitly
  accept the loss of independent human review and select `review_mode=solo-owner`
  for a specific dispatch. Create two approval-only environments,
  `production-solo-plan` and `production-solo-deploy`, with no secrets. Each
  must require exactly the repository owner as its sole named user reviewer,
  allow self-review, restrict deployments to protected branches, and disable
  administrator bypass. Do not change the shared `production` environment's
  reviewer policy for this exception; it must still restrict protected branches
  and disable administrator bypass. Other workflows retain whatever protection
  that shared environment already has; these separate approvals do not protect
  them. The dispatcher must be the owner, who personally approves planning and,
  after reviewing the exact source SHA and saved-plan summary, separately
  approves deployment. Do not approve on the owner's behalf. The workflow
  verifies GitHub's recorded approval for each distinct environment. Solo-owner
  retries are blocked; dispatch a new run and repeat both approvals. This
  exception is not independent review and does not waive other production gates.
- Release-monitoring resources must already be provisioned by an explicitly
  approved [isolated monitoring plan](../infra/release-monitoring/README.md).
  The six output IDs come from that root, not the primary state; absence or drift
  blocks migration. Planning support does not authorize an infrastructure apply.
  The separate monitoring apply workflow verifies exact plan/ciphertext hashes,
  immutable source/provider identity, current states, live query results, and
  rollout ownership before the saved five-resource apply. Its success and email
  send evidence do not authorize application deployment.
- `build-backend-release`: verifies both GHCR staging packages are private
  and linked to this repository **before** any application-image upload. Existing
  public/unlinked packages, API permission errors, or metadata timeouts block
  publication. A 404 is missing **or inaccessible**, never automatic bootstrap
  authorization. Privacy is rechecked after the application builds. Do not bypass
  either gate or restore the retired public package names.
- `backend-tests`: Ruff, pytest, coverage threshold, OpenAPI export, committed OpenAPI contract snapshot check, backend SBOM, Grype.
- `alembic-migration-smoke`: PostgreSQL plus pgvector structural checks, an empty-schema `014 -> 013 -> 014` cycle, and a seeded N-1 migration test with integrity and lock-budget checks. The N-1 test does not execute both application binaries, and the empty-schema cycle does not prove that production data can be downgraded; populated revision `014` uses fix-forward/bridge recovery.
- `frontend-build`: ESLint, Vitest, Vite build, frontend SBOM, Grype.
- `upload-sarif`: SARIF upload attempted for available scans.
- `deploy-backend`: Terraform validation/policy dependencies; renewable private Azure Blob rollout ownership; rollback-priority checks at schema-safe boundaries; exact traffic capture; GitHub build attestation plus OCI-label/embedded-contract verification; schema `013`/`014` bridge and signed immutable manifest; authorization-mode-aware Key Vault grant; same-identity secret/`SELECT 1`/schema preflight; exact-head migration; zero-traffic final smoke; exact restoration trap; production health verify.
  Before mutation, the configured migration environment must match the live app's
  full environment identity and private-network subnet. Any existing dedicated
  migration identity retains its region; a stale environment setting must not
  trigger identity replacement or public Key Vault access.
  Schema discovery reads the exact run-attempt marker and immutable image-bound
  preflight record from the environment's durable Log Analytics console logs,
  with bounded ingestion retries. Missing, duplicate, stale, or unsupported
  evidence fails closed without depending on replica retention.
- `deploy-frontend`: runs only after backend success, deploys the tested artifact, verifies routed pages, and restores the prior successful artifact on failure.
	On the first bridge rollout only, no previous complete artifact contract may
	exist; failure remains release-blocking and the bridge keeps the API compatible
	with the prior frontend instead of attempting an unverified rollback.
- `post-deploy-smoke`: deployed frontend, routed frontend URLs, API health, and OpenAPI schema checks.

Staging uses `archmorph-api-release-staging-v2` and
`archmorph-api-bridge-release-staging-v2`. Production ACR repository names,
immutable digest verification, scan/attestation gates, and rollback contracts are
unchanged. One-time setup uses the owner-only `Bootstrap private release staging`
workflow. Before dispatch, the owner must verify absence of both exact names using
authenticated owner-scoped package inventory with `read:packages` access. Only
then confirm `owner_verified_absence=true` on protected `main`. The bootstrap
publishes only empty scratch images from isolated contexts and verifies privacy.
Normal releases cannot invoke bootstrap from an ambiguous metadata response.
A failed empty bootstrap must be investigated before retrying; it does
not authorize uploading application code to a public package. The manually
dispatched emergency cleanup workflow checks visibility and repository ownership
before deleting these staging packages; deletion still requires operator approval.

The supporting workflows should also be green or explicitly reviewed:

- If the required migration/bridge alerts or their six output identities are
  absent, follow the [scoped monitoring prerequisite plan](operations/release-monitoring-plan.md).
  A preparation request is not authorization to provision monitoring or resume
  migration; keep the applied-alert gate intact.

- `Security Scanning`
- `Backend Performance K6 Tests`
- `Playwright Tests`
- `Live Export Full-Spine Smoke` (required for PRs that touch Live export/IaC/HLD/cost/auth-capability/frontend export surfaces)
- `E2E Health Monitoring`

Generated artifact validation coverage is tracked in the [Generated Artifact Validation Matrix](GENERATED_ARTIFACT_VALIDATION_MATRIX.md). Review that matrix when a release changes Architecture Package, diagram, IaC, HLD, cost, or OpenAPI output behavior.

## 4. Manual Smoke Checks

After deployment, verify:

- Frontend root loads without console-blocking errors.
- `/#translator` opens the translator workflow.
- `/#playground` opens the sample playground.
- `${API_URL}/health` passes `scripts/health_gate.sh`: status must be `healthy`, scheduled jobs must be fresh, and Redis must report either `ok` or `disabled_optional`. `missing_required` is release-blocking.
- The green backend revision must successfully run `/api/service-updates/storage-preflight` and `/api/service-updates/run-now` with `X-API-Key: ARCHMORPH_API_KEY` before traffic shift; this validates API authentication, `AZURE_STORAGE_ACCOUNT_URL`, and the managed-identity Blob Storage read/write/list path.
- Confirm the bridge was directly verified and routed on schema `013` before
	migration. Its signed manifest must name an explicit revision, immutable image,
	source SHA, and accepted schemas `013`/`014`. For the first rollout, confirm
	the bridge base is the exact current immutable release image. The overlay
	adapts readiness for 013/014 and exposes liveness/readiness/schema metadata.
	It also serves only the reviewed authenticated workspace/analysis/version/
	artifact/decision reads through transaction-read-only, tenant-scoped SQL.
	Writes, effectful or unclassified GETs, and unsupported parameters return a
	retryable maintenance response; every bridge response is `no-store`.
- Confirm `PRODUCTION_RUNNER_LABELS` selects the reviewed, dedicated Azure
  private-network runner (`self-hosted`, `Linux`, `X64`,
  `archmorph-production-private`) with private DNS/network reachability to
  rollout-coordination and application storage endpoints. This is an
  operator-started, ephemeral self-hosted runner, not a GitHub-hosted runner:
  start the deallocated VM and register it with a short-lived registration
  token through protected parameters only for an explicitly authorized job.
  After the job, deregister it, remove the temporary Run Command resource, and
  deallocate the VM. Missing runner/network configuration blocks release; public
  Blob access is never enabled as a deployment fallback.
- Confirm the same-identity migration preflight succeeded with one validated
	canonical JSON runtime envelope accepting revision `013` and the reviewed
	target before Alembic ran.
- Confirm final green stayed at exactly zero traffic until direct smoke passed
	and the exact pre-shift manifest is retained for restoration.
- `${API_ROOT}/openapi.json` loads and reports `Archmorph API`.
- Run the [Production Architecture Package Smoke](PRODUCTION_SMOKE_ARCHITECTURE_PACKAGE.md) workflow with `strict_freshness=true`; retain the summary and artifact bundle for release evidence.
- Confirm each changed generated artifact has an owner, validation command or explicit gap note, fixture, release evidence location, and gap tracking entry in the [Generated Artifact Validation Matrix](GENERATED_ARTIFACT_VALIDATION_MATRIX.md).
- A sample diagram can complete analysis without requiring customer data.
- Export actions that are part of the live path still produce files: Architecture Package HTML, target SVG, DR SVG, HLD, cost CSV, IaC, and at least one classic diagram format.
- Drift baseline smoke: run the sample drift audit, accept/reject one non-green finding, and export the Markdown report.

## 5. Scaffolded Feature Gate

These flags default to disabled and require owner approval before enabling:

- `deploy_engine`
- `live_cloud_scanner`
- `enterprise_sso_scim`

Billing remains intentionally disabled/out of scope for this release.

Frontend opt-in flags use matching `VITE_FEATURE_FLAG_*` names, for example `VITE_FEATURE_FLAG_DEPLOY_ENGINE=true`.

Before enabling any scaffolded feature, confirm:

- Tenant-specific credentials and permissions are configured.
- Secrets are in GitHub/Azure secret stores, not source control.
- Rollback or disablement path is documented.
- Tests cover the enabled tenant path.
- Customer-facing copy clearly states preview/beta status when appropriate.
- Admin release gate shows the expected version/SHA metadata and required smoke checks before the flag is enabled.
- Admin release gate readiness has no database/session release blockers, or the blocker is explicitly accepted for a non-production environment.

## 6. Rollback

- Follow the [rollback runbook](runbooks/rollback.md) during production incidents; target a verified rollback in under 10 minutes.
- Prefer `rollback.yml` and supply the exact successful release run **and
	attempt** containing the signed final manifest, or a retained signed manifest
	after artifact expiry. The workflow refuses arbitrary revisions and historical
	fallback, verifies image/source/schema contract at zero traffic, shifts, and
	proves normal authenticated health.
- The rollback dispatch is not placed in the shared GitHub concurrency queue.
	A separate least-privilege OIDC job publishes and maintains Azure Blob priority
	before production approval. The approved job claims it, waits boundedly for any
	migration execution, wins deterministic rollback ordering, acquires exclusive
	rollout ownership, and rechecks quiescence before activation or traffic.
- Use bridge manifests only for supervised migration recovery; never select one
	as a routine manual rollback target.
- Never select the first active or previous-created revision after migration `014`.
- Use direct `az containerapp` traffic commands only as the fallback path documented in the runbook.
- If frontend release is bad, redeploy the previous Static Web Apps artifact or revert and let CI/CD redeploy.
- Do not use `terraform destroy` or `azd down` as normal rollback; they are disaster teardown commands.
- After rollback, run `post-deploy-smoke` or `E2E Health Monitoring` manually.

## 7. Evidence To Keep

- Git commit SHA.
- GitHub Actions run URL.
- Smoke-test output summary and Architecture Package smoke artifact manifest.
- Enabled feature flags and tenant scope.
- Signed final manifest for every successful routine or migration release,
  including exact revision, immutable image digest, source SHA, observed schema,
	schema-contract digest, platform, canonical build-provenance digest, and both
	build and release run identities. Retain the verified GitHub attestation,
	exact OCI inspection, and embedded schema contract. Retain migration bridge
	evidence only with its migration recovery record.
- For manual Helm, retain the exact successful CI/CD build run and attempt used
	by `Helm Release`; direct repository/digest/source inputs are not accepted.
- Migration preflight/migration execution names, immutable image, schema
	current/target values, statuses, and success evidence markers.
- Any known optional dependency warnings accepted for release, including the Redis `disabled_optional` mode when `checks.redis_readiness.require_redis=false` and `checks.redis_readiness.scale_blocked=false`. Required `degraded`, `unhealthy`, `missing_required`, or `scale_blocked=true` production health is release-blocking.
