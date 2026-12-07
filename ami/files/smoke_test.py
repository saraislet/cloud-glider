#!/usr/bin/env python3
"""Run inside a fresh candidate image before any propagation configuration."""
import argparse
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

sys.path.insert(0, '/usr/local/lib/cloud-glider')
from verify_image import verify
from boot_profile import collect


def verify_runtime():
    for command in ('python3', 'bash', 'uname', 'install', 'cat', 'chmod',
                    'sha256sum', 'tar', 'gzip', 'systemctl', 'journalctl', 'systemd-analyze'):
        assert shutil.which(command), f'missing command: {command}'
    assert not shutil.which('aws'), 'AWS CLI unexpectedly present in baked image'
    assert Path(sys.prefix) == Path('/opt/cloud-glider/venv'), 'use the daemon venv'
    # Import the actual SDK, not just its distribution metadata.
    importlib.import_module("boto3")
    importlib.import_module("botocore")


def verify_lifecycle_contract():
    # Import the installed daemon itself; old smoke-passing archives lack these fields.
    sys.path.insert(0, '/opt/cloud-glider')
    import dataclasses
    from cloud_glider.daemon import DaemonConfig, GENERATION_PARAMETER_NAMES
    fields = {field.name for field in dataclasses.fields(DaemonConfig)}
    assert {'request_id', 'generation_table_name'} <= fields, 'legacy daemon configuration'
    assert {'RequestId', 'GenerationTableName', 'DaemonDeliveryMode'} <= GENERATION_PARAMETER_NAMES, 'legacy generation parameter contract'


def verify_ec2_contract():
    import dataclasses
    from botocore.session import Session
    from botocore.validate import validate_parameters
    from cloud_glider.ec2_daemon import Ec2DaemonConfig
    from cloud_glider.ec2_sdk import Ec2SdkGateway
    from cloud_glider.family_daemon import FamilyDaemon, ControlMonitor
    from cloud_glider.family_sdk import FamilySdkGateway
    fields = {field.name for field in dataclasses.fields(Ec2DaemonConfig)}
    assert {'request_id', 'generation_table_name', 'predecessor_instance_id',
            'launch_template_id', 'launch_template_version', 'daemon_delivery_mode'} <= fields
    assert Ec2DaemonConfig.__dataclass_fields__['daemon_delivery_mode'].default == 'baked'
    assert {'inherited_configuration', 'node_path'} <= fields
    assert callable(FamilySdkGateway.launch_child) and callable(FamilyDaemon.cycle)
    assert callable(ControlMonitor.tick)
    spec = {'launch_template_id': 'lt-' + 'a' * 17, 'launch_template_version': '1',
            'client_token': 'isolated-smoke-only', 'tags': {'project': 'cloud-glider'}}
    request = Ec2SdkGateway._run_request(spec)
    model = Session().get_service_model('ec2').operation_model('RunInstances')
    validate_parameters(request, model.input_shape)
    validate_parameters({**request, 'DryRun': True}, model.input_shape)
    assert request['MinCount'] == request['MaxCount'] == 1
    assert 'UserData' not in request and 'ImageId' not in request
    return 'EC2_BAKED_CONTRACT_PASS'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--expected-sha256', required=True)
    args = parser.parse_args()
    manifest = verify(Path('/'), args.expected_sha256)
    assert platform.machine() == 'aarch64', 'not ARM64'
    assert not Path('/etc/cloud-glider/bootstrap.json').exists(), 'baked generation config'
    assert not list(Path('/var/lib/cloud-glider').iterdir()), 'baked runtime state'
    assert subprocess.run(['systemctl', 'is-active', '--quiet', 'cloud-glider']).returncode != 0
    assert subprocess.run(['systemctl', 'is-enabled', '--quiet', 'cloud-glider']).returncode != 0
    verify_runtime()
    native = '/opt/cloud-glider/bin/cloud-glider-go'
    native_contract = subprocess.check_output([native, '--contract-smoke'], text=True).strip()
    assert native_contract == 'GO_EC2_FAMILY_CONTRACT_PASS', 'native Go contract failed'
    native_build = json.loads(subprocess.check_output([native, '--build-info'], text=True))
    assert native_build['goos'] == 'linux' and native_build['goarch'] == 'arm64', 'wrong Go target'
    assert native_build['source_commit'] == manifest['source_commit'], 'Go binary source differs'
    # Keep the WaitCondition callback bounded; full module/settings provenance is
    # retained with the build receipt and available from the binary's build-info.
    native_build = {key:native_build[key] for key in ('source_commit','go_version','goos','goarch')}
    verify_lifecycle_contract()
    ec2_result = verify_ec2_contract()
    from cloud_glider.boot_profile import collect as profile_boot
    profile = profile_boot(0)
    kernel = {r['unit']: r['value_seconds'] for r in profile if r.get('phase') == 'kernel_milestone' and r.get('outcome') == 'OBSERVED'}
    assert set(kernel) == {'kernel_start', 'init_process_started', 'root_filesystem_mounted'}, 'kernel source timestamps unavailable'
    assert kernel['kernel_start'] <= kernel['init_process_started'], 'kernel source timestamp order invalid'
    assert any(r.get('phase') == 'systemd_unit' and r.get('unit') == 'cloud-init.service' for r in profile), 'cloud-init unit profile unavailable'
    assert any(r.get('phase') == 'cloud_init_stage' and r.get('unit') == 'init' for r in profile), 'cloud-init status profile unavailable'
    assert all(r.get('clock') == 'cloud_init_reported' and 'start_seconds' in r and 'start_epoch_seconds' not in r for r in profile if r.get('phase') == 'cloud_init_stage'), 'cloud-init clock mislabeled'
    boot_contract = {kind: sum(r.get('phase') == kind and r.get('outcome') == 'OBSERVED' for r in profile)
                     for kind in ('kernel_milestone', 'systemd_manager', 'systemd_unit', 'cloud_init_stage')}
    # Evaluate the pinned SDK requirements in this interpreter without contacting AWS.
    from pip._vendor.packaging.requirements import Requirement
    for line in Path('/opt/cloud-glider/requirements.txt').read_text().splitlines():
        if not line.strip() or line.startswith('#'):
            continue
        req = Requirement(line)
        if req.marker is None or req.marker.evaluate():
            assert importlib.metadata.version(req.name) in req.specifier, req.name
    subprocess.run([sys.executable, '/opt/cloud-glider/bin/cloud-glider', '--help'], check=True)
    disk = os.statvfs('/')
    assert disk.f_blocks * disk.f_frsize <= 2 * 1024**3, 'root exceeds 2 GiB target'
    free = disk.f_bavail * disk.f_frsize
    assert free >= 384 * 1024**2, 'less than 384 MiB free after boot'
    print(json.dumps({'result': 'CLOUD_GLIDER_AMI_SMOKE_PASS', 'free_bytes': free,
                      'daemon_sha256': manifest['daemon_sha256'], 'python': platform.python_version(), 'ec2_contract': ec2_result, 'go_contract':native_contract, 'go_build':native_build, 'runtime_language':'go', 'boot_profile_contract': boot_contract, 'boot_units': collect()}))


if __name__ == '__main__':
    main()
