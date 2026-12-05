"""Personal local access, restricted to one identity and explicitly approved roles."""
import json
import ssl
import urllib.parse
import urllib.request
import boto3
from asgiref.sync import sync_to_async
from consoleme.config import config
from consoleme.default_plugins.plugins.aws.aws import Aws


def authorized(user, role=None):
    if user != config.get('local_access.email'):
        raise PermissionError('This local instance is restricted to its owner')
    # Service-linked roles are AWS-managed service identities, never local
    # console targets, even if accidentally included in configuration.
    excluded = config.get('local_access.excluded_roles', [])
    roles = [arn for arn in config.get('local_access.roles', [])
             if ':role/aws-service-role/' not in arn and arn not in excluded]
    if role is not None and role not in roles:
        raise PermissionError('Role is not authorized for this local instance')
    return roles


class LocalAws(Aws):
    async def get_credentials(self, user, role, enforce_ip_restrictions=True,
                              user_role=False, account_id=None, custom_ip_restrictions=None):
        authorized(user, role)
        if user_role or custom_ip_restrictions or config.get('aws.ip_restrictions'):
            raise PermissionError('Dynamic roles and IP-restricted sessions are unsupported by this local adapter')
        session = boto3.Session()
        client = session.client('sts', region_name='us-east-1')
        identity = await sync_to_async(client.get_caller_identity)()
        expected = 'arn:aws:sts::482268323955:assumed-role/' + config.get('local_access.manager_role_name') + '/saraislet'
        if identity['Arn'] != expected:
            raise PermissionError('Backend must use the owner’s GliderManager Identity Center session')
        if role == config.get('local_access.manager_role_arn'):
            credentials = session.get_credentials()
            frozen = credentials.get_frozen_credentials()
            # Refreshable process credentials provide the actual SSO expiry.
            expiration = getattr(credentials, '_expiry_time', None)
            if not frozen.token or expiration is None:
                raise PermissionError('Only expiring temporary credentials are accepted')
            return {'Credentials': {'AccessKeyId': frozen.access_key,
                'SecretAccessKey': frozen.secret_key, 'SessionToken': frozen.token,
                'Expiration': int(expiration.timestamp())}, 'AssumedRoleUser': {'Arn': identity['Arn']}}
        result = await sync_to_async(client.assume_role)(RoleArn=role,
            RoleSessionName=user.lower(), DurationSeconds=3600)
        result['Credentials']['Expiration'] = int(result['Credentials']['Expiration'].timestamp())
        return result

    async def generate_url(self, user, role, region='us-east-1', user_role=False, account_id=None):
        result = await self.get_credentials(user, role, user_role=user_role, account_id=account_id)
        credentials = result['Credentials']
        session = {'sessionId': credentials['AccessKeyId'], 'sessionKey': credentials['SecretAccessKey'],
                   'sessionToken': credentials['SessionToken']}
        endpoint = 'https://signin.aws.amazon.com/federation'
        # AWS supports STS and SSO role credentials with getSigninToken. Do not
        # request a new duration for a pre-existing SSO session.
        query = urllib.parse.urlencode({'Action':'getSigninToken','Session':json.dumps(session)})
        def token_request():
            with urllib.request.urlopen(endpoint + '?' + query, context=ssl.create_default_context(), timeout=15) as response:
                return json.load(response)['SigninToken']
        token = await sync_to_async(token_request)()
        return endpoint + '?' + urllib.parse.urlencode({'Action':'login','Issuer':'Anna Sarai',
            'Destination':f'https://{region}.console.aws.amazon.com/', 'SigninToken':token})


# Import after LocalAws exists: the upstream mapping module resolves its AWS
# entry point at import time.
from consoleme.default_plugins.plugins.group_mapping.group_mapping import GroupMapping


class LocalGroupMapping(GroupMapping):
    async def get_eligible_roles(self, username, groups, user_role, console_only, **kwargs):
        return list(authorized(username)) if username == config.get('local_access.email') else []
