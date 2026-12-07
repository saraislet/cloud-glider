#!/usr/bin/env python3
"""Verify or apply the idle sandbox DynamoDB configuration cutover."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bootstrap.handler import CONFIGURATION_SCHEMA, SplitControl, exact_condition, key, snapshot
from scripts.inventory_configuration_split import CONFIGURATION_FIELDS, CONTROL_FIELDS
from scripts.release_sandbox import reconcile_bootstrap_definition, require, require_idle
from scripts.request_bootstrap import approval_matches
from scripts.shared_ami_release import ACCOUNT, REGION, TABLE as AUDIT_TABLE, key as manifest_key, validate


STATE_TABLE = 'cloud-glider-sandbox-state'
CONFIGURATION_TABLE = 'cloud-glider-sandbox-configuration'
GENERATION_TABLE = 'cloud-glider-sandbox-generations'


def split(control):
    unknown = control.keys() - CONTROL_FIELDS - CONFIGURATION_FIELDS - {'PK', 'SK'}
    require(not unknown, 'Unclassified CONTROL fields: ' + ', '.join(sorted(unknown)))
    state = {k: v for k, v in control.items() if k not in CONFIGURATION_FIELDS}
    configuration = {k: v for k, v in control.items() if k in CONFIGURATION_FIELDS}
    # Preserve the routing assertion used by existing baked Python and Go daemons.
    state.update(configuration_schema=CONFIGURATION_SCHEMA, audit_table_name=configuration['audit_table_name'])
    return state, {**key('CONFIG'), **configuration}


def check(table, identity, item=None):
    return {'ConditionCheck': {'TableName': table, 'Key': identity,
        **(exact_condition(item) if item else {'ConditionExpression': 'attribute_not_exists(PK)'})}}


def cutover(control, current, request):
    state, configuration = split(control)
    # Updating known attributes preserves any unrelated attribute added concurrently.
    guard = exact_condition(control)
    names, values = guard['ExpressionAttributeNames'], guard['ExpressionAttributeValues']
    names['#schema'] = 'configuration_schema'
    values[':schema'] = CONFIGURATION_SCHEMA
    removed = sorted(control.keys() - state.keys())
    for index, field in enumerate(removed):
        names[f'#remove{index}'] = field
    transaction = [
        {'Update': {'TableName': STATE_TABLE, 'Key': key('CONTROL'), **guard,
            'ConditionExpression': guard['ConditionExpression'] + ' AND attribute_not_exists(#schema)',
            'UpdateExpression': 'SET #schema = :schema REMOVE ' + ', '.join(
                f'#remove{index}' for index in range(len(removed)))}},
        {'Put': {'TableName': CONFIGURATION_TABLE, 'Item': configuration,
            'ConditionExpression': 'attribute_not_exists(PK)'}},
        check(STATE_TABLE, key('CURRENT'), current),
        check(STATE_TABLE, key('BOOTSTRAP', 'REQUEST'), request),
        check(STATE_TABLE, key('HOLD', 'ACTIVE')),
        check(STATE_TABLE, key('LOCK', 'PROVISIONING')),
        check(STATE_TABLE, key('LOCK', 'PROPAGATION')),
    ]
    return transaction, configuration


def manifests(ddb, apply):
    query = ddb.get_paginator('query').paginate(TableName=STATE_TABLE, ConsistentRead=True,
        KeyConditionExpression='PK = :partition', ExpressionAttributeValues={':partition': {'S': 'RELEASE'}})
    source = [item for page in query for item in page.get('Items', [])]
    targets = []
    for item in source:
        release_id = item['SK']['S']
        fields = {k: v for k, v in item.items() if k not in ('PK', 'SK')}
        record = validate({k: v['S'] for k, v in fields.items()})
        require(record['release_id'] == release_id, 'Manifest identity differs')
        identity = manifest_key(release_id)
        destination = {**identity, **fields}
        found = ddb.get_item(TableName=AUDIT_TABLE, Key=identity, ConsistentRead=True).get('Item')
        require(not found or found == destination, 'Audit manifest collision: ' + release_id)
        targets.append((item, destination, not found))
    if apply:
        for item, destination, needs_copy in targets:
            source_key = {k: item[k] for k in ('PK', 'SK')}
            audit_key = {k: destination[k] for k in ('PK', 'SK')}
            if needs_copy:
                ddb.transact_write_items(TransactItems=[check(STATE_TABLE, source_key, item),
                    {'Put': {'TableName': AUDIT_TABLE, 'Item': destination,
                        'ConditionExpression': 'attribute_not_exists(PK)'}}])
            require(ddb.get_item(TableName=AUDIT_TABLE, Key=audit_key,
                        ConsistentRead=True).get('Item') == destination, 'Audit manifest differs after copy')
            ddb.transact_write_items(TransactItems=[check(AUDIT_TABLE, audit_key, destination),
                {'Delete': {'TableName': STATE_TABLE, 'Key': source_key, **exact_condition(item)}}])
    return len(targets)


def main():
    import boto3
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    session = boto3.Session(profile_name=args.profile, region_name=REGION)
    require(session.client('sts').get_caller_identity()['Account'] == ACCOUNT, 'Wrong AWS account')
    ddb = session.client('dynamodb')
    cfn = session.client('cloudformation')
    stack = cfn.describe_stacks(StackName='cloud-glider-sandbox-bootstrap')['Stacks'][0]
    mapping_id = next(item['OutputValue'] for item in stack['Outputs'] if item['OutputKey'] == 'BootstrapTriggerId')
    mapping = session.client('lambda').get_event_source_mapping(UUID=mapping_id)
    if args.apply:
        require(mapping['State'] == 'Disabled', 'Pause the bootstrap event source before applying')
        deployed = cfn.get_template(StackName=stack['StackId'], TemplateStage='Original')['TemplateBody']
        if isinstance(deployed, str):
            deployed = json.loads(deployed)
        require(deployed == reconcile_bootstrap_definition(deployed), 'Deploy the split-aware bootstrap stack first')
        require(ddb.describe_table(TableName=CONFIGURATION_TABLE)['Table']['TableStatus'] == 'ACTIVE',
                'Deploy the configuration table first')
    control, current, hold, request = snapshot(ddb, STATE_TABLE)
    require_idle(control, current, hold, request)
    require(control.get('configuration_inheritance') == {'BOOL': True}, 'Inherited EC2 configuration is required')
    require(control.get('propagation_backend') == {'S': 'ec2'}, 'EC2 propagation backend is required')
    require(control.get('release_status') == {'S': 'READY'} and approval_matches(control, request),
            'A verified ready release is required')
    require(control.get('audit_table_name') == {'S': AUDIT_TABLE}, 'Audit routing differs')
    require(control.get('generation_table_name') == {'S': GENERATION_TABLE}, 'Generation routing differs')
    require(not any(page.get('Items') for page in ddb.get_paginator('scan').paginate(
        TableName=GENERATION_TABLE, ConsistentRead=True, Limit=1)), 'Generation records remain')
    filters = [{'Name': 'tag:project', 'Values': ['cloud-glider']},
               {'Name': 'instance-state-name', 'Values': ['pending', 'running', 'stopped', 'stopping', 'shutting-down']}]
    require(not any(page['Reservations'] for page in session.client('ec2').get_paginator('describe_instances')
                    .paginate(Filters=filters)), 'Live sandbox instances remain')
    for name in ('PROVISIONING', 'PROPAGATION'):
        require(not ddb.get_item(TableName=STATE_TABLE, Key=key('LOCK', name),
                                 ConsistentRead=True).get('Item'), 'A lifecycle lock remains')
    if isinstance(control, SplitControl):
        require(control.configuration and control.state.get('audit_table_name') ==
                control.configuration.get('audit_table_name'), 'Incomplete configuration cutover')
        transaction, expected = None, control.configuration
    else:
        transaction, expected = cutover(control, current, request)
    count = manifests(ddb, args.apply)
    if args.apply and transaction:
        ddb.transact_write_items(TransactItems=transaction)
    if args.apply:
        migrated = snapshot(ddb, STATE_TABLE)
        require(isinstance(migrated[0], SplitControl) and migrated[0].configuration == expected
                and migrated[1:] == [current, hold, request], 'Cutover verification differs')
    print(json.dumps({'mode': 'APPLIED' if args.apply else 'READ_ONLY',
                      'release_manifests': count, 'configuration_fields': sorted(expected.keys() - {'PK', 'SK'})}))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, RuntimeError) as exc:
        raise SystemExit(str(exc)) from None
