import copy
import unittest
from unittest.mock import Mock, patch

import test_cleanup as fixtures


class CleanupReconciliationTests(unittest.TestCase):
    # Run 54 CloudTrail recorded this token's rejection. The receipt below
    # models what the quota bookkeeping writer would have persisted.
    quota_path = 'r1111100'
    quota_token = 'cg-tree-304d3e12e9b85bd4b06dc9da3d72932d4e02b9e7'
    unknown_path = 'r1111101'
    unknown_token = 'cg-tree-lost-response-fixture'
    instance_id = 'i-' + '8' * 17

    request = fixtures.CleanupTests.request

    def setUp(self):
        fixtures.CleanupTests.setUp(self)
        self.controller = fixtures.controller
        self.request['request_id'] = {'S': '54'}
        self.ddb.items['CURRENT', 'GLOBAL']['request_id'] = {'S': '54'}
        self.control = self.ddb.items['CONTROL', 'GLOBAL']
        self.control.update(configuration_inheritance={'BOOL': True},
                            launch_template_id={'S': 'lt-' + 'a' * 17},
                            launch_template_version={'S': '42'})
        self.results = {}
        self.lookups = []
        self.ec2.get_paginator.side_effect = lambda operation: Mock(
            paginate=lambda **kw: self.pages(operation, kw))
        self.addCleanup(self.ec2.run_instances.assert_not_called)

    def pages(self, operation, options):
        if operation == 'describe_instances':
            filter_ = options['Filters'][0]
            instances = []
            if filter_['Name'] == 'client-token':
                self.assertEqual(self.request['bootstrap_requested'], {'BOOL': False})
                self.assertEqual(self.request['propagation_enabled'], {'BOOL': False})
                token, = filter_['Values']
                self.lookups.append(token)
                instances = self.results.get(token, [])
            return [{'Reservations': [{'Instances': copy.deepcopy(instances)}]}]
        return [{'Volumes': []}] if operation == 'describe_volumes' else [{'Snapshots': []}]

    def submission(self, path, token, **fields):
        row = {**self.controller.key('GEN#' + path, 'SUBMISSION'),
               'request_id': {'S': '54'}, 'token': {'S': token}, 'settled': {'BOOL': False}, **fields}
        self.ddb.items['GEN#' + path, 'SUBMISSION'] = row
        return row

    def quota_receipt(self):
        self.submission(self.quota_path, self.quota_token, settled={'BOOL': True},
                        launch_rejected={'BOOL': True}, launch_rejection_code={'S': 'VcpuLimitExceeded'})

    def instance(self, path, token):
        tags = {'project': 'cloud-glider', 'environment': 'sandbox', 'purpose': 'generation-compute',
                'bootstrap-request-id': '54', 'propagation-backend': 'ec2', 'node-path': path,
                'aws:ec2launchtemplate:id': 'lt-' + 'a' * 17, 'aws:ec2launchtemplate:version': '42'}
        return {'InstanceId': self.instance_id, 'ClientToken': token, 'State': {'Name': 'running'},
                'Tags': [{'Key': name, 'Value': value} for name, value in tags.items()]}

    def step(self, now=100, event=None):
        with patch.object(self.controller.time, 'time', return_value=now):
            self.controller.cleanup_step(event or copy.deepcopy(self.request), self.ddb, self.ec2, self.env)

    def test_run_54_rejection_without_durable_receipt_stays_unknown(self):
        self.submission(self.quota_path, self.quota_token)
        self.step()
        self.assertEqual(self.request['cleanup_status'], {'S': 'QUIESCING'})
        with self.assertRaisesRegex(RuntimeError, 'no EC2 instance or definitive rejection'):
            self.step(280)
        self.assertIn(self.quota_path, self.request['cleanup_error']['S'])
        self.assertIn(self.quota_token, self.request['cleanup_error']['S'])
        self.assertEqual(self.request['cleanup_status'], {'S': 'NEEDS_ATTENTION'})
        self.ec2.terminate_instances.assert_not_called()

    def test_run_54_receipt_aborts_only_its_token_and_sibling_can_recover(self):
        self.quota_receipt()
        self.submission(self.unknown_path, self.unknown_token)
        self.step()
        rejection_key = ('GEN#' + self.quota_path, 'SUBMISSION')
        unknown_key = ('GEN#' + self.unknown_path, 'SUBMISSION')
        self.assertEqual(self.ddb.items[rejection_key]['aborted'], {'BOOL': True})
        self.assertEqual(self.ddb.items[rejection_key]['launch_rejection_code'], {'S': 'VcpuLimitExceeded'})
        self.assertEqual(self.ddb.items[unknown_key]['settled'], {'BOOL': False})
        self.ec2.terminate_instances.assert_not_called()

        instance = self.instance(self.unknown_path, self.unknown_token)
        self.results[self.unknown_token] = [instance]
        described = copy.deepcopy(instance)
        self.ec2.describe_instances.side_effect = lambda **kw: {'Reservations': [{'Instances': [described]}]}
        self.ec2.terminate_instances.side_effect = lambda **kw: described.update(State={'Name': 'shutting-down'})
        self.step(160)
        self.step(161)  # Duplicate stream delivery reuses the recorded inventory.
        inventory_key = (unknown_key[0], 'RESOURCE#' + self.instance_id)
        self.assertEqual(self.ddb.items[inventory_key]['client_token'], {'S': self.unknown_token})
        self.assertEqual(self.ddb.items[unknown_key]['instance_id'], {'S': self.instance_id})
        self.assertEqual(self.ddb.items[unknown_key]['settled'], {'BOOL': True})
        settlement, = [tx for tx in self.ddb.transactions if any(
            'Put' in op and fixtures.MemoryDdb.identity(op['Put']['Item']) == unknown_key for op in tx)]
        self.assertTrue(any('Put' in op and fixtures.MemoryDdb.identity(op['Put']['Item']) == inventory_key
                            for op in settlement))
        self.assertEqual(self.lookups, [self.quota_token, self.unknown_token, self.unknown_token])
        self.ec2.terminate_instances.assert_called_once_with(InstanceIds=[self.instance_id])
        described['State']['Name'] = 'terminated'
        with patch('boto3.client') as cloudwatch:
            cloudwatch.return_value.describe_alarms.return_value = {}
            self.step(220)
        self.assertEqual(self.request['request_id'], {'S': '55'})
        self.assertEqual(self.request['cleanup_status'], {'S': 'COMPLETE'})

    def test_quota_receipt_alone_can_complete_cleanup(self):
        self.quota_receipt()
        self.step()
        self.assertEqual(self.request['request_id'], {'S': '55'})
        self.assertEqual(self.request['cleanup_status'], {'S': 'COMPLETE'})

    def test_conflicting_results_retry_then_report_reason(self):
        for case in ('duplicate', 'wrong node', 'wrong template', 'wrong run', 'wrong token', 'quota conflict'):
            with self.subTest(case=case):
                self.setUp()
                path, token = self.unknown_path, self.unknown_token
                if case == 'quota conflict':
                    path, token = self.quota_path, self.quota_token
                    self.quota_receipt()
                else:
                    self.submission(path, token)
                instance = self.instance(path, token)
                self.results[token] = [instance]
                expected = 'identity or pinned launch template'
                if case == 'duplicate':
                    self.results[token].append({**instance, 'InstanceId': 'i-' + '9' * 17})
                    expected = 'multiple EC2 instances'
                elif case == 'wrong node':
                    instance['Tags'][5]['Value'] = 'r0'
                elif case == 'wrong template':
                    instance['Tags'][-1]['Value'] = '43'
                elif case == 'wrong run':
                    instance['Tags'][3]['Value'] = '53'
                elif case == 'wrong token':
                    instance['ClientToken'] = 'other-token'
                else:
                    expected = 'conflicts with recorded submission outcome'
                self.step()
                self.assertEqual(self.request['cleanup_status'], {'S': 'QUIESCING'})
                with self.assertRaisesRegex(RuntimeError, expected):
                    self.step(280)
                error = self.request['cleanup_error']['S']
                self.assertIn(path, error)
                self.assertIn(token, error)
                self.assertNotIn(('GEN#' + path, 'RESOURCE#' + self.instance_id), self.ddb.items)
                self.ec2.terminate_instances.assert_not_called()

    def test_stale_run_delivery_cannot_read_ec2_or_write_inventory(self):
        self.submission(self.unknown_path, self.unknown_token)
        event = copy.deepcopy(self.request)
        event['request_id'] = {'S': '53'}
        self.step(event=event)
        self.assertEqual(self.ddb.transactions, [])
        self.ec2.get_paginator.assert_not_called()
        self.assertEqual(self.request['propagation_enabled'], {'BOOL': True})

    def test_overlapping_delivery_loses_transaction_fence(self):
        self.submission(self.unknown_path, self.unknown_token)
        self.step()
        instance = self.instance(self.unknown_path, self.unknown_token)
        self.results[self.unknown_token] = [instance]
        state = self.ddb.items['GEN#' + self.unknown_path, 'SUBMISSION']
        args = (self.ddb, self.ec2, self.env, self.control)
        prior_request, prior_submission = copy.deepcopy(self.request), copy.deepcopy(state)
        self.assertIsNone(self.controller.cleanup_submission(
            *args, copy.deepcopy(prior_request), [state], state))
        self.assertIn('fence changed', self.controller.cleanup_submission(
            *args, prior_request, [prior_submission], prior_submission))
        self.assertEqual(len(self.ddb.transactions), 1)

    def test_root_claim_recovery_atomically_releases_lock(self):
        self.request['status'] = {'S': 'CREATING'}
        token = 'cg-root-lost-response-fixture'
        lock = {**self.controller.key('LOCK', 'PROVISIONING'), 'request_id': {'S': '54'},
                'token': {'S': 'bootstrap-54'}, 'client_token': {'S': token}}
        self.ddb.items['LOCK', 'PROVISIONING'] = lock
        instance = self.instance('r', token)
        self.results[token] = [instance]
        self.ec2.describe_instances.return_value = {'Reservations': [{'Instances': [instance]}]}
        self.step()
        self.assertNotIn(('LOCK', 'PROVISIONING'), self.ddb.items)
        self.assertEqual(self.request['instance_id'], {'S': self.instance_id})
        recovery, = [transaction for transaction in self.ddb.transactions if any(
            op.get('Delete', {}).get('Key') == self.controller.key('LOCK', 'PROVISIONING') for op in transaction)]
        self.assertEqual(len(recovery), 3)
        self.ec2.terminate_instances.assert_called_once_with(InstanceIds=[self.instance_id])
