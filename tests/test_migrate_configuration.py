import unittest
from unittest.mock import Mock

from bootstrap.handler import SplitControl, key
from scripts.migrate_configuration import CONFIGURATION_TABLE, cutover, manifests, split
from scripts.shared_ami_release import ACCOUNT, REGION, TABLE as AUDIT_TABLE, key as manifest_key


class ConfigurationMigrationTests(unittest.TestCase):
    def test_cutover_preserves_controls_and_checks_clean_lifecycle(self):
        control = {**key('CONTROL'), 'start_requested': {'BOOL': False},
                   'max_generation': {'N': '9'}, 'max_live_generations': {'N': '-1'},
                   'audit_table_name': {'S': AUDIT_TABLE}, 'approved_image_id': {'S': 'ami-example'}}
        state, config = split(control)
        merged = SplitControl(state, config)
        self.assertEqual({k: merged[k] for k in control}, control)
        self.assertNotIn('approved_image_id', state)
        self.assertNotIn('max_live_generations', config)
        transaction, target = cutover(control, key('CURRENT'), key('BOOTSTRAP', 'REQUEST'))
        self.assertEqual(target, config)
        self.assertEqual(transaction[1]['Put']['TableName'], CONFIGURATION_TABLE)
        self.assertEqual(len(transaction), 7)
        self.assertEqual(transaction[-1]['ConditionCheck']['Key'], key('LOCK', 'PROPAGATION'))
        with self.assertRaisesRegex(ValueError, 'Unclassified CONTROL fields'):
            split({**control, 'unreviewed': {'BOOL': True}})

    def test_release_manifest_is_copied_and_compared_before_source_delete(self):
        release_id = 'historical'
        values = dict(account=ACCOUNT, region=REGION, release_id=release_id,
                      source_commit='a' * 40, image_id='ami-' + 'b' * 17, daemon_sha256='c' * 64,
                      daemon_artifact_bucket='bucket', daemon_artifact_key='daemon.tar.gz',
                      daemon_artifact_version_id='version',
                      smoke_stack_id=f'arn:aws:cloudformation:{REGION}:{ACCOUNT}:stack/test/1')
        fields = {k: {'S': v} for k, v in values.items()}
        item = {**key('RELEASE', release_id), **fields}
        destination = {**manifest_key(release_id), **fields}
        ddb = Mock()
        ddb.get_paginator.return_value.paginate.return_value = [{'Items': [item]}]
        ddb.get_item.side_effect = [{}, {'Item': destination}]
        self.assertEqual(manifests(ddb, apply=True), 1)
        copy, delete = [call.kwargs['TransactItems'] for call in ddb.transact_write_items.call_args_list]
        self.assertEqual(copy[1]['Put']['Item'], destination)
        self.assertEqual(delete[0]['ConditionCheck']['Key'], manifest_key(release_id))
        self.assertEqual(delete[1]['Delete']['Key'], key('RELEASE', release_id))

        ddb.transact_write_items.reset_mock()
        ddb.get_item.side_effect = [{}, {}]
        with self.assertRaisesRegex(ValueError, 'differs after copy'):
            manifests(ddb, apply=True)
        self.assertEqual(ddb.transact_write_items.call_count, 1)
