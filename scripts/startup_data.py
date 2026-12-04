"""Read pinned startup configuration without executing user data."""
import json

def startup_config(text):
    if text.lstrip().startswith('{'):
        payload=json.loads(text)
        if set(payload)!={'schema_version','config'} or payload['schema_version']!='go-bootstrap-v1' or not isinstance(payload['config'],dict):
            raise ValueError('Invalid native startup envelope')
        return payload['config']
    return json.loads(text.split("<<'JSON'\n",1)[1].split('\nJSON',1)[0])
