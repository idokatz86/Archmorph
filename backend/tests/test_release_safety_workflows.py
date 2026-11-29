import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
ROLLBACK_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "rollback.yml"
MONITORING_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "monitoring.yml"
MIGRATION_BOOTSTRAP = REPO_ROOT / "infra" / "migration-bootstrap" / "main.tf"
MAIN_TERRAFORM = REPO_ROOT / "infra" / "main.tf"
MONITORING_TERRAFORM = REPO_ROOT / "infra" / "release-monitoring" / "main.tf"
HELM_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "helm-release.yml"
TERRAFORM_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "terraform-prod.yml"
MIGRATION_ALERT_SPECS = REPO_ROOT / "infra" / "monitoring" / "migration-alert-specs.json"
ROLLOUT_HELPER = REPO_ROOT / "scripts" / "containerapp_rollout.py"
REVIEW_GUARD = REPO_ROOT / "scripts" / "verify_production_review.py"
RELEASE_READINESS = REPO_ROOT / "scripts" / "release_readiness.py"
RELEASE_CHECKLIST = REPO_ROOT / "docs" / "RELEASE_CHECKLIST.md"
ROLLBACK_RUNBOOK = REPO_ROOT / "docs" / "runbooks" / "rollback.md"


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _step_by_name(steps: list[dict], name: str) -> dict:
    for step in steps:
        if step.get("name") == name:
            return step
    raise AssertionError(f'Expected workflow step "{name}"')


def _canonical_kql(query: str) -> str:
    return "\n".join(
        " ".join(line.strip().split())
        for line in query.splitlines()
        if line.strip()
    )


def _terraform_alert_block(terraform: str, resource_name: str) -> str:
    marker = (
        'resource "azurerm_monitor_scheduled_query_rules_alert_v2" '
        f'"{resource_name}" {{'
    )
    start = terraform.index(marker)
    depth = 0
    for index in range(start + len(marker) - 1, len(terraform)):
        if terraform[index] == "{":
            depth += 1
        elif terraform[index] == "}":
            depth -= 1
            if depth == 0:
                return terraform[start : index + 1]
    raise AssertionError(f"Unterminated Terraform alert resource {resource_name}")


def test_ci_production_deploy_requires_explicit_manual_confirmation():
    workflow = _load(CI_WORKFLOW)
    dispatch = workflow[True]["workflow_dispatch"]
    confirmation = dispatch["inputs"]["confirm_production_deploy"]

    assert confirmation["type"] == "boolean"
    assert confirmation["required"] is True
    assert confirmation["default"] is False
    review_mode = dispatch["inputs"]["review_mode"]
    assert review_mode["type"] == "choice"
    assert review_mode["required"] is True
    assert review_mode["default"] == "independent"
    assert review_mode["options"] == ["independent", "solo-owner"]
    for job_name in (
        "release-ready",
        "build-backend-release",
        "scan-backend-release",
        "attest-backend-release",
        "solo-plan-approval",
        "migration-bootstrap-plan",
        "solo-deploy-approval",
        "deploy-backend",
        "deploy-frontend",
        "post-deploy-smoke",
        "production-browser-synthetic-gate",
    ):
        condition = workflow["jobs"][job_name]["if"]
        assert "github.event_name == 'workflow_dispatch'" in condition
        assert "inputs.confirm_production_deploy" in condition
        assert "github.ref == 'refs/heads/main'" in condition


def test_ci_includes_pgvector_empty_schema_structural_migration_cycle():
    workflow = _load(CI_WORKFLOW)
    job = workflow["jobs"]["alembic-migration-smoke"]
    rollout_job = workflow["jobs"]["rollout-contracts"]

    assert job["services"]["postgres"]["image"] == "pgvector/pgvector:pg16"
    assert job["services"]["redis"]["image"] == "redis:7.4-alpine"
    assert job["env"]["POSTGRES_USER"] == "archmorph"
    assert job["env"]["POSTGRES_DB"] == "archmorph"
    assert job["env"]["ARCHMORPH_TEST_REDIS_URL"] == "redis://127.0.0.1:6379/15"
    rollout_contracts = _step_by_name(
        rollout_job["steps"],
        "Run deterministic rollout contracts",
    )["run"]
    assert "backend/tests/test_rollout_telemetry.py" in rollout_contracts
    assert "backend/tests/test_migration_runtime_contract.py" in rollout_contracts
    assert "backend/tests/test_azure_cli_parser_contract.py" in rollout_contracts
    assert "backend/tests/test_run_migrations.py" in rollout_contracts
    assert "backend/tests/test_helm_release_contract.py" in rollout_contracts
    assert "backend/tests/test_kubernetes_lease.py" in rollout_contracts
    assert "backend/tests/test_azure_rollout_lease.py" in rollout_contracts
    assert "backend/tests/test_release_provenance.py" in rollout_contracts
    assert "backend/tests/test_containerapp_revision_builder.py" in rollout_contracts
    assert "backend/tests/test_bridge_overlay.py" in rollout_contracts
    parser_contract = _step_by_name(
        rollout_job["steps"],
        "Verify pinned Azure CLI migration-args parser contract",
    )
    assert parser_contract["uses"] == "azure/CLI@v3"
    assert parser_contract["with"]["azcliversion"] == "2.86.0"
    assert parser_contract["with"]["inlineScript"] == (
        "python3 scripts/azure_cli_parser_contract.py "
        "--require-az --expected-version 2.86.0"
    )

    run_script = _step_by_name(
        job["steps"],
        "Run empty-schema structural migration compatibility cycle",
    )["run"]
    assert "python -m alembic heads" in run_script
    assert "python -m alembic upgrade head --sql" in run_script
    assert "python -m alembic upgrade head" in run_script
    assert "python -m alembic downgrade 013" in run_script
    assert "python -m alembic upgrade 014" in run_script
    assert "python -m alembic downgrade base" not in run_script
    assert 'DATABASE_SCHEME="postgresql"' in run_script
    assert "printf -v DATABASE_URL '%s://%s:%s@127.0.0.1:5432/%s'" in run_script
    assert 'export DATABASE_URL ARCHMORPH_TEST_POSTGRES_URL="$DATABASE_URL"' in run_script

    contracts = _step_by_name(
        job["steps"],
        "Run canonical PostgreSQL, Redis, migration, and Helm contracts",
    )["run"]
    assert "tests/test_workspace_store_postgres.py" in contracts
    assert "tests/test_canonical_state_migration_postgres.py" in contracts
    assert "tests/test_bridge_overlay_postgres.py" in contracts
    assert "tests/test_helm_secret_contract.py" in contracts
    assert 'DATABASE_SCHEME="postgresql"' in contracts
    assert "printf -v DATABASE_URL '%s://%s:%s@127.0.0.1:5432/%s'" in contracts


def test_production_release_is_bound_to_readiness_decision_before_azure_login():
    jobs = _load(CI_WORKFLOW)["jobs"]
    readiness = jobs["release-ready"]
    assert set(readiness["needs"]) >= {
        "backend-tests", "backend-latency-budget", "frontend-build",
        "openapi-client-drift", "alembic-migration-smoke", "rollout-contracts",
        "iac-validate", "terraform-config-validate", "terraform-policy-as-code",
        "source-boundaries", "repository-policy", "cli-full-spine-smoke",
    }
    record = _step_by_name(readiness["steps"], "Record same-commit release readiness decision")
    assert "scripts/release_readiness.py create" in record["run"]
    assert "head_sha=$GITHUB_SHA" in record["run"]
    assert "security.yml playwright.yml backend-performance.yml sla-spine.yml" in record["run"]
    assert "release-ready" in jobs["build-backend-release"]["needs"]

    for job_name in ("migration-bootstrap-plan", "deploy-backend"):
        job = jobs[job_name]
        assert "release-ready" in job["needs"]
        steps = job["steps"]
        download = _step_by_name(steps, "Download release readiness decision")
        verify = _step_by_name(steps, "Verify release readiness decision")
        assert "needs.release-ready.outputs.run_attempt" in download["with"]["name"]
        assert verify["env"]["EXPECTED_DECISION_SHA256"] == "${{ needs.release-ready.outputs.sha256 }}"
        assert "scripts/release_readiness.py verify" in verify["run"]
        assert steps.index(download) < steps.index(verify) < steps.index(
            _step_by_name(steps, "Azure Login (OIDC)")
        )


def test_solo_owner_uses_distinct_approval_jobs_without_production_credentials():
    jobs = _load(CI_WORKFLOW)["jobs"]
    plan_approval = jobs["solo-plan-approval"]
    deploy_approval = jobs["solo-deploy-approval"]
    assert plan_approval["environment"] == "production-solo-plan"
    assert deploy_approval["environment"] == "production-solo-deploy"
    assert "attest-backend-release" in plan_approval["needs"]
    assert "migration-bootstrap-plan" in deploy_approval["needs"]
    for job in (plan_approval, deploy_approval):
        assert job["runs-on"] == "ubuntu-latest"
        assert "inputs.review_mode == 'solo-owner'" in job["if"]
        assert "secrets." not in json.dumps(job)
        assert "id-token" not in job.get("permissions", {})
        assert '$GITHUB_RUN_ATTEMPT" != "1"' in job["steps"][0]["run"]

    for stage, job_name in (("plan", "migration-bootstrap-plan"), ("deploy", "deploy-backend")):
        job = jobs[job_name]
        approval_job = f"solo-{stage}-approval"
        assert approval_job in job["needs"]
        assert f"needs.{approval_job}.result == 'success'" in job["if"]
        assert f"needs.{approval_job}.result == 'skipped'" in job["if"]
        protection = _step_by_name(job["steps"], "Verify required production review protection")
        assert f"environments/production-solo-{stage}" in protection["run"]
        assert 'actions/runs/$GITHUB_RUN_ID/approvals' in protection["run"]
        assert f"--stage {stage}" in protection["run"]
        assert protection["env"]["APPROVAL_JOB_RESULT"] == f"${{{{ needs.{approval_job}.result }}}}"
        assert protection["env"]["APPROVAL_JOB_ATTEMPT"] == (
            f"${{{{ needs.{approval_job}.outputs.run_attempt }}}}"
        )


def test_release_docs_call_downgrade_cycle_structural_and_require_fix_forward():
    checklist = RELEASE_CHECKLIST.read_text(encoding="utf-8")
    runbook = ROLLBACK_RUNBOOK.read_text(encoding="utf-8")
    for document in (checklist, runbook):
        assert "empty-schema" in document
        assert "production" in document
        assert "fix-forward" in document
    assert "not production\nrollback" in runbook
    assert "nonempty-data regression" in runbook
    assert "migration-bootstrap-plan" in checklist
    assert "independent named reviewer" in checklist
    assert "disable" in checklist and "administrator bypass" in checklist
    assert "review_mode=solo-owner" in checklist
    assert "Do not approve on the owner's behalf" in checklist
    assert "never `terraform import`" in checklist
    assert "exact Terraform version" in checklist
    assert "Both workflow jobs verify" in checklist


@pytest.fixture
def release_readiness_inputs(tmp_path):
    source_sha = "a" * 40
    internal_jobs = (
        "azure-skills-governance", "container-image-pins", "source-boundaries",
        "repository-policy", "backend-tests", "backend-latency-budget",
        "rollout-contracts", "alembic-migration-smoke", "iac-validate",
        "terraform-config-validate", "terraform-policy-as-code",
        "cli-full-spine-smoke", "frontend-build", "openapi-client-drift",
    )
    needs = {job: {"result": "success"} for job in internal_jobs}
    needs_file = tmp_path / "needs.json"
    needs_file.write_text(json.dumps(needs), encoding="utf-8")
    for index, workflow in enumerate(
        ("security.yml", "playwright.yml", "backend-performance.yml", "sla-spine.yml"),
        start=1,
    ):
        run = {
            "id": index,
            "run_attempt": 1,
            "path": f".github/workflows/{workflow}",
            "head_branch": "main",
            "head_sha": source_sha,
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "created_at": "2026-11-26T18:48:16Z",
            "repository": {"full_name": "owner/repo"},
        }
        (tmp_path / f"{workflow}.json").write_text(
            json.dumps({"workflow_runs": [run]}), encoding="utf-8",
        )
    return {
        "dir": tmp_path,
        "needs": needs_file,
        "source_sha": source_sha,
        "manifest": tmp_path / "release-ready.json",
    }


def _create_release_readiness(inputs):
    return subprocess.run(
        [
            sys.executable, str(RELEASE_READINESS), "create",
            "--needs", str(inputs["needs"]),
            "--workflow-evidence-dir", str(inputs["dir"]),
            "--repository", "owner/repo",
            "--source-sha", inputs["source_sha"],
            "--run-id", "123", "--run-attempt", "1",
            "--output", str(inputs["manifest"]),
        ],
        capture_output=True, text=True, check=False,
    )


@pytest.mark.parametrize(
    "failure",
    ["failed-internal", "skipped-internal", "missing-internal", "wrong-sha",
     "wrong-branch", "wrong-repository", "wrong-event", "failed-latest",
     "missing-external"],
)
def test_release_readiness_rejects_missing_or_untrusted_evidence(
    release_readiness_inputs, failure,
):
    inputs = release_readiness_inputs
    if failure.endswith("-internal"):
        needs = json.loads(inputs["needs"].read_text(encoding="utf-8"))
        if failure == "missing-internal":
            del needs["backend-tests"]
        else:
            needs["backend-tests"]["result"] = (
                "failure" if failure == "failed-internal" else "skipped"
            )
        inputs["needs"].write_text(json.dumps(needs), encoding="utf-8")
    else:
        path = inputs["dir"] / "security.yml.json"
        evidence = json.loads(path.read_text(encoding="utf-8"))
        run = evidence["workflow_runs"][0]
        if failure == "wrong-sha":
            run["head_sha"] = "b" * 40
        elif failure == "wrong-branch":
            run["head_branch"] = "feature"
        elif failure == "wrong-repository":
            run["repository"]["full_name"] = "other/repo"
        elif failure == "wrong-event":
            run["event"] = "pull_request"
        elif failure == "failed-latest":
            evidence["workflow_runs"].append({
                **run, "id": 99, "created_at": "2026-11-27T18:48:16Z",
                "conclusion": "failure",
            })
        else:
            evidence["workflow_runs"] = []
        path.write_text(json.dumps(evidence), encoding="utf-8")

    result = _create_release_readiness(inputs)
    assert result.returncode != 0
    assert "::error::" in result.stderr
    assert not inputs["manifest"].exists()


def test_release_readiness_manifest_binds_verified_evidence_to_run_and_sha(
    release_readiness_inputs,
):
    inputs = release_readiness_inputs
    result = _create_release_readiness(inputs)
    assert result.returncode == 0, result.stderr
    manifest = json.loads(inputs["manifest"].read_text(encoding="utf-8"))
    assert manifest["source_sha"] == inputs["source_sha"]
    assert manifest["workflow_run_id"] == 123
    assert manifest["external_workflows"]["security.yml"]["run_id"] == 1
    digest = hashlib.sha256(inputs["manifest"].read_bytes()).hexdigest()

    def verify(expected_sha, expected_attempt, expected_digest):
        return subprocess.run(
            [
                sys.executable, str(RELEASE_READINESS), "verify",
                "--manifest", str(inputs["manifest"]),
                "--expected-digest", expected_digest,
                "--repository", "owner/repo", "--source-sha", expected_sha,
                "--run-id", "123", "--run-attempt", expected_attempt,
            ],
            capture_output=True, text=True, check=False,
        )

    assert verify(inputs["source_sha"], "1", digest).returncode == 0
    assert verify("b" * 40, "1", digest).returncode != 0
    assert verify(inputs["source_sha"], "2", digest).returncode != 0
    inputs["manifest"].write_text('{"tampered": true}', encoding="utf-8")
    assert verify(inputs["source_sha"], "1", digest).returncode != 0


def _review_environment(
    *,
    name="production",
    environment_id=10,
    prevent_self_review=False,
    reviewers=None,
    can_admins_bypass=False,
    protected_branches=True,
):
    if reviewers is None:
        reviewers = [{"type": "User", "reviewer": {"login": "owner"}}]
    return {
        "name": name,
        "id": environment_id,
        "can_admins_bypass": can_admins_bypass,
        "deployment_branch_policy": {"protected_branches": protected_branches},
        "protection_rules": [{
            "type": "required_reviewers",
            "prevent_self_review": prevent_self_review,
            "reviewers": reviewers,
        }],
    }


@pytest.mark.parametrize(
    ("environment", "mode", "allowed"),
    [
        pytest.param(
            _review_environment(prevent_self_review=True),
            "independent", True, id="independent",
        ),
        pytest.param(
            _review_environment(), "independent", False,
            id="independent-rejects-self-review",
        ),
        pytest.param(
            _review_environment(reviewers=[]), "independent", False, id="reviewer-missing",
        ),
        pytest.param(
            _review_environment(can_admins_bypass=True), "independent", False,
            id="administrator-bypass",
        ),
        pytest.param(
            _review_environment(protected_branches=False), "independent", False,
            id="unprotected-branches",
        ),
        pytest.param(
            _review_environment(), "unsupported", False, id="unknown-mode",
        ),
    ],
)
def test_independent_production_review_guard_fails_closed(tmp_path, environment, mode, allowed):
    environment_file = tmp_path / "production-environment.json"
    environment_file.write_text(json.dumps(environment), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable, str(REVIEW_GUARD), str(environment_file),
            "--mode", mode, "--owner", "owner", "--actor", "someone",
            "--triggering-actor", "someone",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) is allowed
    if not allowed:
        assert "::error::" in result.stderr


@pytest.mark.parametrize("stage", ["plan", "deploy"])
@pytest.mark.parametrize(
    "failure",
    [None, "production-bypass", "production-unprotected", "shared-self-review",
     "approval-bypass", "approval-unprotected", "wrong-reviewer", "team-reviewer",
     "multiple-reviewers", "self-review-disabled", "missing-reviewer",
     "wrong-actor", "wrong-triggering-actor", "missing-approval", "rejected-approval",
     "wrong-approver", "wrong-environment", "duplicate-approval", "failed-job",
     "retried-run", "old-job-attempt"],
)
def test_solo_production_review_requires_isolated_recorded_owner_approval(
    tmp_path, stage, failure,
):
    production = _review_environment()
    production["protection_rules"] = []
    approval_name = f"production-solo-{stage}"
    approval = _review_environment(name=approval_name, environment_id=42)
    review = {
        "state": "approved",
        "user": {"login": "OWNER"},
        "environments": [{"id": 42, "name": approval_name}],
    }
    reviews = [review]
    actor = triggering_actor = "owner"
    run_attempt = job_attempt = 1
    job_result = "success"
    if failure == "production-bypass":
        production["can_admins_bypass"] = True
    elif failure == "production-unprotected":
        production["deployment_branch_policy"]["protected_branches"] = False
    elif failure == "shared-self-review":
        production["protection_rules"] = _review_environment()["protection_rules"]
    elif failure == "approval-bypass":
        approval["can_admins_bypass"] = True
    elif failure == "approval-unprotected":
        approval["deployment_branch_policy"]["protected_branches"] = False
    elif failure == "wrong-reviewer":
        approval["protection_rules"][0]["reviewers"][0]["reviewer"]["login"] = "other"
    elif failure == "team-reviewer":
        approval["protection_rules"][0]["reviewers"][0]["type"] = "Team"
    elif failure == "multiple-reviewers":
        approval["protection_rules"][0]["reviewers"].append(
            {"type": "User", "reviewer": {"login": "other"}}
        )
    elif failure == "self-review-disabled":
        approval["protection_rules"][0]["prevent_self_review"] = True
    elif failure == "missing-reviewer":
        approval["protection_rules"][0]["reviewers"] = []
    elif failure == "wrong-actor":
        actor = "other"
    elif failure == "wrong-triggering-actor":
        triggering_actor = "other"
    elif failure == "missing-approval":
        reviews = []
    elif failure == "rejected-approval":
        review["state"] = "rejected"
    elif failure == "wrong-approver":
        review["user"]["login"] = "other"
    elif failure == "wrong-environment":
        review["environments"][0]["id"] = 99
    elif failure == "duplicate-approval":
        reviews.append(review)
    elif failure == "failed-job":
        job_result = "failure"
    elif failure == "retried-run":
        run_attempt = job_attempt = 2
    elif failure == "old-job-attempt":
        job_attempt = 2

    paths = {}
    for name, value in (("production", production), ("approval", approval), ("reviews", reviews)):
        paths[name] = tmp_path / f"{name}.json"
        paths[name].write_text(json.dumps(value), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable, str(REVIEW_GUARD), str(paths["production"]),
            "--mode", "solo-owner", "--owner", "owner", "--actor", actor,
            "--triggering-actor", triggering_actor, "--stage", stage,
            "--approval-environment", str(paths["approval"]),
            "--reviews", str(paths["reviews"]), "--approval-job-result", job_result,
            "--approval-job-attempt", str(job_attempt), "--run-attempt", str(run_attempt),
        ],
        capture_output=True, text=True, check=False,
    )
    assert (result.returncode == 0) is (failure is None), result.stderr
    if failure is not None:
        assert "::error::" in result.stderr


def test_backend_deploy_runs_isolated_bootstrap_and_exact_head_migration_before_green():
    workflow = _load(CI_WORKFLOW)
    deploy = workflow["jobs"]["deploy-backend"]
    plan_job = workflow["jobs"]["migration-bootstrap-plan"]

    assert "alembic-migration-smoke" in deploy["needs"]
    assert "terraform-config-validate" in deploy["needs"]
    assert "terraform-policy-as-code" in deploy["needs"]
    assert "migration-bootstrap-plan" in deploy["needs"]
    assert "needs.solo-plan-approval.result == 'success'" in plan_job["if"]
    assert "needs.solo-deploy-approval.result == 'success'" in deploy["if"]
    assert plan_job["runs-on"] == deploy["runs-on"]
    assert plan_job["environment"] == "production"
    assert deploy["environment"] == "production"
    for job in (plan_job, deploy):
        steps = job["steps"]
        protection_step = _step_by_name(
            steps, "Verify required production review protection",
        )
        protection = protection_step["run"]
        assert "gh api" in protection
        assert "scripts/verify_production_review.py" in protection
        assert '--mode "$REVIEW_MODE"' in protection
        assert '--owner "$GITHUB_REPOSITORY_OWNER"' in protection
        assert '--actor "$GITHUB_ACTOR"' in protection
        assert '--triggering-actor "$TRIGGERING_ACTOR"' in protection
        assert protection_step["env"]["REVIEW_MODE"] == "${{ inputs.review_mode }}"
        assert protection_step["env"]["TRIGGERING_ACTOR"] == "${{ github.triggering_actor }}"
        assert steps.index(_step_by_name(
            steps, "Verify required production review protection",
        )) < steps.index(_step_by_name(steps, "Azure Login (OIDC)"))
    assert deploy["concurrency"] == {
        "group": "production-backend-rollout",
        "cancel-in-progress": False,
    }
    assert deploy["env"]["MIGRATION_TFSTATE_KEY"] == "${{ secrets.MIGRATION_TFSTATE_KEY }}"
    assert deploy["outputs"]["initial_schema"] == "${{ steps.current_schema.outputs.revision }}"

    environment_preflight = _step_by_name(
        deploy["steps"], "Verify migration environment and preserve identity location",
    )["run"]
    assert 'az containerapp show' in environment_preflight
    assert 'az containerapp env show' in environment_preflight
    assert 'environmentId:properties.managedEnvironmentId' in environment_preflight
    assert 'subnetId:properties.vnetConfiguration.infrastructureSubnetId' in environment_preflight
    assert "verify_migration_bootstrap.py environment" in environment_preflight
    assert "verify_migration_bootstrap.py identity-location" in environment_preflight
    assert 'az identity list' in environment_preflight

    plan = _step_by_name(
        plan_job["steps"], "Plan and validate migration bootstrap without state mutation",
    )["run"]
    assert 'export TF_VAR_migration_identity_location="$MIGRATION_IDENTITY_LOCATION"' in plan
    apply = _step_by_name(deploy["steps"], "Apply migration bootstrap (Phase A)")["run"]
    propagation = _step_by_name(
        deploy["steps"],
        "Wait for migration identity, RBAC, and secret propagation",
    )["run"]
    prepare_migration = _step_by_name(
        deploy["steps"],
        "Prepare exact-head production migration",
    )["run"]
    start_migration = _step_by_name(
        deploy["steps"],
        "Start exact-head production migration",
    )["run"]
    supervision = _step_by_name(
        deploy["steps"],
        "Supervise exact-head production migration",
    )["run"]
    migration = prepare_migration + start_migration + supervision
    preflight = _step_by_name(
        deploy["steps"],
        "Discover schema with same-identity database preflight",
    )["run"]

    assert "terraform -chdir=infra/migration-bootstrap init" in plan
    assert "terraform -chdir=infra init" in plan
    assert "terraform -chdir=infra state list" in plan
    assert "Legacy application state still owns the migration Job" in plan
    assert "reviewed non-destructive removed block" in plan
    assert '-backend-config="key=${MIGRATION_TFSTATE_KEY}"' in plan
    assert '-backend-config="storage_account_name=${MIGRATION_TFSTATE_STORAGE_ACCOUNT}"' in plan
    assert '-backend-config="container_name=${MIGRATION_TFSTATE_CONTAINER}"' in plan
    assert "terraform -chdir=infra/migration-bootstrap validate -no-color" in plan
    assert "terraform -chdir=infra/migration-bootstrap plan" in plan
    assert plan.index("write-imports") < plan.index(
        "terraform -chdir=infra/migration-bootstrap validate -no-color"
    ) < plan.index("terraform -chdir=infra/migration-bootstrap plan")
    assert "terraform -chdir=infra/migration-bootstrap show -json" in plan
    assert "verify_migration_bootstrap.py plan" in plan
    assert "--require-no-infrastructure-changes" in plan
    assert "-out=migration-bootstrap.tfplan" in plan
    assert "-target" not in plan
    assert "write-imports" in plan
    assert "az containerapp job list" in plan
    assert "Migration Job identity is ambiguous" in plan
    assert "terraform -chdir=infra/migration-bootstrap import" not in plan
    assert plan_job["outputs"]["plan_sha256"] == "${{ steps.plan_summary.outputs.plan_sha256 }}"
    assert plan_job["outputs"]["encrypted_plan_sha256"] == "${{ steps.encrypt_plan.outputs.sha256 }}"
    assert plan_job["outputs"]["run_attempt"] == "${{ steps.plan_summary.outputs.run_attempt }}"
    assert plan_job["outputs"]["terraform_version"] == "${{ steps.terraform_version.outputs.version }}"
    deploy_terraform = _step_by_name(deploy["steps"], "Set up Terraform")["with"]
    assert deploy_terraform["terraform_version"] == (
        "${{ needs.migration-bootstrap-plan.outputs.terraform_version }}"
    )
    assert "review required" in _step_by_name(
        plan_job["steps"], "Publish exact migration plan review summary",
    )["run"]
    assert 'echo "run_attempt=$GITHUB_RUN_ATTEMPT" >> "$GITHUB_OUTPUT"' in _step_by_name(
        plan_job["steps"], "Publish exact migration plan review summary",
    )["run"]
    assert "migration-bootstrap-plan-${{ github.run_id }}-${{ github.run_attempt }}" == _step_by_name(
        plan_job["steps"], "Upload encrypted migration plan for approval",
    )["with"]["name"]
    assert _step_by_name(
        deploy["steps"], "Download reviewed migration bootstrap plan (Phase A)",
    )["with"]["name"] == (
        "migration-bootstrap-plan-${{ github.run_id }}-"
        "${{ needs.migration-bootstrap-plan.outputs.run_attempt }}"
    )
    assert "EXPECTED_PLAN_ARTIFACT_SHA256" in _step_by_name(
        deploy["steps"], "Prepare reviewed migration bootstrap plan (Phase A)",
    )["env"]
    assert "EXPECTED_PLAN_SHA256" in _step_by_name(
        deploy["steps"], "Prepare reviewed migration bootstrap plan (Phase A)",
    )["env"]
    assert _step_by_name(
        deploy["steps"], "Prepare reviewed migration bootstrap plan (Phase A)",
    )["env"]["EXPECTED_PLAN_RUN_ATTEMPT"] == (
        "${{ needs.migration-bootstrap-plan.outputs.run_attempt }}"
    )
    assert "EXPECTED_TERRAFORM_VERSION" in _step_by_name(
        deploy["steps"], "Prepare reviewed migration bootstrap plan (Phase A)",
    )["env"]
    assert "verify-metadata" in apply
    assert "state list" in plan
    assert "RBAC-mode vault is missing" in plan
    assert "Access-policy-mode vault is missing" in plan
    assert "Existing migration Job resources cannot be adopted safely" in plan
    assert "terraform import" not in plan
    assert "terraform -chdir=infra/migration-bootstrap apply" in apply
    assert "migration-bootstrap.tfplan" in apply
    assert "-target" not in apply
    assert "continue-on-error" not in _step_by_name(
        deploy["steps"], "Apply migration bootstrap (Phase A)"
    )
    assert "az role assignment list" in propagation
    assert "key_vault_authorization_mode" in propagation
    assert "az keyvault show" in propagation
    vault_query = propagation.split("az keyvault show", 1)[1].split(" -o tsv)", 1)[0]
    assert '--name "$MIGRATION_KEY_VAULT_NAME"' in vault_query
    assert '--resource-group "$AZURE_RESOURCE_GROUP"' in vault_query
    assert "--ids" not in vault_query
    assert "contains(permissions.secrets, 'Get')" in vault_query
    assert "properties.provisioningState" in propagation
    assert "DATABASE_URL" in propagation
    assert "db-connection" in propagation
    assert "MIGRATION_IMAGE_REFERENCE" in propagation

    assert "az containerapp job update" not in migration
    assert "az containerapp job start" in start_migration
    job_start = start_migration.split("az containerapp job start", 1)[1].split(")", 1)[0]
    assert "--image " not in job_start
    assert "--query name --output tsv" in job_start
    assert "EXPECTED_ALEMBIC_HEAD" in migration
    assert "MIGRATION_IMAGE_REFERENCE" in migration
    assert "properties.template.containers[0].image" in migration
    assert "EXPECTED_ALEMBIC_HEAD" in migration
    assert "did not preserve exact-head evidence" in migration
    assert "az containerapp job execution show" in migration
    assert "--job-execution-name" in migration
    assert "--query properties.status --output tsv" in preflight
    assert "Succeeded)" in migration
    assert "Failed|Stopped|Cancelled)" in migration
    assert "mark-migration-starting" in prepare_migration
    assert "known-migration-executions.json" in prepare_migration
    assert "--execution-marker" in prepare_migration
    assert "record-migration-execution" in start_migration
    assert "migration_runtime_contract.py build" in start_migration
    assert '--execution-marker "$MIGRATION_EXECUTION_MARKER"' in start_migration
    assert '--args "$MIGRATION_RUNTIME_ENVELOPE"' in start_migration
    assert "--args --expect-head" not in start_migration
    assert start_migration.index("record-migration-execution") < start_migration.index(
        "--event migration_started"
    )
    assert "supervise-migration" in supervision
    assert "az containerapp job start" in preflight
    assert "migration_runtime_contract.py build" in preflight
    assert '--args "$PREFLIGHT_RUNTIME_ENVELOPE"' in preflight
    assert "--args --preflight-only" not in preflight
    assert "validate-container-args" in preflight
    assert "Same-identity database preflight failed" in preflight
    assert "Same-identity database preflight timed out" in preflight
    assert "appLogsConfiguration.logAnalyticsConfiguration.customerId" in preflight
    assert "az monitor log-analytics query" in preflight
    assert "ContainerAppConsoleLogs_CL" in preflight
    assert '"$PREFLIGHT_EXECUTION_MARKER"' in preflight
    assert preflight.index("| order by TimeGenerated asc") < preflight.index("| project Log_s")
    assert "seq 1 30" in preflight
    assert "Timed out waiting for exact preflight execution evidence" in preflight
    assert "job replica list" not in preflight
    assert "job logs show" not in preflight
    assert 'verify_migration_preflight.py' in preflight
    assert '--execution-marker "$PREFLIGHT_EXECUTION_MARKER"' in preflight
    assert '--image-digest "$IMAGE_DIGEST"' in preflight
    assert "/api/schema-compatibility" not in preflight

    assert "az containerapp logs show" not in migration
    for event in (
        "migration_started",
        "migration_succeeded",
        "migration_failed",
        "migration_timed_out",
    ):
        assert f"--event {event}" in migration

    step_names = [step.get("name") for step in deploy["steps"]]
    assert step_names.index(
        "Verify migration environment and preserve identity location"
    ) < step_names.index("Acquire durable production rollout ownership")
    assert step_names.index(
        "Verify hosted immutable build evidence before Azure mutation"
    ) < step_names.index("Acquire durable production rollout ownership")
    assert step_names.index("Acquire durable production rollout ownership") < step_names.index(
        "Import verified immutable build digests into production ACR"
    )
    assert "migration-bootstrap-plan" in deploy["needs"]
    assert "Plan migration bootstrap (Phase A)" not in step_names
    assert step_names.index(
        "Acquire durable production rollout ownership"
    ) < step_names.index("Apply migration bootstrap (Phase A)")
    assert step_names.index("Apply migration bootstrap (Phase A)") < step_names.index(
        "Wait for migration identity, RBAC, and secret propagation"
    )
    assert step_names.index("Wait for migration identity, RBAC, and secret propagation") < step_names.index(
        "Discover schema with same-identity database preflight"
    )
    assert step_names.index("Discover schema with same-identity database preflight") < step_names.index(
        "Resolve verified bridge for discovered schema"
    )
    assert step_names.index("Resolve verified bridge for discovered schema") < step_names.index(
        "Route production to verified bridge before migration"
    )
    assert step_names.index("Route production to verified bridge before migration") < step_names.index(
        "Prepare exact-head production migration"
    )
    assert step_names.index("Prepare exact-head production migration") < step_names.index(
        "Persist signed migration start boundary"
    )
    assert step_names.index("Persist signed migration start boundary") < step_names.index(
        "Start exact-head production migration"
    )
    assert step_names.index("Start exact-head production migration") < step_names.index(
        "Persist signed migration execution state"
    )
    assert step_names.index("Persist signed migration execution state") < step_names.index(
        "Supervise exact-head production migration"
    )
    assert step_names.index("Supervise exact-head production migration") < step_names.index(
        "Deploy green revision"
    )
    assert step_names.index("Smoke test green revision") < step_names.index("Shift traffic to green (100%)")


def test_phase_a_bootstrap_is_separate_state_and_cannot_mutate_live_app():
    terraform = MIGRATION_BOOTSTRAP.read_text(encoding="utf-8")
    main_terraform = MAIN_TERRAFORM.read_text(encoding="utf-8")

    assert 'resource "azurerm_container_app_job" "database_migration"' in terraform
    assert 'resource "azurerm_user_assigned_identity" "database_migration"' in terraform
    assert "coalesce(var.migration_identity_location, data.azurerm_container_app_environment.runtime.location)" in terraform
    assert 'resource "azurerm_role_assignment" "acr_pull"' in terraform
    assert 'resource "azurerm_role_assignment" "database_secret_reader"' in terraform
    assert 'resource "azurerm_key_vault_access_policy" "database_secret_reader"' in terraform
    assert 'count = local.key_vault_rbac_mode ? 1 : 0' in terraform
    assert 'count = local.key_vault_rbac_mode ? 0 : 1' in terraform
    assert 'secret_permissions = ["Get"]' in terraform
    assert 'scope                            = local.database_secret_scope' in terraform
    assert 'key_vault_secret_id = local.database_secret_uri' in terraform
    assert 'data "azurerm_key_vault_secret"' not in terraform
    assert "database_secret_uri" in terraform
    assert "database_secret_scope" in terraform
    assert ".value" not in terraform
    assert 'identity_ids = [azurerm_user_assigned_identity.database_migration.id]' in terraform
    assert 'command = ["python", "run_migrations.py"]' in terraform
    assert "args = [jsonencode({" in terraform
    assert 'execution_marker = "terraform-definition"' in terraform
    assert "expected_head" in terraform
    assert 'image_digest' in terraform
    assert 'name        = "DATABASE_URL"\n        secret_name = "db-connection"' in terraform
    assert 'name  = "AZURE_CLIENT_ID"' in terraform
    assert 'value = azurerm_user_assigned_identity.database_migration.client_id' in terraform
    assert 'name  = "MIGRATION_IMAGE_REFERENCE"' in terraform
    assert "parallelism              = 1" in terraform
    assert "replica_completion_count = 1" in terraform
    assert "replica_retry_limit          = 0" in terraform
    assert 'resource "time_sleep" "rbac_propagation"' in terraform
    assert 'resource "azurerm_container_app"' not in terraform
    assert "traffic_weight" not in terraform
    assert "readiness_probe" not in terraform
    assert ":latest" not in terraform
    assert 'backend "azurerm"' in terraform
    assert 'removed {\n  from = azurerm_container_app_job.database_migration' in main_terraform
    assert "destroy = false" in main_terraform
    assert 'resource "azurerm_container_app_job" "database_migration"' not in main_terraform
    variables = (REPO_ROOT / "infra" / "variables.tf").read_text(encoding="utf-8")
    assert 'variable "key_vault_rbac_authorization_enabled"' in variables
    assert 'default     = true' in variables
    assert 'rbac_authorization_enabled = var.key_vault_rbac_authorization_enabled' in main_terraform
    assert 'count = var.key_vault_rbac_authorization_enabled ? 0 : 1' in main_terraform
    assert 'count = var.key_vault_rbac_authorization_enabled ? 1 : 0' in main_terraform


def test_rollout_coordination_storage_is_private_and_managed_identity_only():
    terraform = MAIN_TERRAFORM.read_text(encoding="utf-8")
    variables = (REPO_ROOT / "infra" / "variables.tf").read_text(encoding="utf-8")
    assert 'resource "azurerm_storage_container" "rollout_coordination"' in terraform
    coordination = terraform.split(
        'resource "azurerm_storage_container" "rollout_coordination"',
        1,
    )[1].split("# ─", 1)[0]
    assert 'container_access_type = "private"' in coordination
    release_role = terraform.split(
        'resource "azurerm_role_assignment" "rollout_coordination_release"',
        1,
    )[1].split(
        'resource "azurerm_role_assignment" "rollout_coordination_priority"', 1
    )[0]
    priority_role = terraform.split(
        'resource "azurerm_role_assignment" "rollout_coordination_priority"',
        1,
    )[1].split("# Grant Container App identity access to ACR", 1)[0]
    for role in (release_role, priority_role):
        assert "azurerm_storage_container.rollout_coordination.id" in role
        assert 'role_definition_name = "Storage Blob Data Contributor"' in role
    assert "var.release_automation_principal_id" in release_role
    assert "var.rollout_priority_principal_id" in priority_role
    assert 'variable "release_automation_principal_id"' in variables
    assert 'variable "rollout_priority_principal_id"' in variables
    assert "sensitive   = true" in variables
    assert "account_key" not in coordination.lower()
    assert "sas" not in coordination.lower()


def test_release_identity_has_least_privilege_acr_import_role():
    terraform = MAIN_TERRAFORM.read_text(encoding="utf-8")
    release_import = terraform.split(
        'resource "azurerm_role_assignment" "release_acr_import"',
        1,
    )[1].split("# Grant Container App identity access to ACR", 1)[0]

    assert "azurerm_container_registry.main.id" in release_import
    assert (
        'role_definition_name = "Container Registry Data Importer and Data Reader"'
        in release_import
    )
    assert "var.release_automation_principal_id" in release_import
    assert 'principal_type       = "ServicePrincipal"' in release_import
    assert 'role_definition_name = "Contributor"' not in release_import
    assert 'role_definition_name = "AcrPush"' not in release_import


def test_phase_a_workflow_rejects_concurrency_and_uses_only_job_control_plane():
    workflow = _load(CI_WORKFLOW)
    steps = workflow["jobs"]["deploy-backend"]["steps"]
    plan_steps = workflow["jobs"]["migration-bootstrap-plan"]["steps"]
    phase_a_names = {
        "Reject concurrent production migration execution",
        "Apply migration bootstrap (Phase A)",
        "Wait for migration identity, RBAC, and secret propagation",
    }
    phase_a = "\n".join(
        step.get("run", "") for step in steps if step.get("name") in phase_a_names
    )
    plan = _step_by_name(
        plan_steps, "Plan and validate migration bootstrap without state mutation",
    )["run"]
    assert "write-imports" in plan
    assert "terraform import" not in plan
    assert "terraform -chdir=infra/migration-bootstrap apply" not in plan

    assert "Unknown" in phase_a
    assert "Succeeded" in phase_a
    assert "Cancelled" in phase_a
    assert "nonterminal migration execution is active" in phase_a
    assert "recovery_required" in phase_a
    assert "az containerapp update" not in phase_a
    assert "az containerapp revision" not in phase_a
    assert "az containerapp ingress traffic" not in phase_a


def test_phase_a_enforces_backend_tuple_plan_allowlist_and_integrity_before_apply():
    workflow = _load(CI_WORKFLOW)
    plan_job = workflow["jobs"]["migration-bootstrap-plan"]
    deploy_steps = workflow["jobs"]["deploy-backend"]["steps"]
    plan = _step_by_name(
        plan_job["steps"], "Plan and validate migration bootstrap without state mutation",
    )["run"]
    apply = _step_by_name(deploy_steps, "Apply migration bootstrap (Phase A)")["run"]
    assert "verify_migration_bootstrap.py backend" in plan
    assert "MIGRATION_TFSTATE_STORAGE_ACCOUNT" in plan
    assert "MIGRATION_TFSTATE_CONTAINER" in plan
    assert "terraform -chdir=infra/migration-bootstrap show -json" in plan
    assert "verify_migration_bootstrap.py plan" in plan
    assert "write-metadata" in plan
    assert "primary-state-before-bootstrap.json" in plan
    assert "state-before-apply.json" in plan
    assert "--imports infra/migration-bootstrap/reviewed-imports.auto.tf" in plan
    assert "--source-sha \"$GITHUB_SHA\"" in plan
    assert "--run-id \"$GITHUB_RUN_ID\"" in plan
    assert "--run-attempt \"$GITHUB_RUN_ATTEMPT\"" in plan
    assert 'resource_provider_registrations = "none"' in (
        (REPO_ROOT / "infra/migration-bootstrap/main.tf").read_text()
    )
    assert "terraform import" not in plan
    assert "Encrypt exact migration plan and state binding" in [
        step.get("name") for step in plan_job["steps"]
    ]
    assert "production" == workflow["jobs"]["deploy-backend"]["environment"]
    assert "verify-metadata" in apply
    assert "--imports infra/migration-bootstrap/reviewed-imports.auto.tf" in apply
    assert '--run-attempt "$EXPECTED_PLAN_RUN_ATTEMPT"' in apply
    assert '--run-attempt "$GITHUB_RUN_ATTEMPT"' not in apply
    assert apply.index("verify-metadata") < apply.index("terraform -chdir=infra/migration-bootstrap apply")


def test_alert_attestation_precedes_every_migration_job_start():
    workflow = _load(CI_WORKFLOW)
    steps = workflow["jobs"]["deploy-backend"]["steps"]
    names = [step.get("name") for step in steps]
    attest = _step_by_name(steps, "Attest applied migration alerts before Job execution")["run"]
    assert "terraform -chdir=infra/release-monitoring output -json" in attest
    assert "terraform -chdir=infra output -json" not in attest
    assert "verify_release_monitoring.py backend" in attest
    assert '-backend-config="key=${MONITORING_TFSTATE_KEY}"' in attest
    assert "verify_migration_alerts.py" in attest
    assert "migration_failure_alert_id" in attest
    assert "migration_timeout_alert_id" in attest
    assert "migration_missing_evidence_alert_id" in attest
    assert "bridge_customer_degraded_alert_id" in attest
    assert "application_insights_resource_id" in attest
    assert "critical_action_group_id" in attest
    assert "--spec infra/monitoring/migration-alert-specs.json" in attest
    assert "--application-insights-id" in attest
    assert "--customer-degraded-alert-id" in attest
    assert names.index("Attest applied migration alerts before Job execution") < names.index(
        "Discover schema with same-identity database preflight"
    )
    assert names.index("Attest applied migration alerts before Job execution") < names.index(
        "Prepare exact-head production migration"
    )


def test_cleanup_is_manifest_and_stage_gated_without_obscuring_original_failure():
    workflow = _load(CI_WORKFLOW)
    steps = workflow["jobs"]["deploy-backend"]["steps"]
    recovery = _step_by_name(steps, "Recover exact schema-safe traffic after rollout failure")
    assert "steps.rollout_state.outcome == 'success'" in recovery["if"]
    assert "steps.final_release_evidence.outcome != 'success'" in recovery["if"]
    assert "steps.final_evidence_bundle.outcome != 'success'" in recovery["if"]
    assert "steps.final_evidence_upload.outcome != 'success'" in recovery["if"]
    assert "steps.accept_release.outcome != 'success'" in recovery["if"]
    assert "recover-release" in recovery["run"]
    assert "|| RESTORE_STATUS=$?" in recovery["run"]
    assert "rollout-recovery-evidence.json" in recovery["run"]
    assert "|| true" in recovery["run"]
    deactivate = _step_by_name(
        steps, "Deactivate superseded revisions after final evidence"
    )
    assert deactivate["if"] == "steps.accept_release.outcome == 'success'"
    assert "properties.active" in deactivate["run"]
    assert "remained active after cleanup" in deactivate["run"]
    assemble = _step_by_name(steps, "Assemble complete backend final release evidence")
    assert assemble["id"] == "final_evidence_bundle"
    assert assemble["if"] == "steps.final_release_evidence.outcome == 'success'"
    assert "REQUIRED_EVIDENCE" in assemble["run"]
    assert "Required backend release evidence is missing or empty" in assemble["run"]
    upload = _step_by_name(steps, "Upload complete backend final release evidence")
    assert upload["id"] == "final_evidence_upload"
    assert upload["if"] == "steps.final_evidence_bundle.outcome == 'success'"
    assert "github.run_id" in upload["with"]["name"]
    accept = _step_by_name(steps, "Accept production release after durable evidence upload")
    assert accept["id"] == "accept_release"
    assert accept["if"] == "steps.final_evidence_upload.outcome == 'success'"
    assert "--stage complete" in accept["run"]
    verify = _step_by_name(steps, "Verify production deployment")["run"]
    assert "--stage complete" not in verify
    names = [step.get("name") for step in steps]
    assert names.index("Create signed immutable final release evidence") < names.index(
        "Assemble complete backend final release evidence"
    ) < names.index("Upload complete backend final release evidence")
    assert names.index("Upload complete backend final release evidence") < names.index(
        "Accept production release after durable evidence upload"
    ) < names.index(
        "Recover exact schema-safe traffic after rollout failure"
    )
    assert names.index("Accept production release after durable evidence upload") < names.index(
        "Deactivate superseded revisions after final evidence"
    )
    diagnostics = _step_by_name(steps, "Assemble explicit failed-rollout diagnostics")
    assert "partial:true" in diagnostics["run"]
    assert "steps.final_evidence_upload.outcome != 'success'" in diagnostics["if"]
    assert "steps.accept_release.outcome != 'success'" in diagnostics["if"]


def test_migration_execution_is_persisted_and_quiesced_before_recovery_decisions():
    workflow = _load(CI_WORKFLOW)
    steps = workflow["jobs"]["deploy-backend"]["steps"]
    names = [step.get("name") for step in steps]
    load = _step_by_name(
        steps,
        "Load signed migration execution evidence from a prior run attempt",
    )["run"]
    reject = _step_by_name(steps, "Reject concurrent production migration execution")["run"]
    prepare = _step_by_name(steps, "Prepare exact-head production migration")["run"]
    start_boundary = _step_by_name(steps, "Persist signed migration start boundary")
    start = _step_by_name(steps, "Start exact-head production migration")["run"]
    persist = _step_by_name(steps, "Persist signed migration execution state")
    supervise = _step_by_name(steps, "Supervise exact-head production migration")["run"]
    terminal = _step_by_name(steps, "Persist terminal migration execution state")
    recovery = _step_by_name(
        steps,
        "Recover exact schema-safe traffic after rollout failure",
    )["run"]

    assert "gh api --paginate" in load
    assert 'gh run download "$GITHUB_RUN_ID"' in load
    assert "migration-terminal-state|migration-execution-state|migration-start-boundary" in load
    assert "verify-release-state" in load
    assert "resolve-migration-start" in reject
    assert "cannot be bound to one exact reviewed execution" in reject
    assert "quiesce-migration" in reject
    assert "retaining current schema-compatible traffic" in reject
    assert "traffic remains unchanged" in reject
    assert "mark-migration-starting" in prepare
    assert "known-migration-executions.json" in prepare
    assert "az containerapp job start" in start
    assert start_boundary["with"]["name"] == (
        "migration-start-boundary-${{ github.run_id }}-${{ github.run_attempt }}"
    )
    assert start_boundary["with"]["path"] == "rollout-state.json"
    assert "record-migration-execution" in start
    assert start.index("record-migration-execution") < start.index(
        "--event migration_started"
    )
    assert persist["with"]["name"] == (
        "migration-execution-state-${{ github.run_id }}-${{ github.run_attempt }}"
    )
    assert persist["with"]["path"] == "rollout-state.json\nrollout-telemetry.ndjson\n"
    assert terminal["if"].startswith("always() && steps.start_migration.outcome == 'success'")
    assert terminal["with"]["name"] == (
        "migration-terminal-state-${{ github.run_id }}-${{ github.run_attempt }}"
    )
    assert "migration-execution-evidence.json" in terminal["with"]["path"]
    assert "supervise-migration" in supervise
    assert names.index("Prepare exact-head production migration") < names.index(
        "Persist signed migration start boundary"
    ) < names.index("Start exact-head production migration") < names.index(
        "Persist signed migration execution state"
    ) < names.index("Supervise exact-head production migration") < names.index(
        "Persist terminal migration execution state"
    )
    assert recovery.index("resolve-migration-start") < recovery.index(
        "quiesce-migration"
    )
    assert recovery.index("quiesce-migration") < recovery.index(
        "/api/schema-compatibility"
    ) < recovery.index("recover-release")
    assert "recovery_required" in recovery
    assert "traffic remains on bridge/green" in recovery
    assert "migration-quiescence-evidence.json" in recovery


def test_touched_workflow_never_streams_raw_container_application_logs():
    workflow_text = CI_WORKFLOW.read_text(encoding="utf-8")
    rollback_text = ROLLBACK_WORKFLOW.read_text(encoding="utf-8")
    assert "az containerapp logs show" not in workflow_text
    assert "az containerapp logs show" not in rollback_text
    assert "APPLICATIONINSIGHTS_CONNECTION_STRING is required" not in workflow_text
    assert "rollout-telemetry.ndjson" in workflow_text


def test_exact_execution_helper_uses_official_show_stop_forms_without_unrelated_stop():
    helper = ROLLOUT_HELPER.read_text(encoding="utf-8")
    show_contract = (
        '"execution",\n            "show",\n            "--job-execution-name",\n'
        '            execution_name,\n            "--name",\n            job_name,\n'
        '            "--resource-group",\n            resource_group,\n'
        '            "--query",\n            "properties.status",\n'
        '            "--output",\n            "tsv",'
    )
    stop_contract = (
        '"job",\n            "stop",\n            "--name",\n'
        '            binding["job_name"],\n            "--resource-group",\n'
        '            binding["resource_group"],\n            "--job-execution-name",\n'
        '            binding["execution_name"],'
    )
    assert show_contract in helper
    assert stop_contract in helper
    assert "job stop --name" not in helper


def test_all_production_mutations_use_durable_external_ownership_and_rollback_is_independent():
    ci = _load(CI_WORKFLOW)
    rollback = _load(ROLLBACK_WORKFLOW)
    terraform = _load(TERRAFORM_WORKFLOW)
    helm = _load(HELM_WORKFLOW)
    assert ci["jobs"]["deploy-backend"]["concurrency"]["cancel-in-progress"] is False
    assert "concurrency" not in rollback["jobs"]["rollback"]
    assert "concurrency" not in terraform
    assert "concurrency" not in helm
    for workflow in (CI_WORKFLOW, ROLLBACK_WORKFLOW, TERRAFORM_WORKFLOW, HELM_WORKFLOW):
        text = workflow.read_text(encoding="utf-8")
        assert "azure_rollout_lease.py" in text
        assert "ROLLOUT_COORDINATION_STORAGE_ACCOUNT" in text
        assert "ROLLOUT_COORDINATION_CONTAINER" in text
    assert ci["jobs"]["deploy-backend"]["runs-on"] == (
        "${{ fromJSON(vars.PRODUCTION_RUNNER_LABELS) }}"
    )
    assert rollback["jobs"]["rollback"]["runs-on"] == (
        "${{ fromJSON(vars.PRODUCTION_RUNNER_LABELS) }}"
    )
    priority_job = rollback["jobs"]["publish-priority"]
    assert priority_job["runs-on"] == (
        "${{ fromJSON(vars.ROLLBACK_PRIORITY_RUNNER_LABELS) }}"
    )
    assert "environment" not in priority_job
    assert "needs" not in priority_job
    priority_names = [step.get("name") for step in priority_job["steps"]]
    assert priority_names == [
        None,
        "Azure Login for rollout coordination (OIDC)",
        "Publish and maintain emergency rollback priority",
    ]
    priority_script = _step_by_name(
        priority_job["steps"],
        "Publish and maintain emergency rollback priority",
    )["run"]
    assert "maintain-priority" in priority_script
    assert "--max-seconds 3300" in priority_script
    priority_login = _step_by_name(
        priority_job["steps"],
        "Azure Login for rollout coordination (OIDC)",
    )
    assert priority_login["with"]["client-id"] == (
        "${{ env.ROLLOUT_COORDINATION_CLIENT_ID }}"
    )
    assert rollback["env"]["ROLLOUT_COORDINATION_CLIENT_ID"] == (
        "${{ secrets.ROLLOUT_COORDINATION_CLIENT_ID }}"
    )
    assert helm["jobs"]["release"]["runs-on"] == (
        "${{ fromJSON(vars.PRODUCTION_RUNNER_LABELS) }}"
    )
    assert terraform["jobs"]["prod-apply"]["runs-on"] == (
        "${{ fromJSON(vars.PRODUCTION_RUNNER_LABELS) }}"
    )
    rollback_names = [step.get("name") for step in rollback["jobs"]["rollback"]["steps"]]
    assert rollback_names.index("Claim independently published emergency rollback priority") < rollback_names.index(
        "Wait boundedly for migration execution quiescence"
    ) < rollback_names.index("Acquire exclusive emergency rollout ownership")
    assert rollback_names.index("Acquire exclusive emergency rollout ownership") < rollback_names.index(
        "Reconfirm migration quiescence under exclusive ownership"
    ) < rollback_names.index("Shift traffic to rollback revision")
    backend_names = [step.get("name") for step in ci["jobs"]["deploy-backend"]["steps"]]
    assert (
        backend_names.index("Validate rollout coordination inputs")
        < backend_names.index("Azure Login (OIDC)")
        < backend_names.index("Download hosted immutable backend build evidence")
    )
    assert (
        backend_names.index("Download hosted immutable backend build evidence")
        < backend_names.index(
            "Verify hosted immutable build evidence before Azure mutation"
        )
        < backend_names.index("Acquire durable production rollout ownership")
    )
    assert backend_names.index("Acquire durable production rollout ownership") < backend_names.index(
        "Import verified immutable build digests into production ACR"
    )
    for checkpoint in (
        "Yield to emergency rollback after safe build checkpoint",
        "Yield to emergency rollback before bootstrap mutation",
        "Yield to emergency rollback before bridge traffic mutation",
        "Yield to emergency rollback before migration start boundary",
        "Yield to emergency rollback after migration quiescence",
        "Yield to emergency rollback before final traffic mutation",
        "Yield to emergency rollback before frontend mutation",
    ):
        assert checkpoint in backend_names
    migration_start = backend_names.index("Start exact-head production migration")
    migration_terminal = backend_names.index("Persist terminal migration execution state")
    assert migration_start < backend_names.index("Supervise exact-head production migration")
    assert backend_names.index("Supervise exact-head production migration") < migration_terminal
    assert not any(
        name and name.startswith("Yield to emergency rollback")
        for name in backend_names[migration_start + 1 : migration_terminal]
    )
    assert migration_terminal < backend_names.index(
        "Yield to emergency rollback after migration quiescence"
    )
    assert "Configure Static Web Apps API bridge settings" in backend_names
    assert "Deploy frontend under production mutation lock" in backend_names
    assert "Verify frontend under production mutation lock" in backend_names
    assert backend_names.index("Verify production deployment") < backend_names.index(
        "Download and verify previous frontend recovery bundle"
    )
    assert backend_names.index("Download and verify previous frontend recovery bundle") < backend_names.index(
        "Configure Static Web Apps API bridge settings"
    )
    assert backend_names.index("Configure Static Web Apps API bridge settings") < backend_names.index(
        "Deploy frontend under production mutation lock"
    )
    assert backend_names.index("Deploy frontend under production mutation lock") < backend_names.index(
        "Verify frontend under production mutation lock"
    )


def test_backend_image_and_schema_contract_are_hosted_immutable_and_fail_closed():
    workflow = _load(CI_WORKFLOW)
    build = workflow["jobs"]["build-backend-release"]
    scan = workflow["jobs"]["scan-backend-release"]
    attest = workflow["jobs"]["attest-backend-release"]
    deploy = workflow["jobs"]["deploy-backend"]
    capture = _step_by_name(
        build["steps"], "Capture immutable image and schema contract"
    )["run"]
    green = _step_by_name(deploy["steps"], "Deploy green revision")["run"]
    provenance = _step_by_name(
        build["steps"],
        "Verify hosted image provenance labels and embedded schema contracts",
    )["run"]
    consume = _step_by_name(
        deploy["steps"],
        "Verify hosted immutable build evidence before Azure mutation",
    )["run"]
    import_verified = _step_by_name(
        deploy["steps"],
        "Import verified immutable build digests into production ACR",
    )["run"]
    download_artifact = _step_by_name(
        deploy["steps"],
        "Download hosted immutable backend build evidence",
    )
    upload_normalized = _step_by_name(
        deploy["steps"],
        "Upload privately normalized immutable backend build evidence",
    )
    package_gate = _step_by_name(
        build["steps"],
        "Verify private GHCR staging package ownership",
    )["run"]
    bootstrap = _step_by_name(
        build["steps"],
        "Establish private staging before application image upload",
    )
    build_names = [step.get("name") for step in build["steps"]]
    bootstrap_index = build_names.index(bootstrap["name"])
    assert bootstrap_index < build_names.index("Build and push final staging image")
    assert bootstrap_index < build_names.index("Build and push schema bridge overlay")
    assert "ensure_private_release_staging.py" in bootstrap["run"]
    assert bootstrap["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert "continue-on-error" not in bootstrap
    assert "if" not in bootstrap
    scan_resolve = _step_by_name(
        scan["steps"],
        "Resolve immutable staging images for scanning",
    )["run"]
    attest_resolve = _step_by_name(
        attest["steps"],
        "Resolve hosted final attestation subjects",
    )["run"]
    hosted_upload = _step_by_name(
        build["steps"],
        "Upload immutable backend build evidence",
    )

    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["jobs"]["upload-sarif"]["permissions"] == {
        "actions": "read",
        "contents": "read",
        "security-events": "write",
    }
    assert build["runs-on"] == "ubuntu-latest"
    assert "environment" not in build
    assert build["permissions"]["packages"] == "write"
    assert "attestations" not in build["permissions"]
    assert "id-token" not in build["permissions"]
    assert scan["permissions"] == {
        "actions": "read",
        "contents": "read",
        "packages": "read",
    }
    assert attest["permissions"] == {
        "actions": "read",
        "attestations": "write",
        "contents": "read",
        "id-token": "write",
    }
    assert "packages" not in attest["permissions"]
    assert attest["needs"] == ["build-backend-release", "scan-backend-release"]
    for resolver in (scan_resolve, attest_resolve):
        assert "BUILD_RUN_ATTEMPT" in resolver
        assert '[ "$BUILD_RUN_ATTEMPT" -gt "$GITHUB_RUN_ATTEMPT" ]' in resolver
        assert '--expected-run-attempt "$BUILD_RUN_ATTEMPT"' in resolver
        assert '--expected-run-attempt "$GITHUB_RUN_ATTEMPT"' not in resolver
    assert "AZURE_CLIENT_ID" not in build["env"]
    assert "AZURE_BUILD_CLIENT_ID" not in build["env"]
    assert "AZURE_SUBSCRIPTION_ID" not in build["env"]
    assert "AZURE_TENANT_ID" not in build["env"]
    assert "ACR_NAME" not in build["env"]
    assert "RELEASE_MANIFEST_HMAC_KEY" not in build["env"]
    assert '.visibility == "private"' in package_gate
    assert ".repository.full_name == $repository" in package_gate
    assert hosted_upload["with"]["name"] == (
        "hosted-backend-build-evidence-${{ github.run_id }}"
    )
    assert hosted_upload["with"]["overwrite"] is True
    assert deploy["permissions"]["packages"] == "read"
    assert deploy["permissions"]["attestations"] == "read"
    assert "attest-backend-release" in deploy["needs"]
    assert not any(
        step.get("uses") == "docker/build-push-action@v7" for step in deploy["steps"]
    )
    assert "@${{ steps.build_backend.outputs.digest }}" in capture
    assert "^.+@sha256:[0-9a-f]{64}$" in capture
    assert "backend/schema-contract.json" in capture
    assert "APP_SCHEMA_MIN_REVISION" in capture
    assert "APP_SCHEMA_MAX_REVISION" in capture
    assert "EXPECTED_ALEMBIC_HEAD" in capture
    assert 'APP_SCHEMA_MIN_REVISION="$APP_SCHEMA_MIN_REVISION"' in green
    assert 'APP_SCHEMA_MAX_REVISION="$APP_SCHEMA_MAX_REVISION"' in green
    assert "build_containerapp_revision.py" in green
    assert "--readiness-path /readyz" in green
    assert "--secret-env DATABASE_URL=db-connection" in green
    assert "--secret-env REDIS_URL=redis-url" in green
    assert "az containerapp update" in green
    assert "--yaml green-revision.json" in green
    assert ":latest" not in capture
    assert "docker image inspect" in provenance
    assert "/app/release/schema-contract.json" in provenance
    assert "verify-image" in provenance
    assert "write-unsigned-build-provenance" in provenance
    assert "write-build-provenance" not in provenance
    assert "--unsigned-provenance" in provenance
    assert "--image-repository-alias" in provenance
    assert "gh attestation verify" not in provenance
    assert "release-build-claims.json" not in provenance
    assert download_artifact["with"]["name"] == (
        "hosted-backend-build-evidence-${{ github.run_id }}"
    )
    assert "FINAL_BUILD_RUN_ATTEMPT" in consume
    assert "BRIDGE_BUILD_RUN_ATTEMPT" in consume
    assert '[ "$FINAL_BUILD_RUN_ATTEMPT" -gt "$GITHUB_RUN_ATTEMPT" ]' in consume
    assert '--expected-run-attempt "$BUILD_RUN_ATTEMPT"' in consume
    assert "--deny-self-hosted-runners" in consume
    assert "verify-unsigned-build-provenance" in consume
    assert "verify-attestation" in consume
    assert "--unsigned-provenance" in consume
    assert "docker image inspect" in consume
    assert 'cmp "${role}-source-contract-current.json" "$CONTRACT"' in consume
    assert 'gh attestation verify "oci://${SOURCE_IMAGE}"' in consume
    assert 'az rest --method post --uri "$IMPORT_URI"' not in consume
    assert '--provenance "hosted-build-evidence/${role}-build-provenance-unsigned.json"' in consume
    assert "--unsigned-provenance" in consume
    assert '"${GHCR_BUILD_REGISTRY}/archmorph-api-release-staging-v2"' in consume
    assert '"${GHCR_BUILD_REGISTRY}/archmorph-api-bridge-release-staging-v2"' in consume
    assert "GHCR_BUILD_REGISTRY=\"ghcr.io/${GITHUB_REPOSITORY_OWNER,,}\"" in consume
    assert 'IMAGE_REF="${ACR_LOGIN_SERVER}/archmorph-api@${FINAL_SOURCE_IMAGE_REF#*@}"' in consume
    assert 'BRIDGE_IMAGE_REF="${ACR_LOGIN_SERVER}/archmorph-api-bridge@${BRIDGE_SOURCE_IMAGE_REF#*@}"' in consume
    assert '"password": os.environ["GH_TOKEN"]' in import_verified
    assert "--password \"$GH_TOKEN\"" not in import_verified
    assert 'az rest --method post --uri "$IMPORT_URI"' in import_verified
    assert "ACR import did not preserve hosted immutable image digests" in import_verified
    assert "sign-unsigned-build-provenance" in import_verified
    assert "write-build-provenance" not in import_verified
    assert "provenance-digest" in import_verified
    assert "Private signed provenance differs from hosted attested claims" in import_verified
    assert "schema-contract-digest --input backend/schema-contract.json" in import_verified
    assert '--image-repository-alias "${IMAGE%@*}"' in import_verified
    assert "release-build-claims.json" not in consume
    build_uses = [step["uses"] for step in build["steps"] if "uses" in step]
    scan_uses = [step["uses"] for step in scan["steps"] if "uses" in step]
    attest_uses = [step["uses"] for step in attest["steps"] if "uses" in step]
    for uses in build_uses + scan_uses + attest_uses:
        assert re.fullmatch(r"[^@]+@[0-9a-f]{40}(?: #.*)?", uses)
    assert any("trivy-action@" in uses for uses in scan_uses)
    assert not any("trivy-action@" in uses for uses in build_uses + attest_uses)
    assert any("attest-build-provenance@" in uses for uses in attest_uses)
    assert not any("attest-build-provenance@" in uses for uses in build_uses + scan_uses)
    assert upload_normalized["with"]["name"] == (
        "backend-build-evidence-${{ github.run_id }}-${{ github.run_attempt }}"
    )
    deploy_names = [step.get("name") for step in deploy["steps"]]
    assert deploy_names.index(
        "Verify hosted immutable build evidence before Azure mutation"
    ) < deploy_names.index("Acquire durable production rollout ownership")
    assert deploy_names.index("Acquire durable production rollout ownership") < deploy_names.index(
        "Import verified immutable build digests into production ACR"
    )
    workflow_text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "actions/attest-build-provenance@4d101475d8b20a2381f78447822ac1eab6504dd8" in workflow_text
    assert "push-to-registry: true" not in workflow_text
    assert "docker/login-action@81c6f93d4bc991e510b342a00b419b3bb4efc5c6" in workflow_text
    assert "ghcr.io/${{ github.repository_owner }}" in workflow_text
    assert "ACR_LOGIN_SERVER" not in build["env"]
    assert "ACR_LOGIN_SERVER" not in scan["env"]
    assert "ACR_LOGIN_SERVER" not in attest["env"]
    assert "--build-provenance final-build-provenance.json" in workflow_text
    assert "--build-provenance bridge-build-provenance.json" in workflow_text


def test_secret_bearing_deploy_actions_are_immutable_and_mutations_check_lease_liveness():
    workflow = _load(CI_WORKFLOW)
    deploy = workflow["jobs"]["deploy-backend"]
    steps = deploy["steps"]
    immutable_action = re.compile(r"^[^@]+@[0-9a-f]{40}$")

    for step in steps:
        uses = step.get("uses")
        if uses:
            assert immutable_action.fullmatch(uses), uses

    acquire = _step_by_name(steps, "Acquire durable production rollout ownership")[
        "run"
    ]
    assert '--status-file "$RUNNER_TEMP/rollout-lease-heartbeat-status"' in acquire
    assert "--max-failures 1" in acquire
    guarded_mutations = (
        "Apply migration bootstrap (Phase A)",
        "Route production to verified bridge before migration",
        "Start exact-head production migration",
        "Enable multiple revisions",
        "Deploy green revision",
        "Shift traffic to green (100%)",
        "Deactivate superseded revisions after final evidence",
        "Configure Static Web Apps API bridge settings",
        "Deploy frontend under production mutation lock",
        "Restore frontend settings and artifact after any mutation failure",
    )
    for name in guarded_mutations:
        script = _step_by_name(steps, name)["run"]
        assert "assert-heartbeat" in script, name
        assert "rollout-lease-heartbeat-status" in script, name

    names = [step.get("name") for step in steps]
    reconcile = "Reject unresolved durable rollout transaction before re-baselining"
    assert names.index(reconcile) < names.index("Capture exact original production traffic")
    reconcile_script = _step_by_name(steps, reconcile)["run"]
    assert "load-transaction" in reconcile_script
    assert "verify-release-state" in reconcile_script
    assert 'DURABLE_STAGE" != "complete"' in reconcile_script
    persisted_boundaries = (
        "Make dynamic latest traffic explicit",
        "Route production to verified bridge before migration",
        "Prepare exact-head production migration",
        "Start exact-head production migration",
        "Supervise exact-head production migration",
        "Shift traffic to green (100%)",
        "Accept production release after durable evidence upload",
    )
    for name in persisted_boundaries:
        script = _step_by_name(steps, name)["run"]
        assert script.index("persist-transaction") < (
            script.index("apply-traffic")
            if "apply-traffic" in script
            else len(script)
        ), name
    acceptance = _step_by_name(
        steps,
        "Accept production release after durable evidence upload",
    )["run"]
    assert "accepted-rollout-state.json" in acceptance
    assert acceptance.index("persist-transaction") < acceptance.index(
        "mv accepted-rollout-state.json rollout-state.json"
    )
    for name in (
        "Apply migration bootstrap (Phase A)",
        "Deploy frontend under production mutation lock",
    ):
        assert "supervise-command" in _step_by_name(steps, name)["run"]
    recovery = _step_by_name(
        steps,
        "Recover exact schema-safe traffic after rollout failure",
    )["run"]
    assert recovery.rindex("assert-heartbeat") < recovery.rindex("recover-release")
    assert recovery.rindex("renew --rollout-lease-id-file") < recovery.rindex(
        "recover-release"
    )
    assert recovery.rindex("supervise-command") < recovery.rindex("recover-release")


def test_migration_and_bootstrap_failures_stop_before_live_revision_or_traffic_changes():
    workflow = _load(CI_WORKFLOW)
    deploy_steps = workflow["jobs"]["deploy-backend"]["steps"]
    names = [step.get("name") for step in deploy_steps]
    guarded_steps = (
        "Apply migration bootstrap (Phase A)",
        "Wait for migration identity, RBAC, and secret propagation",
        "Discover schema with same-identity database preflight",
        "Prepare exact-head production migration",
        "Start exact-head production migration",
        "Supervise exact-head production migration",
    )
    for name in guarded_steps:
        step = _step_by_name(deploy_steps, name)
        assert not step.get("continue-on-error", False)
        assert names.index(name) < names.index("Deploy green revision")
        assert names.index(name) < names.index("Shift traffic to green (100%)")
    assert "migration-bootstrap-plan" in workflow["jobs"]["deploy-backend"]["needs"]
    plan_job = workflow["jobs"]["migration-bootstrap-plan"]
    assert "needs.migration-bootstrap-plan.result == 'success'" in workflow["jobs"]["deploy-backend"]["if"]
    assert not any(
        "terraform -chdir=infra/migration-bootstrap apply" in step.get("run", "")
        for step in plan_job["steps"]
    )
    preflight_index = names.index("Discover schema with same-identity database preflight")
    resolve_index = names.index("Resolve verified bridge for discovered schema")
    assert preflight_index < resolve_index
    preflight = _step_by_name(
        deploy_steps,
        "Discover schema with same-identity database preflight",
    )["run"]
    for mutation in (
        "az containerapp update",
        "az containerapp ingress traffic set",
        "az containerapp revision activate",
    ):
        assert mutation not in preflight
    resolve = _step_by_name(
        deploy_steps,
        "Resolve verified bridge for discovered schema",
    )["run"]
    assert "deploy-schema-bridge.sh" in resolve


def test_rollout_captures_exact_traffic_bridges_first_and_restores_post_shift_failure():
    workflow = _load(CI_WORKFLOW)
    steps = workflow["jobs"]["deploy-backend"]["steps"]
    names = [step.get("name") for step in steps]
    capture = _step_by_name(steps, "Capture exact original production traffic")["run"]
    state = _step_by_name(steps, "Create branch-specific rollout state")["run"]
    explicit = _step_by_name(steps, "Make dynamic latest traffic explicit")["run"]
    bridge = _step_by_name(steps, "Stage schema bridge rollout script")["run"]
    green = _step_by_name(steps, "Deploy green revision")["run"]
    shift = _step_by_name(steps, "Shift traffic to green (100%)")["run"]
    verify_step = _step_by_name(steps, "Verify production deployment")
    verify = verify_step["run"]
    restore_step = _step_by_name(
        steps,
        "Recover exact schema-safe traffic after rollout failure",
    )
    restore = restore_step["run"]
    retain = _step_by_name(
        steps, "Deactivate superseded revisions after final evidence"
    )["run"]

    assert "blue-traffic-original.json" in capture
    assert "explicit-traffic" in capture
    assert "--container-app containerapp-before-rollout.json" in capture
    assert "az containerapp revision list" in capture
    assert "--all" in capture
    assert "--revisions revisions-before-rollout.json" in capture
    assert "eval " not in capture
    assert "migration-bootstrap-plan" in workflow["jobs"]["deploy-backend"]["needs"]
    assert "Plan migration bootstrap (Phase A)" not in names
    assert "create-release-state" in state
    assert "--original-traffic" not in state
    assert "--baseline-traffic blue-traffic-manifest.json" in state
    failed_state_restore = _step_by_name(
        steps,
        "Restore original traffic if rollout state creation fails",
    )["run"]
    assert "--input blue-traffic-manifest.json" in failed_state_restore
    assert "--input blue-traffic-original.json" not in failed_state_restore
    assert "apply-traffic" in explicit
    assert "BRIDGE_WEIGHT" in bridge and '!= "0"' in bridge
    assert "BRIDGE_ROLE" in bridge
    assert "missing explicit release-role metadata" in bridge
    assert 'BRIDGE_IMAGE_REF' in bridge
    assert "required_secret in db-connection redis-url" in bridge
    assert "--secret-env DATABASE_URL=db-connection" in bridge
    assert "--secret-env REDIS_URL=redis-url" in bridge
    assert "--secret-env JWT_SECRET=jwt-secret" in bridge
    assert '.current_revision == $current' in bridge
    assert 'bridge_read_only' in bridge
    assert '"https://${BRIDGE_FQDN}/api/workspaces"' in bridge
    assert "-X POST" in bridge
    assert "retry-after: 30" in bridge
    assert "write-release-manifest" in bridge
    assert "--required-role bridge" in bridge
    assert "GREEN_WEIGHT" in green and '!= "0"' in green
    assert "pre-green-traffic-manifest.json" in green
    smoke = _step_by_name(steps, "Smoke test green revision")["run"]
    assert "does not identify as the final release role" in smoke
    assert ".minimum_revision == $minimum" in smoke
    assert ".migration_target_revision == $target" in smoke
    assert "pre-shift-traffic-manifest.json" in shift
    assert "green-target-traffic-manifest.json" in shift
    assert "apply-traffic" in shift
    assert verify_step["id"] == "verify_production"
    assert "health_gate.sh" in verify
    assert "always()" in restore_step["if"]
    assert "steps.rollout_state.outcome == 'success'" in restore_step["if"]
    assert "steps.verify_production.outcome != 'success'" in restore_step["if"]
    assert "recover-release" in restore
    assert "rollout-recovery-evidence.json" in restore
    assert "RESTORE_STATUS" in restore
    assert restore.index("recover-release") < restore.index("az containerapp revision show")
    assert "eval " not in restore
    assert "--field branch" in retain
    assert "ROLLBACK_REVISIONS" in retain
    assert "Migration bridge is recovery-only" in retain
    workflow_text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "BRIDGE_BASE_IMAGE=${{ env.GHCR_BUILD_REGISTRY }}/archmorph-api-release-staging-v2@${{ steps.build_backend.outputs.digest }}" in workflow_text
    assert "backend/bridge_overlay/Dockerfile" in workflow_text
    assert "context: ./backend" in workflow_text
    assert "archmorph-api-bridge-release-staging-v2@${{ steps.build_bridge.outputs.digest }}" in workflow_text
    assert 'az rest --method post --uri "$IMPORT_URI"' in workflow_text
    assert 'IMPORTED_BRIDGE_DIGEST' in workflow_text
    detect = _step_by_name(steps, "Discover schema with same-identity database preflight")["run"]
    resolve = _step_by_name(steps, "Resolve verified bridge for discovered schema")["run"]
    route_bridge = _step_by_name(
        steps,
        "Route production to verified bridge before migration",
    )["run"]
    assert "--accept-current 013" in detect
    assert "verify_migration_preflight.py" in detect
    assert "az monitor log-analytics query" in detect
    assert "/api/schema-compatibility" not in detect
    assert "Stage signed bridge reuse script" not in names
    assert "reuse-signed-bridge.sh" not in CI_WORKFLOW.read_text(encoding="utf-8")
    assert "BRIDGE_REVISION=" in resolve
    assert '[ "$CURRENT_SCHEMA_REVISION" = "013" ]' in resolve
    assert "export CURRENT_SCHEMA_REVISION" in resolve
    assert "pre-green-traffic-manifest.json" in route_bridge
    assert "apply-traffic" in route_bridge
    assert '.release_role == "bridge"' in route_bridge
    assert "routed-bridge-health.json" in route_bridge
    assert "routed-bridge-write-denial.json" in route_bridge
    assert '.status == "healthy"' in route_bridge
    assert 'Routine schema-${EXPECTED_ALEMBIC_HEAD} release preserves current production traffic' in resolve
    assert "set-bridge" in resolve
    final = _step_by_name(steps, "Create signed immutable final release evidence")["run"]
    assert "final-release-manifest.json" in final
    assert "--role final" in final
    assert "--schema-contract backend/schema-contract.json" in final
    assert "--observed-schema" in final
    assert "--run-attempt" in final
    assert "verify-runtime-compatibility" in final
    assert "verify-revision-target" in final
    assemble = _step_by_name(steps, "Assemble complete backend final release evidence")[
        "run"
    ]
    assert "final-release-manifest.json" in assemble
    assert "blue-traffic-original.json" in assemble
    assert "blue-traffic-manifest.json" in assemble


def test_frontend_waits_for_backend_and_has_previous_artifact_rollback():
    workflow = _load(CI_WORKFLOW)
    backend = workflow["jobs"]["deploy-backend"]
    steps = backend["steps"]
    download = _step_by_name(steps, "Download and verify previous frontend recovery bundle")["run"]
    require = _step_by_name(steps, "Require verified frontend recovery before mutation")["run"]
    deploy = _step_by_name(steps, "Deploy frontend under production mutation lock")
    verify = _step_by_name(steps, "Verify frontend under production mutation lock")
    restore = _step_by_name(
        steps,
        "Restore frontend settings and artifact after any mutation failure",
    )
    upload = _step_by_name(steps, "Upload verified frontend recovery bundle")
    assert "gh run download" in download
    assert "frontend-recovery-bundle" in download
    assert "gh api --paginate" in download
    assert "${PREVIOUS_RUN_ID}-[0-9]+" in download
    assert "frontend-dist" in download
    assert "frontend_release.py verify" in download
    assert '--restore-image "$SWA_RESTORE_IMAGE"' in download
    assert "No successful prior frontend artifact exists" in download
    assert "verified-manifest.json" in require
    assert deploy["id"] == "deploy_frontend_locked"
    assert verify["id"] == "verify_frontend_locked"
    assert "curl -fsS" in verify["run"]
    assert "always()" in restore["if"]
    assert "capture_swa_settings" in restore["if"]
    assert "swa-mutation-attempted" in restore["if"]
    assert "--method put" in restore["run"]
    assert "@frontend/live-settings-before-mutation.json" in restore["run"]
    assert "restored-settings.json" in restore["run"]
    assert "cmp frontend/expected-settings.json frontend/actual-settings.json" in restore["run"]
    assert 'RESTORE_IMAGE="${SWA_RESTORE_IMAGE:' in restore["run"]
    assert "jq -er '.restore_image'" not in restore["run"]
    assert "INPUT_API_LOCATION=/api" in restore["run"]
    assert "rollback-dist/dist:/app:ro" in restore["run"]
    assert "rollback-dist/api:/api:ro" in restore["run"]
    assert upload["with"]["name"] == (
        "frontend-recovery-bundle-${{ github.run_id }}-${{ github.run_attempt }}"
    )
    assert backend["concurrency"]["group"] == "production-backend-rollout"


def test_migration_alerts_use_action_group_and_explicit_platform_owner():
    terraform = MONITORING_TERRAFORM.read_text(encoding="utf-8")
    outputs = (MONITORING_TERRAFORM.parent / "outputs.tf").read_text(encoding="utf-8")
    primary_outputs = (REPO_ROOT / "infra" / "outputs.tf").read_text(encoding="utf-8")
    assert 'resource "azurerm_monitor_scheduled_query_rules_alert_v2" "release"' in terraform
    assert "for_each = local.alert_specs" in terraform
    assert "count =" not in terraform
    assert "azurerm_monitor_action_group.critical.name" in terraform
    assert re.search(r'owner\s*=\s*"platform-engineering"', terraform)
    for name in (
        "application_insights_resource_id",
        "migration_failure_alert_id",
        "migration_timeout_alert_id",
        "migration_missing_evidence_alert_id",
        "bridge_customer_degraded_alert_id",
        "critical_action_group_id",
    ):
        assert f'output "{name}"' in outputs
        assert f'output "{name}"' not in primary_outputs


def test_reviewed_migration_alert_specs_match_terraform_exactly():
    workflow = _load(CI_WORKFLOW)
    job = workflow["jobs"]["alembic-migration-smoke"]
    terraform = MONITORING_TERRAFORM.read_text(encoding="utf-8")
    assert 'jsondecode(file("${path.module}/../monitoring/migration-alert-specs.json")).alerts' in terraform
    for name in ("severity", "enabled", "evaluation_frequency", "window_duration"):
        assert re.search(rf"\b{name}\s*=\s*each.value.{name}\b", terraform)
    for name in ("query", "time_aggregation_method", "operator", "threshold", "metric_measure_column"):
        value = "each.value.query" if name == "query" else f"each.value.criteria.{name}"
        assert re.search(rf"\b{name}\s*=\s*{re.escape(value)}\b", terraform)
    for name in ("minimum_failing_periods_to_trigger_alert", "number_of_evaluation_periods"):
        assert f"each.value.criteria.failing_periods.{name}" in terraform
    assert "action_groups = [local.critical_action_id]" in terraform
    assert "/providers/Microsoft.Insights/actionGroups/${azurerm_monitor_action_group.critical.name}" in terraform

    safety_step = _step_by_name(job["steps"], "Run N-1 migration safety gate")
    safety_run = safety_step["run"]
    assert "printf -v MIGRATION_TEST_DATABASE_URL" in safety_run
    assert '"$DATABASE_SCHEME" "$POSTGRES_USER" "$POSTGRES_PASSWORD" "$POSTGRES_DB"' in safety_run
    assert "export MIGRATION_TEST_DATABASE_URL" in safety_run
    assert "python -m pytest -n 0 tests/test_migration_safety.py" in safety_run
    assert "alembic-migration-smoke" in workflow["jobs"]["deploy-backend"]["needs"]


def test_rollback_health_verification_uses_authenticated_api_health():
    workflow = _load(ROLLBACK_WORKFLOW)
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert "traffic_percentage" not in inputs
    assert inputs["release_run_id"]["required"] is False
    assert inputs["release_run_attempt"]["required"] is False
    assert inputs["signed_final_manifest_base64"]["required"] is False
    assert workflow["env"]["ARCHMORPH_API_KEY"] == "${{ secrets.ARCHMORPH_API_KEY }}"
    assert workflow["env"]["ADMIN_KEY"] == "${{ secrets.ADMIN_KEY }}"
    assert workflow["env"]["MIGRATION_JOB_NAME"] == "${{ secrets.MIGRATION_JOB_NAME }}"
    assert workflow["env"]["RELEASE_MANIFEST_HMAC_KEY"] == (
        "${{ secrets.RELEASE_MANIFEST_HMAC_KEY }}"
    )
    assert workflow["env"]["RELEASE_WORKFLOW_NAME"] == "CI/CD"
    assert workflow["permissions"]["actions"] == "read"
    assert workflow["jobs"]["rollback"]["environment"] == "production"

    steps = workflow["jobs"]["rollback"]["steps"]
    assert "concurrency" not in workflow["jobs"]["rollback"]
    compatibility_step = _step_by_name(steps, "Verify target schema compatibility before activation")
    compatibility_script = compatibility_step["run"]
    step_names = [step.get("name") for step in steps]
    quiescence = _step_by_name(
        steps,
        "Wait boundedly for migration execution quiescence",
    )["run"]
    assert "MIGRATION_JOB_NAME is required" in quiescence
    assert "az containerapp job list" in quiescence
    assert "identity is absent or ambiguous" in quiescence
    assert "az containerapp job execution list" in quiescence
    assert "Unknown" in quiescence
    assert "within five minutes" in quiescence
    priority = _step_by_name(
        steps,
        "Claim independently published emergency rollback priority",
    )["run"]
    ownership = _step_by_name(steps, "Acquire exclusive emergency rollout ownership")["run"]
    assert "claim-intent" in priority
    assert "heartbeat --mode rollback" in priority
    assert "wait-turn" in ownership
    assert "acquire --mode rollback" in ownership
    assert step_names.index(
        "Claim independently published emergency rollback priority"
    ) < step_names.index("Wait boundedly for migration execution quiescence")
    assert step_names.index(
        "Wait boundedly for migration execution quiescence"
    ) < step_names.index("Acquire exclusive emergency rollout ownership")
    assert step_names.index("Reconfirm migration quiescence under exclusive ownership") < step_names.index(
        "Verify target schema compatibility before activation"
    )
    assert "verify-revision-target" in compatibility_script
    assert "--require-zero-traffic" in compatibility_script
    assert "verify-runtime-compatibility" in compatibility_script
    assert "/api/schema-compatibility" in compatibility_script
    assert "traffic remains unchanged" in compatibility_script
    assert "Rollback target supports current schema" in compatibility_script
    assert "activating it at zero traffic for schema preflight" in compatibility_script
    assert "az containerapp revision activate" in compatibility_script
    assert "az containerapp revision deactivate" in compatibility_script
    assert "az containerapp ingress traffic set" not in compatibility_script
    assert step_names.index("Capture exact prior traffic and rollback target") < step_names.index(
        "Verify target schema compatibility before activation"
    )
    assert step_names.index("Verify target schema compatibility before activation") < step_names.index(
        "Shift traffic to rollback revision"
    )
    assert "Activate rollback revision" not in step_names
    resolve = _step_by_name(steps, "Resolve explicit signed final rollback target")["run"]
    assert "RELEASE_MANIFEST_HMAC_KEY must contain at least 32 bytes" in resolve
    assert "backend-release-evidence-${RELEASE_RUN_ID}-${RELEASE_RUN_ATTEMPT}" in resolve
    assert (
        'actions/runs/${RELEASE_RUN_ID}/attempts/${RELEASE_RUN_ATTEMPT}' in resolve
    )
    assert '.run_attempt == $attempt' in resolve
    assert '.conclusion == "success"' in resolve
    assert "SIGNED_SOURCE_SHA" in resolve
    assert "SELECTED_SOURCE_SHA" in resolve
    assert "signed_final_manifest_base64" in resolve
    assert "unavailable or expired" in resolve
    assert "final-release-manifest.json" in resolve
    assert "--required-role final" in resolve
    assert "--expected-repository" in resolve
    assert "--expected-workflow" in resolve
    assert "--expected-run-attempt" in resolve
    verify_step = _step_by_name(steps, "Verify rollback health")
    run_script = verify_step["run"]

    assert 'HEALTH_API_KEY="${ARCHMORPH_API_KEY:-${ADMIN_KEY:-}}"' in run_script
    assert 'X-API-Key: ${HEALTH_API_KEY}' in run_script
    assert '"${BASE}/api/health"' in run_script
    assert '"${BASE}/api/schema-compatibility"' in run_script
    assert "verify-runtime-compatibility" in run_script
    assert "verify-revision-target" in run_script
    assert "--required-role final" in run_script
    assert '[ "$HTTP_CODE" = "200" ]' in run_script
    assert ".status == \"healthy\"" in run_script
    shift = _step_by_name(steps, "Shift traffic to rollback revision")["run"]
    assert "rollback-target-traffic-manifest.json" in shift
    assert "apply-traffic" in shift
    restore = _step_by_name(steps, "Restore exact prior traffic after rollback failure")
    capture = _step_by_name(steps, "Capture exact prior traffic and rollback target")["run"]
    assert "explicit-traffic" in capture
    assert "--container-app containerapp-before-rollback.json" in capture
    assert "--revisions revisions-before-rollback.json" in capture
    assert "always()" in restore["if"]
    assert "rollback-shift-attempted" in restore["if"]
    assert "verify_rollback.outcome != 'success'" in restore["if"]
    assert "apply-traffic" in restore["run"]
    assert "RESTORE_STATUS" in restore["run"]


def test_monitoring_health_check_uses_authenticated_health_endpoint():
    workflow = _load(MONITORING_WORKFLOW)
    assert workflow["env"]["ARCHMORPH_API_KEY"] == "${{ secrets.ARCHMORPH_API_KEY }}"

    steps = workflow["jobs"]["api-health-check"]["steps"]
    health_step = _step_by_name(steps, "Check API Health")
    assert health_step["env"]["ADMIN_KEY"] == "${{ secrets.ADMIN_KEY }}"

    run_script = health_step["run"]
    assert 'HEALTH_API_KEY="${ARCHMORPH_API_KEY:-${ADMIN_KEY:-}}"' in run_script
    assert 'X-API-Key: ${HEALTH_API_KEY}' in run_script
    assert '"${{ env.API_URL }}/health"' in run_script
