#!/usr/bin/env python3
"""Verify the production environment's release approval policy."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


def _reviewer_rules(environment: object, name: str) -> list:
    if not isinstance(environment, dict):
        raise ValueError(f"{name} environment metadata must be an object")
    if environment.get("name") != name:
        raise ValueError(f"Expected environment {name}")
    if environment.get("can_admins_bypass") is not False:
        raise ValueError(f"{name} administrator bypass must be disabled")
    branch_policy = environment.get("deployment_branch_policy")
    if not isinstance(branch_policy, dict) or branch_policy.get("protected_branches") is not True:
        raise ValueError(f"{name} must be restricted to protected branches")
    rules = environment.get("protection_rules")
    if not isinstance(rules, list):
        raise ValueError(f"{name} protection rules are missing")
    return [
        rule for rule in rules
        if isinstance(rule, dict) and rule.get("type") == "required_reviewers"
    ]


def _verify_independent_rules(reviewer_rules: list, *, required: bool) -> None:
    if required and not reviewer_rules:
        raise ValueError("Production must require a human reviewer")
    for rule in reviewer_rules:
        reviewers = rule.get("reviewers")
        if not isinstance(reviewers, list) or not reviewers:
            raise ValueError("Production must require at least one reviewer")
        if rule.get("prevent_self_review") is not True:
            raise ValueError("Shared production review must prevent self-review")


def verify_production_review(
    environment: object,
    *,
    mode: str,
    owner: str,
    actor: str,
    triggering_actor: str,
    stage: str | None = None,
    approval_environment: object = None,
    reviews: object = None,
    approval_job_result: str | None = None,
    approval_job_attempt: int | None = None,
    run_attempt: int | None = None,
) -> None:
    if mode not in {"independent", "solo-owner"}:
        raise ValueError("An explicit supported production review mode is required")
    production_rules = _reviewer_rules(environment, "production")
    _verify_independent_rules(production_rules, required=mode == "independent")
    if mode == "independent":
        return
    if not owner or actor.casefold() != owner.casefold() or triggering_actor.casefold() != owner.casefold():
        raise ValueError("Solo-owner releases must be dispatched by the repository owner")
    if run_attempt != 1 or approval_job_attempt != 1:
        raise ValueError("Solo-owner releases require a new workflow run rather than a retry")
    if approval_job_result != "success":
        raise ValueError("The isolated owner approval job did not succeed")
    if stage not in {"plan", "deploy"}:
        raise ValueError("Solo-owner approval stage must be plan or deploy")

    approval_name = f"production-solo-{stage}"
    approval_rules = _reviewer_rules(approval_environment, approval_name)
    if len(approval_rules) != 1:
        raise ValueError(f"{approval_name} must have exactly one reviewer rule")
    rule = approval_rules[0]
    reviewers = rule.get("reviewers")
    if rule.get("prevent_self_review") is not False or not isinstance(reviewers, list) or len(reviewers) != 1:
        raise ValueError("Solo-owner approval must allow only the owner's self-review")
    reviewer = reviewers[0]
    if not isinstance(reviewer, dict) or reviewer.get("type") != "User":
        raise ValueError("Solo-owner approval must name one user, not a team")
    identity = reviewer.get("reviewer")
    if not isinstance(identity, dict) or not isinstance(identity.get("login"), str):
        raise ValueError("Solo-owner reviewer identity is missing")
    if identity["login"].casefold() != owner.casefold():
        raise ValueError("Solo-owner reviewer must be the repository owner")

    if not isinstance(approval_environment, dict):
        raise ValueError("Solo-owner approval environment metadata is missing")
    environment_id = approval_environment.get("id")
    if type(environment_id) is not int or environment_id <= 0 or not isinstance(reviews, list):
        raise ValueError("Solo-owner approval history or environment ID is missing")
    matching_reviews = []
    for review in reviews:
        if not isinstance(review, dict) or not isinstance(review.get("environments"), list):
            raise ValueError("Solo-owner approval history is malformed")
        if any(
            isinstance(item, dict)
            and item.get("id") == environment_id
            and item.get("name") == approval_name
            for item in review["environments"]
        ):
            matching_reviews.append(review)
    if len(matching_reviews) != 1:
        raise ValueError(f"{approval_name} requires exactly one recorded approval")
    review = matching_reviews[0]
    approver = review.get("user")
    if (
        review.get("state") != "approved"
        or not isinstance(approver, dict)
        or not isinstance(approver.get("login"), str)
        or approver["login"].casefold() != owner.casefold()
    ):
        raise ValueError(f"{approval_name} was not approved by the repository owner")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("environment", type=Path)
    parser.add_argument("--mode", required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--triggering-actor", required=True)
    parser.add_argument("--stage", choices=("plan", "deploy"))
    parser.add_argument("--approval-environment", type=Path)
    parser.add_argument("--reviews", type=Path)
    parser.add_argument("--approval-job-result")
    parser.add_argument("--approval-job-attempt", type=int)
    parser.add_argument("--run-attempt", type=int)
    args = parser.parse_args()
    try:
        environment = json.loads(args.environment.read_text(encoding="utf-8"))
        verify_production_review(
            environment,
            mode=args.mode,
            owner=args.owner,
            actor=args.actor,
            triggering_actor=args.triggering_actor,
            stage=args.stage,
            approval_environment=(
                json.loads(args.approval_environment.read_text(encoding="utf-8"))
                if args.approval_environment else None
            ),
            reviews=(
                json.loads(args.reviews.read_text(encoding="utf-8"))
                if args.reviews else None
            ),
            approval_job_result=args.approval_job_result,
            approval_job_attempt=args.approval_job_attempt,
            run_attempt=args.run_attempt,
        )
    except (OSError, ValueError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    print(f"Production review protection verified: {args.mode}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
