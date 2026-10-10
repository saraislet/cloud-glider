#!/usr/bin/env python3
"""Local-only experiment for production validation-read overlap.

No AWS clients are constructed. Serial remains the production default. The
experiment calls the real daemon methods against tests/test_ec2_daemon fixtures.
"""

import argparse
import json
import math
from pathlib import Path
import statistics
import sys
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import test_ec2_daemon as fixtures


class ExperimentalDaemon(fixtures.Daemon):
    """Exercise the production opt-in helper against local fake gateways."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, overlap_validation_reads=True, **kwargs)


def make_candidate(daemon_type):
    cfg = fixtures.config(
        generation="000001", instance_id=fixtures.CHILD,
        predecessor_instance_id=fixtures.CURRENT, handoff_token="candidate-token",
    )
    clock = fixtures.FakeClock()
    gateway = fixtures.FakeGateway(cfg, clock)
    gateway.current.update(generation="000000", instance_id=fixtures.CURRENT)
    daemon = daemon_type(cfg, gateway, clock=clock, sleep=clock.sleep,
                         logger=lambda _: None, timing_clock=clock)
    return daemon, gateway, clock


def benchmark(samples, template_ms, instance_ms):
    results = {}
    for mode, daemon_type in (("serial", fixtures.Daemon),
                              ("overlap", ExperimentalDaemon)):
        durations = []
        for _ in range(samples):
            daemon, gateway, _ = make_candidate(daemon_type)
            verify = gateway.verify_launch_template
            describe = gateway.describe_instance

            def delayed_template(control):
                time.sleep(template_ms / 1000)
                return verify(control)

            def delayed_instance(identifier):
                time.sleep(instance_ms / 1000)
                return describe(identifier)

            gateway.verify_launch_template = delayed_template
            gateway.describe_instance = delayed_instance
            start = time.perf_counter()
            daemon.prove_functional_readiness(gateway.control.copy(), gateway.current.copy())
            durations.append(1000 * (time.perf_counter() - start))
        results[mode] = {"samples": samples, "mean_ms": statistics.mean(durations),
                         "median_ms": statistics.median(durations)}
    return {"kind": "synthetic local latency; not a live speedup",
            "injected_template_ms": template_ms, "injected_instance_ms": instance_ms,
            "results": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--template-ms", type=float, default=80)
    parser.add_argument("--instance-ms", type=float, default=50)
    parser.add_argument("--safety-suite", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.samples <= 100:
        parser.error("samples must be between 1 and 100")
    if any(not math.isfinite(delay) or not 0 <= delay <= 1000
           for delay in (args.template_ms, args.instance_ms)):
        parser.error("delays must be finite and between 0 and 1000 ms")
    if args.safety_suite:
        with patch.object(fixtures, "Daemon", ExperimentalDaemon):
            suite = unittest.defaultTestLoader.loadTestsFromTestCase(fixtures.DaemonTests)
            if not unittest.TextTestRunner(verbosity=1).run(suite).wasSuccessful():
                return 1
    print(json.dumps(benchmark(args.samples, args.template_ms, args.instance_ms), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
