#!/usr/bin/env python3
"""Bounded, smoke-only boot diagnostics; never read config or control state."""
import subprocess

UNITS = (
    'cloud-init-local.service', 'cloud-init.service', 'cloud-config.service',
    'cloud-final.service', 'systemd-networkd-wait-online.service',
    'apt-daily.service', 'apt-daily-upgrade.service',
)
PROPERTIES = ('LoadState', 'ActiveState', 'ActiveEnterTimestampMonotonic',
              'ExecMainStartTimestampMonotonic', 'ExecMainExitTimestampMonotonic')


def collect():
    result = {}
    for unit in UNITS:
        try:
            completed = subprocess.run(
                ['systemctl', 'show', unit, '--no-pager',
                 '--property=' + ','.join(PROPERTIES)],
                capture_output=True, text=True, timeout=0.5, check=True,
            )
            if len(completed.stdout) > 4096:
                raise ValueError('oversized diagnostic')
            values = dict(line.split('=', 1) for line in completed.stdout.splitlines()
                          if '=' in line)
            result[unit] = {key: values[key] for key in PROPERTIES if key in values}
            if not result[unit]:
                result[unit] = {'diagnostic': 'unavailable'}
        except (OSError, subprocess.SubprocessError, ValueError):
            result[unit] = {'diagnostic': 'unavailable'}
    return result
