import copy
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bootstrap = load('bootstrap_handler', 'bootstrap/handler.py')
requester = load('request_bootstrap', 'scripts/request_bootstrap.py')
initializer = load('bootstrap_initializer', 'scripts/initialize_control.py')


class MissingStack(Exception):
    response = {'Error': {'Code': 'ValidationError', 'Message': 'Stack does not exist'}}


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        args = initializer.parse_args([
            '--table-name', 'table', '--operator-id', 'operator', '--template-version', 'v1',
            '--bootstrap-version', 'bootstrap-v1', '--template-bucket', 'bucket',
            '--template-key', 'generation/generation.yaml', '--template-s3-version-id', 'template-version',
            '--template-sha256', hashlib.sha256(b'template').hexdigest(), '--template-build-id', 'abcdefg',
            '--daemon-artifact-bucket', 'bucket', '--daemon-artifact-key', 'generation/daemon.tar.gz',
            '--daemon-artifact-version-id', 'daemon-version', '--daemon-artifact-sha256', hashlib.sha256(b'daemon').hexdigest()])
        initial = initializer.build_transaction(args, now='now', event_id='id')
        self.control = initial[0]['Put']['Item']
        self.current = initial[1]['Put']['Item']
        self.request = requester.build_transaction('table', self.control, 'operator', '1', 100)[3]['Put']['Item']
        self.request['bootstrap_requested'] = {'BOOL': True}
        from test_ec2_bootstrap import Ec2BootstrapTests
        ec2_fixture = Ec2BootstrapTests()
        ec2_fixture.setUp()
        self.control.update(propagation_backend={'S': 'ec2'}, **ec2_fixture.control)
        self.request['control_sha256'] = {'S': bootstrap.fingerprint(self.control)}
        self.event = copy.deepcopy(self.request)
        self.hold = {}
        self.ddb, self.cfn, self.s3, self.ec2 = Mock(), Mock(), Mock(), Mock()
        self.addCleanup(patch.stopall)
        patch.object(bootstrap, 'ensure_root_alarm').start()
        self.env = {'STATE_TABLE': 'table', 'GENERATION_TABLE': 'cloud-glider-sandbox-generations', 'ENVIRONMENT': 'sandbox', 'ARTIFACT_BUCKET': 'bucket',
                    'SERVICE_ROLE_ARN': 'role', 'GENERATION_PARAMETERS': json.dumps({
                        'ApprovedImageId': 'ami-approved', 'RootDeviceName': '/dev/xvda', 'Owner': 'owner'})}
        settings = json.loads(self.env['GENERATION_PARAMETERS'])
        settings.update(ec2_fixture.params)
        self.env['GENERATION_PARAMETERS'] = json.dumps(settings)
        self.env['ALLOWED_LAUNCH_TEMPLATE_ID'] = self.control['launch_template_id']['S']
        self.data = ec2_fixture.data
        import base64
        raw = json.loads(base64.b64decode(self.data['UserData']).decode().split("<<'JSON'",1)[1].split('JSON',1)[0])
        raw.update(template_sha256=self.control['template_sha256']['S'], template_s3_version_id='template-version',
            daemon_artifact_sha256=self.control['daemon_artifact_sha256']['S'], daemon_artifact_version_id='daemon-version',
            bootstrap_version='bootstrap-v1', template_version='v1')
        self.data['UserData'] = base64.b64encode(("#cloud-boothook\ncat >config <<'JSON'\n" + json.dumps(raw) + "\nJSON\n").encode()).decode()
        self.control['launch_template_sha256'] = {'S': hashlib.sha256(json.dumps(self.data,sort_keys=True,separators=(',',':')).encode()).hexdigest()}
        self.request['control_sha256'] = {'S': bootstrap.fingerprint(self.control)}
        self.ec2.describe_launch_template_versions.return_value = {'LaunchTemplateVersions': [dict(LaunchTemplateId=self.control['launch_template_id']['S'],VersionNumber=1,LaunchTemplateData=self.data)]}
        self.ec2.run_instances.return_value = {'Instances': [{'InstanceId': 'i-'+'1'*17}]}
        self.marker = {}
        self.ddb.get_item.side_effect = lambda **kw: {'Item': self.marker} if kw['Key']['PK']['S']=='LOCK' else {}
        self.ddb.transact_write_items.side_effect = lambda **kw: self.marker.update(kw['TransactItems'][-1]['Put']['Item'])
        self.ddb.delete_item.side_effect = lambda **kw: self.marker.clear()
        self.cfn.describe_stacks.side_effect = MissingStack()
        self.ec2.run_instances.return_value = {'StackId': 'stack-id'}
        self.ddb.transact_get_items.side_effect = lambda **kw: {'Responses': [
            {'Item': copy.deepcopy(v)} for v in (self.control, self.current, self.hold, self.request)]}
        def update(**kw):
            values = kw['ExpressionAttributeValues']
            expected = values.get(':requested', values.get(':creating'))
            if self.request['status'] != expected:
                raise RuntimeError('conditional check failed')
            self.request['status'] = copy.deepcopy(values.get(':submitted', values[':creating']))
        self.ddb.update_item.side_effect = update
        self.ec2.run_instances.return_value = {'Instances': [{'InstanceId': 'i-' + '1' * 17}]}
        self.ec2.get_paginator.return_value.paginate.return_value = [{'Reservations': []}]
        self.ec2.describe_images.return_value = {'Images': [{'Architecture': 'arm64', 'State': 'available',
                                                            'RootDeviceType': 'ebs', 'RootDeviceName': '/dev/sda1', 'Tags': [{'Key': k, 'Value':v} for k,v in {'project':'cloud-glider','purpose':'daemon-image','daemon-sha256':self.control['daemon_artifact_sha256']['S']}.items()]}]}
        self.s3.get_object.side_effect = lambda **kw: {'VersionId': kw['VersionId'],
            'Body': io.BytesIO(b'template' if kw['VersionId'] == 'template-version' else b'daemon')}

    def run_request(self):
        bootstrap.process(self.event, self.ddb, self.s3, self.ec2, self.env)

    def existing(self):
        params = bootstrap.parameters(self.control, self.env, '1', self.request)
        params['Environment'] = 'sandbox'
        launch = bootstrap.root_launch(self.control, params, '1', self.data)
        return {'InstanceId': 'i-' + '1' * 17, 'ClientToken': launch['ClientToken'],
                'Tags': launch['TagSpecifications'][0]['Tags'] + [
                    {'Key': 'aws:ec2launchtemplate:id', 'Value': self.control['launch_template_id']['S']},
                    {'Key': 'aws:ec2launchtemplate:version', 'Value': '1'}],
                'ImageId': params['ApprovedImageId'], 'InstanceType': 't4g.micro',
                'SubnetId': params['SubnetId'], 'SecurityGroups': [{'GroupId': params['SecurityGroupId']}],
                'State': {'Name': 'running'}}

    def check_first_generation(self, enabled):
        self.request['propagation_enabled'] = {'BOOL': enabled}
        original = copy.deepcopy(self.control)
        self.run_request()
        self.assertEqual(self.control, original)
        self.assertEqual(self.request['status'], {'S': 'SUBMITTED'})
        call = self.ec2.run_instances.call_args.kwargs
        self.assertEqual(call['MinCount'], 1)
        self.assertEqual(call['MaxCount'], 1)
        self.assertEqual(call['LaunchTemplate'], {'LaunchTemplateId': self.control['launch_template_id']['S'], 'Version': '1'})
        self.assertTrue(call['UserData'].startswith('#cloud-boothook'))
        self.cfn.assert_not_called()

    def test_propagation_disabled_allows_first_generation(self):
        self.check_first_generation(False)

    def test_propagation_enabled_allows_first_generation(self):
        self.check_first_generation(True)

    def test_duplicate_event_does_not_create_again_even_after_stack_deleted(self):
        self.run_request()
        self.run_request()
        self.ec2.run_instances.assert_called_once()

    def test_unmigrated_audit_destination_blocks_launch(self):
        self.control.pop('audit_table_name')
        with self.assertRaisesRegex(RuntimeError, 'Audit table requires migration'):
            self.run_request()
        self.ec2.run_instances.assert_not_called()

    def test_hold_and_missing_or_initialized_current_fail_closed(self):
        for which in ('hold', 'missing_current', 'initialized'):
            with self.subTest(which=which):
                if which == 'hold':
                    self.hold = {'PK': {'S': 'HOLD'}}
                else:
                    self.hold = {}
                    self.current = {} if which == 'missing_current' else {'status': {'S': 'CURRENT'}}
                with self.assertRaises(RuntimeError):
                    self.run_request()
                self.ec2.run_instances.assert_not_called()

    def test_hold_arriving_at_final_read_prevents_creation(self):
        original = self.ddb.update_item.side_effect
        def update(**kw):
            original(**kw)
            self.hold = {'PK': {'S': 'HOLD'}}
        self.ddb.update_item.side_effect = update
        with self.assertRaisesRegex(RuntimeError, 'Emergency hold'):
            self.run_request()
        self.ec2.run_instances.assert_not_called()
        self.assertEqual(self.request['status'], {'S': 'CREATING'})

    def test_propagation_toggle_during_bootstrap_is_not_a_bootstrap_gate(self):
        original = self.ddb.update_item.side_effect
        def update(**kw):
            original(**kw)
            self.request['propagation_enabled'] = {'BOOL': True}
            self.control['updated_at'] = {'S': 'later'}
        self.ddb.update_item.side_effect = update
        self.run_request()
        self.ec2.run_instances.assert_called_once()

    def test_approved_identity_change_at_final_read_blocks_creation(self):
        original = self.ddb.update_item.side_effect
        def update(**kw):
            original(**kw)
            self.control['template_s3_version_id'] = {'S': 'changed'}
        self.ddb.update_item.side_effect = update
        with self.assertRaisesRegex(RuntimeError, 'Launch configuration changed'):
            self.run_request()
        self.ec2.run_instances.assert_not_called()

    def test_bad_artifact_prevents_claim_and_creation(self):
        self.s3.get_object.return_value = {'VersionId': 'template-version', 'Body': io.BytesIO(b'wrong')}
        self.s3.get_object.side_effect = None
        with self.assertRaisesRegex(RuntimeError, 'digest mismatch'):
            self.run_request()
        self.ddb.update_item.assert_not_called()
        self.ec2.run_instances.assert_not_called()

    def test_false_boolean_is_rejected(self):
        self.request['bootstrap_requested'] = {'BOOL': False}
        with self.assertRaisesRegex(RuntimeError, 'disabled'):
            self.run_request()
        self.ec2.run_instances.assert_not_called()

    def test_existing_instance_prevents_bootstrap(self):
        self.ec2.get_paginator.return_value.paginate.return_value = [{'Reservations': [{'Instances': [{'InstanceId': 'i-existing'}]}]}]
        with self.assertRaisesRegex(RuntimeError, 'existing generation'):
            self.run_request()
        self.ec2.run_instances.assert_not_called()

    def test_submission_timeout_reconciles_matching_stack_without_resubmission(self):
        self.ec2.run_instances.side_effect = TimeoutError('response lost')
        with self.assertRaises(TimeoutError):
            self.run_request()
        self.ec2.get_paginator.return_value.paginate.return_value = [{'Reservations': [{'Instances': [self.existing()]}]}]
        self.run_request()
        self.ec2.run_instances.assert_called_once()
        self.assertEqual(self.request['status'], {'S': 'SUBMITTED'})

    def test_claimed_request_without_stack_requires_manual_recovery(self):
        self.request['status'] = {'S': 'CREATING'}
        with self.assertRaisesRegex(RuntimeError, 'Ambiguous bootstrap'):
            self.run_request()
        self.ec2.run_instances.assert_not_called()

    def test_conflicting_instance_is_never_adopted_or_deleted(self):
        self.ec2.run_instances.side_effect = TimeoutError('response lost')
        with self.assertRaises(TimeoutError): self.run_request()
        for field, value in [('ClientToken', 'foreign'), ('Tags', []), ('InstanceId', 'i-foreign')]:
            instance = self.existing()
            instance[field] = value
            self.ec2.get_paginator.return_value.paginate.return_value = [{'Reservations': [{'Instances': [instance]}]}]
            with self.assertRaises(RuntimeError): self.run_request()
        self.ec2.run_instances.assert_called_once()
        self.ec2.terminate_instances.assert_not_called()

    def test_cancellation_and_failed_claim_do_not_create(self):
        self.request['status'] = {'S': 'CANCELLED'}
        self.run_request()
        self.ec2.run_instances.assert_not_called()
        self.request['status'] = {'S': 'READY'}
        self.ddb.update_item.side_effect = RuntimeError('conditional conflict')
        with self.assertRaisesRegex(RuntimeError, 'conditional conflict'):
            self.run_request()
        self.ec2.run_instances.assert_not_called()

    def test_request_transaction_preserves_control_and_requires_uninitialized_no_hold(self):
        transaction = requester.build_transaction('table', self.control, 'operator', '1', 100)
        self.assertEqual(len(transaction), 5)
        self.assertTrue(all('ConditionCheck' in entry for entry in transaction[:3]))
        self.assertEqual(transaction[3]['Put']['ConditionExpression'], 'attribute_not_exists(PK)')
        names = transaction[0]['ConditionCheck']['ExpressionAttributeNames'].values()
        self.assertNotIn('propagation_enabled', names)
        self.assertEqual(requester.fingerprint(self.control), bootstrap.fingerprint(self.control))
        self.assertNotIn('expires_at', transaction[3]['Put']['Item'])

    def test_ambiguous_uninitialized_current_is_rejected(self):
        self.current['stack_id'] = {'S': 'unexpected-stack'}
        with self.assertRaisesRegex(RuntimeError, 'not uninitialized'):
            self.run_request()
        self.ec2.run_instances.assert_not_called()

    def test_template_does_not_supply_cloudformation_runtime_settings(self):
        template = (ROOT / 'cfn/bootstrap.yaml').read_text().split('      Code:', 1)[0]
        self.assertNotIn('SERVICE_ROLE_ARN', template)
        self.assertNotIn('cloudformation:', template)
        self.assertIn('ALLOWED_LAUNCH_TEMPLATE_ID: !Ref AllowedLaunchTemplateId', template)

    def test_preparation_only_creates_false_boolean(self):
        transaction = requester.build_transaction('table', self.control, 'operator', '1', 100)
        item = transaction[3]['Put']['Item']
        self.assertEqual(item['bootstrap_requested'], {'BOOL': False})
        self.assertEqual(item['status'], {'S': 'READY'})
        self.assertNotIn('valid_until_epoch', item)

    def test_only_false_to_true_transition_triggers(self):
        def event(old, new, name='MODIFY', status='READY'):
            return {'eventName': name, 'dynamodb': {
                'OldImage': {'bootstrap_requested': old},
                'NewImage': {'PK': {'S': 'BOOTSTRAP'}, 'SK': {'S': 'REQUEST'},
                             'status': {'S': status}, 'bootstrap_requested': new}}}
        self.assertTrue(bootstrap.is_bootstrap_trigger(event({'BOOL': False}, {'BOOL': True})))
        for record in [event({'BOOL': False}, {'BOOL': False}),
                       event({'BOOL': True}, {'BOOL': True}),
                       event({'BOOL': True}, {'BOOL': False}),
                       event({'BOOL': False}, {'BOOL': True}, name='INSERT'),
                       event({'BOOL': False}, {'BOOL': True}, status='SUBMITTED'),
                       event({'BOOL': False}, {'BOOL': True}, status='CREATING'),
                       event({}, {'BOOL': True}), event({'BOOL': False}, {'S': 'true'})]:
            self.assertFalse(bootstrap.is_bootstrap_trigger(record))

    def test_boolean_disabled_after_claim_blocks_create(self):
        original = self.ddb.update_item.side_effect
        def update(**kw):
            original(**kw)
            self.request['bootstrap_requested'] = {'BOOL': False}
        self.ddb.update_item.side_effect = update
        with self.assertRaisesRegex(RuntimeError, 'disabled'):
            self.run_request()
        self.ec2.run_instances.assert_not_called()

    def test_claim_condition_checks_boolean(self):
        self.run_request()
        claim = self.ddb.update_item.call_args_list[0].kwargs
        self.assertIn('bootstrap_requested = :enabled', claim['ConditionExpression'])
        self.assertEqual(claim['ExpressionAttributeValues'][':enabled'], {'BOOL': True})

    def test_stream_filter_matches_boolean_transition(self):
        template = (ROOT / 'cfn/bootstrap.yaml').read_text()
        patterns = [json.loads(p.split("'", 1)[0]) for p in template.split("- Pattern: '")[1:]]
        pattern = next(p for p in patterns if "bootstrap_requested" in p["dynamodb"].get("OldImage", {}))
        self.assertEqual(pattern['eventName'], ['MODIFY'])
        self.assertEqual(pattern['dynamodb']['OldImage']['bootstrap_requested'], {'BOOL': [False]})
        self.assertEqual(pattern['dynamodb']['NewImage']['bootstrap_requested'], {'BOOL': [True]})

    def test_repeated_preparation_is_a_read_only_noop(self):
        existing = copy.deepcopy(self.request)
        existing['bootstrap_requested'] = {'BOOL': False}
        reads = [json.dumps({'Item': self.control}), json.dumps({'Item': existing})]
        with patch.object(requester.subprocess, 'check_output', side_effect=reads), \
             patch.object(requester.subprocess, 'run') as write, \
             patch('sys.stdout', new_callable=io.StringIO) as output:
            requester.main(['--apply'])
        write.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())['mode'], 'ALREADY_PREPARED')

    def test_existing_active_or_stale_requests_are_not_overwritten(self):
        for field, value in [('status', {'S': 'CREATING'}), ('bootstrap_requested', {'BOOL': True}),
                             ('control_sha256', {'S': 'changed'})]:
            existing = copy.deepcopy(self.request)
            existing['bootstrap_requested'] = {'BOOL': False}
            existing[field] = value
            reads = [json.dumps({'Item': self.control}), json.dumps({'Item': existing})]
            with patch.object(requester.subprocess, 'check_output', side_effect=reads), \
                 patch.object(requester.subprocess, 'run') as write:
                with self.assertRaisesRegex(SystemExit, 'already exists'):
                    requester.main(['--apply'])
            write.assert_not_called()

    def test_concurrent_preparation_failure_has_clear_diagnostic(self):
        reads = [json.dumps({'Item': self.control}), '{}', json.dumps({'Arn': 'operator'})]
        failed = subprocess.CompletedProcess([], 255, '', 'TransactionCanceledException')
        with patch.object(requester.subprocess, 'check_output', side_effect=reads), \
             patch.object(requester.subprocess, 'run', return_value=failed) as write, \
             patch('sys.stderr', new_callable=io.StringIO):
            with self.assertRaisesRegex(SystemExit, 'absent bootstrap request'):
                requester.main(['--apply'])
        write.assert_called_once()

    def test_empty_cli_get_item_response_can_prepare_absent_request(self):
        reads = [json.dumps({'Item': self.control}), '', json.dumps({'Arn': 'operator'})]
        success = subprocess.CompletedProcess([], 0, '', '')
        with patch.object(requester.subprocess, 'check_output', side_effect=reads), \
             patch.object(requester.subprocess, 'run', return_value=success) as write, \
             patch('sys.stdout', new_callable=io.StringIO) as output:
            requester.main(['--apply'])
        write.assert_called_once()
        self.assertEqual(json.loads(output.getvalue())['mode'], 'APPLIED')

    def test_embedded_source_is_current(self):
        subprocess.run([sys.executable, str(ROOT / 'scripts/render_bootstrap_template.py'), '--check'], check=True)


if __name__ == '__main__':
    unittest.main()
