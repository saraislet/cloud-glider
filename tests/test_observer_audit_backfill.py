import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock

from botocore.exceptions import ClientError
from observer.audit_backfill import ACCOUNT, REGION, STATE, apply, milliseconds, prepare, wire


class ArchiveBackfillTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'archive.sqlite3'
        self.db = sqlite3.connect(self.path)
        self.db.executescript('CREATE TABLE raw_events(uid TEXT PRIMARY KEY,data TEXT); CREATE TABLE events(id INTEGER PRIMARY KEY,data TEXT);')

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def raw(self, uid, value):
        self.db.execute('INSERT INTO raw_events VALUES (?,?)', (uid, json.dumps(value)))
        self.db.commit()

    def receipt(self, **changes):
        return dict(PK='BOOTSTRAP', SK='REQUEST', request_id='38', cleanup_target_request_id='37',
                    cleanup_status='COMPLETE', cleanup_completed_at=100, **changes)

    def snapshot(self, row, uid='snapshot'):
        self.raw(uid, dict(source=STATE, observed_at='2026-01-01T00:00:00+00:00', snapshot=[row]))

    def test_cleanup_targets_prior_run_not_prepared_successor(self):
        self.snapshot(self.receipt())
        plan = prepare(self.path)
        self.assertEqual(plan['counts'], {'COMPLETE': 1})
        item = plan['items'][0]
        self.assertEqual((item['run'], item['at_ms'], item['PK']), ('37', 100000, 'RUN_HISTORY'))
        self.assertNotIn('STARTED', {i['phase'] for i in plan['items']})
        self.assertEqual(plan, prepare(self.path))
        self.assertEqual(self.db.execute('select count(*) from raw_events').fetchone()[0], 1)

    def test_stream_old_image_receipt_survives_cleanup_overwrite(self):
        arn = f'arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/{STATE}/stream/dated:event'
        self.raw(arn, {'dynamodb': {'OldImage': wire(self.receipt()), 'NewImage': wire(dict(PK='BOOTSTRAP', SK='REQUEST', request_id='39'))}})
        self.assertEqual(prepare(self.path)['items'][0]['run'], '37')

    def test_duplicate_images_and_snapshots_collapse(self):
        self.snapshot(self.receipt(), 'a')
        self.snapshot(self.receipt(), 'b')
        self.assertEqual(len(prepare(self.path)['items']), 1)

    def test_invalid_successor_and_missing_time_fail_closed(self):
        row = self.receipt(); row['request_id'] = '40'; self.snapshot(row)
        with self.assertRaisesRegex(ValueError, 'inconsistent'):
            prepare(self.path)
        self.db.execute('delete from raw_events'); self.db.commit()
        row = self.receipt(); row.pop('cleanup_completed_at'); self.snapshot(row)
        with self.assertRaisesRegex(ValueError, 'timestamp'):
            prepare(self.path)

    def test_termination_receipt_is_not_completed_cleanup(self):
        item = dict(PK='GEN#r', SK='RESOURCE#i-abc', instance_id='i-abc', request_id='37',
                    termination_confirmed=True, termination_observed_at='2026-01-01T00:00:00+00:00')
        self.snapshot(item)
        plan = prepare(self.path)
        self.assertEqual(plan['counts'], {'TERMINATED': 1})
        self.assertEqual(json.loads(plan['items'][0]['stream'])['identity'], 'i-abc')

    def test_wrong_instance_receipt_does_not_prove_termination(self):
        self.snapshot(dict(PK='GEN#r', SK='RESOURCE#i-other', instance_id='i-abc', request_id='37',
                           termination_confirmed=True, termination_observed_at=100))
        plan = prepare(self.path)
        self.assertEqual(plan['items'], [])
        self.assertEqual(plan['runs_without_exportable_evidence'], ['37'])

    def test_logical_complete_and_removal_do_not_prove_termination(self):
        event = dict(request_id='37', aws_instance_id='i-abc', instance_id='37:i-abc',
                     state='TERMINATED', record_removed=True, region=REGION, terminated_at=100)
        self.db.execute('INSERT INTO events VALUES (1,?)', (json.dumps(event),)); self.db.commit()
        self.assertEqual(prepare(self.path)['items'], [])
        event['ec2_state'] = 'terminated'
        self.db.execute('UPDATE events SET data=?', (json.dumps(event),)); self.db.commit()
        self.assertEqual(prepare(self.path)['counts'], {'TERMINATED': 1})

    def test_foreign_account_stream_and_wrong_table_are_ignored(self):
        for account, table in [('000000000000', STATE), (ACCOUNT, 'unrelated')]:
            self.raw(f'arn:aws:dynamodb:{REGION}:{account}:table/{table}/stream/date:1',
                     {'dynamodb': {'NewImage': wire(self.receipt())}})
        self.assertEqual(prepare(self.path)['items'], [])

    def test_source_time_requires_positive_finite_and_aware(self):
        for value in [None, True, -1, 0, 'NaN', 'Infinity', '2026-01-01T00:00:00']:
            self.assertIsNone(milliseconds(value))
        self.assertEqual(milliseconds('1.234'), 1234)

    def test_conditional_insert_and_readback(self):
        self.snapshot(self.receipt()); plan = prepare(self.path)
        writer, reader = Mock(), Mock()
        reader.query.return_value = {'Items': [wire(plan['items'][0])]}
        self.assertEqual(apply(plan, writer, reader), dict(inserted=1, existing=0, verified=1))
        self.assertEqual(writer.put_item.call_args.kwargs['ConditionExpression'], 'attribute_not_exists(PK)')
        self.assertTrue(reader.query.call_args.kwargs['ConsistentRead'])
        writer.put_item.side_effect = ClientError({'Error': {'Code': 'ConditionalCheckFailedException'}}, 'PutItem')
        self.assertEqual(apply(plan, writer, reader)['existing'], 1)
        reader.query.return_value = {'Items': []}
        with self.assertRaisesRegex(ValueError, 'verification'):
            apply(plan, writer, reader)

    def test_access_denied_is_not_treated_as_duplicate(self):
        self.snapshot(self.receipt())
        writer = Mock()
        writer.put_item.side_effect = ClientError({'Error': {'Code': 'AccessDeniedException'}}, 'PutItem')
        with self.assertRaises(ClientError):
            apply(prepare(self.path), writer, Mock())

    def test_duplicate_preserves_first_locator_but_rejects_other_identity(self):
        self.snapshot(self.receipt())
        plan = prepare(self.path)
        existing = dict(plan['items'][0])
        existing['stream'] = json.dumps({'archive': 'another-valid-image', 'identity': 'cleanup'})
        writer, reader = Mock(), Mock()
        writer.put_item.side_effect = ClientError({'Error': {'Code': 'ConditionalCheckFailedException'}}, 'PutItem')
        reader.query.return_value = {'Items': [wire(existing)]}
        self.assertEqual(apply(plan, writer, reader)['existing'], 1)
        existing['stream'] = json.dumps({'archive': 'another-valid-image', 'identity': 'i-unrelated'})
        reader.query.return_value = {'Items': [wire(existing)]}
        with self.assertRaisesRegex(ValueError, 'verification'):
            apply(plan, writer, reader)

    def test_submitted_is_observation_not_requested_start_clock(self):
        self.snapshot(dict(PK='BOOTSTRAP', SK='REQUEST', request_id='37', status='SUBMITTED',
                           instance_id='i-abc', requested_at=100))
        item = prepare(self.path)['items'][0]
        self.assertEqual(item['phase'], 'SUBMITTED')
        self.assertEqual(item['at_ms'], milliseconds('2026-01-01T00:00:00+00:00'))
