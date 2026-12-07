#!/usr/bin/env python3
"""Coordinate an idle sandbox release using CONTROL as the only pin source."""
import argparse
import base64
import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.request_bootstrap import approval_matches, fingerprint
from scripts.shared_ami_release import verify_evidence
from scripts.startup_data import startup_config
from bootstrap.handler import CONFIGURATION_FIELDS, SplitControl, configuration_table, control_state, snapshot as state_snapshot

STACKS = {
    'foundation': ('cloud-glider-sandbox', 'AllowedImageId', 'release'),
    'boundaries': ('cloud-glider-sandbox-boundaries', 'AllowedImageId', 'security'),
    'bootstrap': ('cloud-glider-sandbox-bootstrap', 'AllowedImageId', 'release'),
    'launch_template': ('cloud-glider-sandbox-launch-template', 'ApprovedImageId', 'release'),
}
PIN_PARAMS = {
    'DaemonArtifactBucket': 'daemon_artifact_bucket', 'DaemonArtifactKey': 'daemon_artifact_key',
    'DaemonArtifactVersionId': 'daemon_artifact_version_id', 'DaemonArtifactSha256': 'daemon_artifact_sha256',
    'TemplateBucket': 'template_s3_bucket', 'TemplateKey': 'template_s3_key',
    'TemplateS3VersionId': 'template_s3_version_id', 'TemplateSha256': 'template_sha256',
    'TemplateBuildId': 'template_build_id', 'BootstrapVersion': 'desired_bootstrap_version',
    'TemplateVersion': 'desired_template_version',
}
RELEASE_FIELDS = {'control_sha256', 'release_revision', 'release_status', 'release_token',
                  'approved_image_id', 'smoke_stack_id'}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def load_config(path):
    import yaml
    config = yaml.safe_load(path.read_text())
    require(isinstance(config, dict) and set(config) == {
        'schema_version', 'aws', 'control', 'bootstrap', 'stacks', 'artifacts', 'evidence'}, 'Unexpected configuration fields')
    require(config['schema_version'] == 1, 'Unsupported configuration version')
    aws = config['aws']
    require(set(aws) == {'account_id', 'region', 'profiles'} and
            aws['account_id'] == '482268323955' and aws['region'] == 'us-west-2', 'Wrong sandbox account or Region')
    require(set(aws['profiles']) == {'observer', 'release', 'security'} and
            all(isinstance(p, str) and p for p in aws['profiles'].values()), 'Expected three AWS profiles')
    require(config['control'] == {'table': 'cloud-glider-sandbox-state', 'key': {'PK': 'CONTROL', 'SK': 'GLOBAL'}} and
            config['bootstrap'] == {'table': 'cloud-glider-sandbox-state', 'key': {'PK': 'BOOTSTRAP', 'SK': 'REQUEST'}}, 'Unexpected state records')
    require(set(config['stacks']) == set(STACKS), 'Expected four sandbox stacks')
    for role, (name, parameter, profile) in STACKS.items():
        expected = {'name': name, 'image_parameter': parameter, 'profile': profile}
        if role == 'bootstrap':
            expected['listener_parameter'] = 'BootstrapTriggerEnabled'
        require(config['stacks'][role] == expected, 'Unexpected stack binding: ' + role)
    require(config['artifacts'] == {'bucket': 'cloud-glider-sandbox-482268323955-us-west-2-artifacts',
                                   'prefix': 'generation/'}, 'Unexpected artifact destination')
    require(set(config['evidence']) == {'directory'}, 'Unexpected evidence settings')
    evidence = (ROOT / config['evidence']['directory']).resolve()
    require(evidence.is_relative_to(ROOT / '.artifacts'), 'Evidence must remain in ignored .artifacts/')
    return config


def native(item, field):
    value = item.get(field, {}).get('S')
    require(isinstance(value, str) and bool(value), 'Missing CONTROL.' + field)
    return value


def release_record(control, config):
    """Adapt the existing evidence validator without publishing a RELEASE record."""
    image = native(control, 'approved_image_id')
    require(re.fullmatch(r'ami-[a-f0-9]{17}', image), 'Invalid approved image')
    require(re.fullmatch(r'[a-f0-9]{40}', native(control, 'template_build_id')), 'Invalid source commit')
    require(re.fullmatch(r'[a-f0-9]{64}', native(control, 'daemon_artifact_sha256')), 'Invalid daemon digest')
    for parameter, field in PIN_PARAMS.items():
        native(control, field)
    require(native(control, 'daemon_artifact_bucket') == config['artifacts']['bucket'] and
            native(control, 'template_s3_bucket') == config['artifacts']['bucket'], 'Artifact bucket differs from sandbox')
    for field in ('daemon_artifact_key', 'template_s3_key'):
        require(native(control, field).startswith(config['artifacts']['prefix']), 'Unexpected artifact prefix')
    for field in ('daemon_artifact_version_id', 'template_s3_version_id'):
        require(native(control, field) != 'null', 'Unversioned release artifact')
    require(native(control, 'smoke_stack_id').startswith(
        'arn:aws:cloudformation:us-west-2:482268323955:stack/cloud-glider-sandbox-ami-smoke-'), 'Unexpected smoke stack ARN')
    require(re.fullmatch(r'lt-[a-f0-9]{17}', native(control, 'launch_template_id')) and
            re.fullmatch(r'[1-9][0-9]*', native(control, 'launch_template_version')), 'Expected numeric launch pin')
    require(native(control, 'approved_account_id') == config['aws']['account_id'] and
            native(control, 'approved_region') == config['aws']['region'], 'CONTROL account or Region differs')
    return {'image_id': image, 'source_commit': native(control, 'template_build_id'),
            'daemon_sha256': native(control, 'daemon_artifact_sha256'),
            'smoke_stack_id': native(control, 'smoke_stack_id'),
            **{field: native(control, field) for field in
               ('daemon_artifact_bucket', 'daemon_artifact_key', 'daemon_artifact_version_id')}}


def require_idle(control, current, hold, request):
    require(not hold, 'Emergency hold is active')
    require(current.get('status') == {'S': 'UNINITIALIZED'} and not any(
        k in current for k in ('generation', 'stack_id', 'instance_id')), 'CURRENT is not idle')
    require(control.get('active_command') == {'S': 'NONE'}, 'An operator command is active')
    require('propagation_enabled' not in control, 'Legacy lifecycle needs migration')
    require(all(control.get(k) == {'BOOL': False} for k in
        ('start_requested', 'stop_requested', 'cleanup_requested')), 'An operator request is pending')
    require(request.get('schema_version') == {'S': '2'} and request.get('status') == {'S': 'READY'} and
            request.get('cleanup_status') == {'S': 'COMPLETE'}, 'Lifecycle is not cleaned and ready')
    require(all(request.get(k) == {'BOOL': False} for k in
        ('bootstrap_requested', 'propagation_enabled', 'cleanup_requested')), 'Lifecycle is active')


def condition(item, absent=()):
    """Compare every snapshotted attribute and guard fields introduced by migration."""
    names, values, clauses = {}, {}, []
    for i, (field, value) in enumerate(item.items()):
        if field in ('PK', 'SK'):
            continue
        names[f'#c{i}'] = field
        values[f':c{i}'] = value
        clauses.append(f'#c{i} = :c{i}')
    for i, field in enumerate(sorted(set(absent) - item.keys())):
        names[f'#a{i}'] = field
        clauses.append(f'attribute_not_exists(#a{i})')
    return {'ConditionExpression': ' AND '.join(clauses) or 'attribute_not_exists(PK)',
            **({'ExpressionAttributeNames': names} if names else {}),
            **({'ExpressionAttributeValues': values} if values else {})}


def update(table, old, changes, remove=()):
    guard = condition(old, RELEASE_FIELDS | {'control_revision'})
    names = guard.setdefault('ExpressionAttributeNames', {})
    values = guard.setdefault('ExpressionAttributeValues', {})
    sets, removals = [], []
    for i, (field, value) in enumerate(changes.items()):
        names[f'#u{i}'] = field
        values[f':u{i}'] = value
        sets.append(f'#u{i} = :u{i}')
    for i, field in enumerate(remove):
        names[f'#r{i}'] = field
        removals.append(f'#r{i}')
    expression = ('SET ' + ', '.join(sets)) if sets else ''
    if removals:
        expression += ' REMOVE ' + ', '.join(removals)
    return {'Update': {'TableName': table, 'Key': {k: old[k] for k in ('PK', 'SK')},
                       'UpdateExpression': expression, **guard}}


def generation_template_url(control):
    return ('https://' + native(control, 'template_s3_bucket') + '.s3.us-west-2.amazonaws.com/' +
            quote(native(control, 'template_s3_key'), safe='/') + '?versionId=' +
            quote(native(control, 'template_s3_version_id'), safe=''))


def source_definition(path):
    """Load CFN YAML without discarding intrinsic functions."""
    import yaml
    class Loader(yaml.SafeLoader):
        pass
    def intrinsic(loader, tag, node):
        value = (loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode) else
                 loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode) else loader.construct_mapping(node))
        name = tag if tag in ('Ref', 'Condition') else 'Fn::' + tag
        if tag == 'GetAtt' and isinstance(value, str):
            value = value.split('.', 1)
        return {name: value}
    Loader.add_multi_constructor('!', intrinsic)
    return yaml.load((ROOT / path).read_text(), Loader=Loader)


def bootstrap_definition():
    return source_definition('cfn/bootstrap.yaml')


def reconcile_launch_startup(template):
    template = copy.deepcopy(template)
    startup = source_definition('cfn/launch-template.yaml')['Resources']['GenerationLaunchTemplate']['Properties']['LaunchTemplateData']['UserData']
    template['Resources']['GenerationLaunchTemplate']['Properties']['LaunchTemplateData']['UserData'] = startup
    return template


def reconcile_bootstrap_definition(template):
    """Replace only the reviewed bootstrap runtime contract; preserve live extras."""
    template = copy.deepcopy(template)
    source = bootstrap_definition()
    template['Parameters'].pop('ApprovedGenerationTemplateUrl', None)
    template['Parameters']['AllowedLaunchTemplateId'] = source['Parameters']['AllowedLaunchTemplateId']
    role = template['Resources']['BootstrapRole']['Properties']
    expected = source['Resources']['BootstrapRole']['Properties']['Policies'][0]
    require(any(p['PolicyName'] == expected['PolicyName'] for p in role['Policies']), 'Bootstrap runtime policy missing')
    role['Policies'] = [copy.deepcopy(expected) if p['PolicyName'] == expected['PolicyName'] else p for p in role['Policies']]
    function = template['Resources']['BootstrapFunction']['Properties']
    function['Code'] = {'ZipFile': (ROOT / 'bootstrap/handler.py').read_text()}
    variables = function['Environment']['Variables']
    variables.pop('SERVICE_ROLE_ARN', None)
    variables['ALLOWED_LAUNCH_TEMPLATE_ID'] = {'Ref': 'AllowedLaunchTemplateId'}
    return template


def reconcile_bootstrap_boundary(template):
    template = copy.deepcopy(template)
    source = json.loads((ROOT / 'cfn/permission-boundaries.json').read_text())
    template['Resources']['BootstrapBoundary']['Properties']['PolicyDocument'] = source['Resources']['BootstrapBoundary']['Properties']['PolicyDocument']
    return template


def stack_parameters(stack, role, control, config, listener=None):
    desired = {config['stacks'][role]['image_parameter']: native(control, 'approved_image_id')}
    if role in ('foundation', 'boundaries'):
        desired['ApprovedGenerationTemplateUrl'] = generation_template_url(control)
    if role == 'launch_template':
        desired.update({parameter: native(control, field) for parameter, field in PIN_PARAMS.items()})
    if role == 'bootstrap' and listener is not None:
        desired[config['stacks'][role]['listener_parameter']] = 'true' if listener else 'false'
    existing = {p['ParameterKey']: p['ParameterValue'] for p in stack['Parameters']}
    if role == 'bootstrap':
        existing.pop('ApprovedGenerationTemplateUrl', None)
        existing.setdefault('AllowedLaunchTemplateId', native(control, 'launch_template_id'))
        desired['AllowedLaunchTemplateId'] = native(control, 'launch_template_id')
    require(desired.keys() <= existing.keys(), 'Stack is missing required release parameters')
    return [({'ParameterKey': key, 'ParameterValue': desired[key]} if key in desired else
             {'ParameterKey': key, 'UsePreviousValue': True}) for key in existing]


def review_changes(changes, role, restoring=False):
    allowed = {'foundation': {'DaemonRole', 'GenerationServiceRole'},
               'boundaries': {'DaemonBoundary', 'GenerationBoundary', 'BootstrapBoundary'},
               'bootstrap': {'BootstrapFunction', 'BootstrapTrigger', 'BootstrapRole'},
               'launch_template': {'GenerationLaunchTemplate'}}[role]
    if restoring:
        allowed = {'BootstrapTrigger'}
    for change in changes:
        resource = change['ResourceChange']
        require(resource['Action'] == 'Modify' and resource.get('Replacement') == 'False' and
                resource['LogicalResourceId'] in allowed, 'Unexpected release resource change')


class Release:
    def __init__(self, config, directory):
        import boto3
        self.config, self.directory = config, directory
        self.sessions = {role: boto3.Session(profile_name=profile, region_name=config['aws']['region'])
                         for role, profile in config['aws']['profiles'].items()}
        for session in self.sessions.values():
            require(session.client('sts').get_caller_identity()['Account'] == config['aws']['account_id'], 'Wrong AWS account')
        self.observer = self.sessions['observer']
        self.ddb = self.observer.client('dynamodb')
        self.writer = self.sessions['release'].client('dynamodb')
        self.ec2 = self.observer.client('ec2')
        self.table = config['control']['table']
        self.token = None

    def save(self, name, value):
        path = self.directory / (name + '.json')
        with path.open('w') as output:
            json.dump(value, output, indent=2, default=str)
            output.write('\n')

    def snapshot(self):
        result = state_snapshot(self.ddb, self.table)
        control = result[0]
        if isinstance(control, SplitControl):
            error = control.configuration_error()
            require(error is None, error)
        return result

    def idle(self):
        snapshot = self.snapshot()
        require_idle(*snapshot)
        require(not self.ddb.get_item(TableName=self.table,
            Key={'PK': {'S': 'LOCK'}, 'SK': {'S': 'PROVISIONING'}},
            ConsistentRead=True).get('Item'), 'A durable provisioning marker remains')
        require(not any(page.get('Items') for page in self.ddb.get_paginator('scan').paginate(
            TableName=snapshot[0]['generation_table_name']['S'], ConsistentRead=True)), 'Generation records remain')
        require(not any(page['Reservations'] for page in self.ec2.get_paginator('describe_instances').paginate(
            Filters=[{'Name': 'tag:project', 'Values': ['cloud-glider']}, {'Name': 'instance-state-name',
            'Values': ['pending', 'running', 'stopped', 'stopping', 'shutting-down']} ])), 'Sandbox instances remain')
        if self.token:
            require(snapshot[0].get('release_token') == {'S': self.token}, 'Release ownership changed')
        return snapshot

    def stacks(self):
        client = self.observer.client('cloudformation')
        result = {role: client.describe_stacks(StackName=cfg['name'])['Stacks'][0]
                  for role, cfg in self.config['stacks'].items()}
        require(all(stack['StackStatus'] in ('UPDATE_COMPLETE', 'CREATE_COMPLETE', 'UPDATE_ROLLBACK_COMPLETE')
                    for stack in result.values()), 'Stacks are updating or require recovery')
        return result

    def validate_evidence(self, control):
        record = release_record(control, self.config)
        verify_evidence(self.observer, record)
        body = self.observer.client('s3').get_object(Bucket=native(control, 'template_s3_bucket'),
            Key=native(control, 'template_s3_key'), VersionId=native(control, 'template_s3_version_id'))['Body']
        with body:
            require(hashlib.sha256(body.read()).hexdigest() == native(control, 'template_sha256'), 'Seed template digest differs')
        return record

    def transaction(self, snapshot, changes, request_changes=None, remove_request=()):
        control, current, hold, request = snapshot
        def guarded_change(table, item, assignments, absent):
            if assignments:
                return update(table, item, assignments)
            return {'ConditionCheck': {'TableName': table, 'Key': {k: item[k] for k in ('PK', 'SK')},
                                       **condition(item, absent)}}

        state = control_state(control)
        config_changes = {}
        if isinstance(control, SplitControl):
            config_changes = {k: v for k, v in changes.items() if k in CONFIGURATION_FIELDS}
            changes = {k: v for k, v in changes.items() if k not in CONFIGURATION_FIELDS}
        items = [guarded_change(self.table, state, changes, RELEASE_FIELDS)]
        if isinstance(control, SplitControl):
            items.append(guarded_change(configuration_table(self.table), control.configuration,
                                        config_changes, CONFIGURATION_FIELDS))
        if request_changes is None:
            items.append({'ConditionCheck': {'TableName': self.table, 'Key': {k: request[k] for k in ('PK', 'SK')},
                                            **condition(request, {'control_revision', 'control_sha256'})}})
        else:
            items.append(update(self.table, request, request_changes, remove_request))
        items.extend([{'ConditionCheck': {'TableName': self.table, 'Key': {k: current[k] for k in ('PK', 'SK')},
                                         **condition(current, {'generation', 'stack_id', 'instance_id'})}},
                      {'ConditionCheck': {'TableName': self.table, 'Key': {'PK': {'S': 'HOLD'}, 'SK': {'S': 'ACTIVE'}},
                                         'ConditionExpression': 'attribute_not_exists(PK)'}}])
        self.writer.transact_write_items(TransactItems=items, ClientRequestToken=uuid.uuid4().hex)

    def wait_stack(self, client, name):
        deadline = time.monotonic() + 1800
        while time.monotonic() < deadline:
            stack = client.describe_stacks(StackName=name)['Stacks'][0]
            if stack['StackStatus'] == 'UPDATE_COMPLETE':
                return stack
            require(stack['StackStatus'] in ('UPDATE_IN_PROGRESS', 'UPDATE_COMPLETE_CLEANUP_IN_PROGRESS'),
                    'Stack update failed: ' + name + ' ' + stack['StackStatus'])
            time.sleep(5)
        raise ValueError('Timed out waiting for stack: ' + name)

    def change(self, role, control, listener=None, restoring=False):
        current = self.idle()[0]
        # During adoption the image and smoke fields have not yet been written.
        expected = control
        if self.token is None and 'release_revision' not in current:
            expected = {k: v for k, v in control.items() if k not in
                        ({'approved_image_id', 'smoke_stack_id'} - current.keys())}
        require(current == expected, 'CONTROL changed before stack preparation')
        cfg = self.config['stacks'][role]
        client = self.sessions[cfg['profile']].client('cloudformation')
        before = client.describe_stacks(StackName=cfg['name'])['Stacks'][0]
        require(before['StackStatus'] in ('UPDATE_COMPLETE', 'CREATE_COMPLETE', 'UPDATE_ROLLBACK_COMPLETE'), 'Stack is not stable')
        request = {'StackName': cfg['name'], 'ChangeSetName': 'control-release-' + uuid.uuid4().hex,
                   'ChangeSetType': 'UPDATE', 'UsePreviousTemplate': True,
                   'Capabilities': ['CAPABILITY_NAMED_IAM'],
                   'Parameters': stack_parameters(before, role, control, self.config, listener)}
        if role in ('foundation', 'bootstrap'):
            request['RoleARN'] = before['RoleARN']
        if role in ('bootstrap', 'boundaries', 'launch_template') and not restoring:
            template = client.get_template(StackName=cfg['name'], TemplateStage='Original')['TemplateBody']
            if isinstance(template, str):
                # Deployed sandbox originals are JSON. Fail rather than lossy-load CFN YAML tags.
                template = json.loads(template)
            template = {'bootstrap': reconcile_bootstrap_definition, 'boundaries': reconcile_bootstrap_boundary,
                        'launch_template': reconcile_launch_startup}[role](template)
            data = json.dumps(template).encode()
            key = 'bootstrap/control-release-' + hashlib.sha256(data).hexdigest() + '.json'
            bucket = self.config['artifacts']['bucket']
            result = self.sessions['release'].client('s3').put_object(Bucket=bucket, Key=key, Body=data)
            require(result.get('VersionId') not in (None, 'null'), 'Bootstrap template must be versioned')
            from urllib.parse import quote
            request.pop('UsePreviousTemplate')
            request['TemplateURL'] = f'https://{bucket}.s3.us-west-2.amazonaws.com/{key}?versionId={quote(result["VersionId"], safe="")}'
            client.validate_template(TemplateURL=request['TemplateURL'])
        prepared = client.create_change_set(**request)
        change_id = prepared['Id']
        deadline = time.monotonic() + 300
        while True:
            change = client.describe_change_set(ChangeSetName=change_id)
            if change['Status'] not in ('CREATE_PENDING', 'CREATE_IN_PROGRESS'):
                break
            require(time.monotonic() < deadline, 'Change-set preparation timed out')
            time.sleep(2)
        self.save(role + ('-restore' if restoring else '') + '-change-set-' + change_id.rsplit('/', 1)[-1], change)
        if change['Status'] == 'FAILED' and ("didn't contain changes" in change.get('StatusReason', '') or
                                            'No updates are to be performed' in change.get('StatusReason', '')):
            client.delete_change_set(ChangeSetName=change_id)
            return before
        require(change['Status'] == 'CREATE_COMPLETE', 'Change set failed: ' + change.get('StatusReason', ''))
        review_changes(change.get('Changes', []), role, restoring)
        require(self.idle()[0] == current, 'CONTROL changed before stack execution')
        client.execute_change_set(ChangeSetName=change_id)
        print('Updating ' + cfg['name'], flush=True)
        return self.wait_stack(client, cfg['name'])

    def launch(self, stack):
        outputs = {v['OutputKey']: v['OutputValue'] for v in stack['Outputs']}
        version = outputs['LaunchTemplateVersion']
        require(re.fullmatch(r'[1-9][0-9]*', version), 'CloudFormation returned a nonnumeric launch version')
        data = self.ec2.describe_launch_template_versions(LaunchTemplateId=outputs['LaunchTemplateId'],
            Versions=[version])['LaunchTemplateVersions'][0]['LaunchTemplateData']
        return outputs, data

    def verify_deployed(self, control):
        stacks = self.stacks()
        for role, stack in stacks.items():
            actual = {p['ParameterKey']: p['ParameterValue'] for p in stack['Parameters']}
            for parameter in stack_parameters(stack, role, control, self.config):
                if 'ParameterValue' in parameter:
                    if (role == 'bootstrap' and 'release_revision' not in control
                            and parameter['ParameterKey'] == 'AllowedLaunchTemplateId'
                            and 'ApprovedGenerationTemplateUrl' in actual):
                        require(actual['ApprovedGenerationTemplateUrl'] == generation_template_url(control), 'Legacy bootstrap template differs')
                        continue
                    require(actual.get(parameter['ParameterKey']) == parameter['ParameterValue'], 'Deployed pin differs: ' + role)
        outputs, launch = self.launch(stacks['launch_template'])
        require(outputs['LaunchTemplateId'] == native(control, 'launch_template_id') and
                launch['ImageId'] == native(control, 'approved_image_id'), 'Launch identity differs')
        guest = startup_config(base64.b64decode(launch['UserData']).decode())
        for parameter, field in PIN_PARAMS.items():
            guest_field = {'TemplateBucket': 'template_bucket', 'TemplateKey': 'template_key',
                           'BootstrapVersion': 'bootstrap_version', 'TemplateVersion': 'template_version'}.get(parameter, field)
            require(guest.get(guest_field) == native(control, field), 'Launch userdata differs: ' + field)
        return outputs, launch

    def listener(self, enabled):
        stack = self.observer.client('cloudformation').describe_stacks(
            StackName=self.config['stacks']['bootstrap']['name'])['Stacks'][0]
        mapping_id = next(o['OutputValue'] for o in stack['Outputs'] if o['OutputKey'] == 'BootstrapTriggerId')
        mapping = self.observer.client('lambda').get_event_source_mapping(UUID=mapping_id)
        require(mapping['State'] == ('Enabled' if enabled else 'Disabled'), 'Listener is not in the expected state')
        if enabled:
            require(mapping.get('LastProcessingResult') == 'OK', 'Listener is not healthy')

    def run(self, plan=False, resume=None, adopt_smoke=None):
        snapshot = self.idle()
        control = snapshot[0]
        stacks = self.stacks()
        for role, stack in stacks.items():
            self.save(role + '-before', stack)
        self.save('state-before', snapshot)
        if adopt_smoke:
            require('release_revision' not in control, 'CONTROL is already migrated')
            # Initial migration derives the current image from all four agreeing deployed pins.
            images = {next(p['ParameterValue'] for p in stacks[role]['Parameters']
                          if p['ParameterKey'] == cfg['image_parameter']) for role, cfg in self.config['stacks'].items()}
            require(len(images) == 1, 'Cannot adopt inconsistent deployed image pins')
            control = {**control, 'approved_image_id': {'S': images.pop()}, 'smoke_stack_id': {'S': adopt_smoke}}
            outputs, launch = self.verify_deployed(control)
            require(outputs['LaunchTemplateVersion'] == native(control, 'launch_template_version') and
                    hashlib.sha256(json.dumps(launch, sort_keys=True, separators=(',', ':')).encode()).hexdigest() ==
                    native(control, 'launch_template_sha256'), 'Cannot adopt a mismatched numeric launch pin')
        self.validate_evidence(control)
        if plan:
            self.save('plan', {'mode': 'READ_ONLY', 'image_id': native(control, 'approved_image_id'),
                              'parameters': {role: stack_parameters(stack, role, control, self.config, False if role == 'bootstrap' else None)
                                             for role, stack in stacks.items()}})
            print('Validated read-only release plan: ' + str(self.directory / 'plan.json'))
            return
        require(adopt_smoke or 'release_revision' in control,
                'First run requires --adopt-current with the verified deleted smoke stack ARN')
        status = snapshot[0].get('release_status', {}).get('S')
        if resume:
            require(status == 'UPDATING' and snapshot[0].get('release_token') == {'S': resume}, 'Resume token does not own the incomplete release')
        else:
            require(status != 'UPDATING', 'Incomplete release; inspect evidence and use --resume TOKEN only after the prior process has stopped')
        if adopt_smoke:
            # The old deployed controller does not understand release_status. Pause it
            # and install the compatible handler before migrating its records.
            self.change('bootstrap', control, listener=False)
            self.listener(False)
            fresh = self.idle()
            require(fresh == snapshot, 'State changed while pausing for migration')
        self.token = uuid.uuid4().hex
        revision = native(control, 'release_revision') if resume else uuid.uuid4().hex
        changes = {k: v for k, v in control.items() if snapshot[0].get(k) != v}
        changes.update(release_status={'S': 'UPDATING'}, release_token={'S': self.token}, release_revision={'S': revision})
        self.transaction(snapshot, changes)
        control = {**control, **changes}
        self.save('ownership', {'release_token': self.token, 'release_revision': revision})
        print('Release ownership: ' + self.token, flush=True)
        self.change('bootstrap', control, listener=False)
        self.listener(False)
        for role in ('boundaries', 'foundation', 'launch_template'):
            self.change(role, control)
        outputs, launch = self.verify_deployed(control)
        snapshot = self.idle()
        require(snapshot[0] == control, 'CONTROL changed during release')
        finalized = {**control, 'launch_template_version': {'S': outputs['LaunchTemplateVersion']},
                     'launch_template_sha256': {'S': hashlib.sha256(json.dumps(launch, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}}
        finalized['control_sha256'] = {'S': fingerprint(finalized)}
        # Keep UPDATING until the listener is restored and its state verified.
        self.transaction(snapshot, {k: v for k, v in finalized.items() if control.get(k) != v},
                         {'control_revision': {'S': revision}}, remove_request=('control_sha256',))
        self.change('bootstrap', finalized, listener=True, restoring=True)
        self.listener(True)
        snapshot = self.idle()
        require(snapshot[0] == finalized, 'CONTROL changed before completion')
        self.verify_deployed(finalized)
        # Run every completion check with START still blocked. A failure leaves UPDATING.
        subprocess.run([sys.executable, str(ROOT / 'scripts/verify_sandbox_release.py'),
            '--profile', self.config['aws']['profiles']['observer'], '--from-control',
            '--pending-token', self.token, '--receipt', str(self.directory / 'verified-pending.json')], check=True)
        snapshot = self.idle()
        require(snapshot[0] == finalized and approval_matches(
            {**finalized, 'release_status': {'S': 'READY'}}, snapshot[3]), 'Approval changed before promotion')
        self.transaction(snapshot, {'release_status': {'S': 'READY'}})
        receipt = json.loads((self.directory / 'verified-pending.json').read_text())
        receipt.update(status='SANDBOX_PROPAGATION_READY', release_revision=revision,
                       promoted_at=datetime.now(timezone.utc).isoformat())
        self.save('propagation-ready', receipt)
        print('Release verified; propagation remains disabled. Receipt: ' + str(self.directory / 'propagation-ready.json'))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=ROOT / 'config/sandbox-release.yaml')
    parser.add_argument('--plan', action='store_true', help='Validate evidence and save inputs without AWS writes')
    parser.add_argument('--resume', metavar='TOKEN', help='Resume an inspected failed release after stopping its prior process')
    parser.add_argument('--adopt-current', metavar='SMOKE_STACK_ARN', help='One-time migration: verify and adopt the current deployed image')
    args = parser.parse_args(argv)
    os.umask(0o077)
    config = load_config(args.config)
    directory = ROOT / config['evidence']['directory'] / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + uuid.uuid4().hex[:8])
    directory.mkdir(parents=True, mode=0o700)
    release = Release(config, directory)
    try:
        release.run(args.plan, args.resume, args.adopt_current)
    except BaseException as exc:
        release.save('failure', {'error': str(exc), 'release_token': release.token,
                                'message': 'Do not START. Inspect stack states and this evidence before recovery.'})
        raise


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError) as exc:
        raise SystemExit(str(exc)) from None
