import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('timing_profile', Path(__file__).resolve().parents[1] / 'scripts/profile_timing_records.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class TimingProfileTests(unittest.TestCase):
    def test_partial_samples_duplicates_and_losses_are_explicit(self):
        base = dict(event='api_timing', service='ec2', operation='describe_images',
                    instance_id='i-one', outcome='PASSED', record_id='p:1',
                    duration_seconds=.04)
        missing = {**base, 'record_id': 'p:2'}
        missing.pop('duration_seconds')
        marker = dict(event='timing_collection_complete', instance_id='i-one',
                      producer_id='p', complete=False, dropped=2, upload_errors=1)
        report = module.profile([base, base, missing, marker], ['i-one', 'i-two'])
        row = report['api'][0]
        self.assertEqual(row['calls'], 2)
        self.assertEqual(row['duration_samples'], 1)
        self.assertEqual(row['missing_durations'], 1)
        self.assertEqual(row['mean_seconds'], .04)
        self.assertEqual(row['instance_coverage'], 1)
        self.assertEqual(report['absent_instances'], ['i-two'])
        self.assertEqual(report['receipts'][0]['dropped'], 2)
        self.assertEqual(report['collection_status'], 'UNVALIDATED_PARTIAL_PROFILE')

    def test_invalid_durations_never_become_zero(self):
        records = [dict(event='api_timing', service='ec2', operation='describe_images',
                        instance_id='i-one', duration_seconds=value)
                   for value in (None, -1, float('nan'), True)]
        row = module.profile(records, ['i-one'])['api'][0]
        self.assertEqual(row['missing_durations'], 4)
        self.assertIsNone(row['mean_seconds'])

    def test_conflicts_and_foreign_instances_are_rejected(self):
        record = dict(event='api_timing', instance_id='i-one', record_id='p:1')
        with self.assertRaises(ValueError):
            module.profile([record, {**record, 'duration_seconds': 1}], ['i-one'])
        with self.assertRaises(ValueError):
            module.profile([record], ['i-two'])
