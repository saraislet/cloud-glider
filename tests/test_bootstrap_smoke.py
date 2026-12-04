import tempfile
import unittest

from scripts.smoke_ec2_bootstrap import set_depth
from scripts.request_bootstrap import fingerprint, approval_matches
from test_control_release import FakeRelease


class RootSmokeTests(unittest.TestCase):
    def fixture(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        release = FakeRelease(directory.name)
        control = release.ddb.items[('CONTROL', 'GLOBAL')]
        control.update(configuration_inheritance={'BOOL': True}, propagation_backend={'S': 'ec2'}, max_generation={'N': '1'})
        control['control_sha256'] = {'S': fingerprint(control)}
        return release

    def test_bounded_depth_and_restoration_keep_one_approval_reference(self):
        release = self.fixture()
        original = release.snapshot()[0]
        for depth in (0, 1):
            set_depth(release, depth)
            control, _, _, request = release.snapshot()
            self.assertEqual(control['max_generation'], {'N': str(depth)})
            self.assertTrue(approval_matches(control, request))
            self.assertEqual(control['control_sha256'], original['control_sha256'])
            self.assertEqual(control['release_revision'], original['release_revision'])
            self.assertEqual(request['control_revision'], original['release_revision'])
            self.assertEqual(control['approved_image_id'], original['approved_image_id'])
            self.assertEqual(control['launch_template_version'], original['launch_template_version'])
            self.assertEqual(request['propagation_enabled'], {'BOOL': False})

    def test_running_or_incomplete_release_prevents_reconfiguration(self):
        release = self.fixture()
        release.ddb.items[('CONTROL', 'GLOBAL')]['release_status'] = {'S': 'UPDATING'}
        with self.assertRaisesRegex(ValueError, 'not READY'): set_depth(release, 0)
        release.ddb.items[('CURRENT', 'GLOBAL')]['status'] = {'S': 'CURRENT'}
        with self.assertRaisesRegex(ValueError, 'not idle'): set_depth(release, 0)
