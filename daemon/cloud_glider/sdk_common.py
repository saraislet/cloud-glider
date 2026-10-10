"""Persistent boto3 clients for the Cloud Glider state machine."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from .timing import emit
from .errors import SafetyViolation, TransientFailure

IMDS = "http://169.254.169.254/latest"


def _imds(path: str) -> str:
    token_request = urllib.request.Request(
        f"{IMDS}/api/token",
        method="PUT",
        headers={"X-aws-ec2-metadata-token-ttl-seconds": "21600"},
    )
    try:
        with urllib.request.urlopen(token_request, timeout=2) as response:
            token = response.read().decode()
        request = urllib.request.Request(
            f"{IMDS}/{path}", headers={"X-aws-ec2-metadata-token": token}
        )
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.read().decode()
    except (OSError, urllib.error.URLError) as exc:
        raise TransientFailure(f"IMDSv2 lookup failed for {path}: {exc}") from exc


def _unmarshal(value: dict[str, Any]) -> Any:
    if "S" in value:
        return value["S"]
    if "N" in value:
        number = value["N"]
        return int(number) if "." not in number else float(number)
    if "BOOL" in value:
        return value["BOOL"]
    if "NULL" in value:
        return None
    if "L" in value:
        return [_unmarshal(item) for item in value["L"]]
    if "M" in value:
        return {key: _unmarshal(item) for key, item in value["M"].items()}
    raise ValueError(f"unsupported DynamoDB attribute: {value}")


def _item(raw: dict[str, Any] | None) -> dict[str, Any]:
    return {key: _unmarshal(value) for key, value in (raw or {}).items()}


def _av(value: Any) -> dict[str, Any]:
    if value is None:
        return {"NULL": True}
    if isinstance(value, dict):
        return {"M": {key: _av(item) for key, item in value.items()}}
    if isinstance(value, bool):
        return {"BOOL": value}
    if isinstance(value, (int, float)):
        return {"N": str(value)}
    if isinstance(value, list):
        return {"L": [_av(item) for item in value]}
    return {"S": str(value)}


def _ddb_item(values: dict[str, Any]) -> dict[str, Any]:
    return {key: _av(value) for key, value in values.items()}


class SdkGateway:
    def __init__(self, config, *, session=None, services=None):
        self.config = config
        self.instance_id = _imds("meta-data/instance-id")
        document = json.loads(_imds("dynamic/instance-identity/document"))
        self.region = document["region"]
        self.account_id = document["accountId"]

        # Construct clients once, before any future concurrent workers start.
        # Do not freeze credentials: the standard provider chain refreshes role credentials.
        session = session or boto3.Session(region_name=self.region)
        client_config = Config(
            connect_timeout=2,
            read_timeout=5,
            max_pool_connections=10,
            retries={"mode": "standard", "total_max_attempts": 1},
        )
        self._clients = {
            service: session.client(
                service, region_name=self.region, config=client_config
            )
            for service in (
                services
                or (
                    "dynamodb",
                    "cloudformation",
                    "ec2",
                    "service-quotas",
                    "s3",
                    "lambda",
                )
            )
        }


    def close(self) -> None:
        for client in self._clients.values():
            client.close()


    def _call(
        self,
        service: str,
        operation: str,
        *,
        allow_failure: bool = False,
        **parameters: Any,
    ) -> dict[str, Any]:
        started = time.monotonic()
        outcome, error_code = "PASSED", None
        try:
            return getattr(self._clients[service], operation)(**parameters)
        except ClientError as exc:
            outcome = "AWS_ERROR"
            error = exc.response.get("Error", {})
            error_code = error.get("Code", "Unknown")
            result = {
                "_code": error.get("Code", "Unknown"),
                "_error": str(exc),
                "_returncode": 1,
                "_cancellation_reasons": exc.response.get("CancellationReasons", []),
            }
            if allow_failure:
                return result
            raise TransientFailure(f"AWS {service}.{operation} failed: {exc}") from exc
        except BotoCoreError as exc:
            outcome, error_code = "TRANSPORT_ERROR", type(exc).__name__
            # Includes network timeouts and credential refresh failures. Never infer
            # absence, lost ownership, or successful mutation from a transport error.
            raise TransientFailure(f"AWS {service}.{operation} failed: {exc}") from exc

        except Exception:
            outcome, error_code = "FAILED", "UnexpectedError"
            raise
        except BaseException as exc:
            # SIGTERM unwinds through SystemExit. An interrupted SDK call has
            # no confirmed response and must never be reported as successful.
            outcome, error_code = "INTERRUPTED", type(exc).__name__
            raise
        finally:
            emit(
                "api_timing",
                service=service,
                operation=operation,
                duration_seconds=round(time.monotonic() - started, 6),
                outcome=outcome,
                error_code=error_code,
                dry_run=parameters.get("DryRun") is True,
                environment=self.config.environment,
                request_id=self.config.request_id,
                generation=getattr(self.config, "generation", None),
                instance_id=self.instance_id,
            )


    def _pages(self, operation: str, **parameters: Any):
        while True:
            result = self._call("ec2", operation, **parameters)
            yield result
            token = result.get("NextToken")
            if not token:
                return
            parameters["NextToken"] = token


    def _get(self, pk: str, sk: str) -> dict[str, Any]:
        result = self._call(
            "dynamodb",
            "get_item",
            TableName=(
                self.config.generation_table_name
                if pk.startswith("GEN#")
                else self.config.state_table_name
            ),
            Key={"PK": {"S": pk}, "SK": {"S": sk}},
            ConsistentRead=True,
        )
        return _item(result.get("Item"))


    def read_control_and_hold(self) -> tuple[dict[str, Any], bool]:
        control, hold, _ = self._read_control_snapshot()
        return control, hold


    def read_cycle_snapshot(self) -> tuple[dict[str, Any], bool, dict[str, Any]]:
        return self._read_control_snapshot(include_current=True)


    def _read_control_snapshot(self, *, include_current=False):
        keys = [("CONTROL", "GLOBAL"), ("HOLD", "ACTIVE"), ("BOOTSTRAP", "REQUEST")]
        if include_current:
            keys.append(("CURRENT", "GLOBAL"))
        result = self._call(
            "dynamodb",
            "transact_get_items",
            TransactItems=[
                {
                    "Get": {
                        "TableName": self.config.state_table_name,
                        "Key": {"PK": {"S": pk}, "SK": {"S": sk}},
                    }
                }
                for pk, sk in keys
            ],
        )
        if len(result.get("Responses", [])) != len(keys):
            raise TransientFailure("control transaction was incomplete")
        records = [_item(entry.get("Item")) for entry in result["Responses"]]
        control, hold, lifecycle = records[:3]
        if "propagation_enabled" in control or lifecycle.get("schema_version") != "2":
            raise SafetyViolation(
                "LIFECYCLE_MIGRATION_REQUIRED", "legacy or missing lifecycle control"
            )
        if lifecycle.get("request_id") != self.config.request_id:
            raise TransientFailure("stale chain identity")
        pending_stop = any(
            (
                control.get(field) is True
                for field in ("stop_requested", "cleanup_requested")
            )
        )
        for field in (
            "request_id",
            "propagation_enabled",
            "cleanup_requested",
            "cleanup_status",
        ):
            if field not in lifecycle:
                raise SafetyViolation(
                    "LIFECYCLE_SCHEMA_INVALID", "missing lifecycle gate"
                )
            control[field] = lifecycle[field]
        if pending_stop:
            control["propagation_enabled"] = False
        return control, bool(hold), records[3] if include_current else {}


    def _lifecycle_check(self, *, provisioning=False):
        values = {
            ":id": {"S": self.config.request_id},
            ":no": {"BOOL": False},
            ":idle": {"S": "IDLE"},
            ":complete": {"S": "COMPLETE"},
        }
        condition = "request_id = :id AND cleanup_requested = :no AND cleanup_status IN (:idle, :complete)"
        if provisioning:
            condition += " AND propagation_enabled = :yes"
            values[":yes"] = {"BOOL": True}
        return {
            "ConditionCheck": {
                "TableName": self.config.state_table_name,
                "Key": {"PK": {"S": "BOOTSTRAP"}, "SK": {"S": "REQUEST"}},
                "ConditionExpression": condition,
                "ExpressionAttributeValues": values,
            }
        }


    def _fenced_write(self, operation, conflict_code=None, *, return_conflict=False):
        result = self._call(
            "dynamodb",
            "transact_write_items",
            allow_failure=True,
            TransactItems=[self._lifecycle_check(), operation],
        )
        if result.get("_code") == "TransactionCanceledException":
            reasons = result.get("_cancellation_reasons", [])
            codes = tuple(reason.get("Code") or "None" for reason in reasons)
            # Cancellation alone is not proof of lost ownership. Contention,
            # throttling, and missing/ambiguous reasons defer this attempt.
            confirmed_condition = (
                len(codes) == 2
                and all(code in ("None", "ConditionalCheckFailed") for code in codes)
                and "ConditionalCheckFailed" in codes
            )
            if not confirmed_condition:
                raise TransientFailure(
                    "transaction cancelled; retry after rereading state"
                )
            if return_conflict:
                return False
            lifecycle = self._get("BOOTSTRAP", "REQUEST")
            if (
                codes == ("None", "ConditionalCheckFailed")
                and conflict_code
                and lifecycle.get("request_id") == self.config.request_id
                and lifecycle.get("cleanup_requested") is False
                and lifecycle.get("cleanup_status") in ("IDLE", "COMPLETE")
            ):
                raise SafetyViolation(
                    conflict_code, "coordination state condition changed"
                )
            raise TransientFailure("lifecycle or state condition changed")
        if result.get("_returncode"):
            raise TransientFailure(result["_error"])
        return True


    def _end_provisioning(self, token):
        self._call(
            "dynamodb",
            "delete_item",
            TableName=self.config.state_table_name,
            Key={"PK": {"S": "LOCK"}, "SK": {"S": "PROVISIONING"}},
            ConditionExpression="request_id = :id AND #token = :token",
            ExpressionAttributeNames={"#token": "token"},
            ExpressionAttributeValues={
                ":id": {"S": self.config.request_id},
                ":token": {"S": token},
            },
        )


    def read_current(self) -> dict[str, Any]:
        return self._get("CURRENT", "GLOBAL")


    def claim_initial_current(self, identity: dict[str, Any]) -> bool:
        names = {"#status": "status"}
        values = {":uninitialized": {"S": "UNINITIALIZED"}}
        assignments = []
        for index, (key, value) in enumerate(identity.items()):
            name = f"#n{index}"
            marker = f":v{index}"
            names[name] = key
            values[marker] = _av(value)
            assignments.append(f"{name} = {marker}")
        operation = {
            "Update": {
                "TableName": self.config.state_table_name,
                "Key": {"PK": {"S": "CURRENT"}, "SK": {"S": "GLOBAL"}},
                "UpdateExpression": "SET " + ", ".join(assignments),
                "ConditionExpression": "#status = :uninitialized",
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": values,
            }
        }
        return self._fenced_write(operation, return_conflict=True)


    def write_heartbeat(self, state: dict[str, Any]) -> None:
        item = _ddb_item({"PK": f"GEN#{state['generation']}", "SK": "STATE", **state})
        values = {
            ":stack": {"S": state["stack_id"]},
            ":instance": {"S": state["instance_id"]},
        }
        self._fenced_write(
            {
                "Put": {
                    "TableName": self.config.generation_table_name,
                    "Item": item,
                    "ConditionExpression": "attribute_not_exists(PK) OR (stack_id = :stack AND instance_id = :instance AND #status <> :error)",
                    "ExpressionAttributeNames": {"#status": "status"},
                    "ExpressionAttributeValues": {**values, ":error": {"S": "ERROR"}},
                }
            },
            conflict_code="GENERATION_IDENTITY_CONFLICT",
        )


    def acquire_lease(
        self, owner: str, generation: str, now: int, expires: int
    ) -> bool:
        return self._fenced_write(
            {
                "Update": {
                    "TableName": self.config.state_table_name,
                    "Key": {"PK": {"S": "LOCK"}, "SK": {"S": "PROPAGATION"}},
                    "UpdateExpression": "SET lease_owner = :owner, generation = :generation, expires_at = :expires, request_id = :id",
                    "ConditionExpression": "attribute_not_exists(PK) OR expires_at < :now OR lease_owner = :owner",
                    "ExpressionAttributeValues": {
                        ":owner": {"S": owner},
                        ":generation": {"S": generation},
                        ":expires": {"N": str(expires)},
                        ":now": {"N": str(now)},
                        ":id": {"S": self.config.request_id},
                    },
                }
            },
            return_conflict=True,
        )


    def renew_lease(self, owner: str, expires: int) -> None:
        self._fenced_write(
            {
                "Update": {
                    "TableName": self.config.state_table_name,
                    "Key": {"PK": {"S": "LOCK"}, "SK": {"S": "PROPAGATION"}},
                    "UpdateExpression": "SET expires_at = :expires",
                    "ConditionExpression": "lease_owner = :owner AND request_id = :id",
                    "ExpressionAttributeValues": {
                        ":owner": {"S": owner},
                        ":expires": {"N": str(expires)},
                        ":id": {"S": self.config.request_id},
                    },
                }
            },
            conflict_code="LEASE_OWNERSHIP_LOST",
        )


    def release_lease(self, owner: str) -> None:
        result = self._call(
            "dynamodb",
            "delete_item",
            TableName=self.config.state_table_name,
            Key={"PK": {"S": "LOCK"}, "SK": {"S": "PROPAGATION"}},
            ConditionExpression="lease_owner = :owner",
            ExpressionAttributeValues={":owner": {"S": owner}},
            allow_failure=True,
        )
        if (
            result.get("_returncode")
            and result.get("_code") != "ConditionalCheckFailedException"
        ):
            raise TransientFailure(result["_error"])


    def read_generation_state(self, generation: str) -> dict[str, Any] | None:
        result = self._get(f"GEN#{generation}", "STATE")
        return result or None


    def invoke_hold(
        self, generation: str, error_code: str, correlation_id: str, *, node_path: str | None = None, asynchronous: bool = False
    ) -> None:
        payload = json.dumps(
            {
                "generation": generation,
                "error_code": error_code,
                "correlation_id": correlation_id,
                "request_id": self.config.request_id,
                **({"node_path": node_path} if node_path is not None else {}),
            }
        ).encode()
        result = self._call(
            "lambda",
            "invoke",
            FunctionName=self.config.emergency_hold_function_name,
            Payload=payload,
            InvocationType="Event" if asynchronous else "RequestResponse",
            allow_failure=True,
        )
        body = result.get("Payload")
        try:
            if body is not None:
                body.read()  # Drain successful responses so the connection can be reused.
        except (BotoCoreError, OSError) as exc:
            raise TransientFailure("emergency hold response incomplete") from exc
        finally:
            if body is not None:
                body.close()
        if (
            result.get("_returncode")
            or result.get("FunctionError")
            or result.get("StatusCode") != (202 if asynchronous else 200)
        ):
            raise TransientFailure("failed to create emergency hold")

