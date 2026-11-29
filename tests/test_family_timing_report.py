import hashlib
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from family_timing_report import overhead, report


def fixture(hop=120, leaf_delay=0):
    records = []
    manifest = dict(request_id="1", root_submit_epoch_seconds=0, clock_error_seconds=0, instances={})
    levels = [["r"]]
    for depth in range(9):
        levels.append([p + digit for p in levels[-1] for digit in "01"])
    for depth, level in enumerate(levels):
        for path in level:
            manifest["instances"][path] = "i-" + path
            identity = dict(environment="test", generation=f"{depth:06}", request_id="1",
                            instance_id="i-" + path, boot_id=path, source_commit="test",
                            daemon_sha256="test", producer_id=path)
            at = 10 + depth * hop
            events = [(path, "ready", at - (1 if depth else 0))]
            for child in ([] if depth == 9 else [path + "0", path + "1"]):
                events.extend([(child, "launch_submit", at + 1),
                               (child, "launch_return", at + 2), (child, "accept", at + hop)])
            if depth == 9:
                events.append((path, "leaf", at + (leaf_delay if path.endswith("1") else 0)))
            digest = hashlib.sha256()
            for n, (target, phase, stamp) in enumerate(events, 1):
                row = dict(identity, event="family_milestone", node_path=target,
                           subject_instance_id="i-" + target, phase=phase, timestamp=stamp,
                           sequence=n, record_id=f"{path}:{n}")
                digest.update(json.dumps(row, separators=(",", ":"), sort_keys=True).encode() + b"\n")
                records.append(row)
            records.append(dict(identity, event="timing_collection_complete", complete=True,
                                dropped=0, upload_errors=0, accepted=n, uploaded=n,
                                sha256=digest.hexdigest()))
    return manifest, records


class ReportTests(unittest.TestCase):
    def test_full_tree_inclusive_limits_and_duplicates(self):
        manifest, rows = fixture(leaf_delay=1090)
        result = report(manifest, list(reversed(rows)) + rows[:1])
        self.assertEqual(result["nine_hops"]["observed"], 512)
        self.assertEqual(result["nine_hops"]["median"], 1080)
        self.assertEqual(result["branch_ratio"], 2)
        self.assertEqual(result["nine_hop_verdict"], "pass")
        self.assertEqual(result["end_to_end_verdict"], "pass")
        self.assertEqual(len(result["sibling_pairs"]), 511)
        self.assertEqual(result["generations"][9]["since_previous_seconds"], 120)

    def test_unknown_clock_missing_leaf_and_known_breach(self):
        manifest, rows = fixture(hop=121)
        rows = [r for r in rows if r["instance_id"] != "i-r111111111"]
        result = report(manifest, rows)
        self.assertEqual(result["nine_hop_verdict"], "fail")
        self.assertEqual(result["end_to_end_verdict"], "undetermined")
        manifest["clock_error_seconds"] = None
        self.assertEqual(report(manifest, rows)["nine_hop_verdict"], "undetermined")

    def test_independent_verdicts_and_clock_bound(self):
        manifest, rows = fixture(leaf_delay=1091)
        self.assertEqual(report(manifest, rows)["end_to_end_verdict"], "fail")
        manifest["clock_error_seconds"] = 1
        result = report(manifest, rows)
        self.assertEqual(result["end_to_end_verdict"], "undetermined")
        self.assertEqual(result["nine_hop_verdict"], "undetermined")

    def test_strict_overhead_limits(self):
        hops = {"r" + format(i, f"0{d}b"): 100 for d in range(1, 10) for i in range(2**d)}
        pair = dict(baseline=hops, instrumented=hops.copy())
        self.assertEqual(overhead([pair, pair])["verdict"], "pass")
        for p in sorted(hops)[:100]:
            pair["instrumented"][p] += 1
        self.assertEqual(overhead([pair, pair])["verdict"], "fail")
        for p in hops:
            hops[p] = 50
            pair["instrumented"][p] = 50.5
        self.assertEqual(overhead([pair, pair])["verdict"], "fail")
