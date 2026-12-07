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
                self.assertEqual(set(names),{'bin/cloud-glider-go','bin/cloud-glider-boot'})
                for name in names:
                    self.assertEqual(archive.getmember(name).mode,0o755)
                    native=archive.extractfile(name).read()
                    self.assertEqual(native[:4],b'\x7fELF')
                    self.assertEqual(int.from_bytes(native[18:20],'little'),183)

    def test_archive_contains_no_python_runtime_or_source(self):
        with tempfile.TemporaryDirectory() as directory:
            artifact=Path(directory)/'daemon.tar.gz'
            result=build_daemon_artifact.build(artifact)
            with tarfile.open(artifact) as archive:
                self.assertTrue(all(not name.endswith(('.py','.pyc')) and 'venv' not in name for name in archive.getnames()))
            self.assertIn('boot_binary',result)


if __name__ == "__main__":
    unittest.main()
