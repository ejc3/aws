#!/usr/bin/env python3
"""The one file of the packing host that knows whose machine it is (dolphin-labs #14508). AWS is the only provider.

The supervisor, the rule, the firewall and the VMs know cores, memory, a processor and a disk; what a provider has of its own
comes from here: who this machine is, its local disks, the addresses a VM must not reach, when the machine is taken back
(`lost`), what is given to it to run and the input of that, its snapshots, where usage records are written, and what a new
machine is started with (`user_data`). What whoever starts machines needs (`price`, `start`, `list`, `stop`) belongs here too.

Run as a program, before anything is installed, it prints facts() for packing_boot.sh: so boto3 is imported late.
"""
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime
from decimal import Decimal

import packing

METADATA = 'http://169.254.169.254/latest'
CONTROL_REGION = 'us-west-1'
FILES = ('packing.py', 'packing_driver.py', 'packing_host.py', 'packing_vm.sh', 'packing_probe.sh')


class Aws:
    """AWS, as a packing host sees it with its own role: its own rows, its own inputs, its snapshots, its usage records."""
    provider = 'aws'
    forbidden = ('169.254.169.254', 'fd00:ec2::254')      # the metadata service: whoever asks it has the machine's role
    # Asked this, that service answers with this word. A guest's own metadata address answers too, without it.
    ask = ('PUT /latest/api/token HTTP/1.1\r\nHost: metadata\r\nX-aws-ec2-metadata-token-ttl-seconds: 60\r\nContent-Length: 0\r\n'
           'Connection: close\r\n\r\n', 'Server: EC2ws')
    packages = ('python3-boto3',)

    def __init__(self, key='', table='', usage_bucket='', store_bucket='', store_region=''):
        self.key, self.names = key, (table, usage_bucket, store_bucket, store_region)

    def open(self):
        """Connect. Apart from the rest, which needs no boto3."""
        import boto3
        from boto3.dynamodb.conditions import Key
        from botocore.config import Config
        from botocore.exceptions import ClientError
        bounded = Config(connect_timeout=3, read_timeout=8, retries={'total_max_attempts': 2})
        table, self.usage_bucket, self.store_bucket, store_region = self.names
        self.Key, self.ClientError = Key, ClientError
        self.table = boto3.resource('dynamodb', region_name=CONTROL_REGION, config=bounded).Table(table)
        self.ssm = boto3.client('ssm', region_name=CONTROL_REGION, config=bounded)
        self.s3 = boto3.client('s3', region_name=store_region)
        return self

    # ------------------------------------------------------------ this machine
    @staticmethod
    def metadata(path):
        ask = urllib.request.Request(f'{METADATA}/api/token', method='PUT', headers={'X-aws-ec2-metadata-token-ttl-seconds': '60'})
        token = urllib.request.urlopen(ask, timeout=2).read().decode()
        ask = urllib.request.Request(f'{METADATA}/{path}', headers={'X-aws-ec2-metadata-token': token})
        return json.load(urllib.request.urlopen(ask, timeout=2))

    def facts(self):
        """Who this machine is and what it has. `key` names its partition of the table: the ARN, which its role is bound to."""
        me = self.metadata('dynamic/instance-identity/document')
        listed = subprocess.run(['lsblk', '-dn', '-o', 'NAME,TYPE,MODEL'], capture_output=True, text=True, check=True).stdout
        return {'provider': self.provider, 'host': me['instanceId'], 'machine': me['instanceType'],
                'key': f"arn:aws:ec2:{me['region']}:{me['accountId']}:instance/{me['instanceId']}",
                'disks': [f'/dev/{line.split()[0]}' for line in listed.splitlines()
                          if line.split()[1] == 'disk' and 'Amazon EC2 NVMe Instance Storage' in line],
                'forbidden': list(self.forbidden), 'packages': list(self.packages)}

    def lost(self):
        """When this machine is taken back (epoch seconds), or None: a Spot machine hears it two minutes before."""
        try:
            return datetime.fromisoformat(self.metadata('meta-data/spot/instance-action')['time'].replace('Z', '+00:00')).timestamp()
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None     # no notice
            raise

    # ------------------------------------------------------------ its jobs
    def rows(self, since):
        """This host's VM items from the name `since` on, as they are now (a consistent read)."""
        found, page = [], {}
        while True:
            out = self.table.query(ConsistentRead=True, KeyConditionExpression=self.Key('host').eq(self.key)
                                   & self.Key('item').between(packing.VM + since, packing.VM + '~'), **page)
            found += out.get('Items', [])
            if 'LastEvaluatedKey' not in out:
                return found
            page = {'ExclusiveStartKey': out['LastEvaluatedKey']}

    def row(self, name):
        return self.table.get_item(Key={'host': self.key, 'item': packing.VM + name}, ConsistentRead=True).get('Item')

    @staticmethod
    def plain(value):
        return Decimal(str(round(value, 3))) if isinstance(value, float) else value

    def put_state(self, fields):
        self.table.put_item(Item={'host': self.key, 'item': packing.STATE, **{k: self.plain(v) for k, v in fields.items()}})

    def update_vm(self, name, fields):
        """Set fields of a VM's item that exists. The caller may set `stop` meanwhile: neither overwrites."""
        names = {f'#{i}': key for i, key in enumerate(fields)}
        self.table.update_item(
            Key={'host': self.key, 'item': packing.VM + name},
            UpdateExpression='SET ' + ', '.join(f'#{i} = :{i}' for i in range(len(fields))),
            ConditionExpression='attribute_exists(#item)', ExpressionAttributeNames={**names, '#item': 'item'},
            ExpressionAttributeValues={f':{i}': self.plain(v) for i, v in enumerate(fields.values())})

    def input(self, name):
        """What this VM's command gets on its standard input: a secret, deleted before it is used. As in bootstrap.sh: until
        it is written there is no tag to match, so IAM's refusal means "not yet"."""
        parameter = f'/github-runner/bootstrap/{name}'
        for _ in range(30):
            try:
                value = self.ssm.get_parameter(Name=parameter, WithDecryption=True)['Parameter']['Value']
                break
            except self.ClientError as error:
                if error.response.get('Error', {}).get('Code') not in (
                        'ParameterNotFound', 'AccessDeniedException', 'AccessDenied'):
                    raise
                time.sleep(1)
        else:
            raise RuntimeError('no input arrived')
        self.ssm.delete_parameter(Name=parameter)
        return value

    # ------------------------------------------------------------ its records and snapshots
    def keep_usage(self, key, body):
        self.s3.put_object(Bucket=self.usage_bucket, Key=key, Body=body, ContentType='application/json', ContentEncoding='gzip')

    def read_store(self, key):
        return self.s3.get_object(Bucket=self.store_bucket, Key=key)['Body'].read()

    def address(self, key):
        return self.s3.generate_presigned_url('get_object', Params={'Bucket': self.store_bucket, 'Key': key}, ExpiresIn=3600)

    # ------------------------------------------------------------ a new machine
    @staticmethod
    def user_data(settings):
        """What a new packing host is started with: packing_boot.sh with the host's own files and settings in it. Lines that
        are only a comment, and what a file says of itself at its top, stay here: EC2 takes 16 KiB, compressed."""
        def text(name):
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), name)) as f:
                told = re.sub(r'\A(#![^\n]*\n)?""".*?"""\n', r'\1', f.read(), flags=re.S)
                return re.sub(r'(?m)^[ \t]*#(?!!|@@).*\n', '', told)
        files = ''.join(f"cat >\"$LIB/{name}\" <<'PACKING_FILE_END'\n{text(name)}PACKING_FILE_END\n" for name in FILES)
        config = json.dumps(settings)
        if "'" in config:
            raise RuntimeError('a packing setting with a quote in it')
        return text('packing_boot.sh').replace('@@CONFIG@@', config).replace('#@@FILES@@\n', files)


if __name__ == '__main__':
    print(json.dumps(Aws().facts()))
