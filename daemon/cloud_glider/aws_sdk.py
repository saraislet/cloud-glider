"""Legacy CloudFormation gateway; EC2 imports only shared transport/state."""
from __future__ import annotations
import hashlib
import json
import time
import urllib.parse
from typing import Any
from botocore.exceptions import BotoCoreError
from .errors import SafetyViolation, TransientFailure
from .sdk_common import SdkGateway, _av, _ddb_item, _item, _unmarshal

class AwsSdkGateway(SdkGateway):
    def _begin_provisioning(self, specification):
        # Non-expiring marker: a lost AWS response requires reconciliation.
        token = specification["client_token"]
        table = self.config.state_table_name
        transaction = [
            self._lifecycle_check(provisioning=True),
            {
                "ConditionCheck": {
                    "TableName": table,
                    "Key": {"PK": {"S": "CONTROL"}, "SK": {"S": "GLOBAL"}},
                    "ConditionExpression": "stop_requested = :no AND cleanup_requested = :no",
                    "ExpressionAttributeValues": {":no": {"BOOL": False}},
                }
            },
            {
                "ConditionCheck": {
                    "TableName": table,
                    "Key": {"PK": {"S": "HOLD"}, "SK": {"S": "ACTIVE"}},
                    "ConditionExpression": "attribute_not_exists(PK)",
                }
            },
            {
                "Put": {
                    "TableName": table,
                    "Item": _ddb_item(
                        {
                            "PK": "LOCK",
                            "SK": "PROVISIONING",
                            "request_id": self.config.request_id,
                            "token": token,
                            "stack_name": specification["stack_name"],
                        }
                    ),
                    "ConditionExpression": "attribute_not_exists(PK)",
                }
            },
        ]
        self._call("dynamodb", "transact_write_items", TransactItems=transaction)
        return token


    def reconcile_submission(self, specification, stack):
        marker = self._get("LOCK", "PROVISIONING")
        if not marker:
            return
        if (
            marker.get("request_id") != self.config.request_id
            or marker.get("token") != specification["client_token"]
            or marker.get("stack_name") != specification["stack_name"]
            or (stack.get("RoleARN") != specification["role_arn"])
            or (
                stack.get("Tags", {}).get("bootstrap-request-id")
                != self.config.request_id
            )
            or (
                stack.get("StackStatus")
                not in ("CREATE_IN_PROGRESS", "CREATE_COMPLETE")
            )
        ):
            raise TransientFailure(
                "ambiguous provisioning marker requires operator inspection"
            )
        self._record_submission(specification, stack["StackId"])
        self._end_provisioning(specification["client_token"])


    def _record_submission(self, specification, stack_id):
        # Persist the exact stack ARN before releasing the submission marker.
        item = _ddb_item(
            {
                "PK": f"GEN#{specification['generation']}",
                "SK": "RESOURCE#" + stack_id,
                "request_id": self.config.request_id,
                "stack_id": stack_id,
            }
        )
        self._call(
            "dynamodb",
            "put_item",
            TableName=self.config.generation_table_name,
            Item=item,
            ConditionExpression="attribute_not_exists(PK) OR request_id = :id",
            ExpressionAttributeValues={":id": {"S": self.config.request_id}},
        )


    @staticmethod
    def _stack(result: dict[str, Any]) -> dict[str, Any]:
        stack = result["Stacks"][0]
        stack["Parameters"] = {
            item["ParameterKey"]: item.get("ParameterValue", "")
            for item in stack.get("Parameters", [])
        }
        stack["Tags"] = {item["Key"]: item["Value"] for item in stack.get("Tags", [])}
        return stack


    def describe_stack(self, stack_id_or_name: str) -> dict[str, Any] | None:
        result = self._call(
            "cloudformation",
            "describe_stacks",
            StackName=stack_id_or_name,
            allow_failure=True,
        )
        if result.get("_returncode"):
            error = result.get("_error", "")
            if result.get("_code") == "ValidationError" and "does not exist" in error:
                return None
            raise TransientFailure(error)
        return self._stack(result)


    def stack_instance_id(self, stack_id: str) -> str:
        result = self._call(
            "cloudformation",
            "describe_stack_resource",
            StackName=stack_id,
            LogicalResourceId="GenerationInstance",
        )
        instance_id = result.get("StackResourceDetail", {}).get("PhysicalResourceId")
        if not instance_id:
            raise TransientFailure("generation instance resource is not yet available")
        return instance_id


    def verify_template_artifact(self, control: dict[str, Any]) -> None:
        result = self._call(
            "s3",
            "get_object",
            Bucket=control["template_s3_bucket"],
            Key=control["template_s3_key"],
            VersionId=control["template_s3_version_id"],
        )
        body = result["Body"]
        digest = hashlib.sha256()
        try:
            for chunk in body.iter_chunks(chunk_size=65536):
                digest.update(chunk)
        except (BotoCoreError, OSError) as exc:
            raise TransientFailure(f"template download incomplete: {exc}") from exc
        finally:
            body.close()
        if digest.hexdigest() != control["template_sha256"]:
            raise SafetyViolation(
                "TEMPLATE_DIGEST_MISMATCH",
                "approved template object digest differs from CONTROL",
            )


    def _template_url(self, specification: dict[str, Any]) -> str:
        bucket = urllib.parse.quote(specification["template_bucket"], safe="")
        key = urllib.parse.quote(specification["template_key"], safe="/")
        version = urllib.parse.quote(specification["template_version_id"], safe="")
        return (
            f"https://{bucket}.s3.{self.region}.amazonaws.com/{key}?versionId={version}"
        )


    @staticmethod
    def _parameters(specification: dict[str, Any]) -> list[dict[str, str]]:
        return [
            {"ParameterKey": key, "ParameterValue": value}
            for key, value in sorted(specification["parameters"].items())
        ]


    @staticmethod
    def _tags(specification: dict[str, Any]) -> list[dict[str, str]]:
        tags = dict(specification["tags"])
        owner = specification["parameters"].get("Owner")
        if owner:
            tags["owner"] = owner
        return [{"Key": key, "Value": value} for key, value in sorted(tags.items())]


    def create_stack(self, specification: dict[str, Any]) -> str:
        token = self._begin_provisioning(specification)
        result = self._call(
            "cloudformation",
            "create_stack",
            StackName=specification["stack_name"],
            TemplateURL=self._template_url(specification),
            Parameters=self._parameters(specification),
            RoleARN=specification["role_arn"],
            OnFailure="DO_NOTHING",
            ClientRequestToken=specification["client_token"],
            Tags=self._tags(specification),
        )
        self._record_submission(specification, result["StackId"])
        self._end_provisioning(token)
        return result["StackId"]


    def check_capacity(self, max_live_generations: int) -> None:
        instances = self._pages(
            "describe_instances",
            Filters=[
                {"Name": "tag:project", "Values": ["cloud-glider"]},
                {"Name": "tag:environment", "Values": [self.config.environment]},
                {
                    "Name": "instance-state-name",
                    "Values": ["pending", "running", "stopping", "stopped"],
                },
            ],
        )
        live = sum(
            len(reservation.get("Instances", []))
            for page in instances
            for reservation in page.get("Reservations", [])
        )
        if live >= max_live_generations:
            raise TransientFailure(
                f"live generation ceiling reached ({live}/{max_live_generations})"
            )
        offerings = self._pages(
            "describe_instance_type_offerings",
            LocationType="region",
            Filters=[{"Name": "instance-type", "Values": ["t4g.micro"]}],
        )
        if not any(page.get("InstanceTypeOfferings") for page in offerings):
            raise TransientFailure("t4g.micro is not offered in this region")
        quota = self._call(
            "service-quotas",
            "get_service_quota",
            ServiceCode="ec2",
            QuotaCode="L-1216C47A",
        )
        quota_value = float(quota.get("Quota", {}).get("Value", 0))
        if quota_value < (live + 1) * 2:
            raise TransientFailure(
                "standard-instance vCPU quota has insufficient headroom"
            )


    def handoff(
        self, expected: dict[str, Any], successor: dict[str, Any], audit: dict[str, Any]
    ) -> bool:
        table = self.config.state_table_name
        current_values = {
            ":request_id": {"S": self.config.request_id},
            ":generation": {"S": expected["generation"]},
            ":stack": {"S": expected["stack_id"]},
            ":instance": {"S": expected["instance_id"]},
            ":current": {"S": "CURRENT"},
        }
        successor_values = {
            f":v{index}": _av(value) for index, value in enumerate(successor.values())
        }
        successor_names = {f"#n{index}": key for index, key in enumerate(successor)}
        assignments = [f"#n{index} = :v{index}" for index in range(len(successor))]
        audit_item = _ddb_item(
            {
                "PK": "AUDIT#PROPAGATION",
                "SK": "LATEST_HANDOFF",
                "schema_version": "1.0",
                "category": "PROPAGATION",
                "request_id": self.config.request_id,
                "action": "CONDITIONAL_HANDOFF",
                "resource_type": "CURRENT_RECORD",
                "resource_id": "CURRENT/GLOBAL",
                "result": "APPLIED",
                "environment": self.config.environment,
                **audit,
            }
        )
        control_identity = {
            key: value
            for key, value in expected["control_identity"].items()
            if key
            not in (
                "request_id",
                "propagation_enabled",
                "cleanup_requested",
                "cleanup_status",
            )
        }
        control_names = {
            f"#c{index}": key for index, key in enumerate(sorted(control_identity))
        }
        control_values = {
            f":c{index}": _av(control_identity[key])
            for index, key in enumerate(sorted(control_identity))
        }
        control_condition = " AND ".join(
            f"#c{index} = :c{index}" for index in range(len(control_names))
        )
        control_condition += (
            " AND stop_requested = :operator_no AND cleanup_requested = :operator_no"
        )
        control_values[":operator_no"] = {"BOOL": False}
        transaction = [
            self._lifecycle_check(provisioning=True),
            {
                "ConditionCheck": {
                    "TableName": table,
                    "Key": {"PK": {"S": "CONTROL"}, "SK": {"S": "GLOBAL"}},
                    "ConditionExpression": control_condition,
                    "ExpressionAttributeNames": control_names,
                    "ExpressionAttributeValues": control_values,
                }
            },
            {
                "ConditionCheck": {
                    "TableName": table,
                    "Key": {"PK": {"S": "HOLD"}, "SK": {"S": "ACTIVE"}},
                    "ConditionExpression": "attribute_not_exists(PK) AND attribute_not_exists(SK)",
                }
            },
            {
                "ConditionCheck": {
                    "TableName": table,
                    "Key": {"PK": {"S": "LOCK"}, "SK": {"S": "PROPAGATION"}},
                    "ConditionExpression": "lease_owner = :owner",
                    "ExpressionAttributeValues": {
                        ":owner": {"S": expected["lease_owner"]}
                    },
                }
            },
            {
                "Update": {
                    "TableName": table,
                    "Key": {"PK": {"S": "CURRENT"}, "SK": {"S": "GLOBAL"}},
                    "UpdateExpression": "SET request_id = :request_id, generation = :next_generation, stack_id = :next_stack, instance_id = :next_instance, #status = :current, handoff_token = :token, updated_at = :updated",
                    "ConditionExpression": "request_id = :request_id AND generation = :generation AND stack_id = :stack AND instance_id = :instance AND #status = :current",
                    "ExpressionAttributeNames": {"#status": "status"},
                    "ExpressionAttributeValues": {
                        **current_values,
                        ":next_generation": {"S": successor["generation"]},
                        ":next_stack": {"S": successor["stack_id"]},
                        ":next_instance": {"S": successor["instance_id"]},
                        ":token": {"S": successor["handoff_token"]},
                        ":updated": {"S": successor["updated_at"]},
                    },
                }
            },
            {
                "Update": {
                    "TableName": self.config.generation_table_name,
                    "Key": {
                        "PK": {"S": f"GEN#{successor['generation']}"},
                        "SK": {"S": "STATE"},
                    },
                    "UpdateExpression": "SET " + ", ".join(assignments),
                    "ConditionExpression": "stack_id = :expected_stack AND instance_id = :expected_instance AND handoff_token = :expected_token",
                    "ExpressionAttributeNames": successor_names,
                    "ExpressionAttributeValues": {
                        **successor_values,
                        ":expected_stack": {"S": successor["stack_id"]},
                        ":expected_instance": {"S": successor["instance_id"]},
                        ":expected_token": {"S": successor["handoff_token"]},
                    },
                }
            },
            {
                "Put": {
                    "TableName": self.config.audit_table_name,
                    "Item": audit_item,
                }
            },
        ]
        result = self._call(
            "dynamodb",
            "transact_write_items",
            TransactItems=transaction,
            allow_failure=True,
        )
        if result.get("_code") == "TransactionCanceledException":
            return False
        if result.get("_returncode"):
            raise TransientFailure(result["_error"])
        return True


    def delete_stack(self, stack_id: str, role_arn: str, token: str) -> None:
        self._call(
            "cloudformation",
            "delete_stack",
            StackName=stack_id,
            RoleARN=role_arn,
            ClientRequestToken=token,
        )

