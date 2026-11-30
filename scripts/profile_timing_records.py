#!/usr/bin/env python3
"""Profile retained local timing JSON; read-only, accepts partial collection."""
import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import statistics


def profile(records, expected_instances):
    expected = set(expected_instances)
    if not expected:
        raise ValueError('independently expected instances are required')
    groups = defaultdict(lambda: {'count': 0, 'instances': set(), 'durations': []})
    unique = {}
    markers = {}
    observed = set()
    for record in records:
        instance = record.get('instance_id')
        if instance not in expected:
            raise ValueError('unexpected or missing instance identity')
        observed.add(instance)
        rid = record.get('record_id')
        if rid:
            if rid in unique:
                if unique[rid] != record:
                    raise ValueError('conflicting duplicate timing record')
                continue
            unique[rid] = record
        if record.get('event') == 'timing_collection_complete':
            producer = record.get('producer_id')
            if not producer:
                raise ValueError('missing receipt producer')
            if producer in markers and markers[producer] != record:
                raise ValueError('conflicting completion receipt')
            markers[producer] = record
            continue
        if record.get('event') != 'api_timing':
            continue
        key = (record.get('service'), record.get('operation'), record.get('outcome'),
               record.get('error_code'), record.get('dry_run', False))
        group = groups[key]
        group['count'] += 1
        group['instances'].add(instance)
        duration = record.get('duration_seconds')
        if isinstance(duration, (int, float)) and not isinstance(duration, bool) and math.isfinite(duration) and duration >= 0:
            group['durations'].append(duration)
    rows = []
    for key, group in sorted(groups.items(), key=lambda pair: repr(pair[0])):
        durations = group['durations']
        rows.append(dict(service=key[0], operation=key[1], outcome=key[2],
                         error_code=key[3], dry_run=key[4],
                         calls=group['count'], duration_samples=len(durations),
                         missing_durations=group['count'] - len(durations),
                         instance_coverage=len(group['instances']),
                         expected_instances=len(expected),
                         mean_seconds=statistics.mean(durations) if durations else None,
                         median_seconds=statistics.median(durations) if durations else None,
                         minimum_seconds=min(durations) if durations else None,
                         maximum_seconds=max(durations) if durations else None))
    # This profile is not receipt/hash validation. Missing receipts make total
    # losses unknown, even when available receipts report no losses.
    return dict(expected_instances=len(expected), observed_instances=len(observed),
                absent_instances=sorted(expected - observed),
                receipt_instances=len({m['instance_id'] for m in markers.values()}),
                receipts=[{k: m.get(k) for k in ('instance_id', 'producer_id', 'complete', 'accepted', 'uploaded', 'dropped', 'upload_errors')}
                          for m in markers.values()],
                collection_status='UNVALIDATED_PARTIAL_PROFILE', api=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('records', type=Path, help='JSON array of decoded timing records')
    parser.add_argument('--expected-instances', type=Path, required=True,
                        help='JSON array of independently identified instance IDs')
    args = parser.parse_args()
    print(json.dumps(profile(json.loads(args.records.read_text()),
                             json.loads(args.expected_instances.read_text())), indent=2))


if __name__ == '__main__':
    main()
