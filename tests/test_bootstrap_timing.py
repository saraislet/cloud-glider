import io
import json
import sys
import types
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch
import test_cleanup as fixtures

b = fixtures.controller


class BootstrapTimingTests(unittest.TestCase):
    def test_seed_submission_retains_the_collectors_root_timestamp(self):
        import test_bootstrap as bootstrap_fixture
        fixture = bootstrap_fixture.BootstrapTests()
        fixture.setUp()
        source = bootstrap_fixture.bootstrap
        output = io.StringIO()
        token = source._TIMING.set({'lambda_request_id': 'root-invocation'})
        try:
            with patch.object(source.time, 'time', return_value=100), redirect_stdout(output):
                fixture.run_request()
        finally:
            source._TIMING.reset(token)
        logs = [json.loads(line) for line in output.getvalue().splitlines()]
        submitted = next(log for log in logs if log['action'] == 'BOOTSTRAP_SUBMITTED')
        seed = next(log for log in logs if log.get('phase') == 'seed_submission')
        self.assertEqual(submitted['root_submit_epoch_seconds'], 100)
        self.assertEqual(seed['root_submit_epoch_seconds'], 100)

    def test_warm_invocations_keep_separate_context_and_stream_times(self):
        output = io.StringIO()
        events = [dict(Records=[dict(eventID='first-event', dynamodb=dict(
            ApproximateCreationDateTime=123, NewImage=dict(request_id={'S': 'cycle-1'})))]), {'Records': []}]
        with patch.object(b, '_INVOCATION_COUNT', 0), patch.object(b, '_handler', return_value='result'), redirect_stdout(output):
            for index, event in enumerate(events):
                self.assertEqual(b.handler(event, types.SimpleNamespace(aws_request_id=str(index))), 'result')
                self.assertIsNone(b._TIMING.get())
        logs = [json.loads(line) for line in output.getvalue().splitlines()]
        entries = [log for log in logs if log['phase'] == 'handler_entry']
        self.assertEqual([log['first_invocation'] for log in entries], [True, False])
        self.assertEqual([log['lambda_request_id'] for log in entries], ['0', '1'])
        stream = next(log for log in logs if log['phase'] == 'stream_record')
        self.assertEqual(stream['stream_created_at'], 123)
        self.assertEqual(stream['request_id'], 'cycle-1')
        self.assertTrue(all(log['utc_ns'] > 0 for log in logs))

    def test_api_timing_records_request_id_without_logging_payload(self):
        output = io.StringIO()
        raw = Mock()
        response = {'Secret': 'private-payload', 'ResponseMetadata': {'RequestId': 'aws-request', 'RetryAttempts': 0}}
        raw.describe_images.return_value = response
        token = b._TIMING.set({'lambda_request_id': 'invocation'})
        try:
            with redirect_stdout(output):
                self.assertIs(b.TimedClient('ec2', raw).describe_images(), response)
        finally:
            b._TIMING.reset(token)
        logs = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(logs[0]['api_request_id'], 'aws-request')
        self.assertEqual(logs[0]['retry_attempts'], 0)
        self.assertEqual(logs[1]['phase'], 'ec2.describe_images')
        self.assertNotIn('private-payload', output.getvalue())

    def test_clients_reused_but_reads_remain_fresh(self):
        sdk = Mock()
        sdk.client.return_value.get_item.side_effect = [{'Item': {'first': True}}, {'Item': {'second': True}}]
        config = types.ModuleType('botocore.config')
        config.Config = Mock()
        with patch.object(b, '_CLIENTS', {}), patch.dict(sys.modules, {'boto3': sdk, 'botocore.config': config}):
            first = b.sdk_client('dynamodb')
            second = b.sdk_client('dynamodb')
            self.assertIs(first, second)
            self.assertNotEqual(first.get_item(), second.get_item())
            sdk.client.assert_called_once()
            self.assertEqual(sdk.client.return_value.get_item.call_count, 2)
            lazy = b.LazyScheduler()
            self.assertEqual(sdk.client.call_count, 1)
            lazy.get_schedule()
            self.assertEqual(sdk.client.call_count, 2)

    def test_failure_span_and_context_reset(self):
        output = io.StringIO()
        context = types.SimpleNamespace(aws_request_id='invocation')
        with patch.object(b, '_handler', side_effect=RuntimeError('private-detail')), redirect_stdout(output):
            with self.assertRaisesRegex(RuntimeError, 'private-detail'):
                b.handler({'Records': [{'eventID': 'event', 'dynamodb': {'ApproximateCreationDateTime': 123}}]}, context)
        logs = [json.loads(line) for line in output.getvalue().splitlines()]
        failed = next(log for log in logs if log['phase'] == 'handler')
        self.assertEqual(failed['outcome'], 'error')
        self.assertEqual(failed['error_type'], 'RuntimeError')
        self.assertGreaterEqual(failed['duration_ns'], 0)
        self.assertNotIn('private-detail', output.getvalue())
        self.assertIsNone(b._TIMING.get())

    def test_logging_failure_preserves_api_result_and_exception(self):
        token = b._TIMING.set({'lambda_request_id': 'invocation'})
        raw = Mock()
        client = b.TimedClient('ec2', raw)
        raw.describe_images.return_value = {'Images': []}
        try:
            with patch('builtins.print', side_effect=OSError('logging unavailable')):
                self.assertEqual(client.describe_images(), {'Images': []})
                raw.describe_images.side_effect = RuntimeError('AWS failed')
                with self.assertRaisesRegex(RuntimeError, 'AWS failed'):
                    client.describe_images()
        finally:
            b._TIMING.reset(token)
