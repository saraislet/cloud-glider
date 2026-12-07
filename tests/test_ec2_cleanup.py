import copy
import unittest
from unittest.mock import patch
import test_cleanup as fixtures


class Ec2CleanupTests(unittest.TestCase):
    request = fixtures.CleanupTests.request
    step = fixtures.CleanupTests.step

    def setUp(self):
        fixtures.CleanupTests.setUp(self)
        control = self.ddb.items[("CONTROL", "GLOBAL")]
        control.update(
            propagation_backend={"S": "ec2"},
            launch_template_id={"S": "lt-" + "a" * 17},
            launch_template_version={"S": "1"},
        )
        self.identifier = "i-" + "2" * 17
        self.instance = {
            "InstanceId": self.identifier,
            "State": {"Name": "running"},
            "ClientToken": "token",
            "Tags": [
                {"Key": k, "Value": v}
                for k, v in {
                    "bootstrap-request-id": "1", "project": "cloud-glider", "environment": "sandbox", "purpose": "generation-compute",
                    "propagation-backend": "ec2",
                    "aws:ec2launchtemplate:id": "lt-" + "a" * 17,
                    "aws:ec2launchtemplate:version": "1",
                }.items()
            ],
        }
        item = {
            **fixtures.controller.key("GEN#000001", "RESOURCE#" + self.identifier),
            "request_id": {"S": "1"},
            "instance_id": {"S": self.identifier},
            "client_token": {"S": "token"},
            "launch_template_id": control["launch_template_id"],
            "launch_template_version": {"S": "1"},
        }
        self.ddb.items[fixtures.MemoryDdb.identity(item)] = item
        self.ec2.get_paginator.side_effect = lambda operation: fixtures.Mock(
            paginate=lambda **kw: (
                [{"Reservations": [{"Instances": [copy.deepcopy(self.instance)]}]}]
                if operation == "describe_instances"
                and self.instance["State"]["Name"] != "terminated"
                else (
                    [{"Reservations": []}]
                    if operation == "describe_instances"
                    else [{"Volumes": []}]
                )
            )
        )
        self.ec2.describe_instances.side_effect = lambda **kw: {
            "Reservations": [{"Instances": [copy.deepcopy(self.instance)]}]
        }
        self.ec2.terminate_instances.side_effect = lambda **kw: self.instance.update(
            State={"Name": "shutting-down"}
        )

    def test_direct_cleanup_waits_for_exact_termination_and_preserves_cycle(self):
        self.step()
        self.ec2.terminate_instances.assert_called_once_with(
            InstanceIds=[self.identifier]
        )
        self.assertEqual(
            self.request["cleanup_instance_ids"], {"L": [{"S": self.identifier}]}
        )
        self.assertEqual(self.request["request_id"], {"S": "1"})
        self.step()
        self.ec2.terminate_instances.assert_called_once()
        self.assertEqual(self.request["cleanup_status"], {"S": "DELETING"})

    def test_unrecorded_successor_stops_all_deletion(self):
        del self.ddb.items[("GEN#000001", "RESOURCE#" + self.identifier)]
        with self.assertRaisesRegex(RuntimeError, "Unrecorded"):
            self.step()
        self.ec2.terminate_instances.assert_not_called()
        self.cfn.delete_stack.assert_not_called()
        self.assertEqual(self.request["cleanup_status"], {"S": "NEEDS_ATTENTION"})

    def test_stale_pin_stops_all_deletion(self):
        self.instance["Tags"][-1]["Value"] = "2"
        with self.assertRaisesRegex(RuntimeError, "ownership"):
            self.step()
        self.ec2.terminate_instances.assert_not_called()
        self.cfn.delete_stack.assert_not_called()

    def test_termination_failure_keeps_cycle_and_exact_inventory(self):
        self.ec2.terminate_instances.side_effect = RuntimeError('denied')
        with self.assertRaisesRegex(RuntimeError, 'denied'): self.step()
        self.assertEqual(self.request['cleanup_status'], {'S': 'NEEDS_ATTENTION'})
        self.assertEqual(self.request['request_id'], {'S': '1'})
        self.assertIn(('GEN#000001', 'RESOURCE#' + self.identifier), self.ddb.items)

    def test_foreign_project_or_stack_owned_instance_is_never_terminated(self):
        for extra in ({'Key': 'project', 'Value': 'other'}, {'Key': 'aws:cloudformation:stack-id', 'Value': 'legacy'}):
            self.instance['Tags'].append(extra)
            with self.assertRaisesRegex(RuntimeError, 'ownership'): self.step()
            self.ec2.terminate_instances.assert_not_called()
            self.instance['Tags'].pop()
            self.request['cleanup_status'] = {'S': 'QUIESCING'}

    def test_actual_termination_precedes_alarm_cleanup_and_cycle_reset(self):
        with patch('boto3.client') as client:
            client.return_value.get_paginator.return_value.paginate.return_value = [{'MetricAlarms': []}]
            client.return_value.describe_alarms.return_value = {'MetricAlarms': [], 'CompositeAlarms': []}
            self.step()
            client.assert_not_called()
            self.instance['State']['Name'] = 'terminated'
            self.ec2.get_paginator.side_effect = lambda operation: fixtures.Mock(paginate=lambda **kw:
                [{'Reservations': []}] if operation == 'describe_instances' else
                [{'Volumes': []}] if operation == 'describe_volumes' else [{'Snapshots': []}])
            self.step()
            self.assertEqual(self.request['cleanup_status'], {'S': 'COMPLETE'})
            self.assertEqual(self.request['request_id'], {'S': '2'})
            self.assertFalse(any(pk.startswith('GEN#') for pk, sk in self.ddb.items))

    def record(self):
        return self.ddb.items[("GEN#000001", "RESOURCE#" + self.identifier)]

    def empty_inventory(self):
        self.ec2.get_paginator.side_effect = lambda operation: fixtures.Mock(paginate=lambda **kw:
            [{'Reservations': []}] if operation == 'describe_instances' else
            [{'Volumes': []}] if operation == 'describe_volumes' else [{'Snapshots': []}])

    def test_cleanup_persists_termination_before_instance_disappears_between_reads(self):
        self.instance['State']['Name'] = 'terminated'
        self.empty_inventory()
        self.ec2.describe_instances.side_effect = [
            {'Reservations': [{'Instances': [copy.deepcopy(self.instance)]}]},
            {'Reservations': []}]
        with patch('boto3.client') as client:
            client.return_value.describe_alarms.return_value = {'MetricAlarms': [], 'CompositeAlarms': []}
            self.step()
        self.assertEqual(self.request['request_id'], {'S': '2'})
        self.ec2.terminate_instances.assert_not_called()
        puts = [entry['Put']['Item'] for tx in self.ddb.transactions for entry in tx if 'Put' in entry]
        self.assertTrue(any(item.get('termination_confirmed') == {'BOOL': True} for item in puts))

    def test_cleanup_receipt_survives_alarm_failure_and_ec2_expiry_on_retry(self):
        self.instance['State']['Name'] = 'terminated'
        self.empty_inventory()
        with patch('boto3.client') as client:
            client.return_value.describe_alarms.side_effect = RuntimeError('alarm read failed')
            with self.assertRaisesRegex(RuntimeError, 'alarm read failed'):
                self.step()
            saved = copy.deepcopy(self.record())
            self.assertEqual(saved['termination_confirmed'], {'BOOL': True})
            self.assertRegex(saved['termination_evidence_sha256']['S'], '^[a-f0-9]{64}$')
            self.assertTrue(saved['termination_observed_at']['S'])
            self.assertEqual(self.request['cleanup_status'], {'S': 'NEEDS_ATTENTION'})
            # An inspected resume can finish after EC2 stops returning the ID.
            self.request['cleanup_status'] = {'S': 'QUIESCING'}
            self.ec2.describe_instances.side_effect = None
            self.ec2.describe_instances.return_value = {'Reservations': []}
            client.return_value.describe_alarms.side_effect = None
            client.return_value.describe_alarms.return_value = {'MetricAlarms': [], 'CompositeAlarms': []}
            self.step()
        self.assertEqual(self.request['request_id'], {'S': '2'})
        self.ec2.terminate_instances.assert_not_called()

    def test_cleanup_records_instance_that_terminates_between_exact_reads(self):
        terminated = copy.deepcopy(self.instance)
        terminated['State']['Name'] = 'terminated'
        self.ec2.describe_instances.side_effect = [
            {'Reservations': [{'Instances': [copy.deepcopy(self.instance)]}]},
            {'Reservations': [{'Instances': [terminated]}]}]
        with patch('boto3.client') as client:
            client.return_value.describe_alarms.side_effect = RuntimeError('alarm read failed')
            with self.assertRaisesRegex(RuntimeError, 'alarm read failed'):
                self.step()
        self.assertEqual(self.record()['termination_confirmed'], {'BOOL': True})
        self.ec2.terminate_instances.assert_not_called()

    def test_terminated_foreign_instance_cannot_receive_a_receipt(self):
        self.instance['State']['Name'] = 'terminated'
        self.instance['ClientToken'] = 'foreign'
        with self.assertRaisesRegex(RuntimeError, 'ownership'):
            self.step()
        self.assertNotIn('termination_confirmed', self.record())
        self.ec2.terminate_instances.assert_not_called()

    def test_running_and_shutting_down_are_never_receipted(self):
        self.step()
        self.step()
        self.assertNotIn('termination_confirmed', self.record())

    def test_failed_receipt_write_does_not_advance_cleanup_or_delete_inventory(self):
        self.instance['State']['Name'] = 'terminated'
        self.empty_inventory()
        original = copy.deepcopy(self.record())
        with patch.object(self.ddb, 'transact_write_items', side_effect=RuntimeError('receipt denied')):
            with self.assertRaisesRegex(RuntimeError, 'receipt denied'):
                self.step()
        self.assertEqual(self.record(), original)
        self.assertEqual(self.request['cleanup_status'], {'S': 'NEEDS_ATTENTION'})
        self.assertEqual(self.request['request_id'], {'S': '1'})
        self.ec2.terminate_instances.assert_not_called()

    def test_receipt_write_is_cycle_fenced_and_preserves_first_observation(self):
        self.step()  # Close launch gates before recording physical termination.
        self.instance['State']['Name'] = 'terminated'
        record = copy.deepcopy(self.record())
        self.request['request_id'] = {'S': '2'}
        with self.assertRaisesRegex(RuntimeError, 'Stale cleanup'):
            fixtures.controller.record_cleanup_termination(self.ddb, self.env, '1', record, self.instance)
        self.assertNotIn('termination_confirmed', self.record())
        self.request['request_id'] = {'S': '1'}
        fixtures.controller.record_cleanup_termination(self.ddb, self.env, '1', record, self.instance)
        saved = copy.deepcopy(self.record())
        count = len(self.ddb.transactions)
        fixtures.controller.record_cleanup_termination(self.ddb, self.env, '1', record, self.instance)
        self.assertEqual(self.record(), saved)
        self.assertEqual(len(self.ddb.transactions), count)

    def test_concurrent_inventory_change_cannot_be_overwritten_by_receipt(self):
        self.step()
        record = copy.deepcopy(self.record())
        self.instance['State']['Name'] = 'terminated'
        self.record()['client_token'] = {'S': 'other'}
        with self.assertRaisesRegex(RuntimeError, 'conditional conflict'):
            fixtures.controller.record_cleanup_termination(self.ddb, self.env, '1', record, self.instance)
        self.assertNotIn('termination_confirmed', self.record())
        self.assertNotIn('termination_confirmed', record)

    def test_missing_exact_instance_is_not_termination_proof(self):
        self.ec2.describe_instances.side_effect = None
        self.ec2.describe_instances.return_value = {"Reservations": []}
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            self.step()
        self.ec2.terminate_instances.assert_not_called()
        self.assertEqual(self.request["request_id"], {"S": "1"})

    def test_missing_instance_with_exact_termination_receipt_is_settled(self):
        record = self.ddb.items[("GEN#000001", "RESOURCE#" + self.identifier)]
        record.update(termination_confirmed={"BOOL": True},
                      termination_observed_at={"S": "2026-10-07T01:34:57+00:00"},
                      termination_evidence_sha256={"S": "a" * 64})
        self.ec2.describe_instances.side_effect = None
        self.ec2.describe_instances.return_value = {"Reservations": []}
        control = self.ddb.items[("CONTROL", "GLOBAL")]
        self.assertIsNone(fixtures.controller.recorded_instance(
            self.ec2, self.identifier, record, control, "1"))
        for field in ("termination_confirmed", "termination_observed_at", "termination_evidence_sha256"):
            changed = copy.deepcopy(record)
            del changed[field]
            with self.assertRaisesRegex(RuntimeError, "ambiguous"):
                fixtures.controller.recorded_instance(self.ec2, self.identifier, changed, control, "1")
        with self.assertRaisesRegex(RuntimeError, "mismatched"):
            fixtures.controller.recorded_instance(self.ec2, self.identifier, record, control, "2")

    def test_receipt_never_masks_present_identity_mismatch_or_api_failure(self):
        record = self.ddb.items[("GEN#000001", "RESOURCE#" + self.identifier)]
        record.update(termination_confirmed={"BOOL": True}, termination_observed_at={"S": "now"},
                      termination_evidence_sha256={"S": "a" * 64})
        control = self.ddb.items[("CONTROL", "GLOBAL")]
        self.instance['ClientToken'] = 'foreign'
        with self.assertRaisesRegex(RuntimeError, "ownership"):
            fixtures.controller.recorded_instance(self.ec2, self.identifier, record, control, "1")
        from botocore.exceptions import ClientError
        for code in ('UnauthorizedOperation', 'RequestLimitExceeded'):
            self.ec2.describe_instances.side_effect = ClientError({'Error': {'Code': code}}, 'DescribeInstances')
            with self.assertRaises(ClientError):
                fixtures.controller.recorded_instance(self.ec2, self.identifier, record, control, "1")
        self.ec2.describe_instances.side_effect = ClientError({'Error': {'Code': 'InvalidInstanceID.NotFound'}}, 'DescribeInstances')
        self.assertIsNone(fixtures.controller.recorded_instance(self.ec2, self.identifier, record, control, "1"))
