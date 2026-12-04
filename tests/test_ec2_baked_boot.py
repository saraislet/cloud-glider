"""Current native startup contract; legacy Python helpers remain reference tests."""
import json
from pathlib import Path
import re
import textwrap
import unittest
from scripts.startup_data import startup_config
ROOT=Path(__file__).resolve().parents[1]

def literal(name):
    text=(ROOT/name).read_text().split('Fn::Base64: !Sub |\n',1)[1]
    text=text.split('\nOutputs:',1)[0].split('\n        - !Ref AWS::NoValue',1)[0]
    text=textwrap.dedent(text).replace('${CycleConfiguration}','{}')
    return re.sub(r'\$\{[^}]+\}','fixture',text)

class Ec2BakedBootTests(unittest.TestCase):
    def test_root_startup_contains_only_versioned_configuration(self):
        data=literal('cfn/launch-template.yaml');payload=json.loads(data)
        self.assertEqual(payload['schema_version'],'go-bootstrap-v1')
        config=startup_config(data)
        self.assertEqual(config['propagation_backend'],'ec2')
        self.assertEqual(config['daemon_delivery_mode'],'baked')
        self.assertNotIn('instance_id',config)
        self.assertNotIn('generation',config)
        self.assertNotIn('python',data)
        self.assertNotIn('#!',data)
    def test_seed_startup_preserves_inherited_envelope(self):
        config=startup_config(literal('cfn/ec2-seed.yaml'))
        self.assertEqual(config['inherited_configuration'],{})
        self.assertEqual(config['daemon_delivery_mode'],'baked')
    def test_network_and_verification_precede_native_workload(self):
        unit=(ROOT/'ami/files/cloud-glider.service').read_text()
        boot=(ROOT/'ami/files/cloud-glider-bootstrap.service').read_text()
        self.assertIn('After=network-online.target',unit)
        self.assertIn('After=network-online.target',boot)
        self.assertIn('--bootstrap',boot)
        self.assertIn('--context service_pre',unit)
        self.assertLess(unit.index('ExecStartPre='),unit.index('ExecStart='))
        self.assertIn('ExecStart=/opt/cloud-glider/bin/cloud-glider-go',unit)
        self.assertNotIn('python',unit+boot)
        self.assertNotIn('cloud-init.service',unit+boot)
    def test_unknown_schema_is_rejected(self):
        for value in ('{}','{"schema_version":"unknown","config":{}}','{"schema_version":"go-bootstrap-v1","config":[],"extra":true}'):
            with self.assertRaises((ValueError,KeyError,IndexError)):
                startup_config(value)
    def test_smoke_is_native_data_with_no_instance_profile(self):
        text=(ROOT/'cfn/ami-smoke-test.yaml').read_text()
        self.assertIn('go-smoke-v1',text)
        self.assertNotIn('IamInstanceProfile',text)
        self.assertNotIn('python',text)
