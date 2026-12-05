"""Export evidenced Observer history to ConsoleMe's append-only sandbox audit partition.

Preview is offline. Only --apply assumes the existing scoped writer/reader roles.
Never writes RUN_STARTS: an observation is not an accepted START boundary.
"""
import argparse
from collections import Counter
from contextlib import closing
import datetime as dt
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

from observer.server import decode

ACCOUNT = '482268323955'
REGION = 'us-west-2'
TABLE = 'cloud-glider-sandbox-audit'
STATE = 'cloud-glider-sandbox-state'
GENERATIONS = 'cloud-glider-sandbox-generations'
SOURCE = 'observer_archive'


def run_number(value):
    return value if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,17}', value) else None


def milliseconds(value):
    """Keep source clocks; never replace missing evidence with import time."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        if isinstance(value, str) and ('T' in value or ':' in value):
            parsed = dt.datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                return None
            value = parsed.timestamp()
        number = Decimal(str(value))
        if not number.is_finite() or number <= 0:
            return None
        return int(number * 1000)
    except (ValueError, InvalidOperation, OverflowError):
        return None


def prepare(database):
    """Read a consistent, read-only snapshot, including WAL, without touching Observer."""
    candidates = {}
    observed_runs = set()

    def add(run, phase, stamp, identity, provenance):
        at = milliseconds(stamp)
        if not run_number(run) or not at:
            return
        key = (run, phase, identity)
        # Collapse repeated snapshots/images of the same fact to its earliest evidence.
        candidate = (at, provenance)
        if key not in candidates or candidate < candidates[key]:
            candidates[key] = candidate

    def row(item, provenance, observed_at=None):
        run = run_number(item.get('request_id'))
        pk, sk = item.get('PK', ''), item.get('SK', '')
        if run and pk.startswith('GEN#') and item.get('instance_id'):
            observed_runs.add(run)
            if (sk == 'RESOURCE#' + item['instance_id']
                    and item.get('termination_confirmed') is True):
                add(run, 'TERMINATED', item.get('termination_observed_at'), item['instance_id'], provenance)
        if pk != 'BOOTSTRAP' or sk != 'REQUEST':
            return
        target = run_number(item.get('cleanup_target_request_id'))
        if item.get('cleanup_status') == 'COMPLETE' and target:
            if not run or int(run) != int(target) + 1:
                raise ValueError('Cleanup receipt has inconsistent target/successor: ' + provenance)
            if not milliseconds(item.get('cleanup_completed_at')):
                raise ValueError('Cleanup receipt lacks a valid completion timestamp: ' + provenance)
            add(target, 'COMPLETE', item['cleanup_completed_at'], 'cleanup', provenance)
            observed_runs.add(target)
        if run and item.get('status') == 'SUBMITTED' and item.get('instance_id'):
            observed_runs.add(run)
            add(run, 'SUBMITTED', observed_at, item['instance_id'], provenance)

    uri = Path(database).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        for uid, payload in db.execute('SELECT uid,data FROM raw_events ORDER BY uid'):
            raw = json.loads(payload)
            if raw.get('source') in (STATE, GENERATIONS):
                for index, item in enumerate(raw.get('snapshot', [])):
                    row(item, 'raw_events:' + uid + ':snapshot:' + str(index), raw.get('observed_at'))
            elif uid.startswith('arn:aws:dynamodb:' + REGION + ':' + ACCOUNT + ':table/'):
                arn = uid.split('/stream/', 1)[0]
                if arn not in ('arn:aws:dynamodb:' + REGION + ':' + ACCOUNT + ':table/' + STATE,
                               'arn:aws:dynamodb:' + REGION + ':' + ACCOUNT + ':table/' + GENERATIONS):
                    continue
                for image in ('OldImage', 'NewImage'):
                    if raw.get('dynamodb', {}).get(image):
                        row(decode(raw['dynamodb'][image]), 'raw_events:' + uid + ':' + image,
                            raw['dynamodb'].get('ApproximateCreationDateTime'))
        # Physical EC2 observations can outlive RESOURCE receipts. Logical state alone
        # (including Observer's all-observed-instances Complete label) is insufficient.
        for event_id, payload in db.execute('SELECT id,data FROM events ORDER BY id'):
            event = json.loads(payload)
            run, instance = event.get('request_id'), event.get('aws_instance_id')
            if (run_number(run) and instance and event.get('region') == REGION
                    and event.get('instance_id') == run + ':' + instance):
                observed_runs.add(run)
                if event.get('ec2_state') == 'terminated' and not event.get('history_recovered'):
                    add(run, 'TERMINATED', event.get('terminated_at') or event.get('timestamp'),
                        instance, 'events:' + str(event_id))

    items = []
    for (run, phase, identity), (at, provenance) in sorted(candidates.items()):
        digest = hashlib.sha256(json.dumps([run, phase, identity, at], separators=(',', ':')).encode()).hexdigest()
        # The existing writer permits exactly these attributes. stream carries an
        # archive locator and exact instance identity, not a CloudWatch stream name.
        items.append(dict(PK='RUN_HISTORY', SK=run.zfill(18) + '#observer#' + digest,
                          run=run, phase=phase, at_ms=at, source=SOURCE,
                          stream=json.dumps({'archive': provenance, 'identity': identity}, sort_keys=True)))
    return {'account': ACCOUNT, 'region': REGION, 'table': TABLE, 'items': items,
            'counts': dict(Counter(item['phase'] for item in items)),
            'runs_without_exportable_evidence': sorted(observed_runs - {item['run'] for item in items}, key=int)}


def wire(item):
    serializer = TypeSerializer()
    return {key: serializer.serialize(value) for key, value in item.items()}


def apply(plan, writer, reader):
    """Conditional append, then strongly consistent verification, including duplicates."""
    inserted = existing = 0
    for item in plan['items']:
        encoded = wire(item)
        try:
            writer.put_item(TableName=TABLE, Item=encoded, ConditionExpression='attribute_not_exists(PK)')
            inserted += 1
        except ClientError as exc:
            if exc.response['Error']['Code'] != 'ConditionalCheckFailedException':
                raise
            existing += 1
        response = reader.query(TableName=TABLE, ConsistentRead=True,
                                KeyConditionExpression='PK = :pk AND SK = :sk',
                                ExpressionAttributeValues={':pk': encoded['PK'], ':sk': encoded['SK']})
        actual = response.get('Items', [])
        # A newly discovered equivalent image may offer a different locator for
        # the same immutable fact. Keep the already recorded locator on retries.
        matches = len(actual) == 1 and {k: v for k, v in actual[0].items() if k != 'stream'} == {k: v for k, v in encoded.items() if k != 'stream'}
        if matches:
            try:
                proof = json.loads(actual[0]['stream']['S'])
                matches = bool(proof['archive']) and proof['identity'] == json.loads(item['stream'])['identity']
            except (KeyError, TypeError, ValueError):
                matches = False
        if not matches:
            raise ValueError('Audit verification failed for ' + item['SK'])
    return {'inserted': inserted, 'existing': existing, 'verified': inserted + existing}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', required=True, type=Path)
    parser.add_argument('--plan', required=True, type=Path, help='Write the complete local provenance manifest')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--profile', help='Existing expiring GliderManager profile; required for apply')
    args = parser.parse_args()
    if args.apply and not args.profile:
        parser.error('--apply requires --profile with an expiring GliderManager session')
    if args.database.resolve() == args.plan.resolve():
        parser.error('--plan must not overwrite the input archive')
    plan = prepare(args.database)
    args.plan.write_text(json.dumps(plan, indent=2) + '\n')
    print(json.dumps({key: value for key, value in plan.items() if key != 'items'}))
    if args.apply:
        import boto3
        from botocore.config import Config
        config = Config(connect_timeout=5, read_timeout=10, retries={'max_attempts': 3})
        sts = boto3.Session(profile_name=args.profile, region_name=REGION).client('sts', config=config)
        if sts.get_caller_identity()['Account'] != ACCOUNT:
            raise ValueError('Unexpected source account')
        def client(purpose):
            credentials = sts.assume_role(RoleArn='arn:aws:iam::' + ACCOUNT + ':role/cloud-glider-sandbox-consoleme-' + purpose,
                                          RoleSessionName='observer-history-backfill', DurationSeconds=3600)['Credentials']
            return boto3.client('dynamodb', region_name=REGION, config=config,
                                aws_access_key_id=credentials['AccessKeyId'],
                                aws_secret_access_key=credentials['SecretAccessKey'],
                                aws_session_token=credentials['SessionToken'])
        writer, reader = client('history-writer'), client('diagnostics')
        print(json.dumps(apply(plan, writer, reader)))


if __name__ == '__main__':
    main()
