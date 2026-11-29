#!/usr/bin/env python3
"""Analyze archived family timing records. Reads local JSON only."""
import argparse
from datetime import datetime
from collections import defaultdict
import json
import math
from pathlib import Path
import statistics

try:
    from .verify_timing_collection import validate
except ImportError:  # direct script invocation
    from verify_timing_collection import validate


def number(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("expected a finite nonnegative measurement")
    return value


def summary(values, expected):
    result = {"observed": len(values), "expected": expected}
    if values:
        fastest = min(values, key=values.get)
        slowest = max(values, key=values.get)
        result.update(fastest=values[fastest], fastest_path=fastest,
                      median=statistics.median(values.values()),
                      slowest=values[slowest], slowest_path=slowest)
    return result


def report(manifest, records):
    levels = [["r"]]
    for _ in range(9):
        levels.append([p + digit for p in levels[-1] for digit in "01"])
    paths = {p for level in levels for p in level}
    inventory = manifest["instances"]  # independently observed path -> instance
    reverse = {instance: path for path, instance in inventory.items()}
    if len(reverse) != len(inventory) or inventory.keys() - paths:
        raise ValueError("invalid family inventory")
    for instance in reverse:
        if not isinstance(instance, str) or not instance:
            raise ValueError("invalid instance identity")
    root_start = manifest.get("root_submit_epoch_seconds")
    if root_start is not None:
        number(root_start)
    skew = manifest.get("clock_error_seconds")
    if skew is not None:
        number(skew)
    by_instance = defaultdict(list)
    for row in records:
        instance = row["instance_id"]
        if (row["request_id"] != manifest["request_id"] or instance not in reverse
                or int(row["generation"]) != len(reverse[instance]) - 1):
            raise ValueError("record outside selected run or inventory")
        by_instance[instance].append(row)

    points = defaultdict(dict)
    stages = defaultdict(lambda: defaultdict(list))
    collection_errors = {}
    drops = {}
    seen = {}
    for instance, rows in by_instance.items():
        path = reverse[instance]
        try:
            validate(rows, require_boot=False)
        except ValueError as exc:
            if str(exc) not in {"IncompleteTimingCollection", "MissingTimingRecords"}:
                raise
            collection_errors[path] = str(exc)
        markers = {}
        for row in rows:
            event = row["event"]
            if event == "timing_collection_complete":
                markers[row["producer_id"]] = row["dropped"]
                continue
            key = row["record_id"]
            if key in seen:
                if row != seen[key]:
                    raise ValueError("conflicting duplicate " + key)
                continue
            seen[key] = row
            if event == "family_milestone":
                target, phase = row["node_path"], row["phase"]
                if phase not in {"accept", "launch_return", "launch_submit", "leaf", "ready"}:
                    raise ValueError("unknown milestone")
                emitter = target[:-1] if phase in {"accept", "launch_return", "launch_submit"} else target
                if (target not in paths or path != emitter or
                        (phase != "launch_submit" and row["subject_instance_id"] != inventory.get(target))):
                    raise ValueError("milestone identity mismatch")
                timestamp = number(row["timestamp"])
                points[target][phase] = min(points[target].get(phase, timestamp), timestamp)
            elif event == "boot_timing" and row.get("phase") == "entrypoint_started":
                stamp = datetime.fromisoformat(row["timestamp"]).timestamp()
                points[path]["entry"] = min(points[path].get("entry", stamp), stamp)
            elif "duration_seconds" in row:
                if (event == "boot_timing" and row.get("phase") == "baked_image_verification"
                        and row.get("boot_context") == "user_data"):
                    finish = datetime.fromisoformat(row["timestamp"]).timestamp()
                    stamp = finish - number(row["duration_seconds"])
                    points[path]["verifier"] = min(points[path].get("verifier", stamp), stamp)
                name = (row["service"] + "." + row["operation"] if event == "api_timing"
                        else row.get("phase", event))
                if row.get("boot_context"):
                    name += "." + row["boot_context"]
                stages[name][path].append(number(row["duration_seconds"]))
        drops[path] = sum(markers.values()) if markers else None

    def interval(start, end):
        if start is None or end is None or start > end:
            return None
        return end - start

    hops, totals, ends, generations, siblings = {}, {}, {}, [], {}
    previous = None
    for depth, level in enumerate(levels):
        boundaries = {}
        for path in level:
            point = points[path]
            if not depth and root_start is not None:
                point["launch_submit"] = root_start
            end = point.get("accept" if depth else "ready")
            if end is not None:
                boundaries[path] = end
            if depth:
                parent = path[:-1]
                start = points[parent].get("ready" if depth == 1 else "accept")
                hop = interval(start, end)
                if hop is not None:
                    hops[path] = hop
                if path.endswith("1"):
                    pair = {}
                    left = points[parent + "0"]
                    for metric, a, b in [
                        ("launch_skew", left.get("launch_submit"), point.get("launch_submit")),
                        ("acceptance_gap", left.get("accept"), end),
                        ("launch_to_ready", interval(left.get("launch_submit"), left.get("ready")),
                         interval(point.get("launch_submit"), point.get("ready"))),
                        ("ready_to_accept", interval(left.get("ready"), left.get("accept")),
                         interval(point.get("ready"), end))]:
                        if a is not None and b is not None:
                            pair[metric] = abs(a - b)
                    siblings[parent] = pair
            for name, start, finish in [
                    ("launch_to_verifier", "launch_submit", "verifier"),
                    ("verifier_to_entry", "verifier", "entry"),
                    ("entry_to_ready", "entry", "ready"),
                    ("launch_to_return", "launch_submit", "launch_return"),
                    ("launch_to_ready", "launch_submit", "ready"),
                    ("ready_to_accept", "ready", "accept"),
                    ("accept_to_leaf", "accept", "leaf")]:
                elapsed = interval(point.get(start), point.get(finish))
                if elapsed is not None:
                    stages[name][path].append(elapsed)
            if depth == 9:
                branch = [path[:i] for i in range(2, 11)]
                if all(p in hops for p in branch):
                    totals[path] = sum(hops[p] for p in branch)
                elapsed = interval(root_start, point.get("leaf"))
                if elapsed is not None and elapsed > 0:
                    ends[path] = elapsed
        complete = max(boundaries.values()) if len(boundaries) == len(level) else None
        pairs = levels[depth - 1] if depth else []
        generations.append(dict(generation=depth, observed=len(boundaries), expected=len(level),
            first=min(boundaries.values(), default=None), completion=complete,
            since_previous_seconds=interval(previous, complete),
            hops=summary({p: hops[p] for p in level if p in hops}, len(level) if depth else 0),
            sibling_gaps={k: summary({p: siblings[p][k] for p in pairs if k in siblings[p]}, len(pairs))
                for k in ("launch_skew", "acceptance_gap", "launch_to_ready", "ready_to_accept")},
            stages={k: summary({p: statistics.median(v[p]) for p in level if p in v}, len(level))
                    for k, v in stages.items() if any(p in v for p in level)}))
        expected_stages = ["launch_to_verifier", "verifier_to_entry", "entry_to_ready",
                           "runtime_imports", "ec2_runtime_imports", "sdk_initialization",
                           "baked_image_verification.user_data", "baked_image_verification.service_pre",
                           "launch_to_ready"]
        if depth:
            expected_stages.extend(["ready_to_accept", "launch_to_return"])
        if depth == 9:
            expected_stages.append("accept_to_leaf")
        for stage in expected_stages:
            generations[-1]["stages"].setdefault(stage, summary({}, len(level)))
        for stage, stats in generations[-1]["stages"].items():
            stats["samples"] = sum(len(stages[stage][p]) for p in level if p in stages[stage])
        previous = complete

    verified = len(by_instance) == len(paths) and not collection_errors
    def verdict(values, ratio):
        if not values or skew is None:
            return "undetermined"
        low, high = min(values.values()), max(values.values())
        error = 2 * skew  # internal hop endpoints cancel in the nine-hop sum
        if ratio:
            fails = high - error > 2 * (low + error)
            passes = high + error <= 2 * (low - error)
        else:
            fails = high - error > 1080
            passes = high + error <= 1080
        if fails:
            return "fail"
        return "pass" if verified and len(values) == 512 and passes else "undetermined"

    return dict(request_id=manifest["request_id"], collection_errors=collection_errors,
        dropped_records_by_path=drops, missing_instances=sorted(paths - inventory.keys()),
        missing_streams=sorted(inventory.keys() - {reverse[i] for i in by_instance}),
        nine_hops=summary(totals, 512), end_to_end=summary(ends, 512),
        branch_ratio=max(ends.values()) / min(ends.values()) if ends else None,
        nine_hop_verdict=verdict(totals, False), end_to_end_verdict=verdict(ends, True),
        generations=generations, sibling_pairs=siblings, hop_seconds=hops,
        nine_hop_seconds=totals, end_to_end_seconds=ends)


def overhead(pairs):
    """Matched independent captures, with the same observation method in both arms."""
    baseline, changed = [], []
    if len(pairs) < 2:
        raise ValueError("need repeated matched trials")
    for pair in pairs:
        before, after = pair["baseline"], pair["instrumented"]
        expected = {"r" + format(i, f"0{d}b") for d in range(1, 10) for i in range(2**d)}
        if before.keys() != expected or after.keys() != expected:
            raise ValueError("need all 1022 matched hop measurements per trial")
        baseline.extend(number(before[p]) for p in sorted(expected))
        changed.extend(number(after[p]) for p in sorted(expected))
    median = statistics.median(baseline)
    if not median:
        raise ValueError("zero baseline median")
    index = math.ceil(.95 * len(baseline)) - 1
    added = statistics.median(changed) - median
    p95 = sorted(changed)[index] - sorted(baseline)[index]
    return dict(samples_per_arm=len(changed), matched_trials=len(pairs),
                added_median_percent=100 * added / median, added_p95_seconds=p95,
                verdict="pass" if added < median * .01 and p95 < 1 else "fail")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("report")
    run.add_argument("manifest", type=Path)
    run.add_argument("records", type=Path)
    commands.add_parser("overhead").add_argument("pairs", type=Path)
    args = parser.parse_args()
    if args.command == "report":
        result = report(json.loads(args.manifest.read_text()), json.loads(args.records.read_text()))
    else:
        result = overhead(json.loads(args.pairs.read_text()))
    print(json.dumps(result, indent=2, allow_nan=False))
