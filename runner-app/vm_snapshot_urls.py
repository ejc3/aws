"""Leave a CI host's jobs an address for each warm VM snapshot in dolphin-labs' CI store (dolphin-labs#14508).

    vm_snapshot_urls.py BUCKET READER DIRECTORY        as root, with the host's own role

Jobs on a host with nested VMs run as a user who is refused the instance metadata service, and so have no AWS
credentials; no pull request's job may have `id-token: write` either. So the host reads the store for them. For each
vm/SUITE/latest.json, which vm-snapshot.yml writes on main and which names the two objects of `fcvm snapshot pack`,

    {"manifest": "vm/SUITE/.../manifest", "data": "vm/SUITE/.../data"}

it writes DIRECTORY/SUITE.json, {"manifest": URL, "data": URL}, for `fcvm snapshot run --from` or `snapshot hold
--from`. Only READER can read it, and nothing of an address is ever printed. A suite without a usable pointer gets no
file, and its job does without.

Embedded in bootstrap.sh by app_runner.py. Any other host with such jobs calls this same file.
"""
import json
import os
import pwd
import re
import sys
import tempfile

import boto3
from botocore.config import Config

REGION = 'us-east-2'  # the store's (dolphin-labs-ci-store.tf), not the control region the host's environment names
# As long as a host may live (app_runner.py MAX_LIFETIME), so no job outlasts its addresses. They also end with the
# role's credentials that signed them, which EC2 gives a new host for about six hours.
SECONDS = 180 * 60


def addresses(store, bucket, suite):
    """The suite's two addresses, or None when it has no pointer."""
    try:
        body = store.get_object(Bucket=bucket, Key=f'vm/{suite}/latest.json')['Body'].read()
    except store.exceptions.NoSuchKey:
        return None
    pointer = json.loads(body)
    keys = {name: pointer[name] for name in ('manifest', 'data')}
    if not all(key.startswith(f'vm/{suite}/') for key in keys.values()):
        raise ValueError('a pointer outside its suite')
    return {name: store.generate_presigned_url('get_object', Params={'Bucket': bucket, 'Key': key}, ExpiresIn=SECONDS)
            for name, key in keys.items()}


def leave(directory, suite, reader, urls):
    """Whole or not at all, and never readable by another user on the way."""
    descriptor, unfinished = tempfile.mkstemp(dir=directory)  # 0600
    with os.fdopen(descriptor, 'w') as file:
        json.dump(urls, file)
        os.fchmod(descriptor, 0o400)
        os.fchown(descriptor, reader.pw_uid, reader.pw_gid)
    os.replace(unfinished, os.path.join(directory, f'{suite}.json'))


def main(bucket, reader, directory):
    # A regional address in both forms: the default one for this region redirects, which fcvm need not follow.
    store = boto3.client('s3', region_name=REGION, config=Config(
        signature_version='s3v4', s3={'addressing_style': 'virtual'},
        connect_timeout=2, read_timeout=3, retries={'total_max_attempts': 1}))
    try:
        listing = store.list_objects_v2(Bucket=bucket, Prefix='vm/', Delimiter='/')
    except Exception as error:  # its type alone: a message may carry an address
        print(f'github-app-runner: no VM snapshots: the CI store did not answer ({type(error).__name__})')
        return
    reader = pwd.getpwnam(reader)
    os.makedirs(directory, mode=0o755, exist_ok=True)
    left = []
    for prefix in listing.get('CommonPrefixes', []):
        suite = prefix['Prefix'].split('/')[1]
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', suite):
            continue
        try:
            urls = addresses(store, bucket, suite)
            if urls:
                leave(directory, suite, reader, urls)
                left.append(suite)
        except Exception as error:
            print(f'github-app-runner: no VM snapshot for {suite} ({type(error).__name__})')
    print(f"github-app-runner: VM snapshots for: {', '.join(left) or 'no suite'}")


if __name__ == '__main__':
    main(*sys.argv[1:])
