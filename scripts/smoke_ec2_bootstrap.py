#!/usr/bin/env python3
"""Exercise one inherited root through START, verify readiness, clean up and restore depth.

Uses config/sandbox-release.yaml. This is an explicit, billable operator smoke;
max_generation=0 prevents successors. Never run alongside another operator.
"""
import json
from pathlib import Path
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.release_sandbox import Release, load_config, require, ROOT
from scripts.request_bootstrap import fingerprint
from scripts.lifecycle import build_control_request


def set_depth(release, depth):
    snapshot = release.idle()
    control = snapshot[0]
    require(control.get('release_status') == {'S': 'READY'} and
            control.get('control_sha256') == {'S': fingerprint(control)}, 'Release is not READY')
    require(control.get('configuration_inheritance') == {'BOOL': True} and
            control.get('propagation_backend') == {'S': 'ec2'}, 'Smoke requires inherited EC2')
    changes = {'max_generation': {'N': str(depth)}, 'release_revision': {'S': uuid.uuid4().hex}}
    changes['control_sha256'] = {'S': fingerprint({**control, **changes})}
    release.transaction(snapshot, changes, {'control_revision': changes['release_revision']}, remove_request=('control_sha256',))
    return {**control, **changes}


def command(release, operator, action):
    control = release.snapshot()[0]
    operator.transact_write_items(TransactItems=[build_control_request(
        release.table, control, action, 'direct-bootstrap-smoke', int(time.time()))])


def wait_for(release, description, check, timeout=480):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = release.snapshot()
        require(not state[2], 'Emergency hold appeared; retain evidence and inspect')
        require(state[0].get('operation_status', {}).get('S') not in ('REJECTED', 'NEEDS_ATTENTION'),
                'Operator reported: ' + state[0].get('last_result', {}).get('S', ''))
        result = check(state)
        if result:
            print(description, flush=True)
            return result
        time.sleep(5)
    raise RuntimeError('Timed out: ' + description)


def main():
    directory = ROOT / '.artifacts' / ('direct-bootstrap-smoke-' + uuid.uuid4().hex)
    directory.mkdir(parents=True)
    release = Release(load_config(ROOT / 'config/sandbox-release.yaml'), directory)
    import boto3
    operator = boto3.Session(profile_name='glider-operate', region_name='us-west-2').client('dynamodb')
    original = release.idle()
    release.save('original', original)
    depth = int(original[0]['max_generation']['N'])
    set_depth(release, 0)
    release.save('bounded-control', release.snapshot())
    started = False
    try:
        command(release, operator, 'start')
        started = True
        submitted = wait_for(release, 'Root submitted through EC2 bootstrap',
            lambda s: s[3] if s[3].get('status') == {'S': 'SUBMITTED'} else None)
        identifier = submitted['instance_id']['S']
        require('stack_id' not in submitted, 'Bootstrap still owns a stack')
        request_id = submitted['request_id']['S']
        def ready(state):
            require(state[3].get('request_id') == {'S': request_id}, 'Cycle changed')
            node = release.ddb.get_item(TableName=state[0]['generation_table_name']['S'],
                Key={'PK': {'S': 'GEN#r'}, 'SK': {'S': 'STATE'}}, ConsistentRead=True).get('Item', {})
            return node if (node.get('instance_id') == {'S': identifier}
                and node.get('daemon_live') == {'BOOL': True} and node.get('continuation') == {'S': 'BOUNDARY'}
                and node.get('configuration_sha256') == state[3].get('cycle_configuration_sha256')) else None
        readiness = wait_for(release, 'Root daemon published cycle-bound readiness', ready)
        instances = [i for p in release.ec2.get_paginator('describe_instances').paginate(Filters=[
            {'Name': 'tag:bootstrap-request-id', 'Values': [request_id]},
            {'Name': 'tag:project', 'Values': ['cloud-glider']}]) for r in p['Reservations'] for i in r['Instances']]
        require(len(instances) == 1 and instances[0]['InstanceId'] == identifier, 'Smoke launched extra instances')
        instance = instances[0]
        tags = {t['Key']: t['Value'] for t in instance.get('Tags', [])}
        require('aws:cloudformation:stack-id' not in tags and tags.get('node-path') == 'r', 'Unexpected root owner')
        require(instance.get('ClientToken', '').startswith('cg-root-'), 'Unexpected root client token')
        require(instance['ImageId'] == original[0]['approved_image_id']['S'], 'Smoke image differs')
        release.save('root-ready', {'readiness': readiness, 'instance': instance, 'bootstrap': submitted})
    finally:
        if started:
            command(release, operator, 'cleanup')
            wait_for(release, 'Cleanup completed and lifecycle rearmed',
                lambda s: s[3] if (s[3].get('status') == {'S': 'READY'} and
                    s[3].get('cleanup_status') == {'S': 'COMPLETE'} and
                    s[0].get('active_command') == {'S': 'NONE'}) else None, timeout=900)
        # Never restore settings over a live or ambiguous cycle.
        set_depth(release, depth)
    # Confirm exact root attachments have gone, even when not tagged.
    for kind, ids, operation, error in (
        ('Volumes', [m['Ebs']['VolumeId'] for m in instance.get('BlockDeviceMappings', []) if 'Ebs' in m], 'describe_volumes', 'InvalidVolume.NotFound'),
        ('NetworkInterfaces', [n['NetworkInterfaceId'] for n in instance.get('NetworkInterfaces', [])], 'describe_network_interfaces', 'InvalidNetworkInterfaceID.NotFound')):
        for identifier in ids:
            try:
                response = getattr(release.ec2, operation)(**{kind[:-1] + 'Ids': [identifier]})
            except Exception as exc:
                if getattr(exc, 'response', {}).get('Error', {}).get('Code') == error:
                    continue
                raise
            require(not response.get(kind), 'Smoke attachment remains: ' + identifier)
    release.save('complete', {'status': 'DIRECT_EC2_BOOTSTRAP_SMOKE_PASS',
        'request_id': request_id, 'instance_id': instance['InstanceId'],
        'image_id': instance['ImageId'], 'restored_max_generation': depth, 'state': release.idle()})
    print('PASS: ' + str(directory / 'complete.json'), flush=True)


if __name__ == '__main__':
    main()
