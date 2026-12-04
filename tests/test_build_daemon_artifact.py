import hashlib
import json
import importlib.util
import tarfile
import tempfile
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "scripts" / "build_daemon_artifact.py"
SPEC = importlib.util.spec_from_file_location("build_daemon_artifact", MODULE_PATH)
build_daemon_artifact = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(build_daemon_artifact)


class BuildDaemonArtifactTests(unittest.TestCase):
    def test_cli_stdout_is_a_json_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            result=subprocess.run([sys.executable,str(MODULE_PATH),'--output',str(Path(directory)/'daemon.tar.gz')],capture_output=True,text=True,check=True)
            receipt=json.loads(result.stdout)
            self.assertEqual(receipt['go_binary']['module_verification'],'all modules verified')
    def test_build_is_deterministic_and_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "first.tar.gz"
            second = Path(directory) / "second.tar.gz"
            first_result = build_daemon_artifact.build(first)
            second_result = build_daemon_artifact.build(second)
            self.assertEqual(first.read_bytes(), second.read_bytes())
            self.assertEqual(first_result["sha256"], hashlib.sha256(first.read_bytes()).hexdigest())
            self.assertEqual(first_result["sha256"], second_result["sha256"])
            with tarfile.open(first, "r:gz") as archive:
                names = archive.getnames()
                self.assertIn("bin/cloud-glider", names)
                self.assertIn('bin/cloud-glider-go', names)
                self.assertEqual(archive.getmember('bin/cloud-glider-go').mode, 0o755)
                native=archive.extractfile('bin/cloud-glider-go').read()
                self.assertEqual(native[:4], b'\x7fELF')
                self.assertEqual(int.from_bytes(native[18:20],'little'),183)
                self.assertIn("cloud_glider/daemon.py", names)
                self.assertIn("cloud_glider/aws_sdk.py", names)
                self.assertIn("cloud_glider/timing.py", names)
                self.assertNotIn("cloud_glider/aws_cli.py", names)
                self.assertEqual(archive.extractfile("requirements.txt").read(),
                                 (ROOT / "daemon/requirements.txt").read_bytes())
                self.assertEqual(archive.getmember("bin/cloud-glider").mode, 0o755)

    @unittest.skipUnless(importlib.util.find_spec("boto3"), "requires daemon SDK dependencies")
    def test_packaged_entrypoint_imports_timing_module(self):
        with tempfile.TemporaryDirectory() as directory:
            artifact = Path(directory) / "daemon.tar.gz"
            build_daemon_artifact.build(artifact)
            with tarfile.open(artifact) as archive:
                archive.extractall(Path(directory) / "release", filter="data")
            result = subprocess.run(
                [sys.executable, str(Path(directory) / "release/bin/cloud-glider"), "--help"],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn('"phase": "runtime_imports"', result.stdout)


if __name__ == "__main__":
    unittest.main()
