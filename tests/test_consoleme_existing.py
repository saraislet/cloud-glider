"""Run the vendored personal diagnostics regressions in the repository's CI suite."""
import importlib.util
from pathlib import Path
import unittest


def load_tests(loader, tests, pattern):
    root=Path(__file__).resolve().parents[1]/'consoleme'
    suite=unittest.TestSuite()
    for name in ['test_run_diagnostics','test_recent_errors']:
        spec=importlib.util.spec_from_file_location('consoleme_'+name,root/(name+'.py'))
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        suite.addTests(loader.loadTestsFromModule(module))
    return suite
