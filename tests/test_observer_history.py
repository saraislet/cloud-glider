"""Recover retained history without mutating AWS or regressing live observations."""
import copy
import datetime as dt
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock

from boto3.dynamodb.types import TypeSerializer
from observer.server import Observer, Store


def record(row, sequence, *, old=False, at=100):
    encoded = {k: TypeSerializer().serialize(v) for k, v in row.items()}
    return {'eventID': str(sequence), 'eventName': 'REMOVE' if old else 'MODIFY',
            'dynamodb': {'Keys': {k: encoded[k] for k in ('PK', 'SK')},
                         'OldImage' if old else 'NewImage': encoded,
                         'SequenceNumber': str(sequence),
                         'ApproximateCreationDateTime': dt.datetime.fromtimestamp(at, dt.timezone.utc)}}


class ObserverHistoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / 'history.sqlite'
        self.store = Store(self.path)

    def tearDown(self):
        self.store.db.close()
        self.directory.cleanup()

    def rows(self, cycle='37', instance='i-root'):
        return [dict(PK='GEN#r', SK='NODE', request_id=cycle, instance_id=instance,
                     configuration_sha256='digest', owner=instance, status='OWNER'),
                dict(PK='GEN#r', SK='STATE', request_id=cycle, instance_id=instance,
                     configuration_sha256='digest', node_path='r', generation='000000',
                     daemon_live=True, first_ready_at=102, ready_at=105,
                     continuation='DRY_RUN_PASSED'),
                dict(PK='GEN#r', SK='RESOURCE#' + instance, request_id=cycle, instance_id=instance,
                     termination_confirmed=True, termination_observed_at='1970-01-01T00:02:00+00:00',
                     termination_evidence_sha256='e' * 64)]

    def archive(self, rows, start=1, old=False):
        for offset, row in enumerate(rows):
            event = record(row, start + offset, old=old, at=100 + offset)
            self.store.update('generations', [], 'us-west-2', 'arn:' + str(start + offset), raw=event)

    def observer(self):
        observer = Observer.__new__(Observer)
        observer.store = self.store
        observer.region = 'us-west-2'
        observer.active = threading.Event()
        observer.collection_lock = threading.RLock()
        observer.status = {'tables': {}, 'warnings': []}
        observer.streams = Mock()
        observer.shards = {}
        observer.watermarks = {'generations': 200}
        return observer

    def test_start_recovers_oldimage_only_history_and_is_idempotent(self):
        self.archive(self.rows(), old=True)
        observer = self.observer()
        observer.set_active(True)
        summary = self.store.snapshot()['instances'][0]
        self.assertEqual(observer.status['history_recovered'], 1)
        self.assertTrue(summary['history_recovered'])
        self.assertEqual(summary['state'], 'TERMINATED')
        self.assertEqual(summary['terminated_at'], '1970-01-01T00:02:00+00:00')
        self.assertEqual(summary['created_at'], '1970-01-01T00:01:40+00:00')
        self.assertEqual(summary['ready_at'], '1970-01-01T00:01:42+00:00')
        self.assertEqual(len(summary['history']), 1, 'intermediate transitions are not invented')
        before = self.store.events()
        observer.set_active(False)
        observer.set_active(True)
        self.assertEqual(observer.status['history_recovered'], 0)
        self.assertEqual(before, self.store.events())

    def test_recovery_survives_restart_without_duplicate_events(self):
        self.archive(self.rows())
        self.store.recover_history('us-west-2')
        before = self.store.snapshot()
        reopened = Store(self.path)
        try:
            self.assertEqual(reopened.recover_history('us-west-2'), 0)
            self.assertEqual(before, reopened.snapshot())
        finally:
            reopened.db.close()

    def test_pre_snapshot_backfill_creates_history_and_preserves_checkpoint(self):
        observer = self.observer()
        observer.shards = {('arn', 'shard'): ('generations', 'iterator')}
        observer.streams.get_records.return_value = {
            'Records': [record(row, n, old=True) for n, row in enumerate(self.rows(), 1)],
            'NextShardIterator': 'next'}
        observer.poll()
        self.assertEqual(self.store.snapshot()['instances'][0]['request_id'], '37')
        self.assertEqual(self.store.checkpoint('arn', 'shard'), ('3', 0))
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM records').fetchone()[0], 0)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM raw_events').fetchone()[0], 3)

    def test_snapshot_and_normal_live_nodes_are_never_overwritten(self):
        live = dict(PK='GEN#000000', SK='STATE', request_id='37', instance_id='i-root',
                    generation='0', status='CANDIDATE')
        self.store.update('generations', [(live, live)], 'us-west-2', 'scan')
        before = copy.deepcopy(self.store.snapshot())
        self.archive(self.rows(), old=True)
        self.assertEqual(self.store.recover_history('us-west-2'), 0)
        self.assertEqual(before, self.store.snapshot())

    def test_missing_receipt_does_not_infer_termination_from_deletion(self):
        self.archive(self.rows()[:2], old=True)
        self.store.recover_history('us-west-2')
        summary = self.store.snapshot()['instances'][0]
        self.assertEqual(summary['state'], 'WAITING')
        self.assertNotIn('terminated_at', summary)
        self.assertTrue(summary['record_removed'])

    def test_live_observation_keeps_provenance_and_is_not_overwritten(self):
        self.archive(self.rows()[:2])
        self.store.recover_history('us-west-2')
        rows = self.rows()[:2]
        self.store.update('generations', [(row, row) for row in rows], 'us-west-2', 'live')
        live = self.store.snapshot()['instances'][0]
        self.assertFalse(live.get('history_recovered', False))
        self.assertIn('following archived summary', live['history_basis'])
        self.archive(self.rows()[2:], start=20)
        self.assertEqual(self.store.recover_history('us-west-2'), 0)
        self.assertEqual(live, self.store.snapshot()['instances'][0])

    def test_later_receipt_updates_recovered_summary_once(self):
        self.archive(self.rows()[:2])
        self.store.recover_history('us-west-2')
        self.archive(self.rows()[2:], start=3)
        self.assertEqual(self.store.recover_history('us-west-2'), 1)
        self.assertEqual(self.store.snapshot()['instances'][0]['state'], 'TERMINATED')
        self.assertEqual(self.store.recover_history('us-west-2'), 0)

    def test_cycle_and_instance_fencing_prevents_lineage_collision(self):
        self.archive(self.rows(), start=1)
        self.archive(self.rows('38', 'i-second'), start=10)
        self.archive(self.rows('37', 'i-replacement'), start=20)
        self.store.recover_history('us-west-2')
        self.assertEqual({n['instance_id'] for n in self.store.snapshot()['instances']},
                         {'37:i-root', '38:i-second', '37:i-replacement'})

    def test_wrong_instance_receipt_does_not_establish_termination(self):
        self.archive(self.rows()[:2])
        receipt = self.rows()[2]
        receipt['instance_id'] = 'i-other'
        self.archive([receipt], start=3)
        self.store.recover_history('us-west-2')
        self.assertEqual(self.store.snapshot()['instances'][0]['state'], 'WAITING')

    def test_source_timestamps_are_required_and_not_replaced_by_recovery_time(self):
        for n, row in enumerate(self.rows(), 1):
            event = record(row, n)
            event['dynamodb']['ApproximateCreationDateTime'] = 'missing-timezone'
            self.store.update('generations', [], 'us-west-2', str(n), raw=event)
        self.assertEqual(self.store.recover_history('us-west-2'), 0)

    def test_late_older_image_cannot_replace_newer_archive_state(self):
        self.archive(self.rows())
        older = self.rows()[2]
        older.pop('termination_confirmed')
        event = record(older, 0, at=90)
        self.store.update('generations', [], 'us-west-2', 'late-old', raw=event)
        self.store.recover_history('us-west-2')
        self.assertEqual(self.store.snapshot()['instances'][0]['state'], 'TERMINATED')
