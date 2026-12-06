import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from scripts.shared_ami_release import ACCOUNT, REGION, bind_change_sets, parameters, publish, resolve, validate


class Conflict(Exception):
    pass


class SharedReleaseTests(unittest.TestCase):
    def setUp(self):
        self.record = dict(account=ACCOUNT, region=REGION, release_id='test-build-1',
            source_commit='a'*40, image_id='ami-'+'b'*17, daemon_sha256='c'*64,
            daemon_artifact_bucket='bucket', daemon_artifact_key='daemon.tar.gz',
            daemon_artifact_version_id='version', smoke_stack_id=f'arn:aws:cloudformation:{REGION}:{ACCOUNT}:stack/test/1')
        self.ddb = Mock()
        self.ddb.exceptions = SimpleNamespace(ConditionalCheckFailedException=Conflict)
        self.ddb.get_item.return_value = {}

    def test_all_four_parameters_use_same_image(self):
        result = parameters(validate(self.record))
        self.assertEqual(len(result), 4)
        self.assertEqual({v['ParameterValue'] for v in result.values()}, {self.record['image_id']})
        self.assertEqual(result['cloud-glider-sandbox-launch-template']['ParameterKey'], 'ApprovedImageId')
        self.assertEqual(sum(p['ParameterKey']=='AllowedImageId' for p in result.values()), 3)

    def test_bind_four_change_sets_and_reject_conflicts(self):
        requests = [dict(StackName=name, Parameters=[
            dict(ParameterKey=param['ParameterKey'], UsePreviousValue=True),
            dict(ParameterKey='Unrelated', UsePreviousValue=True)])
            for name, param in parameters(self.record).items()]
        bound = bind_change_sets(self.record, requests)
        for original, result in zip(requests, bound):
            self.assertEqual(result['Parameters'][0]['ParameterValue'], self.record['image_id'])
            self.assertTrue(original['Parameters'][0]['UsePreviousValue'])
            self.assertEqual(original['Parameters'][1], result['Parameters'][1])
        with self.assertRaisesRegex(ValueError, 'each sandbox stack'):
            bind_change_sets(self.record, requests[:-1])
        requests[0]['Parameters'][0]['ParameterValue'] = 'another-image'
        with self.assertRaisesRegex(ValueError, 'Conflicting'):
            bind_change_sets(self.record, requests)

    def test_conditional_publication_and_retry(self):
        publish(self.ddb, self.record)
        request = self.ddb.put_item.call_args.kwargs
        self.assertEqual(request['TableName'], 'cloud-glider-sandbox-audit')
        self.assertEqual(request['Item']['PK'], {'S': 'AUDIT#RELEASE'})
        self.assertEqual(request['Item']['SK'], {'S': 'MANIFEST#test-build-1'})
        self.assertEqual(request['ConditionExpression'], 'attribute_not_exists(PK)')
        self.ddb.get_item.side_effect = lambda **kw: {'Item': request['Item']} if kw['TableName'].endswith('-audit') else {}
        self.ddb.put_item.side_effect = Conflict
        publish(self.ddb, self.record)
        self.assertTrue(self.ddb.get_item.call_args.kwargs['ConsistentRead'])
        with self.assertRaisesRegex(ValueError, 'already bound'):
            publish(self.ddb, dict(self.record, daemon_artifact_version_id='other'))

    def test_wrong_account_unversioned_or_missing_record(self):
        for invalid in [dict(self.record, account='000000000000'),
                        dict(self.record, daemon_artifact_version_id='null')]:
            with self.assertRaises(ValueError):
                publish(self.ddb, invalid)
        self.ddb.put_item.assert_not_called()
        self.ddb.get_item.return_value = {}
        with self.assertRaisesRegex(ValueError, 'Missing release'):
            resolve(self.ddb, 'test-build-1')

    def test_existing_state_manifest_keeps_its_identity(self):
        item = {**{k: {'S': v} for k, v in self.record.items()},
                'PK': {'S': 'RELEASE'}, 'SK': {'S': 'test-build-1'}}
        self.ddb.get_item.side_effect = lambda **kw: {'Item': item} if kw['TableName'].endswith('-state') else {}
        self.assertEqual(resolve(self.ddb, 'test-build-1'), self.record)
        with self.assertRaisesRegex(ValueError, 'already bound'):
            publish(self.ddb, dict(self.record, daemon_artifact_version_id='other'))
        self.ddb.put_item.assert_not_called()
