#!/usr/bin/env python3
"""Create Cloud Glider's initial DynamoDB records without overwriting state."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bootstrap.handler import configuration_table
from scripts.migrate_configuration import split


SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
DEFAULTS_FILE = Path(__file__).resolve().parents[1] / "config" / "runtime-defaults.json"


def load_defaults() -> dict[str, Any]:
    with DEFAULTS_FILE.open(encoding="utf-8") as defaults_file:
        return json.load(defaults_file)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def av_string(value: str) -> dict[str, str]:
    return {"S": value}


def build_transaction(args: argparse.Namespace, *, now: str, event_id: str) -> list[dict[str, Any]]:
    defaults = load_defaults()
    binary_fanout = getattr(args, "binary_fanout", False)
    if binary_fanout and getattr(args, "propagation_backend", "cloudformation") != "ec2":
        raise ValueError("Binary fan-out requires the EC2 backend")
    if not SHA256_RE.fullmatch(args.template_sha256):
        raise ValueError("--template-sha256 must be exactly 64 hexadecimal characters")
    if not SHA256_RE.fullmatch(args.daemon_artifact_sha256):
        raise ValueError("--daemon-artifact-sha256 must be exactly 64 hexadecimal characters")
    live_limits = (-1, 3) if binary_fanout else (3,)
    if args.max_live_generations not in live_limits:
        raise ValueError("--max-live-generations must be 3, or -1 for unlimited binary fan-out")

    control = {
        "start_requested": {"BOOL": False}, "stop_requested": {"BOOL": False},
        "cleanup_requested": {"BOOL": False}, "operation_status": av_string("IDLE"),
        "last_result": av_string("Ready for a start or cleanup request."),
        "command_sequence": {"N": "0"}, "active_command": av_string("NONE"),
        "active_request_id": av_string(""), "active_command_sequence": {"N": "0"},
        "last_result_sequence": {"N": "0"}, "cycle_initialized": {"BOOL": False},
        "PK": av_string("CONTROL"),
        "SK": av_string("GLOBAL"),
        "audit_table_name": av_string(f"cloud-glider-{args.environment}-audit"),
        "generation_table_name": av_string(f"cloud-glider-{args.environment}-generations"),
        "desired_template_version": av_string(args.template_version),
        "desired_bootstrap_version": av_string(args.bootstrap_version),
        "template_s3_bucket": av_string(args.template_bucket),
        "template_s3_key": av_string(args.template_key),
        "template_s3_version_id": av_string(args.template_s3_version_id),
        "template_sha256": av_string(args.template_sha256.lower()),
        "template_build_id": av_string(args.template_build_id),
        "daemon_artifact_bucket": av_string(args.daemon_artifact_bucket),
        "daemon_artifact_key": av_string(args.daemon_artifact_key),
        "daemon_artifact_version_id": av_string(args.daemon_artifact_version_id),
        "daemon_artifact_sha256": av_string(args.daemon_artifact_sha256.lower()),
        "max_generation": {"N": str(args.max_generation)},
        "max_live_generations": {"N": str(args.max_live_generations)},
        "concurrency_model": av_string(defaults["concurrency_model"]),
        "approved_region": av_string(defaults["aws_region"]),
        "approved_architecture": av_string(defaults["image_architecture"]),
        "approved_instance_types": {"L": [av_string(defaults["instance_type"])]},
        "readiness_poll_seconds": {"N": str(defaults["readiness_poll_seconds"])},
        "readiness_required_heartbeats": {"N": str(defaults["readiness_required_heartbeats"])},
        "heartbeat_interval_seconds": {"N": str(defaults["heartbeat_interval_seconds"])},
        "readiness_timeout_seconds": {"N": str(defaults["readiness_timeout_seconds"])},
        "environment": av_string(args.environment),
        "updated_at": av_string(now),
        "updated_by": av_string(args.operator_id),
    }
    if getattr(args, "propagation_backend", "cloudformation") == "ec2":
        if not 0 <= args.max_generation <= 9:
            raise ValueError("Inherited EC2 cycles support max_generation 0 through 9")
        control.update(configuration_inheritance={"BOOL": True},
            binary_fanout_enabled={"BOOL": bool(binary_fanout)},
            control_poll_seconds={"N": "2"}, control_max_age_seconds={"N": "15"}, retry_backoff_max_seconds={"N": "30"})
        if not re.fullmatch(r"[0-9]{12}", args.approved_account_id or ""):
            raise ValueError("EC2 requires --approved-account-id")
        if not re.fullmatch(r"lt-[0-9a-f]{17}", args.launch_template_id or ""):
            raise ValueError("EC2 requires --launch-template-id")
        if not re.fullmatch(r"[1-9][0-9]*", args.launch_template_version or ""):
            raise ValueError("EC2 requires a positive numeric --launch-template-version")
        if not SHA256_RE.fullmatch(args.launch_template_sha256 or ""):
            raise ValueError("EC2 requires --launch-template-sha256")
        control.update(readiness_poll_seconds={"N": str(defaults["ec2_readiness_poll_seconds"])},
            propagation_backend=av_string("ec2"),
            concurrency_model=av_string("EC2_DRY_RUN_THEN_RETIRE"),
            approved_account_id=av_string(args.approved_account_id),
            launch_template_id=av_string(args.launch_template_id),
            launch_template_version=av_string(args.launch_template_version),
            launch_template_sha256=av_string(args.launch_template_sha256.lower()))
    current = {
        "PK": av_string("CURRENT"),
        "SK": av_string("GLOBAL"),
        "status": av_string("UNINITIALIZED"),
        "environment": av_string(args.environment),
        "updated_at": av_string(now),
        "updated_by": av_string(args.operator_id),
    }
    audit = {
        "PK": av_string("AUDIT#PROPAGATION"),
        "SK": av_string("LATEST_INITIALIZATION"),
        "schema_version": av_string("1.0"),
        "event_id": av_string(event_id),
        "occurred_at": av_string(now),
        "category": av_string("PROPAGATION"),
        "actor": av_string(args.operator_id),
        "action": av_string("INITIALIZE_CONTROL_STATE"),
        "resource_type": av_string("AWS::DynamoDB::Table"),
        "resource_id": av_string(args.table_name),
        "result": av_string("APPLIED"),
        "reason": av_string("initial sandbox safety baseline"),
        "correlation_id": av_string(event_id),
        "environment": av_string(args.environment),
        "template_s3_bucket": av_string(args.template_bucket),
        "template_s3_key": av_string(args.template_key),
        "template_s3_version_id": av_string(args.template_s3_version_id),
        "template_sha256": av_string(args.template_sha256.lower()),
        "template_build_id": av_string(args.template_build_id),
        "daemon_artifact_bucket": av_string(args.daemon_artifact_bucket),
        "daemon_artifact_key": av_string(args.daemon_artifact_key),
        "daemon_artifact_version_id": av_string(args.daemon_artifact_version_id),
        "daemon_artifact_sha256": av_string(args.daemon_artifact_sha256.lower()),
    }

    condition = "attribute_not_exists(PK) AND attribute_not_exists(SK)"
    transaction = [
        {"Put": {"TableName": args.table_name, "Item": control, "ConditionExpression": condition}},
        {"Put": {"TableName": args.table_name, "Item": current, "ConditionExpression": condition}},
        {"Put": {"TableName": f"cloud-glider-{args.environment}-audit", "Item": audit, "ConditionExpression": condition}},
    ]
    if getattr(args, "separate_configuration", False):
        if control.get("configuration_inheritance") != {"BOOL": True}:
            raise ValueError("Separate configuration requires inherited EC2 propagation")
        state, configuration = split(control)
        transaction[0]["Put"]["Item"] = state
        transaction.append({"Put": {"TableName": configuration_table(args.table_name),
                                    "Item": configuration, "ConditionExpression": condition}})
    return transaction


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    defaults = load_defaults()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--table-name", required=True)
    parser.add_argument("--operator-id", required=True, help="Operator ARN or stable identity")
    parser.add_argument("--template-version", required=True)
    parser.add_argument("--bootstrap-version", required=True)
    parser.add_argument("--template-bucket", required=True)
    parser.add_argument("--template-key", required=True)
    parser.add_argument("--template-s3-version-id", required=True)
    parser.add_argument("--template-sha256", required=True)
    parser.add_argument("--template-build-id", required=True, help="Git commit or immutable build ID")
    parser.add_argument("--daemon-artifact-bucket", required=True)
    parser.add_argument("--daemon-artifact-key", required=True)
    parser.add_argument("--daemon-artifact-version-id", required=True)
    parser.add_argument("--daemon-artifact-sha256", required=True)
    parser.add_argument("--environment", default="sandbox")
    parser.add_argument("--separate-configuration", action="store_true",
                        help="Initialize a deployed configuration table with the state records")
    parser.add_argument("--max-generation", type=int, default=defaults["max_generation"])
    parser.add_argument("--max-live-generations", type=int, default=defaults["max_live_generations"],
                        help="Use -1 for unlimited binary fan-out (default: %(default)s)")
    parser.add_argument("--region", default=defaults["aws_region"])
    parser.add_argument("--profile")
    parser.add_argument("--propagation-backend", choices=["cloudformation", "ec2"], default="cloudformation")
    parser.add_argument("--binary-fanout", action="store_true", help="Select inherited EC2 binary fan-out for a new cycle")
    parser.add_argument("--approved-account-id")
    parser.add_argument("--launch-template-id")
    parser.add_argument("--launch-template-version")
    parser.add_argument("--launch-template-sha256")
    parser.add_argument("--apply", action="store_true", help="Execute instead of printing a dry run")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    now = utc_now()
    event_id = str(uuid.uuid4())
    try:
        transaction = build_transaction(args, now=now, event_id=event_id)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if not args.apply:
        print(json.dumps({"mode": "DRY_RUN", "transact_items": transaction}, indent=2, sort_keys=True))
        return 0

    command = [
        "aws",
        "dynamodb",
        "transact-write-items",
        "--transact-items",
        json.dumps(transaction, separators=(",", ":")),
    ]
    if args.region:
        command.extend(["--region", args.region])
    if args.profile:
        command.extend(["--profile", args.profile])

    completed = subprocess.run(command, check=False)
    if completed.returncode != 0:
        print("initialization failed; CloudTrail remains the authoritative failure record", file=sys.stderr)
        return completed.returncode

    print(json.dumps({"mode": "APPLIED", "event_id": event_id, "occurred_at": now}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
