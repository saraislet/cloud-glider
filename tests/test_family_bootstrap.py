import base64
import copy
import json
import unittest
from unittest.mock import patch

import test_cleanup
import test_bootstrap
import test_ec2_bootstrap
import test_operator_controls


class FamilyBootstrapTests(unittest.TestCase):
    def fixture(self):
        fixture = test_operator_controls.OperatorControlTests()
        fixture.setUp()
        fixture.control.update(propagation_backend={"S": "ec2"}, configuration_inheritance={"BOOL": True},
            binary_fanout_enabled={"BOOL": True}, approved_account_id={"S": "111122223333"},
            launch_template_id={"S": "lt-" + "a" * 17}, launch_template_version={"S": "1"},
            concurrency_model={"S": "EC2_DRY_RUN_THEN_RETIRE"})
        return fixture

    def test_start_pins_configuration_before_bootstrap_submission(self):
        fixture = self.fixture()
        fixture.control["start_requested"] = {"BOOL": True}
        with patch.object(test_cleanup.controller.time, "time", return_value=100):
            self.assertTrue(test_cleanup.controller.consume_command(fixture.ddb, fixture.env))
        request = fixture.request
        self.assertEqual(request["cycle_control"]["M"]["binary_fanout_enabled"], {"BOOL": True})
        params = test_cleanup.controller.parameters(fixture.control, fixture.env, "1", request)
        envelope = json.loads(params["CycleConfiguration"])
        self.assertTrue(envelope["settings"]["binary_fanout_enabled"])
        self.assertEqual(envelope["settings"]["audit_table_name"], fixture.control["audit_table_name"]["S"])
        self.assertEqual(request["cycle_configuration_sha256"]["S"], envelope["sha256"])
        self.assertLessEqual(len(params["CycleConfiguration"]), 4096)
        fixture.control["binary_fanout_enabled"] = {"BOOL": False}
        fixture.control["max_generation"] = {"N": "9"}
        self.assertEqual(test_cleanup.controller.parameters(fixture.control, fixture.env, "1", request), params)

    def test_approved_chain_can_start_binary_with_same_artifacts(self):
        fixture = self.fixture()
        controller = test_cleanup.controller
        fixture.control.update(binary_fanout_enabled={"BOOL": False},
                               approved_image_id={"S": "ami-approved"},
                               release_revision={"S": "artifact-release"},
                               release_status={"S": "READY"})
        digest = controller.fingerprint(fixture.control)
        fixture.control['control_sha256'] = {"S": digest}
        fixture.request.pop('control_sha256')
        fixture.request['control_revision'] = fixture.control['release_revision']
        chain = controller.inherited_envelope(fixture.control, '1', True)
        fixture.control.update(binary_fanout_enabled={"BOOL": True}, max_generation={"N": "2"},
                               max_live_generations={"N": "-1"})
        self.assertEqual(controller.fingerprint(fixture.control), digest)
        fixture.submit('start_requested')
        self.assertEqual(fixture.control['operation_status'], {"S": "SUBMITTED"})
        startup = fixture.ec2.run_instances.call_args.kwargs['UserData']
        config = json.loads(startup.split("<<'JSON'", 1)[1].split('JSON', 1)[0])
        envelope = config['inherited_configuration']
        self.assertTrue(envelope['settings']['binary_fanout_enabled'])
        self.assertEqual(envelope['settings']['max_generation'], 2)
        self.assertEqual(envelope['settings']['max_live_generations'], -1)
        self.assertEqual(fixture.request['cycle_control']['M']['max_live_generations'], {"N": "-1"})
        self.assertNotEqual(envelope['sha256'], chain['sha256'])
        self.assertEqual(envelope['sha256'], fixture.request['cycle_configuration_sha256']['S'])

    def test_native_root_uses_pinned_inherited_configuration(self):
        fixture = test_ec2_bootstrap.Ec2BootstrapTests()
        fixture.setUp()
        config = test_bootstrap.bootstrap.startup_config(base64.b64decode(fixture.data["UserData"]).decode())
        fixture.data["UserData"] = base64.b64encode(json.dumps({"schema_version": "go-bootstrap-v1", "config": config}).encode()).decode()
        params = dict(fixture.params, Environment="sandbox", Owner="operator",
                      CycleConfiguration=json.dumps({"settings": {"max_generation": 9}, "sha256": "c" * 64}),
                      ConfigurationSha256="c" * 64)
        first = test_bootstrap.bootstrap.root_launch(fixture.control, params, "1", fixture.data)
        self.assertEqual(first, test_bootstrap.bootstrap.root_launch(fixture.control, params, "1", fixture.data))
        self.assertEqual(first["LaunchTemplate"]["Version"], "1")
        payload = json.loads(first["UserData"])
        self.assertEqual(payload["schema_version"], "go-bootstrap-v1")
        self.assertEqual(payload["config"]["inherited_configuration"], json.loads(params["CycleConfiguration"]))
        del params["CycleConfiguration"]
        with self.assertRaisesRegex(RuntimeError, "requires inherited configuration"):
            test_bootstrap.bootstrap.root_launch(fixture.control, params, "1", fixture.data)

    def test_binary_requires_inherited_ec2_and_valid_depth(self):
        fixture = self.fixture()
        for name, value in (("max_generation", {"N": "10"}), ("binary_fanout_enabled", {"S": "true"})):
            changed = copy.deepcopy(fixture.control)
            changed[name] = value
            with self.assertRaises(RuntimeError):
                test_cleanup.controller.inherited_envelope(changed, "1", True)

    def test_unlimited_limit_requires_binary_mode(self):
        fixture = self.fixture()
        fixture.control.update(binary_fanout_enabled={"BOOL": False}, max_live_generations={"N": "-1"})
        with self.assertRaisesRegex(RuntimeError, "live generation limit"):
            test_cleanup.controller.inherited_envelope(fixture.control, "1", True)

    def test_invalid_live_generation_limit_rejects_start_and_allows_corrected_request(self):
        fixture = self.fixture()
        controller = test_cleanup.controller
        fixture.control.update(max_live_generations={'N': '2'}, start_requested={'BOOL': True},
                               cycle_initialized={'BOOL': True}, command_sequence={'N': '155'},
                               last_result_sequence={'N': '155'}, operation_status={'S': 'COMPLETE'},
                               last_result={'S': 'Cleanup complete. Ready for another start.'})
        fixture.request['cleanup_status'] = {'S': 'COMPLETE'}
        previous_request = copy.deepcopy(fixture.request)
        event = copy.deepcopy(fixture.control)

        controller.run_operator(fixture.ddb, fixture.s3, fixture.ec2, fixture.env, event)

        self.assertEqual(fixture.control['start_requested'], {'BOOL': False})
        self.assertEqual(fixture.control['command_sequence'], {'N': '156'})
        self.assertEqual(fixture.control['last_result_sequence'], {'N': '156'})
        self.assertEqual(fixture.control['operation_status'], {'S': 'REJECTED'})
        self.assertEqual(fixture.control['last_result'], {
            'S': 'Start rejected: Inherited live generation limit (max_live_generations) must be 3, or -1 for unlimited binary fan-out'})
        self.assertEqual(fixture.control['cycle_initialized'], {'BOOL': True})
        self.assertEqual(fixture.request, previous_request)
        self.assertNotIn(('LOCK', 'PROVISIONING'), fixture.ddb.items)
        fixture.ec2.run_instances.assert_not_called()

        fixture.control.update(max_live_generations={'N': '3'}, start_requested={'BOOL': True})
        controller.run_operator(fixture.ddb, fixture.s3, fixture.ec2, fixture.env, event)
        self.assertEqual(fixture.control['start_requested'], {'BOOL': True})
        self.assertEqual(fixture.control['command_sequence'], {'N': '156'})
        fixture.ec2.run_instances.assert_not_called()

        fixture.submit('start_requested')
        self.assertEqual(fixture.control['command_sequence'], {'N': '157'})
        self.assertEqual(fixture.control['operation_status'], {'S': 'SUBMITTED'})
        fixture.ec2.run_instances.assert_called_once()

    def test_missing_inherited_setting_names_the_configuration_key(self):
        fixture = self.fixture()
        fixture.control.pop('readiness_poll_seconds')
        fixture.submit('start_requested')
        self.assertEqual(fixture.control['operation_status'], {'S': 'REJECTED'})
        self.assertIn("'readiness_poll_seconds' is missing", fixture.control['last_result']['S'])
        self.assertEqual(fixture.request['propagation_enabled'], {'BOOL': False})
        fixture.ec2.run_instances.assert_not_called()

    def test_operator_start_delivers_pinned_envelope_to_seed_parameters(self):
        fixture = self.fixture()
        fixture.submit('start_requested')
        startup = fixture.ec2.run_instances.call_args.kwargs['UserData']
        config = json.loads(startup.split("<<'JSON'", 1)[1].split('JSON', 1)[0])
        envelope = config['inherited_configuration']
        self.assertEqual(envelope['sha256'], fixture.request['cycle_configuration_sha256']['S'])
        self.assertTrue(envelope['settings']['initial_propagation_enabled'])

    def test_cleanup_waits_for_unknown_family_submission_before_deletion(self):
        fixture = test_cleanup.CleanupTests()
        fixture.setUp()
        fixture.ddb.items[("GEN#r0", "SUBMISSION")] = {
            **test_cleanup.controller.key("GEN#r0", "SUBMISSION"),
            "request_id": {"S": "1"}, "settled": {"BOOL": False}}
        fixture.step()
        self.assertEqual(fixture.request["cleanup_status"], {"S": "QUIESCING"})
        fixture.cfn.delete_stack.assert_not_called()
        fixture.ec2.terminate_instances.assert_not_called()

    def test_cleanup_reset_removes_old_configuration_pins(self):
        fixture = test_cleanup.CleanupTests()
        fixture.setUp()
        fixture.request.update(cycle_configuration_sha256={"S": "old"}, cycle_control={"M": {}},
                               initial_propagation_enabled={"BOOL": True})
        fixture.step()
        fixture.stacks['stack-one']['StackStatus'] = 'DELETE_COMPLETE'
        fixture.step()
        self.assertEqual(fixture.request["cleanup_status"], {"S": "COMPLETE"})
        self.assertNotIn("cycle_control", fixture.request)
        self.assertNotIn("cycle_configuration_sha256", fixture.request)
