"""Recover historical summaries without replaying old writes over live records."""
import datetime as dt
import hashlib
import json


def source_time(value):
    if isinstance(value, dt.datetime):
        result = value
    elif isinstance(value, str):
        try:
            result = dt.datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    if result.tzinfo is None:
        return None
    return result.astimezone(dt.timezone.utc)


def archived_summaries(archive, region, decode, project):
    """Use retained images and source times; do not invent intermediate transitions.

    Group by exact cycle AND instance: a later attempt at the same lineage must
    not overwrite an earlier instance. Stream sequence numbers order versions of
    each key, not unrelated shards. OldImage retains evidence when the first
    available event is a deletion or a later cycle replacing the key.
    """
    instances = {}
    for raw in archive:
        change = raw.get('dynamodb', {})
        at = source_time(change.get('ApproximateCreationDateTime'))
        if at is None:
            continue
        try:
            sequence = int(change['SequenceNumber'])
        except (KeyError, TypeError, ValueError):
            continue
        for rank, name in enumerate(('OldImage', 'NewImage')):
            if not change.get(name):
                continue
            row = decode(change[name])
            cycle, instance = str(row.get('request_id', '')), row.get('instance_id')
            if not cycle or not instance or not row.get('PK', '').startswith('GEN#'):
                continue
            group = instances.setdefault((cycle, instance), {'rows': {}, 'times': []})
            group['times'].append(at)
            key, order = (row['PK'], row['SK']), (at, sequence, rank)
            previous = group['rows'].get(key)
            if previous is None or order > previous[0]:
                group['rows'][key] = (order, row)

    summaries = []
    for (cycle, instance), group in instances.items():
        rows = [row for _, row in group['rows'].values()]
        for node in project(rows, region):
            if node['instance_id'] != cycle + ':' + instance:
                continue
            first, last = min(group['times']), max(group['times'])
            node.update(created_at=first.isoformat(), timestamp=last.isoformat(),
                        record_removed=True, history_recovered=True,
                        history_basis='Archived stream summary; intermediate transitions unavailable',
                        created_at_basis='Approximate time of first retained stream record')
            if node.get('source_ready_at') and not node.get('ready_at'):
                node['ready_at'] = node['source_ready_at']
            receipts = [r for r in rows if r.get('SK', '').startswith('RESOURCE#')
                        and r.get('request_id') == cycle and r.get('instance_id') == instance
                        and r.get('termination_confirmed') is True
                        and source_time(r.get('termination_observed_at')) is not None]
            if receipts:
                receipt = max(receipts, key=lambda r: source_time(r['termination_observed_at']))
                node.update(state='TERMINATED', ec2_state='terminated',
                            terminated_at=source_time(receipt['termination_observed_at']).isoformat(),
                            termination_evidence_sha256=receipt.get('termination_evidence_sha256'))
            elif node['state'] != 'TERMINATED':
                # A deleted NODE/STATE alone never proves physical termination.
                node['state'] = 'WAITING'
            node['history'] = [{'state': node['state'],
                                'timestamp': node.get('terminated_at', node['timestamp'])}]
            summaries.append(node)
    by_id = {node['instance_id']: node for node in summaries}
    for node in summaries:
        node['child_ids'] = [child['instance_id'] for child in summaries
                             if child.get('parent_id') == node['instance_id']]
        if node.get('parent_id') in by_id:
            by_id[node['parent_id']]['cleanup_owner_id'] = node['instance_id']
    for node in summaries:
        digest = hashlib.sha256(json.dumps(node, sort_keys=True).encode()).hexdigest()
        node['event_id'] = 'archive-summary:' + node['instance_id'] + ':' + digest
    return summaries
