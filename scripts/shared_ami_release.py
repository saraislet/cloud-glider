#!/usr/bin/env python3
"""Publish an immutable sandbox release record or resolve its four stack inputs."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.validate_baked_ami import validate as validate_image

ACCOUNT = '482268323955'
REGION = 'us-west-2'
TABLE = 'cloud-glider-sandbox-audit'
LEGACY_TABLE = 'cloud-glider-sandbox-state'
STACK_PARAMS = {
    'cloud-glider-sandbox': 'AllowedImageId',
    'cloud-glider-sandbox-boundaries': 'AllowedImageId',
    'cloud-glider-sandbox-bootstrap': 'AllowedImageId',
    'cloud-glider-sandbox-launch-template': 'ApprovedImageId',
}
FIELDS = {'release_id', 'account', 'region', 'image_id', 'source_commit', 'daemon_sha256',
          'daemon_artifact_bucket', 'daemon_artifact_key', 'daemon_artifact_version_id',
          'smoke_stack_id'}


def key(release_id):
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}', release_id):
        raise ValueError('Invalid release ID')
    return {'PK': {'S': 'AUDIT#RELEASE'}, 'SK': {'S': 'MANIFEST#' + release_id}}


def validate(record):
    if set(record) != FIELDS or not all(isinstance(v, str) and v.strip() for v in record.values()):
        raise ValueError('Incomplete or unexpected release fields')
    key(record['release_id'])
    if record['account'] != ACCOUNT or record['region'] != REGION:
        raise ValueError('Wrong sandbox account or region')
    for field, pattern in [('image_id', r'ami-[a-f0-9]{17}'), ('source_commit', r'[a-f0-9]{40}'),
                           ('daemon_sha256', r'[a-f0-9]{64}')]:
        if not re.fullmatch(pattern, record[field]):
            raise ValueError('Invalid ' + field)
    if record['daemon_artifact_version_id'] == 'null':
        raise ValueError('Daemon object must be versioned')
    if not record['smoke_stack_id'].startswith(f'arn:aws:cloudformation:{REGION}:{ACCOUNT}:stack/'):
        raise ValueError('Expected sandbox smoke stack ARN')
    return record


def read_manifest(ddb, table, identity, release_id):
    item = ddb.get_item(TableName=table, Key=identity, ConsistentRead=True).get('Item')
    if not item:
        return None
    if any(item.get(k) != v for k, v in identity.items()):
        raise ValueError('Release key differs')
    record = validate({k: v.get('S') for k, v in item.items() if k not in identity})
    if record['release_id'] != release_id:
        raise ValueError('Release ID mismatch')
    return record


def read_legacy_manifest(ddb, release_id):
    return read_manifest(ddb, LEGACY_TABLE,
        {'PK': {'S': 'RELEASE'}, 'SK': {'S': release_id}}, release_id)


def resolve(ddb, release_id):
    record = read_manifest(ddb, TABLE, key(release_id), release_id)
    if record is None:
        record = read_legacy_manifest(ddb, release_id)
    if record is None:
        raise ValueError('Missing release ' + release_id)
    return record


def publish(ddb, record):
    validate(record)
    previous = read_legacy_manifest(ddb, record['release_id'])
    if previous is not None and previous != record:
        raise ValueError('Release ID already bound to different inputs')
    item = {**key(record['release_id']), **{k: {'S': v} for k, v in record.items()}}
    try:
        ddb.put_item(TableName=TABLE, Item=item, ConditionExpression='attribute_not_exists(PK)')
    except ddb.exceptions.ConditionalCheckFailedException:
        if read_manifest(ddb, TABLE, key(record['release_id']), record['release_id']) != record:
            raise ValueError('Release ID already bound to different inputs') from None


def verify_evidence(session, record):
    from scripts.verify_sandbox_release import smoke_signal_result
    ec2 = session.client('ec2')
    image = ec2.describe_images(ImageIds=[record['image_id']])['Images'][0]
    tags = {t['Key']: t['Value'] for t in image['Tags']}
    if tags.get('source-commit') != record['source_commit']:
        raise ValueError('AMI source commit mismatch')
    snapshots = ec2.describe_snapshots(SnapshotIds=[b['Ebs']['SnapshotId']
        for b in image['BlockDeviceMappings'] if 'Ebs' in b])['Snapshots']
    validate_image(image, snapshots, ACCOUNT, record['daemon_sha256'])
    obj = session.client('s3').get_object(Bucket=record['daemon_artifact_bucket'],
        Key=record['daemon_artifact_key'], VersionId=record['daemon_artifact_version_id'])
    digest = hashlib.sha256()
    with obj['Body'] as body:
        for chunk in iter(lambda: body.read(65536), b''):
            digest.update(chunk)
    if digest.hexdigest() != record['daemon_sha256']:
        raise ValueError('Archive digest mismatch')
    stack = session.client('cloudformation').describe_stacks(StackName=record['smoke_stack_id'])['Stacks'][0]
    parameters = {p['ParameterKey']: p['ParameterValue'] for p in stack['Parameters']}
    if (stack['StackId'] != record['smoke_stack_id'] or stack['StackStatus'] != 'DELETE_COMPLETE'
            or parameters.get('CandidateImageId') != record['image_id']):
        raise ValueError('Expected cleaned smoke stack for the selected image')
    smoke_signal_result(stack, record['daemon_sha256'])


def parameters(record):
    return {stack: {'ParameterKey': param, 'ParameterValue': record['image_id']}
            for stack, param in STACK_PARAMS.items()}


def bind_change_sets(record, requests):
    """Fill the image slot in each prepared request while preserving all other inputs."""
    by_stack = {request['StackName']: request for request in requests}
    if len(requests) != len(STACK_PARAMS) or by_stack.keys() != STACK_PARAMS.keys():
        raise ValueError('Expected one change set for each sandbox stack')
    result = []
    for stack, image_parameter in parameters(record).items():
        request = by_stack[stack]
        existing = request['Parameters']
        image_key = image_parameter['ParameterKey']
        slots = [p for p in existing if p['ParameterKey'] == image_key]
        if len(slots) != 1:
            raise ValueError('Expected one image parameter for ' + stack)
        explicit = slots[0].get('ParameterValue')
        if explicit is not None and explicit != record['image_id']:
            raise ValueError('Conflicting explicit image for ' + stack)
        result.append({**request, 'Parameters': [
            image_parameter if p['ParameterKey'] == image_key else p for p in existing]})
    return result


def main():
    import boto3
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', required=True)
    commands = parser.add_subparsers(dest='action', required=True)
    commands.add_parser('publish').add_argument('manifest', type=Path)
    resolver = commands.add_parser('resolve')
    resolver.add_argument('release_id')
    resolver.add_argument('--change-sets', type=Path, help='JSON array of four prepared change-set requests')
    args = parser.parse_args()
    session = boto3.Session(profile_name=args.profile, region_name=REGION)
    if session.client('sts').get_caller_identity()['Account'] != ACCOUNT:
        parser.error('Wrong sandbox account')
    ddb = session.client('dynamodb')
    if args.action == 'publish':
        record = validate(json.loads(args.manifest.read_text()))
        verify_evidence(session, record)
        publish(ddb, record)
    else:
        record = resolve(ddb, args.release_id)
    output = {'release': record, 'image_parameters': parameters(record)}
    if args.action == 'resolve' and args.change_sets:
        output['change_sets'] = bind_change_sets(record, json.loads(args.change_sets.read_text()))
    print(json.dumps(output, indent=2))


if __name__ == '__main__':
    main()
