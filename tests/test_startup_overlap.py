import json
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock
import test_family_sdk as family_fixtures
from cloud_glider.errors import TransientFailure

@unittest.skipIf(family_fixtures.boto3 is None, "SDK dependencies required")
class FamilyOverlapTests(unittest.TestCase):
    def setUp(self):
        fixture = family_fixtures.FamilySdkTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.cfg, self.gateway = fixture.cfg, fixture.gateway

    def test_independent_reads_join_before_identity(self):
        for failure in (None, "template", "instance", "both", "missing"):
            with self.subTest(failure=failure):
                self.gateway.overlap_validation_reads = True
                barrier = threading.Barrier(2, timeout=2)
                completed = []
                def template(control):
                    barrier.wait()
                    completed.append("template")
                    if failure in ("template", "both"):
                        raise TransientFailure("template failed")
                def instance(identifier):
                    self.assertEqual(identifier, self.cfg.instance_id)
                    barrier.wait()
                    completed.append("instance")
                    if failure in ("instance", "both"):
                        raise TransientFailure("instance failed")
                    return None if failure == "missing" else {"InstanceId": identifier}
                def verify(value, specification):
                    self.assertCountEqual(completed, ["template", "instance"])
                self.gateway.verify_launch_template = template
                self.gateway.describe_instance = instance
                self.gateway.verify_instance = Mock(side_effect=verify)
                if failure:
                    with self.assertRaises(TransientFailure) as exc:
                        self.gateway.verify_family_self()
                    if failure == "both":
                        self.assertEqual(str(exc.exception), "template failed")
                    self.gateway.verify_instance.assert_not_called()
                else:
                    self.gateway.verify_family_self()
                    self.gateway.verify_instance.assert_called_once()
                self.assertCountEqual(completed, ["template", "instance"])

    def test_serial_default_and_repeated_validation_are_fresh(self):
        self.assertFalse(self.gateway.overlap_validation_reads)
        calls = []
        self.gateway.verify_launch_template = lambda control: calls.append("template")
        self.gateway.describe_instance = lambda identifier: calls.append(identifier) or {"id": identifier}
        self.gateway.verify_instance = lambda *args: calls.append("identity")
        for _ in range(2):
            self.gateway.verify_family_self()
        self.assertEqual(calls, ["template", self.cfg.instance_id, "identity"] * 2)

class StartupImportTests(unittest.TestCase):
    def test_ec2_family_imports_do_not_load_legacy_backend(self):
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run([sys.executable, "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import cloud_glider.ec2_daemon, cloud_glider.family_sdk, cloud_glider.family_daemon; assert 'cloud_glider.daemon' not in sys.modules; assert 'cloud_glider.aws_sdk' not in sys.modules",
            str(root / "daemon")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
