import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from experiment_read_overlap import ExperimentalDaemon, make_candidate, fixtures


class ReadOverlapExperimentTests(unittest.TestCase):
    def test_reads_overlap_and_workers_finish_before_continuation(self):
        daemon, gateway, _ = make_candidate(ExperimentalDaemon)
        rendezvous = threading.Barrier(2, timeout=2)
        completed = []
        verify, describe, dry_run = (
            gateway.verify_launch_template, gateway.describe_instance, gateway.dry_run_instance
        )

        def template(control):
            rendezvous.wait()
            verify(control)
            completed.append("template")

        def instance(identifier):
            rendezvous.wait()
            result = describe(identifier)
            completed.append("instance")
            return result

        def continuation(spec):
            self.assertCountEqual(completed, ["template", "instance"])
            return dry_run(spec)

        gateway.verify_launch_template = template
        gateway.describe_instance = instance
        gateway.dry_run_instance = continuation
        proof = daemon.prove_functional_readiness(gateway.control, gateway.current)
        self.assertEqual(proof["continuation_status"], "DRY_RUN_PASSED")
        self.assertIs(daemon.gateway, gateway)

    def test_either_read_failure_or_missing_instance_blocks_proof_and_drains(self):
        for failure in ("template", "instance", "both", "missing"):
            with self.subTest(failure=failure):
                daemon, gateway, _ = make_candidate(ExperimentalDaemon)
                rendezvous = threading.Barrier(2, timeout=2)
                completed = []
                describe = gateway.describe_instance

                def template(control):
                    rendezvous.wait()
                    completed.append("template")
                    if failure in ("template", "both"):
                        raise fixtures.TransientFailure("template failed")

                def instance(identifier):
                    rendezvous.wait()
                    completed.append("instance")
                    if failure in ("instance", "both"):
                        raise fixtures.TransientFailure("instance failed")
                    return None if failure == "missing" else describe(identifier)

                gateway.verify_launch_template = template
                gateway.describe_instance = instance
                with self.assertRaises(fixtures.TransientFailure) as error:
                    daemon.prove_functional_readiness(gateway.control, gateway.current)
                if failure == "both":
                    self.assertEqual(str(error.exception), "template failed")
                self.assertCountEqual(completed, ["template", "instance"])
                self.assertIs(daemon.gateway, gateway)
                self.assertNotIn("dry-run", gateway.calls)
                for mutation in ("claim", "create", "handoff", "terminate", "acquire"):
                    self.assertNotIn(mutation, gateway.calls)

    def test_stop_or_hold_during_paired_reads_blocks_continuation(self):
        for hold in (False, True):
            with self.subTest(hold=hold):
                daemon, gateway, _ = make_candidate(ExperimentalDaemon)

                def template(control):
                    gateway.hold_active = hold
                    gateway.control["propagation_enabled"] = hold

                gateway.verify_launch_template = template
                with self.assertRaises(fixtures.TransientFailure):
                    daemon.prove_functional_readiness(gateway.control.copy(), gateway.current.copy())
                self.assertNotIn("dry-run", gateway.calls)

    def test_duplicate_probes_reread_both_sources(self):
        daemon, gateway, _ = make_candidate(ExperimentalDaemon)
        calls = []
        describe = gateway.describe_instance

        def instance(identifier):
            calls.append(identifier)
            return describe(identifier)

        gateway.describe_instance = instance
        for _ in range(2):
            daemon.prove_functional_readiness(gateway.control.copy(), gateway.current.copy())
        self.assertEqual(calls, [gateway.instance_id] * 2)
        self.assertEqual(gateway.calls.count("verify-template"), 2)
        self.assertEqual(gateway.calls.count("dry-run"), 2)
        self.assertNotIn("handoff", gateway.calls)

    def test_serial_default_preserves_read_order(self):
        daemon, gateway, _ = make_candidate(fixtures.Daemon)
        self.assertFalse(daemon.overlap_validation_reads)
        calls = []
        verify, describe = gateway.verify_launch_template, gateway.describe_instance
        def template(control):
            calls.append('template')
            return verify(control)
        def instance(identifier):
            calls.append('instance')
            return describe(identifier)
        gateway.verify_launch_template, gateway.describe_instance = template, instance
        daemon.verify_self()
        self.assertEqual(calls, ['template', 'instance'])

    def test_changed_parent_or_expiry_during_reads_blocks_proof(self):
        for change in ('parent', 'expiry', 'control'):
            with self.subTest(change=change):
                daemon, gateway, clock = make_candidate(ExperimentalDaemon)
                verify = gateway.verify_launch_template
                def template(control):
                    verify(control)
                    if change == 'parent':
                        gateway.current['instance_id'] = 'i-' + '3' * 17
                    elif change == 'expiry':
                        clock.sleep(16)
                    else:
                        gateway.control['max_generation'] += 1
                gateway.verify_launch_template = template
                with self.assertRaises(fixtures.TransientFailure):
                    daemon.prove_functional_readiness(gateway.control.copy(), gateway.current.copy())
                for mutation in ('claim', 'create', 'handoff', 'terminate', 'acquire'):
                    self.assertNotIn(mutation, gateway.calls)

    def test_transport_timeout_drains_other_read_before_raising(self):
        daemon, gateway, _ = make_candidate(ExperimentalDaemon)
        rendezvous = threading.Barrier(2, timeout=2)
        finished = threading.Event()
        def template(control):
            rendezvous.wait()
            finished.set()
        def instance(identifier):
            rendezvous.wait()
            raise fixtures.TransientFailure('AWS read timeout')
        gateway.verify_launch_template, gateway.describe_instance = template, instance
        with self.assertRaisesRegex(fixtures.TransientFailure, 'timeout'):
            daemon.verify_self()
        self.assertTrue(finished.is_set())
        self.assertNotIn('dry-run', gateway.calls)


if __name__ == "__main__":
    unittest.main()
