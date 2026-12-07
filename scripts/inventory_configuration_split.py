#!/usr/bin/env python3
"""Classify a complete local DynamoDB state snapshot without contacting AWS."""

import argparse
import json
from pathlib import Path


import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bootstrap.handler import CONFIGURATION_FIELDS, CONTROL_FIELDS


def inventory(snapshot):
    if snapshot.get('LastEvaluatedKey'):
        raise ValueError('Snapshot is incomplete')
    items = {}
    for item in snapshot['Items']:
        identity = item['PK']['S'], item['SK']['S']
        if identity in items:
            raise ValueError(f'Duplicate key {identity!r}')
        items[identity] = item

    control_key = ('CONTROL', 'GLOBAL')
    if control_key not in items:
        raise ValueError('Snapshot is missing CONTROL/GLOBAL')
    fields = items[control_key].keys() - {'PK', 'SK'}
    return {
        'control_fields': sorted(fields & CONTROL_FIELDS),
        'configuration_fields': sorted(fields & CONFIGURATION_FIELDS),
        'unclassified_control_fields': sorted(fields - CONTROL_FIELDS - CONFIGURATION_FIELDS),
        'release_manifests_to_audit': [
            {'source_key': [pk, sk], 'audit_key': ['AUDIT#RELEASE', 'MANIFEST#' + sk]}
            for pk, sk in sorted(items) if pk == 'RELEASE'
        ],
        'state_items': sorted(key for key in items if key[0] != 'RELEASE'),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot', type=Path, help='Complete, unfiltered DynamoDB Scan JSON')
    args = parser.parse_args()
    try:
        result = inventory(json.loads(args.snapshot.read_text()))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
