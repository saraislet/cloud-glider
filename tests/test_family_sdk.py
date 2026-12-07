import importlib.util
import base64
import json
import unittest
from unittest.mock import Mock, patch

from test_family_daemon import family_config
from cloud_glider.daemon import SafetyViolation, TransientFailure

if importlib.util.find_spec("boto3"):
    import boto3
    from botocore.validate import validate_parameters
    from cloud_glider.family_sdk import FamilySdkGateway
    from cloud_glider.aws_sdk import _ddb_item
else:
    boto3 = None


@unittest.skipIf(boto3 is None, "SDK dependencies required")
class FamilySdkTests(unittest.TestCase):
    def setUp(self):
        self.cfg = family_config()
        with patch("cloud_glider.sdk_common._imds", side_effect=[self.cfg.instance_id,
                   json.dumps({"region": "us-west-2", "accountId": "111122223333"})]):
            self.gateway = FamilySdkGateway(self.cfg, session=boto3.Session(
                aws_access_key_id="testing", aws_secret_access_key="testing"))
        self.addCleanup(self.gateway.close)
        self.calls = []
        self.response = {}

        def call(service, operation, **kw):
            kw.pop("allow_failure", None)
            client = self.gateway._clients[service]
            model = client.meta.service_model.operation_model(client.meta.method_to_api_mapping[operation])
            validate_parameters(kw, model.input_shape)
            self.calls.append((service, operation, kw))
            return self.response
        self.gateway._call = call

    def test_control_read_fetches_only_dynamic_controls_and_family_cancellation(self):
        response = [{"stop_requested": False, "cleanup_requested": False,
                     "audit_table_name": self.cfg.audit_table_name}, {},
            {"request_id": "1", "cycle_configuration_sha256": self.gateway.configuration_sha256,
             "propagation_enabled": True, "cleanup_requested": False}, {}]
        self.response = {"Responses": [{"Item": _ddb_item(r)} for r in response]}
        self.assertFalse(self.gateway.poll_stopped())
        response[0]["audit_table_name"] = "other-audit"
        self.response = {"Responses": [{"Item": _ddb_item(r)} for r in response]}
        self.assertTrue(self.gateway.poll_stopped())
        keys = [r["Get"]["Key"] for r in self.calls[0][2]["TransactItems"]]
        self.assertEqual(keys[-1]["SK"], {"S": "STOP"})
        self.assertEqual(len(keys), 4)  # Root has no parent stop record.

    def test_launch_transaction_has_cycle_cleanup_fence_but_no_global_stop_permit(self):
        self.gateway.transact([self.gateway.owner_check()])
        transaction = self.calls[-1][2]["TransactItems"]
        condition = transaction[0]["ConditionCheck"]["ConditionExpression"]
        self.assertIn("cycle_configuration_sha256", condition)
        self.assertIn("cleanup_requested", condition)
        self.assertNotIn("propagation_enabled", condition)
        self.assertNotIn("CONTROL", str(transaction))
        self.assertNotIn("LOCK", str(transaction))

    def test_handoff_checks_fresh_controls_and_full_readiness_snapshot(self):
        state = {"request_id": "1", "ready_at": 100, "instance_id": "i-child",
                 "configuration_sha256": self.gateway.configuration_sha256, "continuation": "BOUNDARY"}
        with patch("cloud_glider.family_sdk.time.time", return_value=100):
            check = self.gateway.readiness_check("r00", state)
        self.assertIn("continuation", check["ConditionCheck"]["ExpressionAttributeNames"].values())
        self.gateway.transact([check], final=True)
        self.assertIn("HOLD", str(self.calls[-1]))
        self.assertIn("stop_requested", str(self.calls[-1]))

    def test_cancellation_and_settlement_remain_cycle_fenced_during_cleanup(self):
        self.gateway.stop_node("r0")
        check = self.calls[-1][2]["TransactItems"][0]["ConditionCheck"]
        self.assertNotIn("cleanup_requested", check["ConditionExpression"])
        self.assertIn("request_id", check["ConditionExpression"])
        self.assertIn("cycle_configuration_sha256", check["ConditionExpression"])

    def test_ec2_request_uses_exact_template_without_dry_run(self):
        from cloud_glider.inherited import specification
        request = self.gateway.child_request(specification(self.cfg, "r0", self.cfg.instance_id, "handoff-r0"))
        self.assertEqual(request["LaunchTemplate"]["Version"], "1")
        self.assertEqual(request["MaxCount"], 1)
        self.assertIn("UserData", request)
        self.assertNotIn("DryRun", request)

    def test_botocore_encodes_user_data_exactly_once(self):
        from cloud_glider.inherited import specification
        request = self.gateway.child_request(specification(self.cfg, "r0", self.cfg.instance_id, "handoff-r0"))
        self.assertTrue(request["UserData"].startswith("#cloud-boothook\n#!/bin/bash"))
        client = self.gateway._clients["ec2"]
        model = client.meta.service_model.operation_model("RunInstances")
        client.meta.events.emit("before-parameter-build.ec2.RunInstances", params=request, model=model, context={})
        self.assertTrue(base64.b64decode(request["UserData"]).decode().startswith("#cloud-boothook\n#!/bin/bash"))

    def test_lost_launch_response_never_blindly_resubmits(self):
        from cloud_glider.inherited import specification
        spec = specification(self.cfg, "r0", self.cfg.instance_id, "handoff-r0")
        self.gateway.get_node_item = Mock(return_value={"token": spec["client_token"], "request_id": "1"})
        with self.assertRaises(TransientFailure):
            self.gateway.launch_child(spec)
        self.assertFalse(any(op == "run_instances" for _, op, _ in self.calls))

    def test_conflicting_intent_does_not_launch_or_write(self):
        from cloud_glider.inherited import specification
        spec = specification(self.cfg, "r0", self.cfg.instance_id, "handoff-r0")
        self.gateway.get_node_item = Mock(return_value={"token": "other", "request_id": "1"})
        with self.assertRaises(SafetyViolation): self.gateway.launch_child(spec)
        self.assertEqual(self.calls, [])

    def test_initial_node_transaction_does_not_claim_global_current(self):
        self.gateway.read_node = Mock(return_value={})
        self.gateway.describe_instance = Mock(return_value={"ClientToken": "seed-cfn-token"})
        self.gateway.initialize_node()
        transaction = self.calls[-1][2]["TransactItems"]
        self.assertNotIn("CURRENT", str(transaction))
        self.assertIn("GEN#r", str(transaction))

    def proof(self, path="r0"):
        return {"request_id": "1", "instance_id": "i-child", "node_path": path,
            "generation": f"{len(path)-1:06d}", "configuration_sha256": self.gateway.configuration_sha256,
            "predecessor_instance_id": self.cfg.instance_id, "handoff_token": "handoff-" + path,
            "daemon_live": True, "ready_at": 100,
            "continuation": "BOUNDARY" if len(path) == 3 else "DAEMON_READY"}

    def test_ambiguous_or_stale_child_proof_never_changes_ownership(self):
        for change in ({"ready_at": 84}, {"ready_at": 101}, {"request_id": "2"},
                       {"configuration_sha256": "bad"}, {"daemon_live": False},
                       {"generation": "000002"}, {"continuation": "BOUNDARY"}, {"continuation": "DRY_RUN_PASSED"}):
            state = {**self.proof(), **change}
            self.gateway.get_node_item = Mock(return_value=state)
            self.assertIsNone(self.gateway.eligible("r0", "i-child", 100))
        self.assertEqual(self.calls, [])

    def test_running_status_without_functional_evidence_is_not_healthy(self):
        self.gateway.get_node_item = Mock(return_value={})
        self.gateway.describe_instance = Mock(return_value={"State": {"Name": "running"}})
        self.assertIsNone(self.gateway.eligible("r0", "i-child", 100))
        self.gateway.describe_instance.assert_not_called()

    def test_error_evidence_cannot_be_used_for_handoff(self):
        self.gateway.get_node_item = Mock(return_value={**self.proof(), "error_code": "READINESS_ERROR"})
        self.assertIsNone(self.gateway.eligible("r0", "i-child", 100))
        self.assertEqual(self.calls, [])

    def test_family_retirement_checks_both_children_and_durable_exact_plan(self):
        self.gateway.read_node = Mock(side_effect=lambda path: {"instance_id": "i-" + path, "owner": "i-" + path})
        self.gateway.eligible = Mock(side_effect=lambda path, instance, now: {**self.proof(path), "instance_id": instance})
        self.gateway.propagation_checks = Mock(return_value=[])
        with patch("cloud_glider.family_sdk.time.time", return_value=100):
            self.assertTrue(self.gateway.authorize_retirement(("r0", "r1"), 100))
        request = self.calls[-1][2]
        self.assertIn("retirement_children", str(request))
        for path in ("GEN#r0", "GEN#r1"):
            self.assertIn(path, str(request))
        with self.assertRaises(SafetyViolation):
            self.gateway.authorize_retirement(("r0",), 100)

    def test_retirement_retry_revalidates_before_termination(self):
        self.gateway.verify_instance = Mock()
        self.gateway.describe_instance = Mock(return_value={})
        self.gateway.read_node = Mock(return_value={"status": "RETIRING", "retirement_children": ["r0", "r1"]})
        self.gateway.authorize_retirement = Mock(return_value=False)
        with self.assertRaises(TransientFailure): self.gateway.retire_self()
        self.assertFalse(any(op == "terminate_instances" for _, op, _ in self.calls))

    def test_single_launch_can_overlap_accepted_retirement_but_own_retirement_waits(self):
        for state, launch_ready, terminated in (("running", False, False),
                ("shutting-down", True, False), ("terminated", True, True)):
            self.gateway.parent_state = Mock(return_value=state)
            self.assertEqual(self.gateway.parent_launch_ready(), launch_ready)
            self.assertEqual(self.gateway.parent_terminated(), terminated)

    def test_child_inventory_and_alarm_settle_before_cleanup_can_proceed(self):
        from cloud_glider.inherited import specification
        spec = specification(self.cfg, "r0", self.cfg.instance_id, "handoff-r0")
        order = []
        self.gateway.transact = Mock(side_effect=lambda *a, **kw: order.append(("transaction", a)))
        self.gateway.ensure_status_alarm = Mock(side_effect=lambda *a: order.append(("alarm", a)))
        self.gateway.record_child(spec, {"InstanceId": "i-child"})
        self.assertEqual([action for action, _ in order], ["transaction", "alarm", "transaction"])
        self.assertIn("settled", str(order[-1]))

    def test_terminated_parent_requires_durable_retirement_receipt(self):
        import dataclasses
        from cloud_glider.inherited import specification
        self.gateway.config = dataclasses.replace(self.cfg, node_path="r0", generation="000001", predecessor_instance_id="i-parent")
        spec = specification(self.gateway.config, "r", "NONE", "OPERATOR_BOOTSTRAP")
        parent = {"InstanceId": "i-parent", "State": {"Name": "terminated"}, "Tags": spec["tags"]}
        receipt = {"request_id": self.cfg.request_id, "instance_id": "i-parent", "owner": "i-parent", "configuration_sha256": self.gateway.configuration_sha256, "status": "RETIRING", "retirement_children": ["r0", "r1"]}
        self.gateway.describe_instance = Mock(return_value=parent)
        self.gateway.read_node = Mock(return_value=receipt)
        self.assertTrue(self.gateway.parent_terminated())
        self.assertIn('termination_confirmed', str(self.calls[-1]))
        self.assertIn('client_token = :token', str(self.calls[-1]))
        count = len(self.calls)
        self.assertTrue(self.gateway.parent_terminated())
        self.assertEqual(len(self.calls), count)
        for field, value in (("request_id", "other"), ("owner", "other"), ("status", "OWNER"), ("retirement_children", ["r0"])):
            self.gateway.read_node.return_value = {**receipt, field: value}
            with self.assertRaises(SafetyViolation): self.gateway.parent_terminated()

    def test_shutting_down_parent_allows_detached_fields_only_with_receipt(self):
        from dataclasses import replace
        from test_ec2_sdk import template_data
        from cloud_glider.inherited import specification
        self.gateway.config = replace(self.cfg, node_path="r0", generation="000001", predecessor_instance_id="i-parent")
        self.gateway._template_data = template_data()
        spec = specification(self.gateway.config, "r", "NONE", "OPERATOR_BOOTSTRAP")
        parent = {"InstanceId": "i-parent", "State": {"Name": "shutting-down"},
                  "Tags": spec["tags"], "ClientToken": spec["client_token"],
                  "LaunchTemplate": {"LaunchTemplateId": spec["launch_template_id"], "Version": "1"},
                  "ImageId": "ami-approved", "InstanceType": "t4g.micro", "Architecture": "arm64",
                  "MetadataOptions": template_data()["MetadataOptions"]}
        receipt = {"request_id": self.cfg.request_id, "instance_id": "i-parent", "owner": "i-parent",
                   "configuration_sha256": self.gateway.configuration_sha256, "status": "RETIRING",
                   "retirement_children": ["r0", "r1"]}
        self.gateway.describe_instance = Mock(return_value=parent)
        self.gateway.read_node = Mock(return_value=receipt)
        self.assertFalse(self.gateway.parent_terminated())
        self.assertTrue(self.gateway.parent_launch_ready())
        self.assertFalse(self.gateway.confirmed_parent_termination)
        self.assertEqual(self.calls, [])
        for field, value in (("SubnetId", "foreign"), ("IamInstanceProfile", {"Arn": "foreign"}),
                             ("SecurityGroups", [{"GroupId": "foreign"}]), ("ImageId", "foreign"),
                             ("InstanceId", "foreign")):
            self.gateway.describe_instance.return_value = {**parent, field: value}
            with self.assertRaises(SafetyViolation): self.gateway.parent_state()
        self.gateway.describe_instance.return_value = parent
        self.gateway.read_node.return_value = {**receipt, "status": "OWNER"}
        with self.assertRaises(SafetyViolation): self.gateway.parent_state()
        self.gateway.read_node.return_value = receipt
        self.gateway.describe_instance.return_value = {**parent, "State": {"Name": "running"}}
        with self.assertRaises(SafetyViolation): self.gateway.parent_state()

    def test_family_hold_is_async_and_requires_acceptance(self):
        self.response = {"StatusCode": 202}
        self.gateway.invoke_hold("000000", "TEST", "id")
        self.assertEqual(self.calls[-1][2]["InvocationType"], "Event")
        self.response = {"StatusCode": 500}
        with self.assertRaises(TransientFailure): self.gateway.invoke_hold("000000", "TEST", "id")

    def test_explicit_launch_throttle_is_recorded_for_safe_retry(self):
        from cloud_glider.inherited import specification
        spec = specification(self.cfg, 'r0', self.cfg.instance_id, 'handoff-r0')
        self.response = {'_code': 'RequestLimitExceeded'}
        with self.assertRaises(TransientFailure): self.gateway.submit_child(spec)
        self.assertIn('launch_rejected', str(self.calls[-1]))

    def test_quota_rejection_settles_token_and_fences_owner_in_one_transaction(self):
        from cloud_glider.inherited import specification
        spec = specification(self.cfg, "r0", self.cfg.instance_id, "handoff-r0")
        for code in ("VcpuLimitExceeded", "Client.VcpuLimitExceeded"):
            with self.subTest(code=code):
                self.response = {"_code": code}
                self.calls.clear()
                with self.assertRaisesRegex(TransientFailure, "definitively rejected"):
                    self.gateway.submit_child(spec)
                self.assertEqual([operation for _, operation, _ in self.calls],
                                 ["run_instances", "transact_write_items"])
                gate, submission, owner = self.calls[-1][2]["TransactItems"]
                self.assertIn({"S": "QUIESCING"}, gate["ConditionCheck"]["ExpressionAttributeValues"].values())
                submission = submission["Update"]
                self.assertEqual(submission["Key"], self.gateway.node_key("r0", "SUBMISSION"))
                self.assertIn("settled = :yes", submission["UpdateExpression"])
                self.assertIn("attribute_not_exists(instance_id)", submission["ConditionExpression"])
                self.assertEqual(submission["ExpressionAttributeValues"][":token"], {"S": spec["client_token"]})
                self.assertEqual(submission["ExpressionAttributeValues"][":id"], {"S": self.cfg.request_id})
                self.assertEqual(submission["ExpressionAttributeValues"][":code"], {"S": "VcpuLimitExceeded"})
                self.assertEqual(owner["Update"]["Key"], self.gateway.node_key("r"))
                self.assertEqual(owner["Update"]["ExpressionAttributeValues"][":limited"], {"S": "QUOTA_LIMITED"})

    def test_quota_rejection_retries_the_same_receipt_after_lost_write_response(self):
        from cloud_glider.inherited import specification
        spec = specification(self.cfg, "r0", self.cfg.instance_id, "handoff-r0")
        self.gateway._call = Mock(return_value={"_code": "VcpuLimitExceeded"})
        self.gateway.transact = Mock(side_effect=[TransientFailure("receipt response lost"), None])
        with patch("cloud_glider.family_sdk.time.sleep"):
            with self.assertRaisesRegex(TransientFailure, "definitively rejected"):
                self.gateway.submit_child(spec)
        self.gateway._call.assert_called_once()
        first, retry = self.gateway.transact.call_args_list
        self.assertEqual(first, retry)
        self.assertTrue(first.kwargs["bookkeeping"])

    def test_quota_rejection_is_never_replayed(self):
        from cloud_glider.inherited import specification
        spec = specification(self.cfg, "r0", self.cfg.instance_id, "handoff-r0")
        self.gateway.get_node_item = Mock(return_value={
            "token": spec["client_token"], "request_id": self.cfg.request_id,
            "settled": True, "launch_rejected": True, "launch_rejection_code": "VcpuLimitExceeded",
        })
        with self.assertRaisesRegex(TransientFailure, "definitively rejected"):
            self.gateway.launch_child(spec)
        self.assertEqual(self.calls, [])

    def test_quota_termination_is_fenced_and_only_targets_self(self):
        owner = {"request_id": self.cfg.request_id, "instance_id": self.cfg.instance_id,
                 "owner": self.cfg.instance_id, "configuration_sha256": self.gateway.configuration_sha256,
                 "status": "QUOTA_LIMITED"}
        instance = {"InstanceId": self.cfg.instance_id, "State": {"Name": "running"}}
        self.gateway.describe_instance = Mock(return_value=instance)
        self.gateway.verify_instance = Mock()
        self.gateway.terminate_instance = Mock()
        with self.assertRaisesRegex(SafetyViolation, "owner identity changed"):
            self.gateway.terminate_quota_limited_self({**owner, "request_id": "other"})
        self.gateway.terminate_instance.assert_not_called()
        self.gateway.terminate_quota_limited_self(owner)
        self.gateway.verify_instance.assert_called_once_with(instance, self.gateway.own_spec(), retiring=True)
        self.gateway.terminate_instance.assert_called_once_with(self.cfg.instance_id)
        self.assertEqual(self.calls[-1][2]["TransactItems"][-1]["ConditionCheck"]["Key"],
                         self.gateway.node_key("r"))
        instance["State"]["Name"] = "shutting-down"
        self.gateway.terminate_quota_limited_self(owner)
        self.assertEqual(self.gateway.terminate_instance.call_count, 1)

    def test_throttle_receipt_retries_bookkeeping_without_relaunch(self):
        from cloud_glider.inherited import specification
        spec = specification(self.cfg, 'r0', self.cfg.instance_id, 'handoff-r0')
        self.gateway._call = Mock(return_value={'_code': 'RequestLimitExceeded'})
        self.gateway.transact = Mock(side_effect=[TransientFailure('transaction conflict'), None])
        with patch('cloud_glider.family_sdk.time.sleep') as sleep:
            with self.assertRaisesRegex(TransientFailure, 'child launch throttled'):
                self.gateway.submit_child(spec)
        self.gateway._call.assert_called_once()
        self.assertEqual(self.gateway.transact.call_count, 2)
        self.assertEqual(self.gateway.transact.call_args_list[0], self.gateway.transact.call_args_list[1])
        sleep.assert_called_once()

    def test_exhausted_throttle_receipt_preserves_parent_and_fails_closed(self):
        from cloud_glider.inherited import specification
        spec = specification(self.cfg, 'r0', self.cfg.instance_id, 'handoff-r0')
        self.gateway._call = Mock(return_value={'_code': 'RequestLimitExceeded'})
        self.gateway.transact = Mock(side_effect=TransientFailure('transaction unavailable'))
        with patch('cloud_glider.family_sdk.time.sleep') as sleep:
            with self.assertRaises(SafetyViolation) as failure:
                self.gateway.submit_child(spec)
        self.assertEqual(failure.exception.code, 'LAUNCH_REJECTION_RECEIPT_FAILED')
        self.gateway._call.assert_called_once()
        self.assertEqual(self.gateway.transact.call_count, 8)
        self.assertEqual(sleep.call_count, 7)
        self.assertTrue(all(call.kwargs['bookkeeping'] for call in self.gateway.transact.call_args_list))

    def test_retryable_intent_is_cleared_before_same_token_submission(self):
        from cloud_glider.inherited import specification
        spec = specification(self.cfg, 'r0', self.cfg.instance_id, 'handoff-r0')
        self.gateway.get_node_item = Mock(return_value={'token':spec['client_token'], 'request_id':'1', 'launch_rejected':True})
        self.gateway._pages = Mock(return_value=[])
        self.gateway.submit_child = Mock(return_value='i-child')
        self.assertEqual(self.gateway.launch_child(spec), 'i-child')
        self.assertIn('REMOVE launch_rejected', str(self.calls[-1]))
        self.gateway.submit_child.assert_called_once_with(spec)

    def test_existing_instance_wins_over_retryable_throttle_receipt(self):
        from cloud_glider.inherited import specification
        spec = specification(self.cfg, 'r0', self.cfg.instance_id, 'handoff-r0')
        self.gateway.get_node_item = Mock(return_value={'token':spec['client_token'], 'request_id':'1', 'launch_rejected':True})
        self.gateway._pages = Mock(return_value=[{'Reservations':[{'Instances':[{'InstanceId':'i-child'}]}]}])
        self.gateway.verify_instance = Mock(); self.gateway.record_child = Mock()
        self.gateway.submit_child = Mock()
        self.assertEqual(self.gateway.launch_child(spec), 'i-child')
        self.gateway.submit_child.assert_not_called()

    def launch_receipts(self, path, instance):
        from cloud_glider.inherited import child_paths, specification
        records = {}; children = []
        for child in child_paths(path, self.gateway.settings):
            spec = specification(self.cfg, child, instance, "handoff-" + child)
            iid = "i-" + child
            children.append({"node_path": child, "instance_id": iid, "client_token": spec["client_token"]})
            records[(child, "SUBMISSION")] = {"PK": "GEN#" + child, "SK": "SUBMISSION", "request_id": "1",
                "token": spec["client_token"], "instance_id": iid, "settled": True}
            records[(child, "RESOURCE#" + iid)] = {"PK": "GEN#" + child, "SK": "RESOURCE#" + iid,
                "request_id": "1", "instance_id": iid, "client_token": spec["client_token"],
                "launch_template_id": spec["launch_template_id"], "launch_template_version": spec["launch_template_version"]}
        receipt = {"PK": "GEN#" + path, "SK": "PROPAGATION", "request_id": "1", "node_path": path,
            "instance_id": instance, "configuration_sha256": self.gateway.configuration_sha256,
            "result": "LIVE_LAUNCH_PASSED", "children": children, "demonstrated_at": 100}
        return records, receipt

    def test_real_launch_proof_is_durable_cycle_fenced_and_reusable(self):
        records, receipt = self.launch_receipts("r", self.cfg.instance_id)
        self.gateway.get_node_item = Mock(side_effect=lambda p, sk: records.get((p, sk), {}))
        self.gateway.describe_instance = Mock(side_effect=lambda iid: {"InstanceId": iid, "State": {"Name": "running"}})
        self.gateway.verify_instance = Mock()
        self.gateway.publish_propagation(("r0", "r1"), ["i-r0", "i-r1"], 100)
        operations = self.calls[-1][2]["TransactItems"]
        self.assertIn("LIVE_LAUNCH_PASSED", str(operations))
        self.assertIn("HOLD", str(operations))
        self.assertIn("SUBMISSION", str(operations))
        self.assertIn("RESOURCE#", str(operations))
        self.assertFalse(any(op == "run_instances" for _, op, _ in self.calls))
        records[("r", "PROPAGATION")] = receipt
        count = len(self.calls)
        self.gateway.publish_propagation(("r0", "r1"), ["i-r0", "i-r1"], 105)
        self.assertEqual(len(self.calls), count)

    def test_retirement_requires_successors_exact_live_launch_receipts(self):
        records = {}
        for p in ("r0", "r1"):
            more, receipt = self.launch_receipts(p, "i-" + p)
            records.update(more); records[(p, "PROPAGATION")] = receipt
        self.gateway.get_node_item = Mock(side_effect=lambda p, sk: records.get((p, sk), {}))
        self.gateway.read_node = Mock(side_effect=lambda p: {"instance_id": "i-" + p, "owner": "i-" + p})
        self.gateway.eligible = Mock(side_effect=lambda p, i, now: {**self.proof(p), "instance_id": i})
        self.gateway.describe_instance = Mock(side_effect=lambda iid: {"InstanceId": iid, "State": {"Name": "running"}})
        self.gateway.verify_instance = Mock()
        with patch("cloud_glider.family_sdk.time.time", return_value=100):
            self.assertTrue(self.gateway.authorize_retirement(("r0", "r1"), 100))
        transaction = self.calls[-1][2]["TransactItems"]
        self.assertLessEqual(len(transaction), 25)
        self.assertIn("GEN#r00", str(transaction)); self.assertIn("GEN#r11", str(transaction))
        self.calls.clear(); missing = records.pop(("r1", "PROPAGATION"))
        self.assertFalse(self.gateway.authorize_retirement(("r0", "r1"), 100))
        self.assertEqual(self.calls, [])
        records[("r1", "PROPAGATION")] = {**missing, "configuration_sha256": "foreign"}
        with self.assertRaises(SafetyViolation): self.gateway.authorize_retirement(("r0", "r1"), 100)
        self.assertEqual(self.calls, [])
        records[("r1", "PROPAGATION")] = missing
        records[("r11", "SUBMISSION")]["settled"] = False
        with self.assertRaises(TransientFailure): self.gateway.authorize_retirement(("r0", "r1"), 100)
        self.assertEqual(self.calls, [])

    def test_terminated_or_mismatched_continuation_child_cannot_prove_launch(self):
        records, receipt = self.launch_receipts("r", self.cfg.instance_id)
        records[("r", "PROPAGATION")] = receipt
        self.gateway.get_node_item = Mock(side_effect=lambda p, sk: records.get((p, sk), {}))
        self.gateway.describe_instance = Mock(return_value={"State": {"Name": "terminated"}})
        with self.assertRaises(TransientFailure): self.gateway.propagation_checks("r", self.cfg.instance_id)
        self.gateway.describe_instance = Mock(return_value={"State": {"Name": "running"}})
        self.gateway.verify_instance = Mock(side_effect=SafetyViolation("INSTANCE_IDENTITY_MISMATCH", "foreign"))
        with self.assertRaises(SafetyViolation): self.gateway.propagation_checks("r", self.cfg.instance_id)
        self.assertEqual(self.calls, [])

    def test_terminal_boundary_needs_no_propagation_receipt(self):
        self.gateway.get_node_item = Mock(side_effect=AssertionError("no out of bound read"))
        self.assertEqual(self.gateway.propagation_checks("r00", "i-leaf"), [])

    def test_single_launch_waits_for_exact_grandparent_termination(self):
        from dataclasses import replace
        self.gateway.config = replace(self.cfg, node_path="r00", predecessor_instance_id="i-parent")
        self.gateway.get_node_item = Mock(return_value={"instance_id": "i-parent", "request_id": "1",
            "configuration_sha256": self.gateway.configuration_sha256, "predecessor_instance_id": "i-grandparent"})
        self.gateway.read_node = Mock(return_value={"instance_id": "i-grandparent"})
        for state in ("running", "shutting-down", "terminated"):
            self.gateway.ancestor_state = Mock(return_value=state)
            self.assertEqual(self.gateway.single_launch_ready(), state == "terminated")
        self.gateway.read_node = Mock(return_value={"instance_id": "foreign"})
        with self.assertRaises(SafetyViolation): self.gateway.single_launch_ready()

    def test_corrupt_live_launch_receipts_never_authorize_retirement(self):
        import copy
        records, receipt = self.launch_receipts("r", self.cfg.instance_id)
        changes = [{"request_id": "other"}, {"instance_id": "foreign"},
                   {"demonstrated_at": -1}, {"demonstrated_at": True},
                   {"demonstrated_at": 999999999999}, {"children": receipt["children"][:1]}]
        wrong_token = copy.deepcopy(receipt["children"]); wrong_token[0]["client_token"] = "foreign"
        duplicate = copy.deepcopy(receipt["children"]); duplicate[1]["instance_id"] = duplicate[0]["instance_id"]
        changes += [{"children": wrong_token}, {"children": duplicate}, {"children": list(reversed(receipt["children"]))}]
        self.gateway.describe_instance = Mock(return_value={"State": {"Name": "running"}})
        self.gateway.verify_instance = Mock()
        for change in changes:
            with self.subTest(change=change):
                records[("r", "PROPAGATION")] = {**receipt, **change}
                self.gateway.get_node_item = Mock(side_effect=lambda p, sk: records.get((p, sk), {}))
                with self.assertRaises(SafetyViolation): self.gateway.propagation_checks("r", self.cfg.instance_id)
                self.assertEqual(self.calls, [])
