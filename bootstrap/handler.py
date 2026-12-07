"""Operator bootstrap and resumable chain cleanup. Embedded in cfn/bootstrap.yaml by the renderer."""
import time
_MODULE_STARTED = time.perf_counter_ns()
import hashlib
import json
import os
import re
from datetime import datetime, timezone
import base64
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

_TIMING = ContextVar("bootstrap_timing", default=None)
_CLIENTS = {}


def timing_log(**fields):
    context = _TIMING.get()
    if context is not None:
        # Telemetry must never replace a lifecycle result or exception.
        try:
            print(json.dumps({"action": "BOOTSTRAP_TIMING", **context,
                "utc_ns": time.time_ns(), **fields}, sort_keys=True))
        except Exception:
            pass


@contextmanager
def span(phase):
    started = time.perf_counter_ns()
    outcome = "ok"
    error_type = None
    try:
        yield
    except BaseException as exc:
        outcome, error_type = "error", type(exc).__name__
        raise
    finally:
        timing_log(phase=phase, duration_ns=time.perf_counter_ns() - started,
            outcome=outcome, error_type=error_type)


def timed(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with span(function.__name__):
            return function(*args, **kwargs)
    return wrapped


class TimedClient:
    """Reuse the SDK transport, while keeping telemetry invocation-local."""
    def __init__(self, service, client):
        self.service, self.client = service, client

    def __getattr__(self, name):
        method = getattr(self.client, name)
        if name == "get_paginator":
            return method  # Pagination is measured by its enclosing inventory phase.
        def call(*args, **kwargs):
            with span(self.service + "." + name):
                response = method(*args, **kwargs)
                metadata = response.get("ResponseMetadata", {})
                timing_log(phase=self.service + "." + name + ".response",
                    api_request_id=metadata.get("RequestId"),
                    retry_attempts=metadata.get("RetryAttempts"))
                return response
        return call


def sdk_client(service):
    if service not in _CLIENTS:
        with span("sdk_imports"):
            import boto3
            from botocore.config import Config
        with span("client_init." + service):
            _CLIENTS[service] = TimedClient(service, boto3.client(service,
                config=Config(retries={"total_max_attempts": 1}, connect_timeout=3, read_timeout=10)))
    return _CLIENTS[service]


class LazyScheduler:
    def __getattr__(self, name):
        return getattr(sdk_client("scheduler"), name)

_INVOCATION_COUNT = 0



OPERATOR_FIELDS = set('start_requested stop_requested cleanup_requested operation_status last_result command_sequence active_command active_request_id active_command_sequence last_result_sequence cycle_initialized operation_updated_at'.split())


def operator_defaults():
    return {
        'start_requested': {'BOOL': False}, 'stop_requested': {'BOOL': False},
        'cleanup_requested': {'BOOL': False}, 'operation_status': {'S': 'IDLE'},
        'last_result': {'S': 'Ready for a start or cleanup request.'},
        'command_sequence': {'N': '0'}, 'active_command': {'S': 'NONE'},
        'active_request_id': {'S': ''}, 'active_command_sequence': {'N': '0'},
        'last_result_sequence': {'N': '0'}, 'cycle_initialized': {'BOOL': False},
    }

# Release approval identifies executable artifacts only. Run settings are pinned
# separately in the immutable cycle configuration. Keep both implementations equal.
APPROVAL_FIELDS = ('approved_image_id', 'daemon_artifact_bucket', 'daemon_artifact_key',
                   'daemon_artifact_version_id', 'daemon_artifact_sha256')

def fingerprint(item):
    """Hash the approved AMI and versioned daemon artifact identity."""
    approved = {k: item[k] for k in APPROVAL_FIELDS if k in item}
    return hashlib.sha256(json.dumps(approved, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def submission_configuration(control):
    """Freeze all launch inputs during submission, independently of approval."""
    return {k: v for k, v in control.items() if k not in OPERATOR_FIELDS | {
        'propagation_enabled', 'updated_at', 'updated_by', 'control_sha256',
        'release_status', 'release_token'}}


def approval_reference(control):
    """New releases keep their fingerprint on CONTROL; lifecycle records name a revision."""
    if 'release_revision' in control:
        if (not control['release_revision'].get('S') or
                control.get('release_status') != {'S': 'READY'} or
                control.get('control_sha256') != {'S': fingerprint(control)}):
            raise ValueError('CONTROL release is incomplete or its fingerprint differs')
        return {'control_revision': control['release_revision']}
    return {'control_sha256': {'S': fingerprint(control)}}


def approval_matches(control, request):
    try:
        return (not ('release_revision' in control and 'control_sha256' in request) and
                all(request.get(k) == v for k, v in approval_reference(control).items()))
    except ValueError:
        return False


def key(pk, sk='GLOBAL'):
    return {'PK': {'S': pk}, 'SK': {'S': sk}}


CONFIGURATION_SCHEMA = {'N': '1'}
CONTROL_FIELDS = frozenset("""
    start_requested stop_requested cleanup_requested
    operation_status last_result command_sequence active_command active_request_id
    active_command_sequence last_result_sequence cycle_initialized operation_updated_at
    max_generation max_live_generations
    propagation_enabled cleanup_status emergency_hold
    release_status release_token updated_at updated_by configuration_schema
""".split())
CONFIGURATION_FIELDS = frozenset("""
    environment approved_account_id approved_region approved_architecture approved_instance_types
    binary_fanout_enabled propagation_backend concurrency_model configuration_inheritance
    heartbeat_interval_seconds readiness_poll_seconds readiness_required_heartbeats
    readiness_timeout_seconds control_poll_seconds control_max_age_seconds retry_backoff_max_seconds
    generation_table_name audit_table_name
    approved_image_id daemon_artifact_bucket daemon_artifact_key daemon_artifact_version_id
    daemon_artifact_sha256 desired_template_version desired_bootstrap_version template_s3_bucket
    template_s3_key template_s3_version_id template_sha256 template_build_id launch_template_id
    launch_template_version launch_template_sha256 smoke_stack_id release_revision
    control_sha256 active_release_id
""".split())



def configuration_table(table):
    return table.removesuffix('-state') + '-configuration'


class SplitControl(dict):
    def __init__(self, state, configuration):
        self.state = state
        self.configuration = configuration
        super().__init__({k: v for k, v in state.items() if k not in CONFIGURATION_FIELDS})
        self.update({k: v for k, v in configuration.items() if k in CONFIGURATION_FIELDS})

    def configuration_error(self):
        if not self.configuration:
            return 'CONFIG/GLOBAL is missing from the configuration table'
        if self.configuration.keys() - CONFIGURATION_FIELDS - {'PK', 'SK'}:
            return 'CONFIG/GLOBAL contains unsupported attributes'
        if self.configuration.get('audit_table_name') != self.state.get('audit_table_name'):
            return 'Configuration audit destination differs from the runtime routing field'
        return None


def control_state(control):
    return control.state if isinstance(control, SplitControl) else control


def configuration_check(table, control):
    if not isinstance(control, SplitControl) or not control.configuration:
        return []
    guard = exact_condition(control.configuration)
    for index, field in enumerate(sorted(CONFIGURATION_FIELDS - control.configuration.keys())):
        name = f'#missingConfig{index}'
        guard['ExpressionAttributeNames'][name] = field
        guard['ConditionExpression'] += f' AND attribute_not_exists({name})'
    return [{'ConditionCheck': {'TableName': configuration_table(table), 'Key': key('CONFIG'),
        **guard}}]


@timed
def snapshot(ddb, table):
    keys = [key('CONTROL'), key('CURRENT'), key('HOLD', 'ACTIVE'), key('BOOTSTRAP', 'REQUEST')]
    reads = [{'Get': {'TableName': table, 'Key': k}} for k in keys]
    result = ddb.transact_get_items(TransactItems=reads)
    records = [entry.get('Item', {}) for entry in result['Responses']]
    if 'configuration_schema' not in records[0]:
        return records
    result = ddb.transact_get_items(TransactItems=[
        *reads, {'Get': {'TableName': configuration_table(table), 'Key': key('CONFIG')}}])
    control, current, hold, request, configuration = [entry.get('Item', {}) for entry in result['Responses']]
    require(control.get('configuration_schema') == CONFIGURATION_SCHEMA, 'Unsupported configuration schema')
    return [SplitControl(control, configuration), current, hold, request]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def inherited_envelope(control, request_id, enabled):
    def native(value):
        if 'S' in value: return value['S']
        if 'N' in value: return int(value['N'])
        if 'BOOL' in value: return value['BOOL']
        if 'L' in value: return [native(v) for v in value['L']]
        raise RuntimeError('Unsupported inherited setting')
    names = ('environment approved_region approved_account_id approved_architecture approved_instance_types '
        'launch_template_id launch_template_version launch_template_sha256 max_generation max_live_generations '
        'readiness_poll_seconds readiness_timeout_seconds heartbeat_interval_seconds '
        'template_sha256 template_s3_version_id template_s3_bucket template_s3_key template_build_id '
        'desired_template_version desired_bootstrap_version generation_table_name audit_table_name '
        'daemon_artifact_sha256 daemon_artifact_version_id daemon_artifact_bucket daemon_artifact_key').split()
    settings = {name: native(control[name]) for name in names}
    binary = control.get('binary_fanout_enabled', {'BOOL': False})
    require(type(binary.get('BOOL')) is bool, 'binary_fanout_enabled must be Boolean')
    require(type(settings['max_generation']) is int and 0 <= settings['max_generation'] <= 9,
            'Inherited cycles support generation 0 through 9')
    live_limits = (-1, 3) if binary['BOOL'] else (3,)
    require(type(settings['max_live_generations']) is int and settings['max_live_generations'] in live_limits,
            'Inherited live generation limit (max_live_generations) must be 3, or -1 for unlimited binary fan-out')
    settings.update(schema_version='3', request_id=request_id, binary_fanout_enabled=binary['BOOL'],
        initial_propagation_enabled=enabled,
        retry_backoff_max_seconds=int(control.get('retry_backoff_max_seconds', {'N': '30'})['N']),
        control_poll_seconds=int(control.get('control_poll_seconds', {'N': '2'})['N']),
        control_max_age_seconds=int(control.get('control_max_age_seconds', {'N': '15'})['N']))
    require(all(type(settings[n]) is int and settings[n] > 0 for n in
        ('readiness_poll_seconds', 'readiness_timeout_seconds', 'heartbeat_interval_seconds',
         'control_poll_seconds', 'control_max_age_seconds', 'retry_backoff_max_seconds')), 'Invalid inherited timing')
    require(settings['retry_backoff_max_seconds'] >= settings['readiness_poll_seconds'], 'Retry cap shorter than polling')
    require(settings['control_max_age_seconds'] >= settings['control_poll_seconds'], 'Control freshness shorter than polling')
    digest = hashlib.sha256(json.dumps(settings, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return {'settings': settings, 'sha256': digest}


@timed
def parameters(control, env, request_id, request=None):
    if request and 'cycle_control' in request:
        control = request['cycle_control']['M']
    result = json.loads(env['GENERATION_PARAMETERS'])
    fields = {
        'BootstrapVersion': 'desired_bootstrap_version', 'TemplateVersion': 'desired_template_version',
        'TemplateBucket': 'template_s3_bucket', 'TemplateKey': 'template_s3_key',
        'TemplateS3VersionId': 'template_s3_version_id', 'TemplateSha256': 'template_sha256',
        'TemplateBuildId': 'template_build_id', 'DaemonArtifactBucket': 'daemon_artifact_bucket',
        'DaemonArtifactKey': 'daemon_artifact_key', 'DaemonArtifactVersionId': 'daemon_artifact_version_id',
        'DaemonArtifactSha256': 'daemon_artifact_sha256',
    }
    result.update({target: control[source]['S'] for target, source in fields.items()})
    if control.get('propagation_backend') == {'S': 'ec2'}:
        result['LaunchTemplateId'] = control['launch_template_id']['S']
        result['LaunchTemplateVersion'] = control['launch_template_version']['S']
        if control.get('configuration_inheritance') == {'BOOL': True}:
            enabled = bool(request and request.get('initial_propagation_enabled') == {'BOOL': True})
            envelope = inherited_envelope(control, request_id, enabled)
            result['CycleConfiguration'] = json.dumps(envelope, sort_keys=True, separators=(',', ':'))
            result['ConfigurationSha256'] = envelope['sha256']
    result['GenerationTableName'] = env['GENERATION_TABLE']
    result.update(Generation='000000', HandoffToken='OPERATOR_BOOTSTRAP', RequestId=request_id)
    return result


@timed
def guard(control, current, hold, request, event_request, env, status):
    if isinstance(control, SplitControl):
        error = control.configuration_error()
        require(error is None, error)
    require(control.get('propagation_backend') == {'S': 'ec2'}, 'Bootstrap requires an EC2 cycle; migrate offline')
    require(control.get('launch_template_id') == {'S': env['ALLOWED_LAUNCH_TEMPLATE_ID']}, 'Deployed launch template differs from CONTROL')
    require(request.get('request_id') == event_request.get('request_id'), 'Request identity changed')
    require(request.get('status') == {'S': status}, 'Request canceled or already handled')
    require('propagation_enabled' not in control, 'Legacy CONTROL requires migration')
    require(control.get('generation_table_name') == {'S': env['GENERATION_TABLE']}, 'Generation table requires migration')
    require(control.get('audit_table_name') == {'S': 'cloud-glider-' + env['ENVIRONMENT'] + '-audit'}, 'Audit table requires migration')
    require(control.get('cleanup_requested') != {'BOOL': True}, 'A cleanup command blocks bootstrap')
    require(control.get('propagation_backend') == {'S': 'ec2'}, 'Direct EC2 bootstrap requires offline backend migration')
    require(request.get('schema_version') == {'S': '2'}, 'Lifecycle schema requires migration')
    require(type(request.get('propagation_enabled', {}).get('BOOL')) is bool, 'Invalid propagation control')
    require(request.get('cleanup_requested') == {'BOOL': False}
            and request.get('cleanup_status', {}).get('S') in ('IDLE', 'COMPLETE'), 'Cleanup blocks bootstrap')
    require(not hold, 'Emergency hold prevents bootstrap')
    require(current.get('status') == {'S': 'UNINITIALIZED'}
            and not any(field in current for field in ('generation', 'stack_id', 'instance_id')),
            'CURRENT is not uninitialized')
    require(approval_matches(control, request), 'Approved control changed or release incomplete; inspect manually')
    if 'release_revision' in control:
        require(control.get('approved_image_id') == {'S': json.loads(env['GENERATION_PARAMETERS'])['ApprovedImageId']}, 'Deployed image differs from CONTROL')
    require(request.get('bootstrap_requested') == {'BOOL': True}, 'Bootstrap request is disabled')
    require(control.get('environment') == {'S': env['ENVIRONMENT']}, 'Environment mismatch')
    require(control.get('approved_region') == {'S': 'us-west-2'}, 'Region mismatch')
    require(control.get('approved_architecture') == {'S': 'arm64'}, 'Architecture mismatch')
    require(control.get('approved_instance_types') == {'L': [{'S': 't4g.micro'}]}, 'Instance type mismatch')
    if control.get('configuration_inheritance') != {'BOOL': True}:
        require(control.get('max_live_generations') == {'N': '3'}, 'Live generation limit mismatch')
    require(control.get('binary_fanout_enabled') != {'BOOL': True} or (
        control.get('propagation_backend') == {'S': 'ec2'} and
        control.get('configuration_inheritance') == {'BOOL': True}), 'Binary mode requires inherited EC2 lifecycle')
    require(int(control['max_generation']['N']) >= 0, 'Invalid generation limit')


@timed
def verify_artifacts(s3, control, env):
    for fields in [('template_s3_bucket', 'template_s3_key', 'template_s3_version_id', 'template_sha256'),
                   ('daemon_artifact_bucket', 'daemon_artifact_key', 'daemon_artifact_version_id', 'daemon_artifact_sha256')]:
        bucket, path, version, digest = [control[field]['S'] for field in fields]
        require(bucket == env['ARTIFACT_BUCKET'] and path.startswith('generation/'), 'Artifact location not approved')
        require(version and version != 'null' and re.fullmatch('[0-9a-f]{64}', digest), 'Invalid artifact identity')
        obj = s3.get_object(Bucket=bucket, Key=path, VersionId=version)
        require(obj.get('VersionId') == version, 'Artifact version mismatch')
        require(hashlib.sha256(obj['Body'].read()).hexdigest() == digest, 'Artifact digest mismatch')


@timed
def verify_ec2_template(ec2, control, params, images=None):
    require(control.get('approved_account_id') == {'S': params['OperationalAlertsTopicArn'].split(':')[4]}, 'Approved account mismatch')
    require(params.get('DaemonDeliveryMode') == 'baked' and str(params.get('RootVolumeGiB')) == '2'
        and params.get('RootDeviceName') == '/dev/sda1', 'EC2 requires the baked 2 GiB image')
    template_id = control['launch_template_id']['S']
    version = control['launch_template_version']['S']
    require(re.fullmatch('lt-[0-9a-f]{17}', template_id) and re.fullmatch('[1-9][0-9]*', version), 'Invalid launch template pin')
    require(control.get('concurrency_model') == {'S': 'EC2_DRY_RUN_THEN_RETIRE'}, 'EC2 continuation model mismatch')
    versions = ec2.describe_launch_template_versions(LaunchTemplateId=template_id, Versions=[version])['LaunchTemplateVersions']
    require(len(versions) == 1 and versions[0]['LaunchTemplateId'] == template_id
            and str(versions[0]['VersionNumber']) == version, 'Launch template identity mismatch')
    data = versions[0]['LaunchTemplateData']
    digest = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    require(control.get('launch_template_sha256') == {'S': digest}, 'Launch template digest mismatch')
    require(data.get('ImageId') == params['ApprovedImageId'] and data.get('InstanceType') == 't4g.micro'
        and data.get('IamInstanceProfile') == {'Name': params['DaemonInstanceProfileName']}
        and data.get('MetadataOptions') == {'HttpEndpoint': 'enabled', 'HttpTokens': 'required',
            'HttpPutResponseHopLimit': 1, 'InstanceMetadataTags': 'enabled'}, 'Launch template configuration mismatch')
    networks = data.get('NetworkInterfaces', [])
    require(len(networks) == 1 and networks[0].get('SubnetId') == params['SubnetId']
        and networks[0].get('Groups') == [params['SecurityGroupId']]
        and networks[0].get('AssociatePublicIpAddress') is True
        and networks[0].get('DeleteOnTermination') is True, 'Launch template network mismatch')
    disks = data.get('BlockDeviceMappings', [])
    require(len(disks) == 1 and disks[0].get('DeviceName') == '/dev/sda1'
        and disks[0].get('Ebs', {}).get('VolumeSize') == 2
        and disks[0]['Ebs'].get('Encrypted') is True
        and disks[0]['Ebs'].get('DeleteOnTermination') is True
        and disks[0]['Ebs'].get('VolumeType') == 'gp3', 'Launch template root mismatch')
    if images is None:
        images = ec2.describe_images(ImageIds=[params['ApprovedImageId']])['Images']
    require(len(images) == 1, 'Approved baked image missing')
    tags = {t['Key']: t['Value'] for t in images[0].get('Tags', [])}
    require(tags.get('project') == 'cloud-glider' and tags.get('purpose') == 'daemon-image'
        and tags.get('daemon-sha256') == params['DaemonArtifactSha256'], 'Baked image artifact mismatch')
    # Static bootstrap pins must agree with the versioned seed and artifact.
    import base64
    userdata = base64.b64decode(data['UserData']).decode()
    raw = startup_config(userdata)
    require(raw.get('propagation_backend') == 'ec2' and raw.get('daemon_delivery_mode') == 'baked' and raw.get('generation_table_name') == params['GenerationTableName'], 'Launch template backend mismatch')
    for field, param in {'template_sha256': 'TemplateSha256', 'template_s3_version_id': 'TemplateS3VersionId',
            'daemon_artifact_sha256': 'DaemonArtifactSha256', 'daemon_artifact_version_id': 'DaemonArtifactVersionId',
            'bootstrap_version': 'BootstrapVersion', 'template_version': 'TemplateVersion'}.items():
        require(raw.get(field) == params[param], 'Launch template artifact mismatch: ' + field)
    return data

    return data


def startup_config(startup):
    if startup.lstrip().startswith('{'):
        payload=json.loads(startup)
        require(set(payload)=={'schema_version','config'} and payload['schema_version']=='go-bootstrap-v1' and isinstance(payload['config'],dict), 'Invalid native startup envelope')
        return payload['config']
    return json.loads(startup.split("<<'JSON'\n",1)[1].split('\nJSON',1)[0])


def root_launch(control, params, request_id, data):
    """Use executable startup from the verified numeric template; vary only JSON."""
    startup = base64.b64decode(data['UserData'], validate=True).decode()
    native = startup.lstrip().startswith('{')
    raw = startup_config(startup)
    if native:
        require('CycleConfiguration' in params, 'Native bootstrap requires inherited configuration')
    else:
        prefix, remainder = startup.split("<<'JSON'\n", 1)
        _, suffix = remainder.split('\nJSON', 1)
    tags = {'project': 'cloud-glider', 'environment': params['Environment'],
        'owner': params['Owner'], 'purpose': 'generation-compute', 'propagation-backend': 'ec2',
        'bootstrap-request-id': request_id, 'generation': '000000',
        'predecessor-instance-id': 'NONE', 'handoff-token': 'OPERATOR_BOOTSTRAP',
        'template-sha256': params['TemplateSha256'],
        'Name': 'cloud-glider-' + params['Environment'] + '-' + request_id + '-r'}
    if 'CycleConfiguration' in params:
        raw['inherited_configuration'] = json.loads(params['CycleConfiguration'])
        tags.update({'node-path': 'r', 'configuration-sha256': params['ConfigurationSha256']})
    startup = (json.dumps({'schema_version':'go-bootstrap-v1','config':raw},sort_keys=True,separators=(',',':'))+'\n' if native else
               prefix + "<<'JSON'\n" + json.dumps(raw, sort_keys=True, separators=(',', ':')) + '\nJSON' + suffix)
    require(len(startup.encode()) <= 16384, 'Bootstrap user data exceeds EC2 limit')
    identity = {'account': control['approved_account_id']['S'], 'environment': params['Environment'],
        'cycle': request_id, 'template': control['launch_template_id']['S'],
        'version': control['launch_template_version']['S'], 'startup': startup, 'tags': tags}
    token = 'cg-root-' + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:48]
    return {'MinCount': 1, 'MaxCount': 1, 'LaunchTemplate': {
        'LaunchTemplateId': control['launch_template_id']['S'], 'Version': control['launch_template_version']['S']},
        'ClientToken': token, 'UserData': startup,
        'TagSpecifications': [{'ResourceType': kind, 'Tags': [{'Key': k, 'Value': v} for k, v in sorted(tags.items())]}
                              for kind in ('instance', 'volume')]}


def verify_root(instance, launch, control, params):
    tags = {t['Key']: t['Value'] for t in instance.get('Tags', [])}
    expected = {t['Key']: t['Value'] for t in launch['TagSpecifications'][0]['Tags']}
    require(re.fullmatch('i-[0-9a-f]{17}', instance.get('InstanceId', ''))
        and instance.get('State', {}).get('Name') in ('pending', 'running', 'stopping', 'stopped', 'shutting-down', 'terminated')
        and instance.get('ClientToken') == launch['ClientToken']
        and instance.get('ImageId') == params['ApprovedImageId']
        and instance.get('InstanceType') == 't4g.micro'
        and instance.get('SubnetId') == params['SubnetId']
        and {g['GroupId'] for g in instance.get('SecurityGroups', [])} == {params['SecurityGroupId']}
        and all(tags.get(k) == v for k, v in expected.items())
        and tags.get('aws:ec2launchtemplate:id') == control['launch_template_id']['S']
        and tags.get('aws:ec2launchtemplate:version') == control['launch_template_version']['S'],
        'Bootstrap instance identity differs; operator inspection required')


def ensure_root_alarm(params, instance_id):
    name = 'r' if 'CycleConfiguration' in params else '000000'
    sdk_client('cloudwatch').put_metric_alarm(
        AlarmName='cloud-glider-' + params['Environment'] + '-gen-' + name + '-status-check',
        AlarmDescription='Root generation EC2 system or instance check failed.',
        Namespace='AWS/EC2', MetricName='StatusCheckFailed',
        Dimensions=[{'Name': 'InstanceId', 'Value': instance_id}], Statistic='Maximum',
        Period=60, EvaluationPeriods=2, DatapointsToAlarm=2, Threshold=1,
        ComparisonOperator='GreaterThanOrEqualToThreshold', TreatMissingData='missing',
        AlarmActions=[params['OperationalAlertsTopicArn']])


@timed
def finish(ddb, table, request_id, instance_id, root_submit=None):
    ddb.update_item(TableName=table, Key=key('BOOTSTRAP', 'REQUEST'),
        UpdateExpression='SET #s = :submitted, instance_id = :instance',
        ConditionExpression='request_id = :id AND #s = :creating',
        ExpressionAttributeNames={'#s': 'status'},
        ExpressionAttributeValues={':id': {'S': request_id}, ':creating': {'S': 'CREATING'},
            ':submitted': {'S': 'SUBMITTED'}, ':instance': {'S': instance_id}})
    print(json.dumps({'action': 'BOOTSTRAP_SUBMITTED', 'request_id': request_id, 'instance_id': instance_id,
                      'root_submit_epoch_seconds': root_submit}))


@timed
def record_bootstrap_submission(ddb, table, request_id, instance_id, control, launch):
    path = 'r' if control.get('configuration_inheritance') == {'BOOL': True} else '000000'
    item = {**key('GEN#' + path, 'RESOURCE#' + instance_id),
        'request_id': {'S': request_id}, 'instance_id': {'S': instance_id},
        'client_token': {'S': launch['ClientToken']},
        'launch_template_id': control['launch_template_id'], 'launch_template_version': control['launch_template_version']}
    ddb.put_item(TableName=table, Item=item,
        ConditionExpression='attribute_not_exists(PK) OR (request_id = :id AND instance_id = :instance AND client_token = :token AND launch_template_id = :lt AND launch_template_version = :version)',
        ExpressionAttributeValues={':id': item['request_id'], ':instance': item['instance_id'],
            ':token': item['client_token'], ':lt': item['launch_template_id'], ':version': item['launch_template_version']})


def instances_for_token(ec2, token, *, deadline=None):
    found = []
    for page in ec2.get_paginator('describe_instances').paginate(
            Filters=[{'Name': 'client-token', 'Values': [token]}]):
        found.extend(i for reservation in page.get('Reservations', []) for i in reservation.get('Instances', []))
        if len(found) > 1:
            break
        if deadline is not None and page.get('NextToken') and time.monotonic() >= deadline:
            raise TimeoutError('EC2 token pagination exceeded the reconciliation read budget')
    return found


def reconcile_bootstrap(ddb, ec2, table, control, request, env, launch, params):
    marker = read_item(ddb, table, 'LOCK', 'PROVISIONING')
    request_id = request['request_id']['S']
    if request.get('status') == {'S': 'SUBMITTED'} and not marker:
        return
    require(marker.get('request_id') == {'S': request_id}
        and marker.get('token') == {'S': 'bootstrap-' + request_id}
        and marker.get('client_token') == {'S': launch['ClientToken']},
        'Ambiguous bootstrap marker; operator inspection required')
    instances = instances_for_token(ec2, launch['ClientToken'])
    require(len(instances) == 1, 'Ambiguous bootstrap submission; operator inspection required')
    instance = instances[0]
    verify_root(instance, launch, control, params)
    require('instance_id' not in request or request['instance_id'] == {'S': instance['InstanceId']},
        'Submitted bootstrap identity changed')
    record_bootstrap_submission(ddb, env['GENERATION_TABLE'], request_id, instance['InstanceId'], control, launch)
    ensure_root_alarm(params, instance['InstanceId'])
    if request['status'] == {'S': 'CREATING'}:
        finish(ddb, table, request_id, instance['InstanceId'])
    release_submission(ddb, table, request_id)


@timed
def process(event_request, ddb, s3, ec2, env):
    table = env['STATE_TABLE']
    control, current, hold, request = snapshot(ddb, table)
    require(request.get('request_id') == event_request.get('request_id'), 'Stale bootstrap event')
    status = request.get('status', {}).get('S')
    if status == 'CANCELLED':
        return
    if status == 'SUBMITTED' and not read_item(ddb, table, 'LOCK', 'PROVISIONING'):
        return
    request_id = request['request_id']['S']
    require(re.fullmatch('[1-9][0-9]{0,17}', request_id), 'Invalid request id')
    pin = {}
    if control.get('configuration_inheritance') == {'BOOL': True} and 'cycle_control' not in request:
        require(status == 'READY', 'Unpinned inherited bootstrap requires offline preparation')
        enabled = request.get('propagation_enabled') == {'BOOL': True}
        require(enabled, 'Inherited bootstrap requires START with propagation enabled')
        envelope = inherited_envelope(control, request_id, enabled)
        pin = {'cycle_control': {'M': {k: v for k, v in control.items() if k not in OPERATOR_FIELDS | {'control_sha256'}}},
               'cycle_configuration_sha256': {'S': envelope['sha256']},
               'initial_propagation_enabled': {'BOOL': enabled}}
        request = {**request, **pin}
    pinned = request.get('cycle_control', {}).get('M', control)
    params = parameters(control, env, request_id, request)
    params['Environment'] = env['ENVIRONMENT']
    if status == 'READY':
        guard(control, current, hold, request, event_request, env, 'READY')
        require(not inspect_instances(ec2, env), 'An existing generation prevents bootstrap')
        verify_artifacts(s3, control, env)
    image = ec2.describe_images(ImageIds=[params['ApprovedImageId']])['Images']
    require(len(image) == 1 and image[0]['Architecture'] == 'arm64' and image[0]['State'] == 'available'
        and image[0]['RootDeviceType'] == 'ebs' and image[0]['RootDeviceName'] == params['RootDeviceName'],
        'Approved AMI is not ready or root device differs')
    data = verify_ec2_template(ec2, pinned, params, images=image)
    launch = root_launch(pinned, params, request_id, data)
    if status in ('CREATING', 'SUBMITTED'):
        reconcile_bootstrap(ddb, ec2, table, pinned, request, env, launch, params)
        return
    # Claim before submission. A lost response is reconciled by the exact client
    # token; retries NEVER submit RunInstances again, even after EC2 forgets it.
    ddb.update_item(TableName=table, Key=key('BOOTSTRAP', 'REQUEST'),
        UpdateExpression='SET #s = :creating' + ''.join(', ' + name + ' = :pin_' + name for name in pin),
        ConditionExpression='request_id = :id AND #s = :requested AND #approval = :digest AND bootstrap_requested = :enabled AND cleanup_requested = :no AND cleanup_status IN (:idle, :complete)',
        ExpressionAttributeNames={'#s': 'status', '#approval': next(iter(approval_reference(control)))}, ExpressionAttributeValues={
            ':id': {'S': request_id}, ':requested': {'S': 'READY'}, ':enabled': {'BOOL': True}, ':creating': {'S': 'CREATING'},
            ':digest': next(iter(approval_reference(control).values())), ':no': {'BOOL': False}, ':idle': {'S': 'IDLE'}, ':complete': {'S': 'COMPLETE'},
            **{':pin_' + name: value for name, value in pin.items()}})
    claim_submission(ddb, table, request_id, launch['ClientToken'])
    fresh = snapshot(ddb, table)
    guard(*fresh, event_request, env, 'CREATING')
    require(submission_configuration(fresh[0]) == submission_configuration(control),
            'Launch configuration changed before provisioning')
    root_submit = time.time()
    result = ec2.run_instances(**launch)
    require(len(result.get('Instances', [])) == 1, 'Ambiguous bootstrap response; inspect manually')
    instance_id = result['Instances'][0]['InstanceId']
    require(re.fullmatch('i-[0-9a-f]{17}', instance_id), 'Invalid bootstrap instance response')
    # Inventory records authorize cleanup only after exact EC2 identity checks.
    record_bootstrap_submission(ddb, env['GENERATION_TABLE'], request_id, instance_id, pinned, launch)
    ensure_root_alarm(params, instance_id)
    timing_log(phase='seed_submission', request_id=request_id, instance_id=instance_id,
               root_submit_epoch_seconds=root_submit)
    finish(ddb, table, request_id, instance_id, root_submit)
    release_submission(ddb, table, request_id)


def is_bootstrap_trigger(record):
    change = record.get('dynamodb', {})
    old, new = change.get('OldImage', {}), change.get('NewImage', {})
    return (record.get('eventName') == 'MODIFY'
            and new.get('PK') == {'S': 'BOOTSTRAP'} and new.get('SK') == {'S': 'REQUEST'}
            and old.get('bootstrap_requested') == {'BOOL': False}
            and new.get('bootstrap_requested') == {'BOOL': True}
            and new.get('status') == {'S': 'READY'})



def lifecycle_check(table, request_id):
    return {'ConditionCheck': {'TableName': table, 'Key': key('BOOTSTRAP', 'REQUEST'),
        'ConditionExpression': 'request_id = :id AND cleanup_requested = :no AND cleanup_status IN (:idle, :complete)',
        'ExpressionAttributeValues': {':id': {'S': request_id}, ':no': {'BOOL': False},
            ':idle': {'S': 'IDLE'}, ':complete': {'S': 'COMPLETE'}}}}


@timed
def claim_submission(ddb, table, request_id, client_token):
    ddb.transact_write_items(TransactItems=[lifecycle_check(table, request_id),
        {'ConditionCheck': {'TableName': table, 'Key': key('CONTROL'),
            'ConditionExpression': 'cleanup_requested = :no', 'ExpressionAttributeValues': {':no': {'BOOL': False}}}},
        {'ConditionCheck': {'TableName': table, 'Key': key('HOLD', 'ACTIVE'),
                           'ConditionExpression': 'attribute_not_exists(PK)'}},
        {'Put': {'TableName': table, 'Item': {**key('LOCK', 'PROVISIONING'),
            'request_id': {'S': request_id}, 'token': {'S': 'bootstrap-' + request_id},
            'client_token': {'S': client_token}}, 'ConditionExpression': 'attribute_not_exists(PK)'}}])


@timed
def release_submission(ddb, table, request_id):
    ddb.delete_item(TableName=table, Key=key('LOCK', 'PROVISIONING'),
        ConditionExpression='request_id = :id AND #token = :token',
        ExpressionAttributeNames={'#token': 'token'},
        ExpressionAttributeValues={':id': {'S': request_id}, ':token': {'S': 'bootstrap-' + request_id}})


def read_item(ddb, table, pk, sk):
    return ddb.get_item(TableName=table, Key=key(pk, sk), ConsistentRead=True).get('Item', {})


def cleanup_update(ddb, table, request_id, assignments, *, expected=None, reconcile_fence=None):
    names = {f'#set{i}': field for i, field in enumerate(assignments)}
    values = {f':set{i}': value for i, value in enumerate(assignments.values())}
    values[':id'] = {'S': request_id}
    condition = 'request_id = :id'
    if expected is not None:
        names['#cs'] = 'cleanup_status'
        values[':expected'] = {'S': expected}
        condition += ' AND #cs = :expected'
    if reconcile_fence is not None:
        guard = cleanup_reconcile_fence(reconcile_fence)
        condition += ' AND ' + guard['ConditionExpression']
        names.update(guard['ExpressionAttributeNames'])
        values.update(guard['ExpressionAttributeValues'])
    ddb.update_item(TableName=table, Key=key('BOOTSTRAP', 'REQUEST'),
        UpdateExpression='SET ' + ', '.join(f'#set{i} = :set{i}' for i in range(len(assignments))),
        ConditionExpression=condition, ExpressionAttributeNames=names, ExpressionAttributeValues=values)


def begin_cleanup(ddb, table, request):
    require(request.get('schema_version') == {'S': '2'}, 'Migrate legacy lifecycle before cleanup')
    request_id = request['request_id']['S']
    require(re.fullmatch('[1-9][0-9]{0,17}', request_id), 'Invalid cleanup cycle')
    # One atomic write closes both launch gates. No state is erased here.
    cleanup_update(ddb, table, request_id, {
        'propagation_enabled': {'BOOL': False}, 'bootstrap_requested': {'BOOL': False},
        'cleanup_requested': {'BOOL': True}, 'cleanup_status': {'S': 'QUIESCING'},
        'cleanup_started_at': {'N': str(int(time.time()))}, 'cleanup_error': {'S': ''},
        'cleanup_target_request_id': {'S': request_id},
        'cleanup_volume_ids': {'L': []}, 'cleanup_instance_ids': {'L': []}}, expected=request['cleanup_status']['S'])


def cleanup_guard(ddb, table, request_id):
    request = read_item(ddb, table, 'BOOTSTRAP', 'REQUEST')
    require(request.get('request_id') == {'S': request_id}, 'Stale cleanup invocation')
    require(request.get('cleanup_status', {}).get('S') in ('QUIESCING', 'DELETING', 'VERIFYING'),
            'Cleanup is not active')
    require(request.get('cleanup_requested') == {'BOOL': True}
            and request.get('propagation_enabled') == {'BOOL': False}
            and request.get('bootstrap_requested') == {'BOOL': False}, 'Cleanup gates changed')
    require(not read_item(ddb, table, 'LOCK', 'PROVISIONING'), 'Ambiguous provisioning marker; inspect before cleanup')
    return request


def generation_state(ddb, table, request_id):
    result = []
    for page in ddb.get_paginator('scan').paginate(TableName=table, ConsistentRead=True,
            FilterExpression='begins_with(PK, :gen)',
            ExpressionAttributeValues={':gen': {'S': 'GEN#'}}):
        for item in page.get('Items', []):
            require(item.get('request_id') == {'S': request_id}, 'Generation state belongs to a different cycle')
            result.append(item)
    return result


def inspect_instances(ec2, env):
    filters = [{'Name': 'tag:project', 'Values': ['cloud-glider']},
               {'Name': 'tag:environment', 'Values': [env['ENVIRONMENT']]},
               {'Name': 'instance-state-name', 'Values': ['pending', 'running', 'stopping', 'stopped', 'shutting-down']}]
    return [instance for page in ec2.get_paginator('describe_instances').paginate(Filters=filters)
            for reservation in page['Reservations'] for instance in reservation['Instances']]


def recorded_instance(ec2, instance_id, record, control, request_id):
    """Missing EC2 descriptions require an explicit durable termination receipt."""
    require(record is not None and record.get('instance_id') == {'S': instance_id}
            and record.get('request_id') == {'S': request_id}
            and record.get('launch_template_id') == control['launch_template_id']
            and record.get('launch_template_version') == control['launch_template_version'],
            'Missing or mismatched exact EC2 inventory')
    try:
        exact = [i for r in ec2.describe_instances(InstanceIds=[instance_id]).get('Reservations', []) for i in r.get('Instances', [])]
    except Exception as exc:
        if getattr(exc, 'response', {}).get('Error', {}).get('Code') != 'InvalidInstanceID.NotFound':
            raise
        exact = []
    if not exact:
        require(record.get('termination_confirmed') == {'BOOL': True}
                and bool(record.get('termination_observed_at', {}).get('S'))
                and re.fullmatch('[a-f0-9]{64}', record.get('termination_evidence_sha256', {}).get('S', '')),
                f'Recorded EC2 deletion is ambiguous for {instance_id}: missing durable termination receipt')
        return None
    require(len(exact) == 1 and exact[0]['InstanceId'] == instance_id, 'Recorded EC2 deletion is ambiguous')
    tags = {t['Key']: t['Value'] for t in exact[0].get('Tags', [])}
    require(all(tags.get(k) == v for k, v in {'project': 'cloud-glider', 'environment': control['environment']['S'], 'purpose': 'generation-compute'}.items())
            and 'aws:cloudformation:stack-id' not in tags
            and tags.get('bootstrap-request-id') == request_id and tags.get('propagation-backend') == 'ec2'
            and tags.get('aws:ec2launchtemplate:id') == control['launch_template_id']['S']
            and tags.get('aws:ec2launchtemplate:version') == control['launch_template_version']['S']
            and record.get('client_token') == {'S': exact[0].get('ClientToken', '')}, 'Exact EC2 ownership changed')
    return exact[0]


TERMINATION_RECEIPT_FIELDS = ('termination_confirmed', 'termination_observed_at', 'termination_evidence_sha256')


def cleanup_termination_receipt(instance):
    proof = json.dumps(instance, sort_keys=True, default=str, separators=(',', ':'))
    return {'termination_confirmed': {'BOOL': True},
        'termination_observed_at': {'S': datetime.now(timezone.utc).isoformat()},
        'termination_evidence_sha256': {'S': hashlib.sha256(proof.encode()).hexdigest()}}


def record_cleanup_termination(ddb, env, request_id, record, instance):
    """Persist verified physical termination before EC2 forgets the instance."""
    require(instance['State']['Name'] == 'terminated', 'Termination is not confirmed')
    if (record.get('termination_confirmed') == {'BOOL': True}
            and bool(record.get('termination_observed_at', {}).get('S'))
            and re.fullmatch('[a-f0-9]{64}', record.get('termination_evidence_sha256', {}).get('S', ''))):
        return
    request = cleanup_guard(ddb, env['STATE_TABLE'], request_id)
    updated = {**record, **cleanup_termination_receipt(instance)}
    # Put with an exact precondition uses the existing inventory permissions and
    # cannot recreate deleted inventory or overwrite concurrent daemon evidence.
    ddb.transact_write_items(TransactItems=[
        {'ConditionCheck': {'TableName': env['STATE_TABLE'], 'Key': key('BOOTSTRAP', 'REQUEST'),
            **exact_condition(request)}},
        {'ConditionCheck': {'TableName': env['STATE_TABLE'], 'Key': key('LOCK', 'PROVISIONING'),
            'ConditionExpression': 'attribute_not_exists(PK)'}},
        {'Put': {'TableName': env['GENERATION_TABLE'], 'Item': updated, **exact_condition(record)}}])
    record.update(updated)  # The second exact read may already find EC2 absence.


def verify_residuals(ec2, env, volume_ids):
    require(not inspect_instances(ec2, env), 'Residual generation instances require inspection')
    filters = [{'Name': 'tag:project', 'Values': ['cloud-glider']},
               {'Name': 'tag:environment', 'Values': [env['ENVIRONMENT']]}]
    volumes = [volume for page in ec2.get_paginator('describe_volumes').paginate(Filters=filters)
               for volume in page['Volumes']]
    require(not volumes, 'Residual tagged EBS volumes require inspection')
    # Implicit root volumes might not inherit tags: inspect the IDs captured before deletion.
    for volume_id in volume_ids:
        try:
            found = ec2.describe_volumes(VolumeIds=[volume_id]).get('Volumes', [])
        except Exception as exc:
            if getattr(exc, 'response', {}).get('Error', {}).get('Code') == 'InvalidVolume.NotFound':
                continue
            raise
        require(not found, 'Residual generation root volume requires inspection')
    require(not ec2.describe_addresses(Filters=filters).get('Addresses'), 'Residual elastic IPs require inspection')
    for page in ec2.get_paginator('describe_snapshots').paginate(Filters=filters, OwnerIds=['self']):
        require(not page['Snapshots'], 'Residual snapshots require inspection')


def exact_condition(item):
    names = {f'#f{i}': field for i, field in enumerate(item)}
    values = {f':v{i}': value for i, value in enumerate(item.values())}
    return {'ConditionExpression': ' AND '.join(f'#f{i} = :v{i}' for i in range(len(item))),
            'ExpressionAttributeNames': names, 'ExpressionAttributeValues': values}


def complete_cleanup(ddb, table, control, current, request, env):
    request_id = request['request_id']['S']
    states = generation_state(ddb, env['GENERATION_TABLE'], request_id)
    # Delete obsolete state conditionally while the durable cleanup gate remains closed.
    for item in states:
        ddb.transact_write_items(TransactItems=[
            {'ConditionCheck': {'TableName': table, 'Key': key('BOOTSTRAP', 'REQUEST'), **exact_condition(request)}},
            {'Delete': {'TableName': env['GENERATION_TABLE'], 'Key': {'PK': item['PK'], 'SK': item['SK']}, **exact_condition(item)}}])
    next_id = str(int(request_id) + 1)
    require(re.fullmatch('[1-9][0-9]{0,17}', next_id), 'Cycle counter exhausted')
    ready = {**request, 'request_id': {'S': next_id}, 'status': {'S': 'READY'},
        'bootstrap_requested': {'BOOL': False}, 'propagation_enabled': {'BOOL': False},
        'cleanup_requested': {'BOOL': False}, 'cleanup_status': {'S': 'COMPLETE'},
        'cleanup_completed_at': {'N': str(int(time.time()))}}
    if not isinstance(control, SplitControl) or control.configuration:
        ready.update(approval_reference(control))
    for field in ('cleanup_retry_token', 'cleanup_retry_at', 'cleanup_retry_sequence', 'cleanup_reconciled_submissions',
                  'cycle_control', 'cycle_configuration_sha256', 'initial_propagation_enabled'):
        ready.pop(field, None)
    if 'control_revision' in ready:
        ready.pop('control_sha256', None)
    ready.pop('stack_id', None)
    ready.pop('instance_id', None)
    ready.pop('requested_at', None)
    ready['prepared_at'] = {'N': str(int(time.time()))}
    state = control_state(control)
    control_guard = {'ConditionCheck': {'TableName': table, 'Key': key('CONTROL'),
        **exact_condition({k: v for k, v in state.items() if k not in OPERATOR_FIELDS | {'updated_at', 'updated_by'}})}}
    live_control = read_item(ddb, table, 'CONTROL', 'GLOBAL')
    if (live_control.get('active_command') == {'S': 'CLEANUP'}
            and live_control.get('active_request_id') == {'S': request_id}):
        assignments = {'active_command': {'S': 'NONE'}, 'active_request_id': {'S': ''},
            'operation_status': {'S': 'COMPLETE'}, 'operation_updated_at': {'N': str(int(time.time()))}}
        if live_control.get('last_result_sequence') == live_control.get('active_command_sequence'):
            assignments['last_result'] = {'S': 'Cleanup complete. Ready for another start.'}
        # Acknowledge the matching operator command atomically with cycle reset.
        # Use fresh interface fields; inherited settings may contain older timestamps.
        acknowledgement = command_update(table, live_control, assignments)['Update']
        for i, (field, value) in enumerate(state.items()):
            if field in OPERATOR_FIELDS | {'updated_at', 'updated_by'}:
                continue
            acknowledgement['ExpressionAttributeNames'][f'#pin{i}'] = field
            acknowledgement['ExpressionAttributeValues'][f':pin{i}'] = value
            acknowledgement['ConditionExpression'] += f' AND #pin{i} = :pin{i}'
        control_guard = {'Update': acknowledgement}
    ddb.transact_write_items(TransactItems=[
        control_guard, *configuration_check(table, control),
        {'ConditionCheck': {'TableName': table, 'Key': key('LOCK', 'PROVISIONING'), 'ConditionExpression': 'attribute_not_exists(PK)'}},
        {'Put': {'TableName': table, 'Item': {**key('CURRENT'), 'status': {'S': 'UNINITIALIZED'},
            'environment': {'S': env['ENVIRONMENT']}}, **exact_condition(current)}},
        {'Delete': {'TableName': table, 'Key': key('LOCK', 'PROPAGATION')}},
        {'Put': {'TableName': table, 'Item': ready, **exact_condition(request)}}])
    print(json.dumps({'action': 'CLEANUP_COMPLETE', 'request_id': request_id, 'next_request_id': next_id}))


def cleanup_status_alarms(alarms, resources, instance_ids, environment, guard):
    expected = {}
    for instance_id in sorted(instance_ids):
        record = resources.get(instance_id)
        require(record is not None, 'Missing recorded EC2 inventory')
        generation = record['PK']['S'].removeprefix('GEN#')
        name = 'cloud-glider-' + environment + '-gen-' + generation + '-status-check'
        require(name not in expected, 'Alarm identity is ambiguous')
        expected[name] = instance_id
    names = sorted(expected)
    verified = []
    # CloudWatch accepts at most 100 names. Validate the entire recorded set
    # before deleting any alarm, and keep every batch cycle-fenced.
    for offset in range(0, len(names), 100):
        batch = names[offset:offset + 100]
        token = None
        seen_tokens = set()
        while True:
            guard()
            kwargs = {'AlarmNames': batch, 'MaxRecords': 100}
            if token:
                kwargs['NextToken'] = token
            result = alarms.describe_alarms(**kwargs)
            require(not result.get('CompositeAlarms'), 'Alarm identity is ambiguous')
            metrics = result.get('MetricAlarms', [])
            for metric in metrics:
                name = metric.get('AlarmName')
                require(name in batch and name not in verified
                    and metric.get('Namespace') == 'AWS/EC2'
                    and metric.get('MetricName') == 'StatusCheckFailed'
                    and metric.get('Dimensions') == [{'Name': 'InstanceId', 'Value': expected[name]}],
                    'Alarm ownership mismatch')
                verified.append(name)
            token = result.get('NextToken')
            if not token:
                break
            require(metrics and token not in seen_tokens, 'Alarm pagination is ambiguous')
            seen_tokens.add(token)
    for offset in range(0, len(verified), 100):
        guard()
        alarms.delete_alarms(AlarmNames=verified[offset:offset + 100])


def cleanup_reconcile_fence(request):
    guard = exact_condition(request)
    if 'cleanup_reconciled_submissions' not in request:
        guard['ConditionExpression'] += ' AND attribute_not_exists(cleanup_reconciled_submissions)'
    return guard


def cleanup_submission(ddb, ec2, env, control, request, states, submission, marker=None, *, root=False, deadline=None):
    """Resolve one token against EC2 and conditionally write its cleanup inventory."""
    path = submission['PK']['S'].removeprefix('GEN#')
    token = submission.get('token', {}).get('S', '')
    request_id = request['request_id']['S']
    table, generations = env['STATE_TABLE'], env['GENERATION_TABLE']
    if not token or not re.fullmatch(r'r[01]*|[0-9]{6}', path):
        return 'missing or invalid submission identity'
    if submission.get('request_id') != request['request_id']:
        return 'submission belongs to another run'
    if any(item['SK'] == {'S': 'SUBMISSION'} and item['PK'] != submission['PK']
                        and item.get('token') == {'S': token} for item in states):
        return 'client token is shared by multiple submissions'

    try:
        instances = instances_for_token(ec2, token, deadline=deadline)
    except Exception as exc:
        code = getattr(exc, 'response', {}).get('Error', {}).get('Code', type(exc).__name__)
        return f'EC2 lookup failed ({code})'
    if len(instances) > 1:
        return 'multiple EC2 instances returned for client token'

    resources = [item for item in states if item['SK']['S'].startswith('RESOURCE#')
                 and (item['PK'] == submission['PK'] or item.get('client_token') == {'S': token})]
    recorded_id = (request if root else submission).get('instance_id')
    quota_rejected = submission.get('launch_rejection_code') == {'S': 'VcpuLimitExceeded'}
    rejected = submission.get('launch_rejected') == {'BOOL': True} and (
        quota_rejected or 'launch_rejection_code' not in submission)
    operations = []
    updated_request = dict(request)
    settled = {**submission, 'settled': {'BOOL': True}}
    if instances:
        instance = instances[0]
        instance_id = instance.get('InstanceId', '')
        tag_items = instance.get('Tags', [])
        tags = {tag['Key']: tag['Value'] for tag in tag_items}
        expected_tags = {'project': 'cloud-glider', 'environment': env['ENVIRONMENT'],
            'purpose': 'generation-compute', 'propagation-backend': 'ec2',
            'bootstrap-request-id': request_id,
            'aws:ec2launchtemplate:id': control['launch_template_id']['S'],
            'aws:ec2launchtemplate:version': control['launch_template_version']['S']}
        expected_tags['node-path' if path.startswith('r') else 'generation'] = path
        if (instance.get('ClientToken') != token or not re.fullmatch('i-[0-9a-f]{17}', instance_id)
                or len(tags) != len(tag_items) or 'aws:cloudformation:stack-id' in tags
                or any(tags.get(name) != value for name, value in expected_tags.items())
                or instance.get('State', {}).get('Name') not in
                ('pending', 'running', 'stopping', 'stopped', 'shutting-down', 'terminated')):
            return 'EC2 identity or pinned launch template conflicts with submission'
        if quota_rejected or rejected or (recorded_id is not None and recorded_id != {'S': instance_id}):
            return 'EC2 instance conflicts with recorded submission outcome'

        inventory = {**key('GEN#' + path, 'RESOURCE#' + instance_id),
            'request_id': request['request_id'], 'instance_id': {'S': instance_id},
            'client_token': {'S': token}, 'launch_template_id': control['launch_template_id'],
            'launch_template_version': control['launch_template_version']}
        inventory_guard = {'ConditionExpression': 'attribute_not_exists(PK)'}
        if resources:
            if len(resources) != 1 or any(resources[0].get(k) != v for k, v in inventory.items()):
                return 'EC2 instance conflicts with existing inventory'
            inventory = resources[0].copy()
            inventory_guard = exact_condition(inventory)
            # A concurrent termination receipt must survive a stale inventory write.
            for field in TERMINATION_RECEIPT_FIELDS:
                if field not in inventory:
                    inventory_guard['ConditionExpression'] += f' AND attribute_not_exists({field})'
        if instance['State']['Name'] == 'terminated':
            inventory.update(cleanup_termination_receipt(instance))
        volumes = {value['S'] for value in request.get('cleanup_volume_ids', {}).get('L', [])}
        volumes.update(mapping['Ebs']['VolumeId'] for mapping in instance.get('BlockDeviceMappings', [])
                       if 'Ebs' in mapping)
        if volumes:
            updated_request['cleanup_volume_ids'] = {'L': [{'S': volume} for volume in sorted(volumes)]}
        operations.append({'Put': {'TableName': generations, 'Item': inventory, **inventory_guard}})
        settled['instance_id'] = inventory['instance_id']
        if root:
            updated_request.update(status={'S': 'SUBMITTED'}, instance_id=inventory['instance_id'])
    elif rejected and not recorded_id and not resources:
        # The writer clears the throttle receipt before admitting another attempt.
        # Cleanup has closed that gate; quota receipts are terminal for this token.
        settled['aborted'] = {'BOOL': True}
    else:
        return 'no EC2 instance or definitive rejection accounts for the client token'

    # Advance the fence even for an abort, so an overlapping delivery with stale
    # evidence cannot publish NEEDS_ATTENTION after this transaction commits.
    count = int(request.get('cleanup_reconciled_submissions', {'N': '0'})['N'])
    updated_request['cleanup_reconciled_submissions'] = {'N': str(count + 1)}
    operations.append({'Put': {'TableName': table, 'Item': updated_request,
                               **cleanup_reconcile_fence(request)}})
    if not root:
        submission_guard = exact_condition(submission)
        for field in ('instance_id', 'launch_rejected', 'launch_rejection_code', 'aborted'):
            if field not in submission:
                submission_guard['ConditionExpression'] += f' AND attribute_not_exists({field})'
        operations.append({'Put': {'TableName': generations, 'Item': settled, **submission_guard}})
    if marker:
        operations.append({'Delete': {'TableName': table, 'Key': key('LOCK', 'PROVISIONING'),
                                      **exact_condition(marker)}})
    if not command_transaction(ddb, operations):
        return 'submission or cleanup fence changed during reconciliation'
    request.update(updated_request)
    return None


def reconcile_cleanup_submissions(ddb, ec2, env, control, request, states, marker):
    problems = []
    # Leave time in the 60-second Lambda to publish feedback and schedule another
    # delivery even when an EC2 call uses its full SDK timeout.
    read_deadline = time.monotonic() + 20

    def reconcile(submission, marker=None, *, root=False):
        path = submission['PK']['S'].removeprefix('GEN#')
        token = submission.get('token', {}).get('S', '')
        if time.monotonic() >= read_deadline:
            problems.append((path, token, 'reconciliation read budget exhausted'))
            return False
        reason = cleanup_submission(ddb, ec2, env, control, request, states, submission, marker,
                                    root=root, deadline=read_deadline)
        if reason:
            problems.append((path, token, reason))
        return True

    submissions = [item for item in states if item['SK'] == {'S': 'SUBMISSION'}]
    if marker:
        path = 'r' if control.get('configuration_inheritance') == {'BOOL': True} else '000000'
        root = marker.get('token') == {'S': 'bootstrap-' + request['request_id']['S']}
        token = marker.get('client_token' if root else 'token', {}).get('S', '')
        matches = [item for item in submissions if item.get('token') == {'S': token}
                   and item.get('specification_sha256') == marker.get('specification_sha256')]
        if marker.get('request_id') != request['request_id']:
            problems.append((path if root else '?', token, 'provisioning marker belongs to another run'))
        elif root and request.get('status', {}).get('S') in ('CREATING', 'SUBMITTED'):
            submission = {**key('GEN#' + path, 'SUBMISSION'), 'request_id': request['request_id'],
                          'token': {'S': token}}
            reconcile(submission, marker, root=True)
        elif not root and len(matches) == 1 and marker.get('specification_sha256'):
            submission = matches[0]
            submissions.remove(submission)
            reconcile(submission, marker)
        else:
            problems.append((path if root else '?', token, 'provisioning marker did not settle or match a submission'))
    elif request.get('status') == {'S': 'CREATING'}:
        path = 'r' if control.get('configuration_inheritance') == {'BOOL': True} else '000000'
        problems.append((path, '', 'Unsettled bootstrap claim requires inspection (missing provisioning marker)'))

    for submission in submissions:
        quota_receipt = submission.get('launch_rejection_code') == {'S': 'VcpuLimitExceeded'}
        if submission.get('settled') != {'BOOL': False} and not (
                quota_receipt and submission.get('aborted') != {'BOOL': True}):
            continue
        if not reconcile(submission):
            break
    return problems


def cleanup_step(event_request, ddb, ec2, env):
    table = env['STATE_TABLE']
    control, current, hold, request = snapshot(ddb, table)
    if 'cycle_control' in request:
        control = {**control, **request['cycle_control']['M']}
    if request.get('request_id') != event_request.get('request_id'):
        return  # Old stream records cannot operate on a newer chain.
    status = request.get('cleanup_status', {}).get('S')
    if status in ('IDLE', 'COMPLETE'):
        if request.get('cleanup_requested') != {'BOOL': True}:
            return
        begin_cleanup(ddb, table, request)
        request = read_item(ddb, table, 'BOOTSTRAP', 'REQUEST')
    elif status == 'NEEDS_ATTENTION':
        return
    request_id = request['request_id']['S']
    try:
        require('propagation_enabled' not in control, 'Legacy CONTROL requires migration')
        require(control.get('environment') == {'S': env['ENVIRONMENT']}, 'Cleanup environment mismatch')
        require(control.get('generation_table_name') == {'S': env['GENERATION_TABLE']}, 'Generation table requires migration')
        require(cleanup_active(request, request_id)
                and request.get('propagation_enabled') == {'BOOL': False}
                and request.get('bootstrap_requested') == {'BOOL': False}, 'Cleanup gates changed')
        elapsed = int(time.time()) - int(request['cleanup_started_at']['N'])
        # Legacy stack-owned cycles require offline operator migration.
        require(not any(k in request or k in current for k in ('stack_id',)), 'Legacy stack inventory requires offline cleanup')
        require(current.get('status', {}).get('S') in ('UNINITIALIZED', 'CURRENT'), 'Missing or invalid CURRENT')
        require('request_id' not in current or current['request_id'] == {'S': request_id}, 'CURRENT belongs to another cycle')
        require(control.get('propagation_backend') == {'S': 'ec2'}, 'Cleanup requires EC2 backend')
        states = generation_state(ddb, env['GENERATION_TABLE'], request_id)
        require(not any('stack_id' in item for item in states), 'Legacy stack inventory requires offline cleanup')
        marker = read_item(ddb, table, 'LOCK', 'PROVISIONING')
        problems = reconcile_cleanup_submissions(ddb, ec2, env, control, request, states, marker)
        if problems:
            require(elapsed < 180, 'Unsettled EC2 submissions: ' + '; '.join(
                f'node {path}, token {token or "(missing)"}: {reason}' for path, token, reason in problems))
            return
        require(elapsed < 1800, 'Cleanup exceeded 30 minutes; inspect')
        request = cleanup_guard(ddb, table, request_id)
        states = generation_state(ddb, env['GENERATION_TABLE'], request_id)
        resources = {item['instance_id']['S']: item for item in states if 'instance_id' in item
                     and item.get('SK', {}).get('S', '').startswith('RESOURCE#')}
        direct_ids = set(resources) | {v['S'] for v in request.get('cleanup_instance_ids', {}).get('L', [])}
        direct_ids.update(item['instance_id']['S'] for item in (request, current) if 'instance_id' in item)
        volumes = {v['S'] for v in request.get('cleanup_volume_ids', {}).get('L', [])}
        for instance in inspect_instances(ec2, env):
            require(instance['InstanceId'] in resources, 'Unrecorded EC2 instance requires inspection')
        for instance_id in sorted(direct_ids):
            require(re.fullmatch('i-[0-9a-f]{17}', instance_id), 'Invalid EC2 inventory')
            exact = recorded_instance(ec2, instance_id, resources.get(instance_id), control, request_id)
            if exact:
                if exact['State']['Name'] == 'terminated':
                    record_cleanup_termination(ddb, env, request_id, resources[instance_id], exact)
                volumes.update(m['Ebs']['VolumeId'] for m in exact.get('BlockDeviceMappings', []) if 'Ebs' in m)
        cleanup_update(ddb, table, request_id, {
            'cleanup_status': {'S': 'DELETING' if direct_ids else 'VERIFYING'},
            'cleanup_instance_ids': {'L': [{'S': value} for value in sorted(direct_ids)]},
            'cleanup_volume_ids': {'L': [{'S': value} for value in sorted(volumes)]}}, expected=request['cleanup_status']['S'])
        request = cleanup_guard(ddb, table, request_id)
        direct_pending = False
        for instance_id in sorted(direct_ids):
            cleanup_guard(ddb, table, request_id)
            exact = recorded_instance(ec2, instance_id, resources.get(instance_id), control, request_id)
            if exact is not None and exact['State']['Name'] == 'terminated':
                record_cleanup_termination(ddb, env, request_id, resources[instance_id], exact)
            elif exact is not None:
                direct_pending = True
                if exact['State']['Name'] != 'shutting-down':
                    cleanup_guard(ddb, table, request_id)
                    ec2.terminate_instances(InstanceIds=[instance_id])
        if direct_pending:
            return  # Scheduled retry waits for actual termination.
        if direct_ids:
            import boto3
            from botocore.config import Config
            alarms = boto3.client('cloudwatch', region_name='us-west-2', config=Config(connect_timeout=2, read_timeout=5, retries={'total_max_attempts': 1}))
            try:
                cleanup_status_alarms(alarms, resources, direct_ids, env['ENVIRONMENT'],
                    lambda: cleanup_guard(ddb, table, request_id))
            finally:
                alarms.close()
        verify_residuals(ec2, env, volumes)
        control, current, hold, request = snapshot(ddb, table)
        cleanup_guard(ddb, table, request_id)
        complete_cleanup(ddb, table, control, current, request, env)
    except Exception as exc:
        # Keep all gates closed and retain identifiers for operator inspection.
        attention = {'cleanup_status': {'S': 'NEEDS_ATTENTION'},
            'cleanup_requested': {'BOOL': True}, 'propagation_enabled': {'BOOL': False},
            'bootstrap_requested': {'BOOL': False}, 'cleanup_error': {'S': str(exc)[:1000]}}
        try:
            cleanup_update(ddb, table, request_id, attention, reconcile_fence=request)
        except Exception as conflict:
            if (getattr(conflict, 'response', {}).get('Error', {}).get('Code') == 'ConditionalCheckFailedException'
                    or str(conflict) == 'conditional conflict'):
                return
            raise
        raise



def is_cleanup_trigger(record):
    change = record.get('dynamodb', {})
    old, new = change.get('OldImage', {}), change.get('NewImage', {})
    return (record.get('eventName') == 'MODIFY' and new.get('PK') == {'S': 'BOOTSTRAP'}
            and new.get('SK') == {'S': 'REQUEST'} and new.get('cleanup_requested') == {'BOOL': True}
            and (old.get('cleanup_requested') == {'BOOL': False}
                 or (old.get('cleanup_status') == {'S': 'NEEDS_ATTENTION'}
                     and new.get('cleanup_status') == {'S': 'QUIESCING'})))



def command_update(table, control, assignments):
    require(set(assignments) <= OPERATOR_FIELDS, 'Controller cannot change approved settings')
    control = control_state(control)
    guard = exact_condition(control)
    names, values = guard['ExpressionAttributeNames'], guard['ExpressionAttributeValues']
    # Guard absent interface fields too, so a concurrent console edit is never overwritten.
    condition = guard['ConditionExpression']
    for i, field in enumerate(sorted(OPERATOR_FIELDS - control.keys())):
        names[f'#missing{i}'] = field
        condition += f' AND attribute_not_exists(#missing{i})'
    for i, (field, value) in enumerate(assignments.items()):
        names[f'#u{i}'] = field
        values[f':u{i}'] = value
    return {'Update': {'TableName': table, 'Key': key('CONTROL'),
        'UpdateExpression': 'SET ' + ', '.join(f'#u{i} = :u{i}' for i in range(len(assignments))),
        'ConditionExpression': condition, 'ExpressionAttributeNames': names, 'ExpressionAttributeValues': values}}


def command_transaction(ddb, transaction):
    try:
        ddb.transact_write_items(TransactItems=transaction)
        return True
    except Exception as exc:
        if (getattr(exc, 'response', {}).get('Error', {}).get('Code') == 'TransactionCanceledException'
                or str(exc) == 'conditional conflict'):
            return False  # A timer delivery rereads; never overwrite a concurrent request.
        raise


def prepared_request(control, current, request_id='1'):
    require(current.get('status') == {'S': 'UNINITIALIZED'} and not any(
        field in current for field in ('generation', 'stack_id', 'instance_id')), 'CURRENT needs inspection before bootstrap')
    return {**key('BOOTSTRAP', 'REQUEST'), 'schema_version': {'S': '2'},
        'request_id': {'S': request_id}, 'status': {'S': 'READY'},
        'bootstrap_requested': {'BOOL': False}, 'propagation_enabled': {'BOOL': False},
        'cleanup_requested': {'BOOL': False}, 'cleanup_status': {'S': 'IDLE'},
        **approval_reference(control), 'requested_by': {'S': 'lifecycle-controller'},
        'requested_at': {'N': str(int(time.time()))}}


@timed
def consume_command(ddb, env, event_control=None):
    table = env['STATE_TABLE']
    control, current, hold, request = snapshot(ddb, table)
    sequence = int(control.get('command_sequence', {'N': '0'})['N'])
    if event_control is not None and event_control.get('command_sequence', {'N': '0'}) != {'N': str(sequence)}:
        return False  # Duplicate/stale stream delivery cannot consume a later request.
    fields = ('start_requested', 'stop_requested', 'cleanup_requested')
    selected = [field for field in fields if control.get(field) == {'BOOL': True}]
    malformed = [field for field in fields if field in control and type(control[field].get('BOOL')) is not bool]
    if not selected and not malformed:
        return False
    next_sequence = str(sequence + 1)
    feedback = {field: {'BOOL': False} for field in fields}
    feedback.update(command_sequence={'N': next_sequence}, last_result_sequence={'N': next_sequence},
                    operation_updated_at={'N': str(int(time.time()))})
    active = control.get('active_command', {'S': 'NONE'})['S']
    idle_status = control.get('operation_status', {'S': 'IDLE'})

    def reject(message):
        feedback.pop('cycle_initialized', None)
        feedback.update(last_result={'S': message},
                        operation_status=idle_status if active != 'NONE' else {'S': 'REJECTED'})
        return command_transaction(ddb, [command_update(table, control, feedback)])

    if malformed:
        return reject('Request rejected: use Boolean true or false for each request switch.')
    if len(selected) != 1:
        return reject('Request rejected: choose just one switch: start, stop, or cleanup.')
    if 'propagation_enabled' in control:
        return reject('Request rejected: this installation still needs the offline lifecycle migration.')
    action = {'start_requested': 'START', 'stop_requested': 'STOP', 'cleanup_requested': 'CLEANUP'}[selected[0]]
    if isinstance(control, SplitControl) and action == 'START':
        error = control.configuration_error()
        if error:
            return reject('Start rejected: ' + error + '.')
    if (action == 'START' or not isinstance(control, SplitControl)) and control.get('environment') != {'S': env['ENVIRONMENT']}:
        return reject('Request rejected: control environment does not match this Lambda.')
    if (action == 'START' or not isinstance(control, SplitControl)) and control.get('generation_table_name') != {'S': env['GENERATION_TABLE']}:
        return reject('Request rejected: migrate the generation table configuration first.')
    if action == 'START' and control.get('audit_table_name') != {'S': 'cloud-glider-' + env['ENVIRONMENT'] + '-audit'}:
        return reject('Request rejected: migrate the audit table configuration first.')
    original = request
    if not request:
        if control.get('cycle_initialized') == {'BOOL': True}:
            return reject('Request rejected: the internal lifecycle record is missing; inspect before restarting.')
        try:
            request = prepared_request(control, current)
        except (RuntimeError, ValueError) as exc:
            return reject('Request rejected: ' + str(exc))
    if request.get('schema_version') != {'S': '2'}:
        return reject('Request rejected: migrate the legacy lifecycle before using these switches.')
    request_id = request.get('request_id', {}).get('S', '')
    if not re.fullmatch('[1-9][0-9]{0,17}', request_id):
        return reject('Request rejected: the internal cycle identity needs inspection.')
    cleanup_status = request.get('cleanup_status', {}).get('S')
    cleaning = request.get('cleanup_requested') == {'BOOL': True} or cleanup_status not in ('IDLE', 'COMPLETE')
    updated = dict(request)
    extra = []
    feedback['cycle_initialized'] = {'BOOL': True}
    if action == 'START':
        if 'release_revision' in control and not approval_matches(control, request):
            return reject('Start rejected: release is incomplete or CONTROL fingerprint differs.')
        # A request made during cleanup is rejected rather than queued for a later launch.
        if cleaning or active == 'CLEANUP':
            return reject('Start rejected: cleanup is still running or needs attention. Start again after it finishes.')
        if hold:
            return reject('Start rejected: an emergency hold is active. Resolve and clear the hold first.')
        status = request.get('status', {}).get('S')
        if status == 'READY':
            updated.update(bootstrap_requested={'BOOL': True}, propagation_enabled={'BOOL': True})
            if 'release_revision' in control:
                updated.pop('control_sha256', None)
            try:
                if control.get('configuration_inheritance') == {'BOOL': True}:
                    require(control.get('propagation_backend') == {'S': 'ec2'}, 'Inheritance requires EC2')
                    envelope = inherited_envelope(control, request_id, True)
                    updated.update(cycle_control={'M': {k: v for k, v in control.items() if k not in OPERATOR_FIELDS | {'control_sha256'}}},
                        **approval_reference(control),
                        cycle_configuration_sha256={'S': envelope['sha256']},
                        initial_propagation_enabled={'BOOL': True})
                guard(control, current, hold, updated, updated, env, 'READY')
            except KeyError as exc:
                return reject(f'Start rejected: required configuration key {exc.args[0]!r} is missing. Check CONTROL and the bootstrap deployment.')
            except (RuntimeError, ValueError) as exc:
                return reject('Start rejected: ' + str(exc))
            feedback.update(active_command={'S': 'START'}, active_request_id={'S': request_id},
                active_command_sequence={'N': next_sequence}, operation_status={'S': 'STARTING'},
                last_result={'S': 'Start accepted. Bootstrap and propagation are enabled.'})
        elif status == 'SUBMITTED' and current.get('status') == {'S': 'CURRENT'} and current.get('request_id') == {'S': request_id}:
            updated['propagation_enabled'] = {'BOOL': True}
            feedback.update(last_result={'S': 'Propagation enabled for the existing chain; no second bootstrap was created.'},
                            operation_status={'S': 'PROPAGATION_ENABLED'})
        else:
            return reject('Start rejected: bootstrap is already submitted or ambiguous. Inspect it or request cleanup before a new launch.')
        extra = [*configuration_check(table, control), {'ConditionCheck': {'TableName': table,
            'Key': key('HOLD', 'ACTIVE'), 'ConditionExpression': 'attribute_not_exists(PK)'}}]
    elif action == 'STOP':
        updated['propagation_enabled'] = {'BOOL': False}
        feedback.update(last_result={'S': 'Propagation stopped. Running instances remain intact.'},
                        operation_status=idle_status if active != 'NONE' else {'S': 'STOPPED'})
    else:
        updated.update(cleanup_requested={'BOOL': True}, bootstrap_requested={'BOOL': False}, propagation_enabled={'BOOL': False}, cleanup_retry_token={'S': ''})
        if cleanup_status == 'NEEDS_ATTENTION':
            updated.update(cleanup_status={'S': 'QUIESCING'}, cleanup_started_at={'N': str(int(time.time()))}, cleanup_error={'S': ''}, cleanup_retry_token={'S': ''})
        feedback.update(active_command={'S': 'CLEANUP'}, active_request_id={'S': request_id},
            active_command_sequence={'N': next_sequence}, operation_status={'S': 'QUIESCING'},
            last_result={'S': 'Cleanup accepted. Bootstrap and propagation are disabled.'})
    request_guard = exact_condition(original) if original else {'ConditionExpression': 'attribute_not_exists(PK)'}
    transaction = [command_update(table, control, feedback),
        {'Put': {'TableName': table, 'Item': updated, **request_guard}},
        {'ConditionCheck': {'TableName': table, 'Key': key('CURRENT'), **exact_condition(current)}}, *extra]
    return command_transaction(ddb, transaction)


@timed
def operation_feedback(ddb, env, action, request_id, status, message, *, finished=False):
    table = env['STATE_TABLE']
    control = read_item(ddb, table, 'CONTROL', 'GLOBAL')
    if control.get('active_command') != {'S': action} or control.get('active_request_id') != {'S': request_id}:
        return
    assignments = {'operation_status': {'S': status}, 'operation_updated_at': {'N': str(int(time.time()))}}
    # Preserve a newer rejection/stop message while updating the active operation's progress.
    if control.get('last_result_sequence') == control.get('active_command_sequence'):
        assignments['last_result'] = {'S': message}
    if finished:
        assignments.update(active_command={'S': 'NONE'}, active_request_id={'S': ''})
    command_transaction(ddb, [command_update(table, control, assignments)])


def run_operator(ddb, s3, ec2, env, event_control=None):
    consume_command(ddb, env, event_control)
    control, current, hold, request = snapshot(ddb, env['STATE_TABLE'])
    if any(control.get(field) == {'BOOL': True} for field in ('start_requested', 'stop_requested', 'cleanup_requested')):
        return
    action = control.get('active_command', {}).get('S')
    target = control.get('active_request_id', {}).get('S')
    if action not in ('START', 'CLEANUP'):
        return
    if action == 'CLEANUP' and request.get('cleanup_status') == {'S': 'COMPLETE'} and request.get('cleanup_target_request_id') == {'S': target}:
        # Reject requests entered while this operation was finishing before clearing its busy gate.
        consume_command(ddb, env)
        operation_feedback(ddb, env, action, target, 'COMPLETE', 'Cleanup complete. Ready for another start.', finished=True)
        return
    if request.get('request_id') != {'S': target}:
        operation_feedback(ddb, env, action, target, 'NEEDS_ATTENTION', 'Operation stopped: cycle identity changed; inspect the lifecycle record.', finished=True)
        return
    try:
        if action == 'START':
            process(request, ddb, s3, ec2, env)
            operation_feedback(ddb, env, action, target, 'SUBMITTED', 'Bootstrap submitted. Propagation follows its current setting.', finished=True)
        else:
            cleanup_step(request, ddb, ec2, env)
            # A concurrently edited switch must not turn into a queued start after cleanup.
            consume_command(ddb, env)
            fresh = read_item(ddb, env['STATE_TABLE'], 'BOOTSTRAP', 'REQUEST')
            status = fresh.get('cleanup_status', {}).get('S', 'NEEDS_ATTENTION')
            messages = {'QUIESCING': 'Cleanup is waiting for provisioning to settle.',
                'DELETING': 'Cleanup is terminating generation instances.', 'VERIFYING': 'Cleanup is checking for leftover resources.',
                'COMPLETE': 'Cleanup complete. Ready for another start.',
                'NEEDS_ATTENTION': 'Cleanup needs attention: ' + fresh.get('cleanup_error', {}).get('S', 'inspect Lambda logs.')}
            operation_feedback(ddb, env, action, target, status, messages.get(status, 'Cleanup is in progress.'),
                               finished=status == 'COMPLETE')
    except Exception as exc:
        retry_bookkeeping = False
        if action == 'START':
            failed = read_item(ddb, env['STATE_TABLE'], 'BOOTSTRAP', 'REQUEST')
            retry_bookkeeping = (failed.get('request_id') == {'S': target}
                and failed.get('status') == {'S': 'SUBMITTED'}
                and bool(read_item(ddb, env['STATE_TABLE'], 'LOCK', 'PROVISIONING')))
            # The marker fences provisioning while stream retries or an operator
            # recovery verify the submitted instance. Cleanup schedules never launch bootstrap.
            if failed.get('request_id') == {'S': target} and not retry_bookkeeping:
                paused = {**failed, 'bootstrap_requested': {'BOOL': False}, 'propagation_enabled': {'BOOL': False}}
                command_transaction(ddb, [{'Put': {'TableName': env['STATE_TABLE'], 'Item': paused, **exact_condition(failed)}}])
        operation_feedback(ddb, env, action, target, 'NEEDS_ATTENTION', action.title() + ' needs attention: ' + str(exc)[:800],
                           finished=action == 'START' and not retry_bookkeeping)
        raise


def is_operator_trigger(record):
    change = record.get('dynamodb', {})
    old, new = change.get('OldImage', {}), change.get('NewImage', {})
    return (record.get('eventName') == 'MODIFY' and new.get('PK') == {'S': 'CONTROL'} and new.get('SK') == {'S': 'GLOBAL'}
            and any(old.get(field) != new.get(field) for field in ('start_requested', 'stop_requested', 'cleanup_requested')))


ACTIVE_CLEANUP = ('QUIESCING', 'DELETING', 'VERIFYING')


def cleanup_active(request, request_id=None):
    return (request.get('cleanup_requested') == {'BOOL': True}
        and request.get('cleanup_status', {}).get('S') in ACTIVE_CLEANUP
        and (request_id is None or request.get('request_id') == {'S': request_id}))


def cancel_cleanup_retry(scheduler, env, token):
    if not token:
        return
    try:
        scheduler.delete_schedule(GroupName=env['CLEANUP_SCHEDULE_GROUP'], Name=token)
    except Exception as exc:
        if getattr(exc, 'response', {}).get('Error', {}).get('Code') != 'ResourceNotFoundException':
            raise


def schedule_cleanup_retry(ddb, scheduler, env, request_id):
    request = read_item(ddb, env['STATE_TABLE'], 'BOOTSTRAP', 'REQUEST')
    if not cleanup_active(request, request_id):
        return
    token = request.get('cleanup_retry_token', {}).get('S', '')
    if not token:
        sequence = int(request.get('cleanup_retry_sequence', {'N': '0'})['N']) + 1
        token = 'cleanup-' + request_id + '-' + str(sequence)
        due = int(time.time()) + 60
        fields = {'cleanup_retry_sequence': {'N': str(sequence)},
            'cleanup_retry_token': {'S': token}, 'cleanup_retry_at': {'N': str(due)}}
        # A conditional write fences stale/duplicate invocations before creating a schedule.
        ddb.update_item(TableName=env['STATE_TABLE'], Key=key('BOOTSTRAP', 'REQUEST'),
            UpdateExpression='SET #sequence = :sequence, #token = :token, #due = :due',
            ConditionExpression=exact_condition(request)['ConditionExpression'],
            ExpressionAttributeNames={**exact_condition(request)['ExpressionAttributeNames'],
                '#sequence': 'cleanup_retry_sequence', '#token': 'cleanup_retry_token', '#due': 'cleanup_retry_at'},
            ExpressionAttributeValues={**exact_condition(request)['ExpressionAttributeValues'],
                ':sequence': fields['cleanup_retry_sequence'], ':token': fields['cleanup_retry_token'], ':due': fields['cleanup_retry_at']})
        request = {**request, **fields}
    # A fired schedule may already have auto-deleted. Never recreate a past
    # one-time schedule; bounded delivery retries retain the matching token.
    if token and int(request['cleanup_retry_at']['N']) <= int(time.time()):
        return
    target = {'Arn': env['FUNCTION_ARN'], 'RoleArn': env['CLEANUP_RETRY_ROLE_ARN'],
        'Input': json.dumps({'source': 'cloud-glider.cleanup', 'request_id': request_id, 'retry_token': token}, sort_keys=True),
        'RetryPolicy': {'MaximumRetryAttempts': 2, 'MaximumEventAgeInSeconds': 300}}
    expression = 'at(' + datetime.fromtimestamp(int(request['cleanup_retry_at']['N']), timezone.utc).strftime('%Y-%m-%dT%H:%M:%S') + ')'
    args = dict(GroupName=env['CLEANUP_SCHEDULE_GROUP'], Name=token,
        ClientToken=hashlib.sha256(token.encode()).hexdigest(), ScheduleExpression=expression,
        ScheduleExpressionTimezone='UTC', FlexibleTimeWindow={'Mode': 'OFF'},
        ActionAfterCompletion='DELETE', State='ENABLED', Target=target)
    try:
        scheduler.create_schedule(**args)
    except Exception as exc:
        if getattr(exc, 'response', {}).get('Error', {}).get('Code') != 'ConflictException':
            raise
        existing = scheduler.get_schedule(GroupName=args['GroupName'], Name=token)
        require(all(existing.get(field) == args[field] for field in
            ('ScheduleExpression', 'ScheduleExpressionTimezone', 'FlexibleTimeWindow', 'ActionAfterCompletion', 'State', 'Target')),
            'Cleanup retry schedule conflicts; inspect before resuming')
    # AWS creation cannot be atomic with DynamoDB. A raced completion gets at most
    # one harmless stale invocation; remove its schedule when observable here.
    fresh = read_item(ddb, env['STATE_TABLE'], 'BOOTSTRAP', 'REQUEST')
    if not cleanup_active(fresh, request_id) or fresh.get('cleanup_retry_token') != {'S': token}:
        cancel_cleanup_retry(scheduler, env, token)


def finish_cleanup_delivery(ddb, scheduler, env, before):
    request_id = before.get('request_id', {}).get('S')
    if not request_id:
        return
    fresh = read_item(ddb, env['STATE_TABLE'], 'BOOTSTRAP', 'REQUEST')
    old_token = before.get('cleanup_retry_token', {}).get('S', '')
    if not cleanup_active(fresh, request_id):
        cancel_cleanup_retry(scheduler, env, old_token)
        return
    try:
        schedule_cleanup_retry(ddb, scheduler, env, request_id)
        fresh = read_item(ddb, env['STATE_TABLE'], 'BOOTSTRAP', 'REQUEST')
        if old_token and fresh.get('cleanup_retry_token') != {'S': old_token}:
            cancel_cleanup_retry(scheduler, env, old_token)
    except Exception as exc:
        fresh = read_item(ddb, env['STATE_TABLE'], 'BOOTSTRAP', 'REQUEST')
        if cleanup_active(fresh, request_id):
            cleanup_update(ddb, env['STATE_TABLE'], request_id, {
                'cleanup_status': {'S': 'NEEDS_ATTENTION'}, 'cleanup_error': {'S': 'Cleanup retry scheduling failed: ' + str(exc)[:800]}})
            operation_feedback(ddb, env, 'CLEANUP', request_id, 'NEEDS_ATTENTION',
                'Cleanup needs attention: retry scheduling failed; inspect Lambda logs.')
        raise


def retry_cleanup(event, ddb, s3, ec2, scheduler, env):
    request = read_item(ddb, env['STATE_TABLE'], 'BOOTSTRAP', 'REQUEST')
    request_id, token = event.get('request_id'), event.get('retry_token')
    if not isinstance(request_id, str) or not re.fullmatch('[1-9][0-9]{0,17}', request_id):
        return
    if not cleanup_active(request, request_id) or not token or request.get('cleanup_retry_token') != {'S': token}:
        return  # Duplicate delivery, resumed operation, or another cycle: no work and no successor timer.
    before = dict(request)
    # Clear the pending token only after work succeeds. A Lambda timeout retains
    # it for AWS's bounded delivery retry; successful processing replaces it.
    control = read_item(ddb, env['STATE_TABLE'], 'CONTROL', 'GLOBAL')
    try:
        if control.get('active_command') == {'S': 'CLEANUP'} and control.get('active_request_id') == {'S': request_id}:
            run_operator(ddb, s3, ec2, env)
        else:
            cleanup_step(request, ddb, ec2, env)
        fresh = read_item(ddb, env['STATE_TABLE'], 'BOOTSTRAP', 'REQUEST')
        if cleanup_active(fresh, request_id) and fresh.get('cleanup_retry_token') == {'S': token}:
            ddb.update_item(TableName=env['STATE_TABLE'], Key=key('BOOTSTRAP', 'REQUEST'),
                UpdateExpression='SET #token = :empty',
                ConditionExpression=exact_condition(fresh)['ConditionExpression'],
                ExpressionAttributeNames={**exact_condition(fresh)['ExpressionAttributeNames'], '#token': 'cleanup_retry_token'},
                ExpressionAttributeValues={**exact_condition(fresh)['ExpressionAttributeValues'], ':empty': {'S': ''}})
    finally:
        finish_cleanup_delivery(ddb, scheduler, env, before)


def is_terminal_trigger(record):
    image = record.get('dynamodb', {}).get('NewImage', {})
    return (record.get('eventName') == 'MODIFY' and image.get('PK') == {'S': 'CURRENT'}
            and image.get('SK') == {'S': 'GLOBAL'} and image.get('retirement_completed') == {'BOOL': True})


def request_terminal_cleanup(ddb, env, image):
    control, current, hold, request = snapshot(ddb, env['STATE_TABLE'])
    if (hold or any(current.get(k) != image.get(k) for k in ('request_id','generation','instance_id')) or current.get('status') != {'S': 'CURRENT'}
            or current.get('retirement_completed') != {'BOOL': True}
            or current.get('request_id') != request.get('request_id')
            or request.get('propagation_enabled') != {'BOOL': True}
            or request.get('cleanup_requested') != {'BOOL': False}
            or request.get('cleanup_status', {}).get('S') not in ('IDLE', 'COMPLETE')
            or any(control.get(f) != {'BOOL': False} for f in ('start_requested','stop_requested','cleanup_requested'))):
        return False
    pinned = request.get('cycle_control', {}).get('M', control)
    if int(current.get('generation', {}).get('S', '-1')) != int(pinned['max_generation']['N']):
        return False
    table = env['STATE_TABLE']
    return command_transaction(ddb, [
        {'ConditionCheck': {'TableName': table, 'Key': key('CURRENT'), **exact_condition(current)}},
        {'ConditionCheck': {'TableName': table, 'Key': key('BOOTSTRAP', 'REQUEST'), **exact_condition(request)}},
        {'ConditionCheck': {'TableName': table, 'Key': key('HOLD','ACTIVE'), 'ConditionExpression': 'attribute_not_exists(PK)'}},
        command_update(table, control, {'cleanup_requested': {'BOOL': True},
            'last_result': {'S': 'Max generation completed. Automatic cleanup requested.'}, 'operation_updated_at': {'N': str(int(time.time()))}})])


def _handler(event, context):
    env = os.environ
    require(env['AWS_REGION'] == 'us-west-2', 'Unsupported Region')
    ddb, s3, ec2 = [sdk_client(service)
        for service in ('dynamodb', 's3', 'ec2')]
    scheduler = LazyScheduler()
    if event.get('source') == 'cloud-glider.cleanup':
        retry_cleanup(event, ddb, s3, ec2, scheduler, env)
        return
    for record in event.get('Records', []):
        image = record.get('dynamodb', {}).get('NewImage', {})
        if not any(trigger(record) for trigger in (is_operator_trigger, is_bootstrap_trigger, is_cleanup_trigger, is_terminal_trigger)):
            continue
        require(record.get('eventSourceARN') == env['STREAM_ARN'], 'Unexpected event source')
        before = read_item(ddb, env['STATE_TABLE'], 'BOOTSTRAP', 'REQUEST')
        try:
            if is_terminal_trigger(record):
                request_terminal_cleanup(ddb, env, image)
            elif is_operator_trigger(record):
                run_operator(ddb, s3, ec2, env, image)
            elif is_cleanup_trigger(record):
                cleanup_step(image, ddb, ec2, env)
            else:
                process(image, ddb, s3, ec2, env)
        finally:
            finish_cleanup_delivery(ddb, scheduler, env, before)


def handler(event, context):
    global _INVOCATION_COUNT
    _INVOCATION_COUNT += 1
    token = _TIMING.set({"lambda_request_id": getattr(context, "aws_request_id", None),
        "first_invocation": _INVOCATION_COUNT == 1, "invocation_count": _INVOCATION_COUNT})
    try:
        timing_log(phase="handler_entry", module_import_ns=_MODULE_IMPORT_NS)
        for record in event.get("Records", []):
            change = record.get("dynamodb", {})
            image = change.get("NewImage", {})
            timing_log(phase="stream_record", event_id=record.get("eventID"),
                stream_created_at=change.get("ApproximateCreationDateTime"),
                command_sequence=image.get("command_sequence", {}).get("N"),
                request_id=image.get("request_id", {}).get("S"))
        with span("handler"):
            return _handler(event, context)
    finally:
        _TIMING.reset(token)

_MODULE_IMPORT_NS = time.perf_counter_ns() - _MODULE_STARTED
