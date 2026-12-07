"""Smoke profiling is bounded, read-only and tolerant of missing diagnostics."""
import importlib.util
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    'boot_profile', Path(__file__).resolve().parents[1] / 'ami/files/boot_profile.py')
profile = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(profile)


class BootProfileTests(unittest.TestCase):
    def test_retains_only_allowlisted_properties_and_bounds_each_read(self):
        output = 'ActiveState=activating\nExecMainStartTimestampMonotonic=123\nSecret=hidden\n'
        with patch.object(profile.subprocess, 'run', return_value=
                          subprocess.CompletedProcess([], 0, output)) as run:
            result = profile.collect()
        self.assertEqual(len(result), len(profile.UNITS))
        self.assertEqual(result['cloud-final.service'], {
            'ActiveState': 'activating', 'ExecMainStartTimestampMonotonic': '123'})
        for call in run.call_args_list:
            self.assertEqual(call.kwargs['timeout'], 0.5)
            self.assertEqual(call.args[0][:2], ['systemctl', 'show'])

    def test_missing_systemctl_failed_read_and_timeout_are_unavailable(self):
        for error in (FileNotFoundError(), subprocess.CalledProcessError(1, []),
                      subprocess.TimeoutExpired([], 0.5)):
            with self.subTest(error=type(error)), patch.object(
                    profile.subprocess, 'run', side_effect=error):
                self.assertTrue(all(value == {'diagnostic': 'unavailable'}
                                    for value in profile.collect().values()))

    def test_oversized_or_empty_output_is_unavailable(self):
        for output in ('x' * 4097, ''):
            with self.subTest(size=len(output)), patch.object(profile.subprocess, 'run',
                    return_value=subprocess.CompletedProcess([], 0, output)):
                self.assertTrue(all(value == {'diagnostic': 'unavailable'}
                                    for value in profile.collect().values()))
