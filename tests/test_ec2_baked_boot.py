"""Exercise the actual launch-template script with a baked runtime fixture."""

import os
import importlib.util
from pathlib import Path
import re
import subprocess
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]


class Ec2BakedBootTests(unittest.TestCase):
    def boot(self, manifest=True, verifier_status=0, script_override=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "bin"
            binary.mkdir()
            for name, body in {
                "uname": "echo aarch64",
                "systemctl": 'echo "$*" >> "$CALL_LOG"',
                "aws": 'echo unexpected-download >> "$CALL_LOG"; exit 99',
                "tar": 'echo unexpected-extract >> "$CALL_LOG"; exit 99',
            }.items():
                path = binary / name
                path.write_text("#!/bin/bash\n" + body + "\n")
                path.chmod(0o755)
            image = root / "etc/cloud-glider/image.json"
            image.parent.mkdir(parents=True)
            if manifest:
                image.write_text("{}")
            python = root / "opt/cloud-glider/venv/bin/python"
            python.parent.mkdir(parents=True)
            python.write_text("#!/bin/sh\nexit 0\n")
            python.chmod(0o755)
            verifier = root / "usr/local/lib/cloud-glider/verify_image.py"
            verifier.parent.mkdir(parents=True)
            verifier.write_text(
                'import json,sys\nraw=json.load(open(sys.argv[2]))\nassert raw["propagation_backend"]=="ec2"\nassert raw["daemon_delivery_mode"]=="baked"\nassert "request_id" not in raw and "generation" not in raw\nsys.exit('
                + str(verifier_status)
                + ")\n"
            )
            script = textwrap.dedent(
                (ROOT / "cfn/launch-template.yaml")
                .read_text()
                .split("Fn::Base64: !Sub |\n", 1)[1]
                .split("\nOutputs:", 1)[0]
            )
            if script_override is not None:
                script = script_override
            script = re.sub(r"\$\{[^}]+\}", "fixture", script)
            for path in (
                "/etc/cloud-glider",
                "/opt/cloud-glider",
                "/var/lib/cloud-glider",
                "/usr/local/lib/cloud-glider",
            ):
                script = script.replace(path, str(root) + path)
            log = root / "calls"
            result = subprocess.run(
                ["bash"],
                input=script,
                text=True,
                capture_output=True,
                env={
                    **os.environ,
                    "PATH": str(binary) + ":" + os.environ["PATH"],
                    "CALL_LOG": str(log),
                },
            )
            return result, log.read_text() if log.exists() else ""

    def test_baked_startup_uses_existing_service_without_download_or_extract(self):
        result, calls = self.boot()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls.strip(), "start --no-block cloud-glider.service")

    def test_missing_or_failed_image_verification_never_starts_service(self):
        for manifest, status in ((False, 0), (True, 1)):
            with self.subTest(manifest=manifest, status=status):
                result, calls = self.boot(manifest, status)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, "")

    def test_early_hook_preserves_network_and_config_ordering(self):
        template = (ROOT / "cfn/launch-template.yaml").read_text()
        self.assertIn("#cloud-boothook\n            #!/bin/bash", template)
        self.assertLess(template.index("mv /etc/cloud-glider/bootstrap.json.pending"),
                        template.index("--context user_data"))
        unit = (ROOT / "ami/files/cloud-glider.service").read_text()
        self.assertIn("After=network-online.target cloud-init.service", unit)
        self.assertIn("Wants=network-online.target", unit)
        self.assertIn("--context service_pre", unit)
        self.assertIn('ExecStart=/opt/cloud-glider/bin/cloud-glider-go --config',unit)

    def test_actual_inherited_successor_hook_starts_only_after_verification(self):
        from test_family_daemon import family_config
        from cloud_glider.inherited import user_data
        script = user_data(family_config())
        self.assertTrue(script.startswith("#cloud-boothook\n#!/bin/bash"))
        result, calls = self.boot(script_override=script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls.strip(), "start --no-block cloud-glider.service")
        result, calls = self.boot(verifier_status=1, script_override=script)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, "")

    def test_actual_inherited_seed_hook_starts_only_after_verification(self):
        script = textwrap.dedent(
            (ROOT / "cfn/ec2-seed.yaml").read_text()
            .split("Fn::Base64: !Sub |\n", 1)[1]
            .split("\n        - !Ref AWS::NoValue", 1)[0]
        ).replace("${CycleConfiguration}", "{}")
        self.assertTrue(script.startswith("#cloud-boothook\n#!/bin/bash"))
        self.assertLess(script.index("mv /etc/cloud-glider/bootstrap.json.pending"),
                        script.index("--context user_data"))
        for manifest, status in ((True, 0), (False, 0), (True, 1)):
            with self.subTest(manifest=manifest, status=status):
                result, calls = self.boot(manifest, status, script)
                if manifest and not status:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(calls.strip(), "start --no-block cloud-glider.service")
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(calls, "")

class UserDataEntryTimingTests(unittest.TestCase):
    def test_valid_shell_marker_preserves_original_time_without_inventing_duration(self):
        spec = importlib.util.spec_from_file_location("verify_entry", ROOT / "ami/files/verify_image.py")
        verifier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(verifier)
        record = verifier.user_data_entry_record({"CLOUD_GLIDER_USER_DATA_UPTIME": "12.25",
                                                 "CLOUD_GLIDER_USER_DATA_EPOCH": "1700000000.5"})
        self.assertEqual(record["boot_elapsed_seconds"], 12.25)
        self.assertEqual(record["timestamp"], "2023-11-14T22:13:20.500000+00:00")
        self.assertNotIn("duration_seconds", record)
        for bad in ({}, {"CLOUD_GLIDER_USER_DATA_UPTIME": "nan", "CLOUD_GLIDER_USER_DATA_EPOCH": "1"},
                    {"CLOUD_GLIDER_USER_DATA_UPTIME": "-1", "CLOUD_GLIDER_USER_DATA_EPOCH": "1"}):
            self.assertIsNone(verifier.user_data_entry_record(bad))

    def test_entry_capture_precedes_configuration_and_verification(self):
        for path in ("cfn/launch-template.yaml", "cfn/generation.yaml", "cfn/ec2-seed.yaml",
                     "daemon/cloud_glider/inherited.py"):
            with self.subTest(path=path):
                script = (ROOT / path).read_text()
                marker = script.index("export CLOUD_GLIDER_USER_DATA_EPOCH=$EPOCHREALTIME")
                self.assertLess(marker, script.index('test "$(uname -m)"'))
                self.assertLess(marker, script.index("cat >/etc/cloud-glider/bootstrap.json"))
