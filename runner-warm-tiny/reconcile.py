"""Maintain a small warm spot pool for seconds-long dolphin-labs Linux jobs (#1292).

Runs every 2 minutes with reserved concurrency 1:
  * Keeps TARGET_HOSTS (default 2) diversified xlarge spot hosts spread across us-west-1a and
    us-west-1c, each running SLOTS (default 2) persistent listeners labeled [dolphin, tiny].
  * Rotates hosts cleanly at MAX_AGE_HOURS (12h): launches the fresh replacement first, then
    deregisters and terminates the aging host once all its slots are idle (hard cap 13h).
  * Reaps hosts that never register a slot within BOOT_GRACE_MINUTES (10m) and removes offline
    GitHub registrations whose host is gone.
  * Emits GitHubAppRunner/WarmTinyLiveHosts and GitHubAppRunner/WarmTinyOnlineSlots.
"""

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.request

import boto3


REPO = os.environ.get('REPO', 'dolphin-labs-hq/dolphin-labs')
OWNER, REPO_NAME = REPO.split('/', 1)
LABELS = os.environ.get('LABELS', 'dolphin,tiny')
ROLE = 'github-warm-tiny-runner'
IMAGE_NAME = os.environ.get('IMAGE_NAME', 'dolphin-labs-runner')
IMAGE_PURPOSE = 'github-app-runner-image'
CANONICAL_AMI_PARAM = '/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id'
RUNNER_APP_SECRET = os.environ.get('RUNNER_APP_SECRET', 'github-app/runners')
METRIC_NAMESPACE = os.environ.get('METRIC_NAMESPACE', 'GitHubAppRunner')

TARGET_HOSTS = int(os.environ.get('TARGET_HOSTS', '2'))
SLOTS = int(os.environ.get('SLOTS', '2'))
VOLUME_GB = int(os.environ.get('VOLUME_GB', '40'))
BOOT_GRACE = timedelta(minutes=int(os.environ.get('BOOT_GRACE_MINUTES', '10')))
MAX_AGE = timedelta(hours=int(os.environ.get('MAX_AGE_HOURS', '12')))
HARD_MAX_AGE = timedelta(hours=int(os.environ.get('HARD_MAX_AGE_HOURS', '13')))

WARM_RUNNER_RE = re.compile(r'^warm-(i-(?:[0-9a-f]{8}|[0-9a-f]{17}))-(\d+)$')
BOOTSTRAP_PATH = Path(__file__).resolve().parent / 'bootstrap.sh'
_SHA256_DIGEST_INFO = bytes.fromhex('3031300d060960864801650304020105000420')

ec2 = boto3.client('ec2', region_name='us-west-1')
ssm = boto3.client('ssm', region_name='us-west-1')
secrets = boto3.client('secretsmanager', region_name='us-west-1')
cloudwatch = boto3.client('cloudwatch', region_name='us-west-1')
sts = boto3.client('sts', region_name='us-west-1')

_ACCOUNT = None


def now():
    return datetime.now(timezone.utc)


def account_id():
    global _ACCOUNT
    if not _ACCOUNT:
        _ACCOUNT = sts.get_caller_identity()['Account']
    return _ACCOUNT


def emit(**fields):
    print(json.dumps(fields, separators=(',', ':')))


def tag(instance, key):
    for item in instance.get('Tags') or []:
        if item.get('Key') == key:
            return item.get('Value') or ''
    return ''


def _der(buf, i):
    t, length = buf[i], buf[i + 1]
    i += 2
    if length & 0x80:
        width = length & 0x7f
        length, i = int.from_bytes(buf[i:i + width], 'big'), i + width
    return t, buf[i:i + length], i + length


def rsa_private_numbers(pem):
    der = base64.b64decode(''.join(l for l in pem.strip().splitlines() if not l.startswith('-----')))
    _, seq, _ = _der(der, 0)
    if 'BEGIN PRIVATE KEY' in pem:
        _, _, i = _der(seq, 0)
        _, _, i = _der(seq, i)
        _, inner, _ = _der(seq, i)
        _, seq, _ = _der(inner, 0)
    ints, i = [], 0
    while len(ints) < 4:
        _, val, i = _der(seq, i)
        ints.append(int.from_bytes(val, 'big'))
    return ints[1], ints[3]


def rs256(message, pem):
    n, d = rsa_private_numbers(pem)
    k = (n.bit_length() + 7) // 8
    digest_info = _SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    em = b'\x00\x01' + b'\xff' * (k - len(digest_info) - 3) + b'\x00' + digest_info
    return pow(int.from_bytes(em, 'big'), d, n).to_bytes(k, 'big')


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def app_jwt(app_id, pem, at=None):
    at = int(time.time() if at is None else at)
    head = _b64url(json.dumps({'alg': 'RS256', 'typ': 'JWT'}, separators=(',', ':')).encode())
    body = _b64url(json.dumps({'iat': at - 60, 'exp': at + 540, 'iss': str(app_id)}, separators=(',', ':')).encode())
    return f'{head}.{body}.{_b64url(rs256(f"{head}.{body}".encode(), pem))}'


def github(method, path, token, body=None):
    data = None if body is None else json.dumps(body).encode('utf-8')
    headers = {
        'Authorization': f'Bearer {token}',
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
        'User-Agent': 'ejc3-aws-warm-tiny-runner',
    }
    if data is not None:
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request('https://api.github.com' + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=10) as resp:
        raw = resp.read(4_000_000)
    return json.loads(raw) if raw else {}


def repo_token():
    """Mint a 1-hour GitHub App installation token narrowed to REPO and administration:write."""
    creds = json.loads(secrets.get_secret_value(SecretId=RUNNER_APP_SECRET)['SecretString'])
    installation = creds['installations'][OWNER]
    jwt = app_jwt(creds['app_id'], creds['private_key'])
    resp = github(
        'POST',
        f'/app/installations/{installation}/access_tokens',
        jwt,
        body={'repositories': [REPO_NAME], 'permissions': {'administration': 'write'}},
    )
    return resp['token']


def list_warm_runners(token):
    """All repo-level runners matching warm-i-<hex>-<slot>."""
    found = []
    for page in range(1, 10):
        runners = github('GET', f'/repos/{REPO}/actions/runners?per_page=100&page={page}', token).get('runners') or []
        for r in runners:
            m = WARM_RUNNER_RE.fullmatch(str(r.get('name') or ''))
            if m:
                found.append({
                    'id': r['id'],
                    'name': r['name'],
                    'instance_id': m.group(1),
                    'status': r.get('status'),
                    'busy': bool(r.get('busy')),
                })
        if len(runners) < 100:
            break
    return found


def delete_runner(runner_id, token):
    try:
        github('DELETE', f'/repos/{REPO}/actions/runners/{runner_id}', token)
        return True
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return True
        if err.code == 422:
            return False  # runner became busy right before delete
        raise


def list_live_hosts():
    hosts = []
    pages = ec2.get_paginator('describe_instances').paginate(Filters=[
        {'Name': 'tag:Role', 'Values': [ROLE]},
        {'Name': 'tag:Repo', 'Values': [REPO]},
        {'Name': 'instance-state-name', 'Values': ['pending', 'running']},
    ])
    for page in pages:
        for res in page.get('Reservations') or []:
            hosts.extend(res.get('Instances') or [])
    return hosts


def pick_image():
    """Newest prebuilt dolphin-labs-runner AMI owned by this account, or Canonical Ubuntu 24.04."""
    if IMAGE_NAME:
        try:
            acct = account_id()
            listed = ec2.describe_images(Owners=['self'], Filters=[
                {'Name': 'state', 'Values': ['available']},
                {'Name': 'architecture', 'Values': ['x86_64']},
                {'Name': 'tag:Purpose', 'Values': [IMAGE_PURPOSE]},
                {'Name': 'tag:Image', 'Values': [IMAGE_NAME]},
                {'Name': 'tag:Repo', 'Values': [REPO]},
            ]).get('Images') or []
            ours = [i for i in listed if i.get('OwnerId') == acct and i.get('State') == 'available'
                    and tag(i, 'Purpose') == IMAGE_PURPOSE and tag(i, 'Image') == IMAGE_NAME and tag(i, 'Repo') == REPO]
            if ours:
                best = max(ours, key=lambda i: i['CreationDate'])
                return best['ImageId'], best.get('RootDeviceName') or '/dev/sda1'
        except Exception as err:
            emit(event='warm_tiny_image_lookup_error', error=type(err).__name__)
    ami = ssm.get_parameter(Name=CANONICAL_AMI_PARAM)['Parameter']['Value']
    return ami, '/dev/sda1'


def render_user_data():
    script = (BOOTSTRAP_PATH.read_text()
              .replace('@@REPO@@', REPO)
              .replace('@@LABELS@@', LABELS)
              .replace('@@SLOTS@@', str(SLOTS)))
    return base64.b64encode(script.encode('utf-8')).decode('ascii')


def broker_token(instance_id, reg_token):
    arn = f'arn:aws:ec2:us-west-1:{account_id()}:instance/{instance_id}'
    ssm.put_parameter(
        Name=f'/github-runner/bootstrap/{instance_id}',
        Description='One-host GitHub Actions warm-tiny bootstrap credential',
        Value=reg_token,
        Type='SecureString',
        Overwrite=False,
        Tags=[{'Key': 'Role', 'Value': ROLE}, {'Key': 'InstanceArn', 'Value': arn}],
    )


def delete_bootstrap(instance_id):
    try:
        ssm.delete_parameter(Name=f'/github-runner/bootstrap/{instance_id}')
    except Exception:
        pass


def launch_warm_host(subnets, instance_types, token):
    """Launch one diversified xlarge spot host in the preferred subnet order and broker its token."""
    ami_id, root_dev = pick_image()
    reg_token = github('POST', f'/repos/{REPO}/actions/runners/registration-token', token)['token']
    user_data = render_user_data()
    sg_id = os.environ['SECURITY_GROUP_ID']
    profile = os.environ['INSTANCE_PROFILE']

    common_tags = [
        {'Key': 'Name', 'Value': 'github-app-runner-dolphin-tiny'},
        {'Key': 'Role', 'Value': ROLE},
        {'Key': 'Repo', 'Value': REPO},
        {'Key': 'Size', 'Value': 'tiny'},
        {'Key': 'Vcpus', 'Value': '4'},
        {'Key': 'InspectorEc2Exclusion', 'Value': 'true'},
    ]
    refused = []
    for subnet in subnets:
        for itype in instance_types:
            try:
                resp = ec2.run_instances(
                    MinCount=1,
                    MaxCount=1,
                    ImageId=ami_id,
                    InstanceType=itype,
                    NetworkInterfaces=[{
                        'DeviceIndex': 0,
                        'SubnetId': subnet['subnet_id'],
                        'Groups': [sg_id],
                        'AssociatePublicIpAddress': True,
                    }],
                    IamInstanceProfile={'Name': profile},
                    InstanceMarketOptions={'MarketType': 'spot', 'SpotOptions': {'SpotInstanceType': 'one-time'}},
                    InstanceInitiatedShutdownBehavior='terminate',
                    MetadataOptions={'HttpTokens': 'required', 'HttpEndpoint': 'enabled',
                                     'HttpPutResponseHopLimit': 1, 'InstanceMetadataTags': 'enabled'},
                    BlockDeviceMappings=[{
                        'DeviceName': root_dev,
                        'Ebs': {'VolumeSize': VOLUME_GB, 'VolumeType': 'gp3', 'Encrypted': True, 'DeleteOnTermination': True},
                    }],
                    UserData=user_data,
                    TagSpecifications=[
                        {'ResourceType': 'instance', 'Tags': common_tags},
                        {'ResourceType': 'volume', 'Tags': [{'Key': 'Role', 'Value': ROLE}, {'Key': 'Repo', 'Value': REPO}]},
                        {'ResourceType': 'network-interface', 'Tags': [{'Key': 'Role', 'Value': ROLE}]},
                    ],
                )
            except Exception as err:
                code = (getattr(err, 'response', None) or {}).get('Error', {}).get('Code') or type(err).__name__
                refused.append(f"{itype}@{subnet['availability_zone']}:{code}")
                continue
            iid = resp['Instances'][0]['InstanceId']
            try:
                broker_token(iid, reg_token)
            except Exception:
                try:
                    ec2.terminate_instances(InstanceIds=[iid])
                except Exception:
                    pass
                raise
            emit(event='warm_tiny_launched', instance_id=iid, instance_type=itype,
                 az=subnet['availability_zone'], ami=ami_id)
            return iid, subnet['availability_zone']
    raise RuntimeError(f'All warm-tiny spot pools refused: {", ".join(refused[:8])}')


def publish_metrics(live_hosts, online_slots):
    cloudwatch.put_metric_data(
        Namespace=METRIC_NAMESPACE,
        MetricData=[
            {'MetricName': 'WarmTinyLiveHosts', 'Value': live_hosts, 'Unit': 'Count'},
            {'MetricName': 'WarmTinyOnlineSlots', 'Value': online_slots, 'Unit': 'Count'},
        ],
    )


def handler(event, context):
    target = int(os.environ.get('TARGET_HOSTS', str(TARGET_HOSTS)))
    subnets = json.loads(os.environ['LAUNCH_SUBNETS'])
    instance_types = json.loads(os.environ['INSTANCE_TYPES'])
    t = now()

    token = repo_token()
    hosts = list_live_hosts()
    runners = list_warm_runners(token)

    live_ids = {h['InstanceId'] for h in hosts}
    by_host = {}
    for r in runners:
        by_host.setdefault(r['instance_id'], []).append(r)

    # 1. Remove offline GitHub registrations whose EC2 instance is gone.
    orphans_removed = 0
    for r in runners:
        if r['instance_id'] not in live_ids and r['status'] == 'offline':
            if delete_runner(r['id'], token):
                orphans_removed += 1

    # 2. Reap hosts that failed to register after BOOT_GRACE or hit HARD_MAX_AGE.
    terminated = []
    remaining = []
    for h in hosts:
        iid = h['InstanceId']
        age = t - h['LaunchTime']
        slots = by_host.get(iid, [])
        online = [s for s in slots if s['status'] == 'online']
        if age >= HARD_MAX_AGE or (age >= BOOT_GRACE and not online):
            reason = 'hard-max-age' if age >= HARD_MAX_AGE else 'boot-timeout'
            for s in slots:
                delete_runner(s['id'], token)
            delete_bootstrap(iid)
            ec2.terminate_instances(InstanceIds=[iid])
            terminated.append(iid)
            emit(event='warm_tiny_terminated', instance_id=iid, reason=reason, age_minutes=int(age.total_seconds() // 60))
        else:
            remaining.append(h)

    # 3. Split remaining hosts into fresh (< MAX_AGE) and aging (>= MAX_AGE).
    fresh, aging = [], []
    for h in remaining:
        (aging if (t - h['LaunchTime']) >= MAX_AGE else fresh).append(h)

    # 4. Launch fresh hosts to reach target, balancing across AZs.
    launched = []
    if len(fresh) < target:
        az_counts = {s['availability_zone']: 0 for s in subnets}
        for h in fresh:
            az = (h.get('Placement') or {}).get('AvailabilityZone') or ''
            if az in az_counts:
                az_counts[az] += 1
        for _ in range(target - len(fresh)):
            ordered = sorted(subnets, key=lambda s: az_counts.get(s['availability_zone'], 0))
            iid, az = launch_warm_host(ordered, instance_types, token)
            az_counts[az] = az_counts.get(az, 0) + 1
            launched.append(iid)

    # 5. Cleanly drain aging hosts (or excess hosts if target was lowered to 0) once replacements are online.
    ready_fresh = sum(1 for h in fresh if any(s['status'] == 'online' for s in by_host.get(h['InstanceId'], [])))
    drain_pool = list(aging)
    if target == 0:
        drain_pool = list(remaining)
    elif len(fresh) > target:
        drain_pool.extend(sorted(fresh, key=lambda h: h['LaunchTime'])[:len(fresh) - target])

    if target == 0 or ready_fresh >= target:
        for h in drain_pool:
            iid = h['InstanceId']
            slots = by_host.get(iid, [])
            if any(s['busy'] for s in slots):
                continue
            if all(delete_runner(s['id'], token) for s in slots):
                delete_bootstrap(iid)
                ec2.terminate_instances(InstanceIds=[iid])
                terminated.append(iid)
                emit(event='warm_tiny_terminated', instance_id=iid, reason='rotated-idle')

    online_slots = sum(
        1 for h in remaining if h['InstanceId'] not in terminated
        for s in by_host.get(h['InstanceId'], []) if s['status'] == 'online'
    )
    live_count = len([h for h in remaining if h['InstanceId'] not in terminated]) + len(launched)
    publish_metrics(live_count, online_slots)

    result = {
        'target': target,
        'live_hosts': live_count,
        'online_slots': online_slots,
        'launched': launched,
        'terminated': terminated,
        'orphans_removed': orphans_removed,
    }
    emit(event='warm_tiny_reconcile', **result)
    return result
