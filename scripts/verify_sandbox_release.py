#!/usr/bin/env python3
"""Read-only release completion gate. Never starts propagation."""
import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.request_bootstrap import fingerprint, approval_matches
from scripts.shared_ami_release import STACK_PARAMS, resolve
from scripts.validate_baked_ami import validate as validate_image
from scripts.startup_data import startup_config
from scripts.release_sandbox import generation_template_url, bootstrap_definition, source_definition, ROOT


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify_template_approvals(stacks, control):
    expected = generation_template_url(control)
    for suffix in ('', '-boundaries'):
        parameters = {p['ParameterKey']: p['ParameterValue'] for p in stacks[suffix]['Parameters']}
        require(parameters.get('ApprovedGenerationTemplateUrl') == expected,
                'Stack seed-template approval differs: ' + (suffix or '-foundation'))
    parameters = {p['ParameterKey']: p['ParameterValue'] for p in stacks['-bootstrap']['Parameters']}
    require(parameters.get('AllowedLaunchTemplateId') == control['launch_template_id']['S']
            and 'ApprovedGenerationTemplateUrl' not in parameters, 'Bootstrap direct EC2 approval differs')


def verify_bootstrap_contract(template, boundaries):
    """Check the deployed runtime and permission ceiling, not just stack inputs."""
    expected = bootstrap_definition()
    properties = template['Resources']['BootstrapFunction']['Properties']
    code = properties['Code']['ZipFile']
    require(code == (ROOT / 'bootstrap/handler.py').read_text(), 'Deployed bootstrap source differs')
    variables = properties['Environment']['Variables']
    require('SERVICE_ROLE_ARN' not in variables and variables.get('ALLOWED_LAUNCH_TEMPLATE_ID') ==
            {'Ref': 'AllowedLaunchTemplateId'}, 'Legacy bootstrap environment remains')
    policies = template['Resources']['BootstrapRole']['Properties']['Policies']
    runtime = next((p for p in policies if p['PolicyName'] == 'one-shot-bootstrap'), None)
    require(runtime == expected['Resources']['BootstrapRole']['Properties']['Policies'][0],
            'Bootstrap runtime policy differs')
    for policy in policies:
        for statement in policy['PolicyDocument']['Statement']:
            actions = statement.get('Action', [])
            actions = [actions] if isinstance(actions, str) else actions
            require(not any(a.lower().startswith('cloudformation:') for a in actions),
                    'Bootstrap still has CloudFormation actions')
    boundary = boundaries['Resources']['BootstrapBoundary']['Properties']['PolicyDocument']
    source = json.loads((ROOT / 'cfn/permission-boundaries.json').read_text())
    require(boundary == source['Resources']['BootstrapBoundary']['Properties']['PolicyDocument'],
            'Bootstrap boundary differs')
    return hashlib.sha256(code.encode()).hexdigest()


def verify_launch_startup(template, launch):
    expected = source_definition('cfn/launch-template.yaml')['Resources']['GenerationLaunchTemplate']['Properties']['LaunchTemplateData']['UserData']
    require(template['Resources']['GenerationLaunchTemplate']['Properties']['LaunchTemplateData']['UserData'] == expected,
            'Deployed launch startup script differs')
    raw = base64.b64decode(launch['UserData'], validate=True).decode()
    require(raw.lstrip().startswith('{') and json.loads(raw).get('schema_version')=='go-bootstrap-v1',
            'Native Go startup envelope missing from numeric launch pin')
    startup_config(raw)


def verify_listener(mapping):
    require(mapping.get('State') == 'Enabled' and mapping.get('LastProcessingResult') == 'OK',
            'Bootstrap stream listener is not healthy and enabled')
    expected = bootstrap_definition()['Resources']['BootstrapTrigger']['Properties']['FilterCriteria']
    def patterns(criteria):
        try:
            return sorted(json.dumps(json.loads(f['Pattern']), sort_keys=True)
                          for f in criteria['Filters'])
        except (KeyError, TypeError, ValueError):
            raise ValueError('Bootstrap stream filters are missing or malformed') from None
    require(patterns(mapping.get('FilterCriteria', {})) == patterns(expected),
            'Bootstrap stream filters differ from the supported operator path')


def verify_pins(control, request, current, hold, launch, config, mapping, image_id, digest, commit,
                pending_token=None):
    require(not hold, 'Emergency hold remains active')
    require(current.get('status') == {'S': 'UNINITIALIZED'}, 'CURRENT is not idle')
    require(control.get('active_command') == {'S': 'NONE'}, 'Operator command is active')
    require(all(control.get(k) == {'BOOL': False} for k in
                ('start_requested', 'stop_requested', 'cleanup_requested')), 'Operator request is pending')
    require(request.get('status') == {'S': 'READY'} and
            request.get('cleanup_status') == {'S': 'COMPLETE'}, 'Lifecycle is not cleaned and ready')
    require(all(request.get(k) == {'BOOL': False} for k in
                ('bootstrap_requested', 'propagation_enabled', 'cleanup_requested')), 'Lifecycle is active')
    approval_control = control
    if pending_token:
        require(control.get('release_status') == {'S': 'UPDATING'} and
                control.get('release_token') == {'S': pending_token}, 'Pending release ownership differs')
        approval_control = {**control, 'release_status': {'S': 'READY'}}
    require(approval_matches(approval_control, request), 'Bootstrap approval reference or CONTROL fingerprint differs')
    if 'release_revision' in control:
        require(control.get('approved_image_id') == {'S': image_id}, 'CONTROL image pin differs')
    verify_listener(mapping)
    require(launch['ImageId'] == image_id, 'Launch template AMI differs')
    for field, expected in [('daemon_artifact_sha256', digest), ('template_build_id', commit)]:
        require(control.get(field) == {'S': expected} and config.get(field) == expected,
                field + ' differs between approved release and deployed pins')
    for field in ('daemon_artifact_bucket', 'daemon_artifact_key', 'daemon_artifact_version_id',
                  'template_s3_bucket', 'template_s3_key', 'template_s3_version_id', 'template_sha256'):
        config_field = {'template_s3_bucket': 'template_bucket', 'template_s3_key': 'template_key'}.get(field, field)
        require(control.get(field, {}).get('S') and config.get(config_field) == control[field]['S'], field + ' differs')
    actual = hashlib.sha256(json.dumps(launch, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    require(control.get('launch_template_sha256') == {'S': actual}, 'Launch template digest differs')


def smoke_result(text, digest):
    require('CLOUD_GLIDER_AMI_SMOKE_FAIL' not in text, 'Guest smoke failed')
    for line in text.splitlines():
        try:
            result = json.loads(line[line.index('{'):])
        except (ValueError, json.JSONDecodeError):
            continue
        if result.get('result') == 'CLOUD_GLIDER_AMI_SMOKE_PASS':
            require(result.get('daemon_sha256') == digest, 'Smoke digest differs')
            require(result.get('ec2_contract') == 'EC2_BAKED_CONTRACT_PASS' and
                    result.get('free_bytes', 0) >= 384 * 1024 * 1024, 'Smoke contract/headroom failed')
            if result.get('runtime_language') == 'go':
                native=result.get('go_build')
                require(result.get('go_contract') == 'GO_EC2_FAMILY_CONTRACT_PASS' and
                        isinstance(native,dict) and native.get('goos') == 'linux' and
                        native.get('goarch') == 'arm64' and native.get('go_version') == 'go1.26.0',
                        'Native Go smoke contract failed')
                require(result.get('bootstrap_runtime')=='go-native-v1' and
                        result.get('python_present') is False and result.get('cloud_init_present') is False,
                        'Python-free native boot contract failed')
            return result
    raise ValueError('Explicit guest smoke result is missing')


def smoke_signal_result(stack, digest):
    """Read the exact guest result retained by the fresh wait-condition handle."""
    outputs = {x['OutputKey']: x['OutputValue'] for x in stack.get('Outputs', [])}
    require('SmokeResultData' in outputs, 'Explicit smoke signal data is missing')
    try:
        signals = json.loads(outputs['SmokeResultData'])
        require(isinstance(signals, dict) and set(signals) == {'runtime'}, 'Unexpected smoke signal identity')
        result = smoke_result(signals['runtime'], digest)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError('Invalid smoke signal data') from exc
    return result


def main():
    import boto3
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--profile', required=True)
    p.add_argument('--listener-profile', help='Optional read identity for Lambda listener metadata')
    p.add_argument('--image-id')
    p.add_argument('--daemon-sha256')
    p.add_argument('--source-commit')
    p.add_argument('--smoke-stack-id')
    p.add_argument('--release-id', help='Resolve the image, build and smoke pins from DynamoDB')
    p.add_argument('--from-control', action='store_true', help='Read all release pins from CONTROL/GLOBAL')
    p.add_argument('--pending-token', help='Coordinator: verify the owned UPDATING release before unblocking START')
    evidence = p.add_mutually_exclusive_group()
    evidence.add_argument('--smoke-console', type=Path)
    evidence.add_argument('--smoke-signal', action='store_true',
                          help='Validate the retained explicit guest result from SmokeResultData')
    p.add_argument('--receipt', type=Path, required=True)
    a = p.parse_args()
    if a.pending_token and not a.from_control:
        p.error('--pending-token requires --from-control')
    s = boto3.Session(profile_name=a.profile, region_name='us-west-2')
    identity = s.client('sts').get_caller_identity()
    require(identity['Account'] == '482268323955', 'Wrong sandbox account')
    c, d, e = s.client('cloudformation'), s.client('dynamodb'), s.client('ec2')
    fields = ('image_id', 'source_commit', 'daemon_sha256', 'smoke_stack_id')
    selected_control = None
    if a.from_control:
        if a.release_id or any(getattr(a, field) for field in fields) or a.smoke_console:
            p.error('--from-control supplies all release pins')
        selected_control = d.get_item(TableName='cloud-glider-sandbox-state',
            Key={'PK': {'S': 'CONTROL'}, 'SK': {'S': 'GLOBAL'}}, ConsistentRead=True)['Item']
        for arg, field in zip(fields, ('approved_image_id', 'template_build_id', 'daemon_artifact_sha256', 'smoke_stack_id')):
            setattr(a, arg, selected_control[field]['S'])
        a.smoke_signal = True
    elif a.release_id:
        if any(getattr(a, field) for field in fields) or a.smoke_console:
            p.error('Release ID supplies all image and smoke pins')
        release = resolve(d, a.release_id)
        for field in fields:
            setattr(a, field, release[field])
        a.smoke_signal = True
    elif not all(getattr(a, field) for field in fields) or not (a.smoke_console or a.smoke_signal):
        p.error('Supply --release-id or all explicit release pins and smoke evidence')
    stacks = {}
    for suffix in ('', '-boundaries', '-bootstrap', '-launch-template'):
        stack = c.describe_stacks(StackName='cloud-glider-sandbox' + suffix)['Stacks'][0]
        require(stack['StackStatus'] == 'UPDATE_COMPLETE', 'Deployment stack not complete: ' + suffix)
        params = {x['ParameterKey']: x['ParameterValue'] for x in stack['Parameters']}
        image_field = STACK_PARAMS['cloud-glider-sandbox' + suffix]
        require(params.get(image_field) == a.image_id, 'Stack image pin differs: ' + suffix)
        stacks[suffix] = stack
    def get(pk, sk='GLOBAL'):
        return d.get_item(TableName='cloud-glider-sandbox-state',
                          Key={'PK': {'S': pk}, 'SK': {'S': sk}}, ConsistentRead=True).get('Item', {})
    control, request = get('CONTROL'), get('BOOTSTRAP', 'REQUEST')
    verify_template_approvals(stacks, control)
    templates = []
    for suffix in ('-bootstrap', '-boundaries'):
        body = c.get_template(StackName='cloud-glider-sandbox' + suffix, TemplateStage='Original')['TemplateBody']
        templates.append(json.loads(body) if isinstance(body, str) else body)
    bootstrap_digest = verify_bootstrap_contract(*templates)
    require(selected_control is None or selected_control == control, 'CONTROL changed during collection')
    current, hold = get('CURRENT'), get('HOLD', 'ACTIVE')
    out = {x['OutputKey']: x['OutputValue'] for x in stacks['-launch-template']['Outputs']}
    require(control['launch_template_id']['S'] == out['LaunchTemplateId'] and
            control['launch_template_version']['S'] == out['LaunchTemplateVersion'], 'Numeric template pin differs')
    launch = e.describe_launch_template_versions(LaunchTemplateId=out['LaunchTemplateId'],
              Versions=[out['LaunchTemplateVersion']])['LaunchTemplateVersions'][0]['LaunchTemplateData']
    startup_template = c.get_template(StackName='cloud-glider-sandbox-launch-template', TemplateStage='Original')['TemplateBody']
    verify_launch_startup(json.loads(startup_template) if isinstance(startup_template, str) else startup_template, launch)
    config = startup_config(base64.b64decode(launch['UserData']).decode())
    listener = boto3.Session(profile_name=a.listener_profile or a.profile, region_name='us-west-2')
    require(listener.client('sts').get_caller_identity()['Account'] == identity['Account'], 'Wrong listener account')
    outputs = {x['OutputKey']: x['OutputValue'] for x in stacks['-bootstrap']['Outputs']}
    mapping = listener.client('lambda').get_event_source_mapping(UUID=outputs['BootstrapTriggerId'])
    verify_pins(control, request, current, hold, launch, config, mapping,
                a.image_id, a.daemon_sha256, a.source_commit, a.pending_token)
    if a.release_id:
        for field in ('daemon_artifact_bucket', 'daemon_artifact_key', 'daemon_artifact_version_id'):
            require(control.get(field) == {'S': release[field]}, 'Release artifact mismatch: ' + field)
        require(control.get('active_release_id') == {'S': a.release_id}, 'Active release ID differs')
    # Pagination matters: residue on later pages also blocks completion.
    require(not any(page.get('Items') for page in d.get_paginator('scan').paginate(
        TableName='cloud-glider-sandbox-generations', ConsistentRead=True)), 'Generation records remain')
    filters = [{'Name': 'tag:project', 'Values': ['cloud-glider']},
               {'Name': 'instance-state-name', 'Values': ['pending', 'running', 'stopped', 'stopping', 'shutting-down']}]
    require(not any(page['Reservations'] for page in e.get_paginator('describe_instances').paginate(
        Filters=filters)), 'Live sandbox instances remain')
    image = e.describe_images(ImageIds=[a.image_id])['Images'][0]
    snapshots = e.describe_snapshots(SnapshotIds=[image['BlockDeviceMappings'][0]['Ebs']['SnapshotId']])['Snapshots']
    metadata = validate_image(image, snapshots, identity['Account'], a.daemon_sha256)
    smoke = c.describe_stacks(StackName=a.smoke_stack_id)['Stacks'][0]
    require(smoke['StackStatus'] == 'DELETE_COMPLETE', 'Smoke stack cleanup incomplete')
    require({x['ParameterKey']: x['ParameterValue'] for x in smoke['Parameters']}.get('CandidateImageId') == a.image_id,
            'Smoke evidence belongs to another AMI')
    result = (smoke_signal_result(smoke, a.daemon_sha256) if a.smoke_signal else
              smoke_result(a.smoke_console.read_text(), a.daemon_sha256))
    if result.get('runtime_language') == 'go':
        require(result['go_build']['source_commit'] == a.source_commit, 'Native Go source differs')
        require(control.get('configuration_inheritance')=={'BOOL':True}, 'Native Go release requires inherited configuration')
    # Re-read mutable controls after collection; never publish stale idle proof.
    require(control == get('CONTROL') and request == get('BOOTSTRAP', 'REQUEST') and
            current == get('CURRENT') and hold == get('HOLD', 'ACTIVE'), 'State changed during validation')
    receipt = {'status': 'SANDBOX_PROPAGATION_READY', 'bootstrap_backend': 'ec2',
               'bootstrap_source_sha256': bootstrap_digest, 'verified_at': datetime.now(timezone.utc).isoformat(),
               'identity': identity['Arn'], 'image_id': a.image_id, 'source_commit': a.source_commit,
               'daemon_sha256': a.daemon_sha256, 'launch_template_version': out['LaunchTemplateVersion'],
               'max_generation': int(control['max_generation']['N']), 'metadata': metadata,
               'smoke': result, 'smoke_evidence_source': 'CloudFormation WaitCondition.Data' if a.smoke_signal else 'EC2 console',
               'propagation_started': False}
    if a.release_id:
        receipt['release_id'] = a.release_id
    if a.pending_token:
        receipt['status'] = 'SANDBOX_RELEASE_VERIFIED_PENDING_PROMOTION'
    a.receipt.parent.mkdir(parents=True, exist_ok=True)
    a.receipt.write_text(json.dumps(receipt, indent=2) + '\n')
    a.receipt.chmod(0o600)
    print(json.dumps(receipt, indent=2))


if __name__ == '__main__':
    main()
