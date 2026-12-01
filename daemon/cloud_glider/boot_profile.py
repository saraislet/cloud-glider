"""Bounded, allowlisted early-boot observations; no AWS or lifecycle operations.

Called only by the diagnostic export worker. Raw journals, command lines,
cloud-init user data and service environments are never exported.
"""
import json
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import re
import subprocess
import time

UNITS = (
    'cloud-init-local.service', 'cloud-init.service', 'cloud-config.service',
    'cloud-final.service', 'cloud-glider.service', 'systemd-networkd.service',
    'systemd-networkd-wait-online.service', 'systemd-resolved.service',
    'systemd-udev-trigger.service', 'systemd-udevd.service', 'systemd-journald.service',
    'systemd-remount-fs.service', 'sysinit.target', 'basic.target',
    'network.target', 'network-online.target', 'multi-user.target',
)
UNIT_PROPERTIES = ('Id', 'LoadState', 'ActiveState', 'SubState',
    'InactiveExitTimestampMonotonic', 'ExecMainStartTimestampMonotonic',
    'ExecMainExitTimestampMonotonic', 'ActiveEnterTimestampMonotonic')
MANAGER_PROPERTIES = ('FirmwareTimestampMonotonic', 'LoaderTimestampMonotonic',
    'KernelTimestampMonotonic', 'InitRDTimestampMonotonic',
    'UserspaceTimestampMonotonic', 'FinishTimestampMonotonic')
KERNEL_MARKERS = (
    ('kernel_start', re.compile(r'^Linux version ')),
    ('root_filesystem_mounted', re.compile(r'^(?:VFS: Mounted root|EXT4-fs .*mounted filesystem)')),
    ('init_process_started', re.compile(r'^Run /(?:sbin/init|init) as init process')),
)


def run(arguments, limit=131072):
    completed = subprocess.run(arguments, capture_output=True, text=True,
        timeout=.7, check=True, env={**os.environ, 'LC_ALL': 'C'})
    if len(completed.stdout.encode()) > limit:
        raise ValueError('oversized boot diagnostic')
    return completed.stdout


def number(value):
    if isinstance(value, bool):
        raise ValueError('invalid boot timestamp')
    value = float(value)
    if not math.isfinite(value) or value < 0 or value >= 1e12:
        raise ValueError('invalid boot timestamp')
    return value


def unavailable(kind, snapshot):
    return dict(event='boot_profile', phase=kind, snapshot=snapshot, outcome='UNAVAILABLE')


def properties(text):
    return dict(line.split('=', 1) for line in text.splitlines() if '=' in line)


def collect(snapshot):
    """Four bounded subprocesses, one bounded status read, at most two snapshots."""
    started = time.monotonic()
    result = []
    def record(kind, **values):
        return dict(event='boot_profile', phase=kind, snapshot=snapshot, **values)
    try:
        text = run(['systemctl', 'show', '--no-pager', '--property=' + ','.join(MANAGER_PROPERTIES)], 8192)
        values = properties(text)
        for name in MANAGER_PROPERTIES:
            if name not in values:
                continue
            try:
                seconds = number(values[name]) / 1e6
            except ValueError:
                continue  # Absent/negative pre-kernel clocks do not hide other properties.
            # Firmware/loader can use unsigned representations of negative
            # pre-kernel timestamps. Do not mistake them for boot durations.
            if seconds <= number(Path('/proc/uptime').read_text().split()[0]) + 1:
                result.append(record('systemd_manager', unit='manager', property=name,
                    value_seconds=seconds, clock='boot_monotonic',
                    outcome='IN_PROGRESS' if seconds == 0 and name != 'KernelTimestampMonotonic' else 'OBSERVED'))
        if not any(r['phase'] == 'systemd_manager' for r in result):
            result.append(unavailable('systemd_manager', snapshot))
    except (OSError, ValueError, subprocess.SubprocessError):
        result.append(unavailable('systemd_manager', snapshot))
    try:
        text = run(['systemctl', 'show', *UNITS, '--no-pager', '--property=' + ','.join(UNIT_PROPERTIES)])
        seen = set()
        for block in text.strip().split('\n\n'):
            values = properties(block)
            unit = values.get('Id')
            if unit not in UNITS:
                continue
            seen.add(unit)
            for name in UNIT_PROPERTIES[4:]:
                if name in values and number(values[name]) > 0:
                    result.append(record('systemd_unit', unit=unit, property=name,
                        value_seconds=number(values[name]) / 1e6, clock='boot_monotonic', outcome='OBSERVED'))
            result.append(record('systemd_unit_state', unit=unit,
                outcome='UNAVAILABLE' if values.get('LoadState') != 'loaded' else 'OBSERVED',
                active_state=values.get('ActiveState', 'unknown'), sub_state=values.get('SubState', 'unknown')))
        result.extend(record('systemd_unit_state', unit=unit, outcome='UNAVAILABLE') for unit in UNITS if unit not in seen)
    except (OSError, ValueError, subprocess.SubprocessError):
        result.append(unavailable('systemd_units', snapshot))
    try:
        text = run(['journalctl', '-b', '-k', '--no-pager', '-o', 'json',
                    '--output-fields=_SOURCE_MONOTONIC_TIMESTAMP,MESSAGE', '-n', '32',
                    '--grep=^(Linux version |VFS: Mounted root|EXT4-fs .*mounted filesystem|Run /(sbin/init|init) as init process)'])
        seen = set()
        for line in text.splitlines():
            entry = json.loads(line)
            message = entry.get('MESSAGE', '')
            if not isinstance(message, str):
                continue
            for label, pattern in KERNEL_MARKERS:
                if label not in seen and pattern.search(message) and '_SOURCE_MONOTONIC_TIMESTAMP' in entry:
                    seen.add(label)
                    result.append(record('kernel_milestone', unit=label,
                        value_seconds=number(entry['_SOURCE_MONOTONIC_TIMESTAMP']) / 1e6,
                        clock='boot_monotonic', outcome='OBSERVED'))
        for label, _ in KERNEL_MARKERS:
            if label not in seen:
                result.append(record('kernel_milestone', unit=label, outcome='UNAVAILABLE'))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        result.append(unavailable('kernel_milestones', snapshot))
    try:
        path = Path('/var/lib/cloud/data/status.json')
        with path.open() as stream:
            text = stream.read(65537)
        if len(text) > 65536:
            raise ValueError('oversized cloud-init status')
        stages = json.loads(text)['v1']
        seen = 0
        for name in ('init-local', 'init', 'modules-config', 'modules-final'):
            stage = stages.get(name, {})
            if not stage.get('start'):
                continue
            seen += 1
            start = number(stage['start'])
            # The status format has used both epoch and uptime across releases.
            # Keep its original clock unspecified; only same-stage differences
            # are portable. Systemd provides independent boot-relative bounds.
            values = dict(unit=name, start_seconds=start, clock='cloud_init_reported',
                          error_count=len(stage.get('errors') or []), outcome='IN_PROGRESS')
            if stage.get('finished'):
                end = number(stage['finished'])
                if end < start:
                    raise ValueError('reversed cloud-init timestamps')
                values.update(finish_seconds=end, duration_seconds=end-start, outcome='OBSERVED')
            result.append(record('cloud_init_stage', **values))
        if not seen:
            result.append(unavailable('cloud_init_stages', snapshot))
    except (OSError, ValueError, KeyError, TypeError):
        result.append(unavailable('cloud_init_stages', snapshot))
    try:
        text = run(['systemd-analyze', 'time', '--no-pager'], 8192)
        durations = re.findall(r'((?:[0-9]+(?:\.[0-9]+)?(?:h|min|ms|us|s)\s*)+)\((firmware|loader|kernel|initrd|userspace)\)', text)
        for value, component in durations:
            seconds = sum(float(n) * {'h':3600, 'min':60, 's':1, 'ms':.001, 'us':.000001}[unit]
                          for n, unit in re.findall(r'([0-9]+(?:\.[0-9]+)?)(min|ms|us|h|s)', value))
            result.append(record('systemd_boot_duration', unit=component,
                duration_seconds=seconds, outcome='OBSERVED'))
        if not durations:
            result.append(unavailable('systemd_boot_duration', snapshot))
    except (OSError, ValueError, subprocess.SubprocessError):
        result.append(unavailable('systemd_boot_duration', snapshot))
    result.append(record('boot_profile_collection', duration_seconds=time.monotonic()-started,
                         outcome='OBSERVED'))
    timestamp = datetime.now(timezone.utc).isoformat()
    try:
        uptime = float(Path('/proc/uptime').read_text().split()[0])
    except (OSError, ValueError, IndexError):
        uptime = None
    for item in result:
        item.update(event='boot_profile', snapshot=snapshot, timestamp=timestamp, boot_elapsed_seconds=uptime)
    return result
