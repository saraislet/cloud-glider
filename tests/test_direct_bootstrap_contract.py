import copy
import hashlib
import json
import unittest
from unittest.mock import Mock, patch

import test_bootstrap
import test_cleanup
from scripts.release_sandbox import bootstrap_definition, reconcile_bootstrap_definition, reconcile_bootstrap_boundary
from scripts.verify_sandbox_release import verify_bootstrap_contract
from test_permission_guardrails import resolve, VALUES, decision


class DirectBootstrapContractTests(unittest.TestCase):
    def fixture(self):
        fixture = test_bootstrap.BootstrapTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        return fixture

    def test_raw_userdata_sdk_contract_and_deterministic_cycle_token(self):
        f = self.fixture()
        f.run_request()
        call = f.ec2.run_instances.call_args.kwargs
        from botocore.session import Session
        from botocore.validate import validate_parameters
        validate_parameters(call, Session().get_service_model('ec2').operation_model('RunInstances').input_shape)
        self.assertLessEqual(len(call['ClientToken']), 64)
        self.assertIn("<<'JSON'\n", call['UserData'])
        params = test_bootstrap.bootstrap.parameters(f.control, f.env, '1', f.request)
        params['Environment'] = 'sandbox'
        self.assertEqual(call, test_bootstrap.bootstrap.root_launch(f.control, params, '1', f.data))
        other = test_bootstrap.bootstrap.root_launch(f.control, params, '2', f.data)
        self.assertNotEqual(call['ClientToken'], other['ClientToken'])

    def test_changed_deployed_template_blocks_run_instances(self):
        f = self.fixture()
        f.env['ALLOWED_LAUNCH_TEMPLATE_ID'] = 'lt-' + 'b' * 17
        with self.assertRaisesRegex(RuntimeError, 'Deployed launch template'): f.run_request()
        f.ec2.run_instances.assert_not_called()

    def test_legacy_backend_requires_offline_migration(self):
        f = self.fixture()
        f.control['propagation_backend'] = {'S': 'cloudformation'}
        with self.assertRaisesRegex(RuntimeError, 'requires an EC2 cycle'): f.run_request()
        f.ec2.run_instances.assert_not_called()

    def test_accepted_response_with_failed_inventory_never_relaunches(self):
        f = self.fixture()
        f.ddb.put_item.side_effect = RuntimeError('storage unavailable')
        with self.assertRaisesRegex(RuntimeError, 'storage unavailable'): f.run_request()
        f.ddb.put_item.side_effect = None
        f.ec2.get_paginator.return_value.paginate.return_value = [{'Reservations': [{'Instances': [f.existing()]}]}]
        f.run_request()
        f.ec2.run_instances.assert_called_once()
        self.assertEqual(f.request['status'], {'S': 'SUBMITTED'})

    def test_zero_or_multiple_reconciled_instances_never_relaunch(self):
        f = self.fixture()
        f.ec2.run_instances.side_effect = TimeoutError('lost response')
        with self.assertRaises(TimeoutError): f.run_request()
        for instances in ([], [f.existing(), f.existing()]):
            f.ec2.get_paginator.return_value.paginate.return_value = [{'Reservations': [{'Instances': instances}]}]
            with self.assertRaisesRegex(RuntimeError, 'Ambiguous bootstrap submission'): f.run_request()
        f.ec2.run_instances.assert_called_once()

    def test_cleanup_rejects_unsettled_root_before_any_termination(self):
        f = test_cleanup.CleanupTests()
        f.setUp()
        f.request['status'] = {'S': 'CREATING'}
        f.step()
        f.request['cleanup_started_at'] = {'N': '0'}
        with patch.object(test_cleanup.controller.time, 'time', return_value=280):
            with self.assertRaisesRegex(RuntimeError, 'Unsettled bootstrap'):
                test_cleanup.controller.cleanup_step(f.request, f.ddb, f.ec2, f.env)
        f.ec2.terminate_instances.assert_not_called()
        self.assertEqual(f.request['cleanup_status'], {'S': 'NEEDS_ATTENTION'})

    def test_runtime_and_boundary_have_no_cloudformation_permissions(self):
        source = bootstrap_definition()
        policy = source['Resources']['BootstrapRole']['Properties']['Policies'][0]['PolicyDocument']
        boundaries = json.loads((test_bootstrap.ROOT / 'cfn/permission-boundaries.json').read_text())
        ceiling = boundaries['Resources']['BootstrapBoundary']['Properties']['PolicyDocument']
        for backend in ('ec2', 'cloudformation'):
            resolved = resolve(ceiling, {**VALUES, 'PropagationBackend': backend})
            self.assertNotIn('cloudformation:', json.dumps(resolved).lower())
            self.assertLessEqual(len(json.dumps(resolved, separators=(',', ':'))), 6144)
        self.assertNotIn('cloudformation:', json.dumps(policy).lower())
        self.assertNotIn('generation-cfn', json.dumps(policy))

    def test_root_launch_permissions_require_exact_template_and_generation_zero(self):
        source = bootstrap_definition()
        policy = resolve(source['Resources']['BootstrapRole']['Properties']['Policies'][0]['PolicyDocument'],
                         {**VALUES, 'StateStreamArn': 'stream'})
        arn = 'arn:aws:ec2:us-west-2:' + VALUES['AWS::AccountId'] + ':'
        context = {'ec2:LaunchTemplate': arn + 'launch-template/lt-approved',
            'ec2:InstanceType': 't4g.micro', 'ec2:MetadataHttpTokens': 'required',
            'ec2:InstanceProfile': 'arn:aws:iam::' + VALUES['AWS::AccountId'] + ':instance-profile/cloud-glider/cloud-glider-sandbox-daemon',
            'aws:RequestTag/project': 'cloud-glider', 'aws:RequestTag/environment': 'sandbox',
            'aws:RequestTag/purpose': 'generation-compute', 'aws:RequestTag/generation': '000000',
            'aws:RequestTag/propagation-backend': 'ec2'}
        resource = arn + 'instance/i-new'
        self.assertEqual(decision(policy, 'ec2:RunInstances', resource, context), 'allowed')
        for name, value in [('ec2:LaunchTemplate', arn + 'launch-template/lt-other'),
                            ('aws:RequestTag/generation', '000001'), ('aws:RequestTag/environment', 'other')]:
            self.assertNotEqual(decision(policy, 'ec2:RunInstances', resource, {**context, name: value}), 'allowed')

    def test_release_preserves_live_extras_and_verifies_runtime_source(self):
        source = bootstrap_definition()
        source['Resources']['Unrelated'] = {'Type': 'AWS::Logs::LogGroup'}
        source['Resources']['BootstrapFunction']['Properties']['Environment']['Variables']['EXTRA'] = 'preserved'
        updated = reconcile_bootstrap_definition(source)
        self.assertEqual(updated['Resources']['Unrelated'], source['Resources']['Unrelated'])
        self.assertEqual(updated['Resources']['BootstrapFunction']['Properties']['Environment']['Variables']['EXTRA'], 'preserved')
        boundary = json.loads((test_bootstrap.ROOT / 'cfn/permission-boundaries.json').read_text())
        expected = hashlib.sha256((test_bootstrap.ROOT / 'bootstrap/handler.py').read_bytes()).hexdigest()
        self.assertEqual(verify_bootstrap_contract(updated, boundary), expected)
        updated['Resources']['BootstrapFunction']['Properties']['Code']['ZipFile'] = 'stale'
        with self.assertRaisesRegex(ValueError, 'source differs'): verify_bootstrap_contract(updated, boundary)
