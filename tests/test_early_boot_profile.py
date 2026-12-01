import json
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'daemon'))
from cloud_glider import boot_profile as profile
from cloud_glider.timing_export import Exporter, sanitize
from test_timing_export import Sink
from scripts.release_sandbox import reconcile_launch_startup, source_definition
from scripts.verify_sandbox_release import verify_launch_startup
import base64
import copy


class EarlyBootTests(unittest.TestCase):
    def fixture(self, args, **kwargs):
        if args[0] == 'journalctl':
            text = '\n'.join(json.dumps({'_SOURCE_MONOTONIC_TIMESTAMP': str(t), '__MONOTONIC_TIMESTAMP': '9000000', 'MESSAGE': m}) for t,m in [
                (0, 'Linux version secret-host'), (2000000, 'VFS: Mounted root secret'),
                (2500000, 'Run /sbin/init as init process'), (3000000, 'password=secret')])
        elif args[0] == 'systemd-analyze':
            text = 'Startup finished in 2.5s (kernel) + 1min 2.25s (userspace) = 64.75s'
        elif 'cloud-init.service' in args:
            text = 'Id=cloud-init.service\nLoadState=loaded\nActiveState=active\nExecMainStartTimestampMonotonic=3000000\nExecMainExitTimestampMonotonic=7000000\nEnvironment=SECRET\n'
        else:
            text = 'KernelTimestampMonotonic=0\nUserspaceTimestampMonotonic=2500000\nFinishTimestampMonotonic=9000000\nSecret=SECRET\n'
        return subprocess.CompletedProcess(args, 0, text)

    def reads(self, path, *args, **kwargs):
        if str(path) == '/proc/uptime': return '20.0 5.0'
        raise FileNotFoundError()

    def test_reads_only_allowlisted_boot_measurements(self):
        from io import StringIO
        status = {'v1': {'init': {'start': 100., 'finished': 104., 'errors': []}, 'datasource': 'SECRET'}}
        with patch.object(profile.subprocess, 'run', side_effect=self.fixture) as run, \
                patch.object(profile.Path, 'read_text', return_value='20.0 5.0'), \
                patch.object(profile.Path, 'open', return_value=StringIO(json.dumps(status))):
            rows = profile.collect(0)
        safe = [sanitize(r) for r in rows]
        self.assertNotIn('secret', json.dumps(safe).lower())
        kernel = [r for r in rows if r['phase'] == 'kernel_milestone']
        self.assertEqual([r['value_seconds'] for r in kernel], [0., 2., 2.5])
        self.assertTrue(any(r.get('unit') == 'userspace' and r['duration_seconds'] == 62.25 for r in rows))
        self.assertTrue(any(r.get('unit') == 'init' and r.get('duration_seconds') == 4 for r in rows))
        for call in run.call_args_list:
            self.assertEqual(call.kwargs['timeout'], .7)
            self.assertEqual(call.kwargs['env']['LC_ALL'], 'C')
        self.assertEqual(len(run.call_args_list), 4)

    def test_kernel_never_substitutes_journal_receipt_time(self):
        def receipt_only(args, **kwargs):
            if args[0] == 'journalctl':
                return subprocess.CompletedProcess(args, 0, '{"__MONOTONIC_TIMESTAMP":"9000000","MESSAGE":"Linux version test"}')
            return self.fixture(args, **kwargs)
        with patch.object(profile.subprocess, 'run', side_effect=receipt_only), \
                patch.object(profile.Path, 'read_text', return_value='20.0 5.0'), \
                patch.object(profile.Path, 'open', side_effect=FileNotFoundError()):
            rows = profile.collect(0)
        kernel = [r for r in rows if r['phase'] == 'kernel_milestone']
        self.assertEqual(len(kernel), 3)
        self.assertTrue(all(r['outcome'] == 'UNAVAILABLE' and 'value_seconds' not in r for r in kernel))

    def test_cloud_init_preserves_reported_clock_without_epoch_claim(self):
        from io import StringIO
        for start in (6.79, 1796097839.0):
            status = {'v1': {'init': {'start': start, 'finished': start + 2, 'errors': []}}}
            with patch.object(profile.subprocess, 'run', side_effect=self.fixture), \
                    patch.object(profile.Path, 'read_text', return_value='20.0 5.0'), \
                    patch.object(profile.Path, 'open', return_value=StringIO(json.dumps(status))):
                rows = [sanitize(r) for r in profile.collect(0)]
            stage = next(r for r in rows if r['phase'] == 'cloud_init_stage')
            self.assertEqual(stage['clock'], 'cloud_init_reported')
            self.assertEqual(stage['start_seconds'], start)
            self.assertEqual(stage['finish_seconds'], start + 2)
            self.assertAlmostEqual(stage['duration_seconds'], 2)
            self.assertNotIn('start_epoch_seconds', stage)

    def test_cloud_init_status_uses_documented_data_path(self):
        opened = []
        def open_status(path, *args, **kwargs):
            opened.append(str(path))
            import io
            return io.StringIO('{"v1":{"init":{"start":100,"finished":101,"errors":[]}}}')
        with patch.object(profile.Path, 'open', open_status), patch.object(profile.Path, 'read_text', return_value='20.0 5.0'), patch.object(profile.subprocess, 'run', side_effect=FileNotFoundError()):
            result = profile.collect(0)
        self.assertEqual(opened, ['/var/lib/cloud/data/status.json'])
        self.assertTrue(any(r.get('unit') == 'init' and r.get('duration_seconds') == 1 for r in result))

    def test_missing_tools_and_status_are_explicit_and_tolerated(self):
        with patch.object(profile.subprocess, 'run', side_effect=FileNotFoundError()), \
                patch.object(profile.Path, 'read_text', return_value='20.0 5.0'), patch.object(profile.Path, 'open', side_effect=FileNotFoundError()):
            rows = profile.collect(1)
        self.assertTrue(any(r['phase'] == 'kernel_milestones' and r['outcome'] == 'UNAVAILABLE' for r in rows))
        self.assertTrue(all(r['snapshot'] == 1 for r in rows))
        for invalid in (True, -1, 'nan', 'inf', 2**64-1):
            with self.assertRaises(ValueError): profile.number(invalid)

    def test_release_reconciles_only_startup_and_requires_root_marker(self):
        template = source_definition('cfn/launch-template.yaml')
        old = copy.deepcopy(template)
        old['Resources']['GenerationLaunchTemplate']['Properties']['LaunchTemplateData']['UserData'] = {'Fn::Base64': 'legacy'}
        old['Resources']['Unrelated'] = {'Type': 'AWS::Logs::LogGroup'}
        changed = reconcile_launch_startup(old)
        self.assertEqual(changed['Resources']['Unrelated'], old['Resources']['Unrelated'])
        data = changed['Resources']['GenerationLaunchTemplate']['Properties']['LaunchTemplateData']
        self.assertEqual({k:v for k,v in data.items() if k != 'UserData'},
                         {k:v for k,v in old['Resources']['GenerationLaunchTemplate']['Properties']['LaunchTemplateData'].items() if k != 'UserData'})
        script = data['UserData']['Fn::Base64']['Fn::Sub']
        verify_launch_startup(changed, {'UserData': base64.b64encode(script.encode()).decode()})
        with self.assertRaisesRegex(ValueError, 'marker missing'):
            verify_launch_startup(changed, {'UserData': base64.b64encode(b'legacy').decode()})

    def test_boot_collection_does_not_block_lifecycle_enqueue_or_shutdown(self):
        started, release = threading.Event(), threading.Event()
        def slow(snapshot):
            started.set();release.wait(2)
            return [dict(event='boot_profile', phase='systemd_unit', unit='cloud-init.service', value_seconds=3)]
        sink = Sink(); exporter = Exporter(sink, 'g', 's', {}, interval=.001, boot_profile=slow)
        self.assertTrue(started.wait(1))
        before = time.monotonic(); exporter.enqueue(dict(event='boot_timing', phase='entrypoint_started'))
        self.assertLess(time.monotonic()-before, .1)
        self.assertFalse(exporter.close(.01));release.set();self.assertTrue(exporter.done.wait(1))
        self.assertTrue(sink.records[-1]['complete'])
        self.assertEqual(exporter.profile_snapshot, 1)

    def test_release_replaces_only_launch_userdata_and_gate_requires_marker(self):
        template = source_definition('cfn/launch-template.yaml')
        template['Resources']['GenerationLaunchTemplate']['Properties']['LaunchTemplateData']['UserData'] = 'old'
        template['Resources']['Unrelated'] = {'Type': 'AWS::Logs::LogGroup'}
        updated = reconcile_launch_startup(template)
        self.assertEqual(updated['Resources']['Unrelated'], template['Resources']['Unrelated'])
        raw = '#cloud-boothook\nCLOUD_GLIDER_USER_DATA_UPTIME=\nexport CLOUD_GLIDER_USER_DATA_EPOCH=$EPOCHREALTIME\n'
        verify_launch_startup(updated, {'UserData': base64.b64encode(raw.encode()).decode()})
        with self.assertRaisesRegex(ValueError, 'marker missing'):
            verify_launch_startup(updated, {'UserData': base64.b64encode(b'old').decode()})
