import base64
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts import release_sandbox as release
from scripts.request_bootstrap import approval_matches, approval_reference, fingerprint
from scripts.verify_sandbox_release import verify_pins
import test_bootstrap as bootstrap_fixture
bootstrap = bootstrap_fixture.bootstrap
from test_cleanup import MemoryDdb


class ReleaseDdb(MemoryDdb):
    def check_table(self, kw):
        assert kw['TableName'] in ('cloud-glider-sandbox-state', 'cloud-glider-sandbox-generations')

    def update_item(self, **kw):
        self.check(kw)
        item = self.items[self.identity(kw['Key'])]
        expression = kw['UpdateExpression']
        sets, _, removes = expression.partition(' REMOVE ')
        if sets:
            for assignment in sets.removeprefix('SET ').split(', '):
                name, marker = assignment.split(' = ')
                item[kw['ExpressionAttributeNames'][name]] = copy.deepcopy(kw['ExpressionAttributeValues'][marker])
        for name in removes.split(', ') if removes else ():
            item.pop(kw['ExpressionAttributeNames'][name], None)


def fixture():
    original = bootstrap_fixture.BootstrapTests()
    original.setUp()
    control = copy.deepcopy(original.control)
    values = dict(approved_image_id='ami-' + 'a' * 17, template_build_id='b' * 40,
        daemon_artifact_sha256='c' * 64, template_sha256='d' * 64,
        launch_template_id='lt-' + 'e' * 17, launch_template_version='19',
        launch_template_sha256='f' * 64,
        smoke_stack_id='arn:aws:cloudformation:us-west-2:482268323955:stack/cloud-glider-sandbox-ami-smoke-test/id',
        approved_account_id='482268323955', approved_region='us-west-2',
        daemon_artifact_bucket='cloud-glider-sandbox-482268323955-us-west-2-artifacts',
        template_s3_bucket='cloud-glider-sandbox-482268323955-us-west-2-artifacts',
        release_revision='initial-revision', release_status='READY')
    control.update({k: {'S': v} for k, v in values.items()})
    control['control_sha256'] = {'S': fingerprint(control)}
    request = copy.deepcopy(original.request)
    request.pop('control_sha256')
    request.update(control_revision=control['release_revision'], bootstrap_requested={'BOOL': False},
                   propagation_enabled={'BOOL': False}, cleanup_status={'S': 'COMPLETE'})
    return control, original.current, {}, request


class FakeRelease(release.Release):
    def __init__(self, directory):
        self.config = release.load_config(release.ROOT / 'config/sandbox-release.yaml')
        self.directory, self.token = Path(directory), None
        self.table = self.config['control']['table']
        self.ddb = self.writer = ReleaseDdb()
        for item in fixture():
            if item:
                self.ddb.items[self.ddb.identity(item)] = copy.deepcopy(item)
        self.ec2 = Mock()
        self.ec2.get_paginator.return_value.paginate.return_value = [{'Reservations': []}]
        self.enabled, self.fail_role = True, None
        control = self.snapshot()[0]
        self.deployed = {}
        for role, cfg in self.config['stacks'].items():
            params = {cfg['image_parameter']: release.native(control, 'approved_image_id'), 'Unrelated': 'preserved'}
            if role != 'launch_template':
                params['ApprovedGenerationTemplateUrl'] = release.generation_template_url(control)
            if role == 'launch_template':
                params.update({p: release.native(control, f) for p, f in release.PIN_PARAMS.items()})
            if role == 'bootstrap':
                params['BootstrapTriggerEnabled'] = 'true'
            self.deployed[role] = {'StackName': cfg['name'], 'StackStatus': 'UPDATE_COMPLETE',
                'Parameters': [{'ParameterKey': k, 'ParameterValue': v} for k, v in params.items()]}
        self.version = 19

    def stacks(self):
        return copy.deepcopy(self.deployed)

    def validate_evidence(self, control):
        return release.release_record(control, self.config)

    def change(self, role, control, listener=None, restoring=False):
        self.idle()
        if role == self.fail_role:
            raise ValueError('simulated stack failure')
        before = self.deployed[role]
        params = release.stack_parameters(before, role, control, self.config, listener)
        previous = {p['ParameterKey']: p['ParameterValue'] for p in before['Parameters']}
        updated = {p['ParameterKey']: (p['ParameterValue'] if 'ParameterValue' in p else previous[p['ParameterKey']]) for p in params}
        if role == 'launch_template' and updated != previous:
            self.version += 1
        before['Parameters'] = [{'ParameterKey': k, 'ParameterValue': v} for k, v in updated.items()]
        if role == 'bootstrap' and listener is not None:
            self.enabled = listener
        return copy.deepcopy(before)

    def launch(self, stack):
        params = {p['ParameterKey']: p['ParameterValue'] for p in stack['Parameters']}
        guest = {}
        for parameter, field in release.PIN_PARAMS.items():
            guest[{'TemplateBucket': 'template_bucket', 'TemplateKey': 'template_key',
                   'BootstrapVersion': 'bootstrap_version', 'TemplateVersion': 'template_version'}.get(parameter, field)] = params[parameter]
        data = {'ImageId': params['ApprovedImageId'], 'UserData': base64.b64encode(
            ("<<'JSON'\n" + json.dumps(guest) + '\nJSON').encode()).decode()}
        return {'LaunchTemplateId': self.snapshot()[0]['launch_template_id']['S'],
                'LaunchTemplateVersion': str(self.version)}, data

    def listener(self, enabled):
        release.require(self.enabled == enabled, 'listener state differs')


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.release = FakeRelease(self.temp.name)

    def gate(self, *args, **kwargs):
        control, _, _, request = self.release.snapshot()
        self.assertEqual(control['release_status'], {'S': 'UPDATING'})
        self.assertEqual(control['control_sha256'], {'S': fingerprint(control)})
        self.assertNotIn('control_sha256', request)
        self.assertEqual(request['control_revision'], control['release_revision'])
        self.assertTrue(self.release.enabled)
        (Path(self.temp.name) / 'verified-pending.json').write_text(json.dumps(
            {'status': 'SANDBOX_RELEASE_VERIFIED_PENDING_PROMOTION', 'propagation_started': False}))

    def test_coordinated_release_blocks_start_through_final_gate(self):
        with patch.object(release.subprocess, 'run', side_effect=self.gate):
            self.release.run()
        control, _, _, request = self.release.snapshot()
        self.assertTrue(approval_matches(control, request))
        self.assertEqual(control['launch_template_version'], {'S': '19'})
        self.assertEqual(control['approved_image_id'], {'S': 'ami-' + 'a' * 17})
        self.assertEqual(request['propagation_enabled'], {'BOOL': False})
        self.assertEqual(json.loads((Path(self.temp.name) / 'propagation-ready.json').read_text())['status'],
                         'SANDBOX_PROPAGATION_READY')

    def test_partial_failure_keeps_start_blocked_and_can_resume(self):
        self.release.fail_role = 'foundation'
        with self.assertRaisesRegex(ValueError, 'stack failure'):
            self.release.run()
        control, _, _, request = self.release.snapshot()
        self.assertEqual(control['release_status'], {'S': 'UPDATING'})
        self.assertFalse(approval_matches(control, request))
        self.assertFalse(self.release.enabled)
        token = self.release.token
        with self.assertRaisesRegex(ValueError, 'Incomplete release'):
            self.release.run()
        self.release.fail_role = None
        with patch.object(release.subprocess, 'run', side_effect=self.gate):
            self.release.run(resume=token)
        self.assertNotEqual(self.release.token, token)
        self.assertTrue(approval_matches(self.release.snapshot()[0], self.release.snapshot()[3]))

    def test_failed_gate_never_publishes_ready_and_resume_preserves_version(self):
        with patch.object(release.subprocess, 'run', side_effect=RuntimeError('gate failed')):
            with self.assertRaisesRegex(RuntimeError, 'gate failed'):
                self.release.run()
        self.assertEqual(self.release.snapshot()[0]['release_status'], {'S': 'UPDATING'})
        self.assertFalse((Path(self.temp.name) / 'propagation-ready.json').exists())
        token = self.release.token
        with patch.object(release.subprocess, 'run', side_effect=self.gate):
            self.release.run(resume=token)
        self.assertEqual(self.release.version, 19)

    def test_plan_has_no_writes(self):
        before = copy.deepcopy(self.release.ddb.items)
        self.release.run(plan=True)
        self.assertEqual(self.release.ddb.items, before)
        self.assertTrue(self.release.enabled)
        self.assertFalse(self.release.ddb.transactions)

    def test_initial_adoption_pauses_legacy_listener_before_record_migration(self):
        control = self.release.ddb.items[('CONTROL', 'GLOBAL')]
        smoke = control['smoke_stack_id']['S']
        for field in ('release_revision', 'release_status', 'control_sha256', 'approved_image_id', 'smoke_stack_id'):
            control.pop(field)
        _, launch = self.release.launch(self.release.deployed['launch_template'])
        control['launch_template_sha256'] = {'S': hashlib.sha256(json.dumps(launch, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}
        request = self.release.ddb.items[('BOOTSTRAP', 'REQUEST')]
        request.pop('control_revision')
        request['control_sha256'] = {'S': fingerprint(control)}
        original_transaction = self.release.transaction
        def transaction(snapshot, changes, *args, **kwargs):
            if 'release_revision' in changes and 'release_revision' not in snapshot[0]:
                self.assertFalse(self.release.enabled)
            return original_transaction(snapshot, changes, *args, **kwargs)
        with patch.object(self.release, 'transaction', side_effect=transaction), patch.object(
                release.subprocess, 'run', side_effect=self.gate):
            self.release.run(adopt_smoke=smoke)
        self.assertTrue(approval_matches(self.release.snapshot()[0], self.release.snapshot()[3]))

    def test_bootstrap_change_preserves_live_template_and_uses_versioned_source(self):
        r = self.release
        client, s3 = Mock(), Mock()
        before = copy.deepcopy(r.deployed['bootstrap'])
        before['RoleARN'] = 'existing-foundation-role'
        client.describe_stacks.return_value = {'Stacks': [before]}
        template = release.bootstrap_definition()
        template['Resources']['Unrelated'] = {'Type': 'AWS::Logs::LogGroup'}
        client.get_template.return_value = {'TemplateBody': template}
        client.create_change_set.return_value = {'Id': 'prepared-id'}
        client.describe_change_set.return_value = {'Status': 'CREATE_COMPLETE', 'Changes': [
            {'ResourceChange': {'Action': 'Modify', 'Replacement': 'False', 'LogicalResourceId': 'BootstrapFunction'}}]}
        s3.put_object.return_value = {'VersionId': 'version+/'}
        session = Mock()
        session.client.side_effect = lambda service: s3 if service == 's3' else client
        r.sessions = {'release': session}
        with patch.object(r, 'wait_stack', return_value=before):
            release.Release.change(r, 'bootstrap', r.snapshot()[0], listener=False)
        uploaded = json.loads(s3.put_object.call_args.kwargs['Body'])
        self.assertEqual(uploaded['Resources']['Unrelated'], template['Resources']['Unrelated'])
        self.assertEqual(uploaded['Resources']['BootstrapFunction']['Properties']['Code']['ZipFile'],
                         (release.ROOT / 'bootstrap/handler.py').read_text())
        request = client.create_change_set.call_args.kwargs
        self.assertEqual(request['RoleARN'], 'existing-foundation-role')
        self.assertTrue(request['TemplateURL'].endswith('versionId=version%2B%2F'))
        self.assertNotIn('UsePreviousTemplate', request)
        client.validate_template.assert_called_once()
        client.execute_change_set.assert_called_once_with(ChangeSetName='prepared-id')

    def test_concurrent_start_hold_or_revision_cancels_claim(self):
        for mutation in ('start', 'hold', 'revision', 'current'):
            r = FakeRelease(self.temp.name)
            snapshot = r.idle()
            if mutation == 'start':
                r.ddb.items[('CONTROL', 'GLOBAL')]['start_requested'] = {'BOOL': True}
            elif mutation == 'revision':
                r.ddb.items[('CONTROL', 'GLOBAL')]['release_revision'] = {'S': 'other'}
            elif mutation == 'current':
                r.ddb.items[('CURRENT', 'GLOBAL')]['instance_id'] = {'S': 'other'}
            else:
                r.ddb.items[('HOLD', 'ACTIVE')] = {'PK': {'S': 'HOLD'}, 'SK': {'S': 'ACTIVE'}}
            with self.subTest(mutation=mutation), self.assertRaisesRegex(RuntimeError, 'conditional conflict'):
                r.transaction(snapshot, {'release_status': {'S': 'UPDATING'}})
            self.assertFalse(r.ddb.transactions)

    def test_changed_ami_is_supplied_to_every_stack(self):
        self.release.ddb.items[('CONTROL', 'GLOBAL')]['approved_image_id'] = {'S': 'ami-' + '9' * 17}
        with patch.object(release.subprocess, 'run', side_effect=self.gate):
            self.release.run()
        for role, stack in self.release.stacks().items():
            parameters = {p['ParameterKey']: p['ParameterValue'] for p in stack['Parameters']}
            self.assertEqual(parameters[release.STACKS[role][1]], 'ami-' + '9' * 17)
            self.assertEqual(parameters['Unrelated'], 'preserved')
        self.assertEqual(self.release.snapshot()[0]['launch_template_version'], {'S': '20'})

    def test_new_seed_version_updates_all_three_policy_approvals(self):
        control = self.release.ddb.items[('CONTROL', 'GLOBAL')]
        control['template_s3_key'] = {'S': 'generation/new-seed.yaml'}
        control['template_s3_version_id'] = {'S': 'version+/='}
        with patch.object(release.subprocess, 'run', side_effect=self.gate):
            self.release.run()
        expected = release.generation_template_url(control)
        self.assertTrue(expected.endswith('new-seed.yaml?versionId=version%2B%2F%3D'))
        for role in ('foundation', 'boundaries'):
            parameters = {p['ParameterKey']: p['ParameterValue'] for p in self.release.deployed[role]['Parameters']}
            self.assertEqual(parameters['ApprovedGenerationTemplateUrl'], expected)
        self.assertEqual(self.release.snapshot()[0]['launch_template_version'], {'S': '20'})


class ApprovalTests(unittest.TestCase):
    def test_fingerprint_covers_only_ami_and_daemon_identity(self):
        control, _, _, request = fixture()
        self.assertTrue(approval_matches(control, request))
        self.assertEqual(approval_reference(control), {'control_revision': {'S': 'initial-revision'}})
        self.assertEqual(bootstrap.fingerprint(control), fingerprint(control))
        for field in ('approved_image_id', 'daemon_artifact_bucket', 'daemon_artifact_key',
                      'daemon_artifact_version_id', 'daemon_artifact_sha256'):
            changed = {**control, field: {'S': 'different'}}
            self.assertFalse(approval_matches(changed, request))
        self.assertEqual(fingerprint(control), fingerprint({**control, 'control_sha256': {'S': 'ignored'}}))
        self.assertFalse(approval_matches(control, {**request, 'control_revision': {'S': 'stale'}}))
        self.assertFalse(approval_matches(control, {**request, 'control_sha256': control['control_sha256']}))
        self.assertFalse(approval_matches({**control, 'release_status': {'S': 'UPDATING'}}, request))

    def test_nonartifact_settings_do_not_require_artifact_reapproval(self):
        control, _, _, request = fixture()
        for field in control.keys() - set(bootstrap.APPROVAL_FIELDS):
            with self.subTest(field=field):
                changed = {**control, field: {'S': 'changed'}}
                self.assertEqual(fingerprint(control), fingerprint(changed))
                self.assertEqual(bootstrap.fingerprint(changed), fingerprint(changed))
        for field, value in [('binary_fanout_enabled', {'BOOL': True}),
                             ('max_generation', {'N': '2'}),
                             ('control_poll_seconds', {'N': '3'}),
                             ('launch_template_version', {'S': '20'}),
                             ('template_s3_version_id', {'S': 'new-version'})]:
            with self.subTest(field=field):
                changed = {**control, field: value}
                self.assertTrue(approval_matches(changed, request))
                self.assertTrue(bootstrap.approval_matches(changed, request))

    def test_removing_any_artifact_identity_field_invalidates_approval(self):
        control, _, _, request = fixture()
        for field in bootstrap.APPROVAL_FIELDS:
            with self.subTest(field=field):
                changed = {k: v for k, v in control.items() if k != field}
                self.assertFalse(approval_matches(changed, request))
                self.assertFalse(bootstrap.approval_matches(changed, request))

    def test_old_full_control_hash_requires_coordinated_migration(self):
        control, _, _, request = fixture()
        old_scope = bootstrap.submission_configuration(control)
        old_hash = hashlib.sha256(json.dumps(old_scope, sort_keys=True,
                                            separators=(',', ':')).encode()).hexdigest()
        control['control_sha256'] = {'S': old_hash}
        self.assertFalse(approval_matches(control, request))
        self.assertFalse(bootstrap.approval_matches(control, request))

    def test_bootstrap_uses_revision_and_rejects_stale_or_unfinished_control(self):
        original = bootstrap_fixture.BootstrapTests()
        original.setUp()
        control = original.control
        control.update(release_revision={'S': 'revision'}, release_status={'S': 'READY'},
                       approved_image_id={'S': 'ami-approved'})
        control['control_sha256'] = {'S': fingerprint(control)}
        original.request.pop('control_sha256')
        original.request['control_revision'] = {'S': 'revision'}
        original.event = copy.deepcopy(original.request)
        original.run_request()
        claim = original.ddb.update_item.call_args_list[0].kwargs
        self.assertEqual(claim['ExpressionAttributeNames']['#approval'], 'control_revision')
        for field, value in [('release_status', {'S': 'UPDATING'}), ('approved_image_id', {'S': 'ami-other'})]:
            changed = {**control, field: value}
            with self.assertRaises(RuntimeError):
                bootstrap.guard(changed, original.current, {}, original.request, original.event, original.env, 'READY')

    def test_configuration_cannot_introduce_a_second_image_source(self):
        import yaml
        config = release.load_config(release.ROOT / 'config/sandbox-release.yaml')
        config['approved_image_id'] = 'ami-other'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'release.yaml'
            path.write_text(yaml.safe_dump(config))
            with self.assertRaisesRegex(ValueError, 'Unexpected configuration'):
                release.load_config(path)

    def test_change_set_replacement_and_unrelated_resources_rejected(self):
        for resource in [dict(Action='Add', Replacement='False', LogicalResourceId='DaemonRole'),
                         dict(Action='Modify', Replacement='True', LogicalResourceId='DaemonRole'),
                         dict(Action='Modify', Replacement='False', LogicalResourceId='AuditTable')]:
            with self.assertRaisesRegex(ValueError, 'Unexpected release'):
                release.review_changes([{'ResourceChange': resource}], 'foundation')


if __name__ == '__main__':
    unittest.main()
