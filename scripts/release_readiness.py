#!/usr/bin/env python3
"""Create and verify an immutable, same-commit release readiness decision."""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import sys


INTERNAL_GATES = (
    "azure-skills-governance",
    "container-image-pins",
    "source-boundaries",
    "repository-policy",
    "backend-tests",
    "backend-latency-budget",
    "rollout-contracts",
    "alembic-migration-smoke",
    "iac-validate",
    "terraform-config-validate",
    "terraform-policy-as-code",
    "cli-full-spine-smoke",
    "frontend-build",
    "openapi-client-drift",
)
EXTERNAL_WORKFLOWS = (
    "security.yml",
    "playwright.yml",
    "backend-performance.yml",
    "sla-spine.yml",
)


def _read_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def _positive_integer(value: object, description: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{description} must be a positive integer")
    return value


def _run_time(run: dict) -> datetime:
    value = run.get("created_at")
    if not isinstance(value, str):
        raise ValueError("Workflow run creation time is missing")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("Workflow run creation time is invalid") from exc
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("Workflow run creation time must include a timezone")
    return result


def _external_evidence(
    payload: object, workflow: str, repository: str, source_sha: str,
) -> dict:
    runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
    if not isinstance(runs, list) or not runs:
        raise ValueError(f"No main-branch push evidence for {workflow}")
    validated = []
    for run in runs:
        if not isinstance(run, dict):
            raise ValueError(f"Malformed run evidence for {workflow}")
        run_repository = run.get("repository")
        if (
            run.get("path") != f".github/workflows/{workflow}"
            or run.get("head_branch") != "main"
            or run.get("head_sha") != source_sha
            or run.get("event") != "push"
            or not isinstance(run_repository, dict)
            or not isinstance(run_repository.get("full_name"), str)
            or run_repository["full_name"].casefold() != repository.casefold()
        ):
            raise ValueError(f"Untrusted or mismatched run evidence for {workflow}")
        run_id = _positive_integer(run.get("id"), f"{workflow} run ID")
        attempt = _positive_integer(run.get("run_attempt"), f"{workflow} run attempt")
        validated.append((_run_time(run), run_id, attempt, run))
    _, run_id, attempt, latest = max(validated, key=lambda item: (item[0], item[1]))
    if latest.get("status") != "completed" or latest.get("conclusion") != "success":
        raise ValueError(f"Latest same-commit main-branch run for {workflow} did not pass")
    return {"run_id": run_id, "run_attempt": attempt}


def create_decision(args: argparse.Namespace) -> None:
    if re.fullmatch(r"[0-9a-f]{40}", args.source_sha) is None:
        raise ValueError("Source SHA must be a full lowercase Git commit SHA")
    run_id = _positive_integer(args.run_id, "Workflow run ID")
    run_attempt = _positive_integer(args.run_attempt, "Workflow run attempt")
    needs = _read_json(args.needs)
    if not isinstance(needs, dict):
        raise ValueError("Internal workflow evidence must be an object")
    internal = {}
    for name in INTERNAL_GATES:
        job = needs.get(name)
        if not isinstance(job, dict) or job.get("result") != "success":
            raise ValueError(f"Required internal gate {name} did not pass")
        internal[name] = "success"
    external = {
        workflow: _external_evidence(
            _read_json(args.workflow_evidence_dir / f"{workflow}.json"),
            workflow, args.repository, args.source_sha,
        )
        for workflow in EXTERNAL_WORKFLOWS
    }
    decision = {
        "schema_version": 1,
        "repository": args.repository,
        "source_sha": args.source_sha,
        "workflow_run_id": run_id,
        "workflow_run_attempt": run_attempt,
        "internal_gates": internal,
        "external_workflows": external,
    }
    args.output.write_text(
        json.dumps(decision, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )


def verify_decision(args: argparse.Namespace) -> None:
    if re.fullmatch(r"[0-9a-f]{64}", args.expected_digest) is None:
        raise ValueError("Expected release readiness digest is invalid")
    data = args.manifest.read_bytes()
    if hashlib.sha256(data).hexdigest() != args.expected_digest:
        raise ValueError("Release readiness artifact digest does not match")
    decision = json.loads(data)
    if not isinstance(decision, dict) or (
        decision.get("schema_version") != 1
        or decision.get("repository") != args.repository
        or decision.get("source_sha") != args.source_sha
        or decision.get("workflow_run_id") != args.run_id
        or decision.get("workflow_run_attempt") != args.run_attempt
    ):
        raise ValueError("Release readiness decision does not match this workflow and source")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    create.add_argument("--needs", type=Path, required=True)
    create.add_argument("--workflow-evidence-dir", type=Path, required=True)
    create.add_argument("--output", type=Path, required=True)
    verify = commands.add_parser("verify")
    verify.add_argument("--manifest", type=Path, required=True)
    verify.add_argument("--expected-digest", required=True)
    for command in (create, verify):
        command.add_argument("--repository", required=True)
        command.add_argument("--source-sha", required=True)
        command.add_argument("--run-id", type=int, required=True)
        command.add_argument("--run-attempt", type=int, required=True)
    args = parser.parse_args()
    try:
        if args.command == "create":
            create_decision(args)
        else:
            verify_decision(args)
    except (OSError, ValueError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    print(f"Release readiness decision {args.command} succeeded")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
