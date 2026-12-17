"""Rerun an ejc3/fcvm metal-runner job once when EC2 reclaimed its spot host mid-job (#1277).

Extends the #488 app-runner spot-rerun contract to Pattern B metal runners (`runner-i-*`) across
all configured runner regions (`us-east-2`, `us-west-1`):

  * Only `Server.SpotInstanceTermination` with `reclaimed_at <= completed_at` earns a rerun.
    Any other end (`Client.InstanceInitiatedShutdown`, missing reason, or a host reclaimed after
    the job ended) is never rerun.
  * EC2 keeps terminated instances for ~1 hour, while a workflow run can outlive that. Each
    2-minute scan caches newly seen `Server.SpotInstanceTermination` metal hosts in DynamoDB
    (`repo = "<REPO>#spot"`, `job = instance_id`, 7-day TTL) so evidence survives long runs.
  * Quiet ticks make zero GitHub API calls when no spot host was reclaimed within SPOT_LOOKBACK
    and no open `spot` rerun record is waiting for its run to finish.
  * At most one automatic rerun per logical job: conditional `PutItem` per job id, conditional
    `UpdateItem` for every state transition, `called = True` written before `POST .../rerun`,
    `jobs?filter=latest` check for lost HTTP responses, and `rerun_parent` check across attempts.
"""

from datetime import datetime, timedelta, timezone
import json
import os
import re
import time
import urllib.error
import urllib.request

import boto3
from botocore.exceptions import BotoCoreError, ClientError


REPO = os.environ.get('REPO', 'ejc3/fcvm')
RERUNS_TABLE = os.environ.get('RERUNS_TABLE', '')
GITHUB_PAT_PARAM = os.environ.get('GITHUB_PAT_PARAM', '/github-runner/pat')
METRIC_NAMESPACE = os.environ.get('METRIC_NAMESPACE', 'GitHubRunners')

RUNNER_NAMES = {'github-runner-arm64', 'github-runner-x86_64'}
END_STATES = ['shutting-down', 'terminated']
RUNNER_INSTANCE_NAME = re.compile(r'^runner-(i-(?:[0-9a-f]{8}|[0-9a-f]{17}))$')
SPOT_REASON = 'Server.SpotInstanceTermination'
RERUN_CONCLUSIONS = ('failure', 'cancelled')

SPOT_LOOKBACK = timedelta(hours=2)
RERUN_WINDOW = timedelta(hours=6)
RERUN_RECORD_DAYS = 7
DISCOVERY_STATUSES = ('in_progress', 'failure')
RUNS_PER_PAGE = 100
MAX_RUN_PAGES = 3
LATEST_JOB_PAGES = 10
GITHUB_TIMEOUT = 15
TIME_MARGIN_SECONDS = 15

dynamodb = boto3.client('dynamodb', region_name='us-west-1')
ssm = boto3.client('ssm', region_name='us-west-1')
cloudwatch = boto3.client('cloudwatch', region_name='us-west-1')
_ec2_clients = {}


def now():
    return datetime.now(timezone.utc)


def ec2_client(region):
    client = _ec2_clients.get(region)
    if client is None:
        client = boto3.client('ec2', region_name=region)
        _ec2_clients[region] = client
    return client


def emit(**fields):
    print(json.dumps(fields, separators=(',', ':')))


def parse_time(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00')) if value else None
    except ValueError:
        return None
    return parsed if parsed is not None and parsed.tzinfo is not None else None


def reclaimed_at(instance):
    """When EC2 ended the host, from StateTransitionReason ('... (YYYY-MM-DD HH:MM:SS GMT)'), or None."""
    found = re.search(r'\((\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) GMT\)', instance.get('StateTransitionReason') or '')
    return datetime.strptime(found.group(1), '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc) if found else None


def spot_reclaim_info(instance, region):
    """Return reclaim metadata if this metal runner ended via Server.SpotInstanceTermination, else None."""
    tags = {t['Key']: t.get('Value') for t in instance.get('Tags') or []}
    if tags.get('Role') != 'github-runner' or tags.get('Name') not in RUNNER_NAMES:
        return None
    iid = instance.get('InstanceId') or ''
    if not re.fullmatch(r'i-(?:[0-9a-f]{8}|[0-9a-f]{17})', iid):
        return None
    if (instance.get('State') or {}).get('Name') not in END_STATES:
        return None
    code = (instance.get('StateReason') or {}).get('Code') or ''
    if code != SPOT_REASON:
        return None
    at = reclaimed_at(instance)
    if at is None:
        return None
    return {
        'instance': iid,
        'region': region,
        'reclaimed_at': at.isoformat(),
        'instance_type': str(instance.get('InstanceType') or ''),
        'zone': str((instance.get('Placement') or {}).get('AvailabilityZone') or ''),
    }


def ddb(value):
    if isinstance(value, bool):
        return {'BOOL': value}
    if isinstance(value, (int, float)):
        return {'N': str(value)}
    return {'S': str(value)}


def rerun_record(item):
    out = {}
    for k, v in item.items():
        out[k] = v.get('S') if 'S' in v else (int(float(v['N'])) if 'N' in v else v.get('BOOL'))
    return out


def spot_partition(repo):
    return f'{repo}#spot'


def record_spot_host(repo, info, timestamp):
    """Persist one verified Server.SpotInstanceTermination metal host; True when newly recorded."""
    item = {
        'repo': ddb(spot_partition(repo)),
        'job': ddb(info['instance']),
        'instance': ddb(info['instance']),
        'region': ddb(info['region']),
        'reclaimed_at': ddb(info['reclaimed_at']),
        'instance_type': ddb(info['instance_type']),
        'zone': ddb(info['zone']),
        'first_seen': ddb(timestamp),
        'ttl': ddb(timestamp + RERUN_RECORD_DAYS * 86400),
    }
    try:
        dynamodb.put_item(
            TableName=RERUNS_TABLE,
            Item=item,
            ConditionExpression='attribute_not_exists(job)',
        )
        return True
    except dynamodb.exceptions.ConditionalCheckFailedException:
        return False


def scan_spot_reclaims(repo, regions):
    """Scan all runner regions for metal hosts reclaimed by spot and cache them in DynamoDB."""
    timestamp = int(now().timestamp())
    recorded, failed_regions = [], []
    for region in regions:
        try:
            pages = ec2_client(region).get_paginator('describe_instances').paginate(
                Filters=[
                    {'Name': 'tag:Role', 'Values': ['github-runner']},
                    {'Name': 'tag:Name', 'Values': sorted(RUNNER_NAMES)},
                    {'Name': 'instance-state-name', 'Values': END_STATES},
                ],
                PaginationConfig={'PageSize': 100},
            )
            for page in pages:
                for reservation in page.get('Reservations') or []:
                    for instance in reservation.get('Instances') or []:
                        info = spot_reclaim_info(instance, region)
                        if info and record_spot_host(repo, info, timestamp):
                            recorded.append(info['instance'])
                            emit(event='fcvm_spot_reclaim_recorded', **info)
        except (BotoCoreError, ClientError) as error:
            failed_regions.append(region)
            emit(event='fcvm_spot_rerun_ec2_error', region=region, error=type(error).__name__)
    return recorded, failed_regions


def recent_spot_hosts(repo, cutoff_epoch):
    """Verified spot-reclaimed metal hosts cached within SPOT_LOOKBACK: {instance_id: record}."""
    hosts, page = {}, {}
    while True:
        response = dynamodb.query(
            TableName=RERUNS_TABLE,
            ConsistentRead=True,
            KeyConditionExpression='repo = :repo',
            FilterExpression='first_seen >= :cutoff',
            ExpressionAttributeValues={
                ':repo': {'S': spot_partition(repo)},
                ':cutoff': {'N': str(cutoff_epoch)},
            },
            **page,
        )
        for item in response.get('Items') or []:
            rec = rerun_record(item)
            iid = rec.get('instance') or rec.get('job')
            if iid:
                hosts[iid] = rec
        if 'LastEvaluatedKey' not in response:
            return hosts
        page = {'ExclusiveStartKey': response['LastEvaluatedKey']}


def open_reruns(repo):
    """This repo's records currently in state 'spot' waiting for their run to finish or rerun."""
    found, page = [], {}
    while True:
        response = dynamodb.query(
            TableName=RERUNS_TABLE,
            ConsistentRead=True,
            KeyConditionExpression='repo = :repo',
            FilterExpression='#s = :spot',
            ExpressionAttributeNames={'#s': 'state'},
            ExpressionAttributeValues={':repo': {'S': repo}, ':spot': {'S': 'spot'}},
            **page,
        )
        found += [rerun_record(item) for item in response.get('Items') or []]
        if 'LastEvaluatedKey' not in response:
            return found
        page = {'ExclusiveStartKey': response['LastEvaluatedKey']}


def known_job_ids(repo):
    """Job ids already recorded for `repo` (any state) so quiet follow-up scans skip them."""
    ids, page = set(), {}
    while True:
        response = dynamodb.query(
            TableName=RERUNS_TABLE,
            ConsistentRead=True,
            KeyConditionExpression='repo = :repo',
            ProjectionExpression='job',
            ExpressionAttributeValues={':repo': {'S': repo}},
            **page,
        )
        for item in response.get('Items') or []:
            if 'S' in item.get('job', {}):
                ids.add(item['job']['S'])
        if 'LastEvaluatedKey' not in response:
            return ids
        page = {'ExclusiveStartKey': response['LastEvaluatedKey']}


def rerun_parent(repo, job, attempt):
    """An earlier-attempt record of ours for the same run and job name that already called /rerun."""
    if not job.get('name'):
        return None
    page = {}
    while True:
        response = dynamodb.query(
            TableName=RERUNS_TABLE,
            ConsistentRead=True,
            KeyConditionExpression='repo = :repo',
            FilterExpression='run_id = :run AND #called = :yes',
            ExpressionAttributeNames={'#called': 'called'},
            ExpressionAttributeValues={
                ':repo': {'S': repo},
                ':run': {'S': str(job['run_id'])},
                ':yes': {'BOOL': True},
            },
            **page,
        )
        for item in response.get('Items') or []:
            rec = rerun_record(item)
            if rec.get('name') == job['name'] and rec.get('run_attempt', 0) < attempt and rec.get('job_id') != str(job['id']):
                return rec
        if 'LastEvaluatedKey' not in response:
            return None
        page = {'ExclusiveStartKey': response['LastEvaluatedKey']}


def move_rerun(repo, rec, to, **fields):
    """Move `rec` from its current state to `to`, setting `fields`; False if another writer moved it."""
    names = {'#s': 'state'}
    values = {':from': {'S': rec['state']}, ':to': {'S': to}}
    sets = ['#s = :to']
    for i, (k, v) in enumerate(sorted(fields.items())):
        names[f'#f{i}'], values[f':f{i}'] = k, ddb(v)
        sets.append(f'#f{i} = :f{i}')
    try:
        dynamodb.update_item(
            TableName=RERUNS_TABLE,
            Key={'repo': {'S': repo}, 'job': {'S': rec['job']}},
            UpdateExpression='SET ' + ', '.join(sets),
            ConditionExpression='#s = :from',
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
    except dynamodb.exceptions.ConditionalCheckFailedException:
        return False
    rec.update(fields, state=to)
    return True


def count_spot(repo, metric):
    cloudwatch.put_metric_data(
        Namespace=METRIC_NAMESPACE,
        MetricData=[{
            'MetricName': metric,
            'Dimensions': [{'Name': 'Repo', 'Value': repo}],
            'Value': 1,
            'Unit': 'Count',
        }],
    )


def get_github_pat():
    return ssm.get_parameter(Name=GITHUB_PAT_PARAM, WithDecryption=True)['Parameter']['Value']


def github(method, path, token, body=None):
    data = json.dumps(body).encode('utf-8') if body is not None else None
    headers = {
        'Authorization': f'Bearer {token}',
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
        'User-Agent': 'ejc3-aws-fcvm-spot-rerun',
    }
    if data is not None:
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(f'https://api.github.com{path}', data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=GITHUB_TIMEOUT) as response:
        raw = response.read()
        return json.loads(raw.decode('utf-8')) if raw else {}


def still_latest(repo, rec, token):
    """True while the record's job is still its run's latest execution of that job."""
    for page in range(1, LATEST_JOB_PAGES + 1):
        jobs = github(
            'GET',
            f"/repos/{repo}/actions/runs/{rec['run_id']}/jobs?filter=latest&per_page=100&page={page}",
            token,
        ).get('jobs') or []
        if any(str(j.get('id')) == rec['job_id'] for j in jobs):
            return True
        if len(jobs) < 100:
            return False
    return True


def has_time(deadline):
    return deadline is None or time.monotonic() < deadline - TIME_MARGIN_SECONDS


def discover_lost_jobs(repo, spot_hosts, token, deadline=None):
    """Match failed/cancelled runner-i-* jobs to verified spot-reclaimed hosts and record them."""
    if not spot_hosts:
        return []
    reclaimed_times = [parse_time(h.get('reclaimed_at')) for h in spot_hosts.values()]
    reclaimed_times = [t for t in reclaimed_times if t is not None]
    if not reclaimed_times:
        return []
    earliest_reclaim = min(reclaimed_times) - timedelta(minutes=10)
    known = known_job_ids(repo)
    seen_runs = set()
    created = []
    timestamp = int(now().timestamp())

    # GitHub lists workflow runs newest created_at first, not updated_at first, so a rerun of an
    # older PR sits behind pages of newer runs. Querying active (in_progress) and failed (failure)
    # runs at per_page=100 without stopping early on an older updated_at reaches old reruns while
    # still skipping stale runs before fetching /jobs (#1386).
    for status in DISCOVERY_STATUSES:
        for page in range(1, MAX_RUN_PAGES + 1):
            if not has_time(deadline):
                break
            runs = github(
                'GET',
                f'/repos/{repo}/actions/runs?status={status}&per_page={RUNS_PER_PAGE}&page={page}',
                token,
            ).get('workflow_runs') or []
            if not runs:
                break
            for run in runs:
                if not has_time(deadline):
                    break
                run_id = run.get('id')
                if run_id is None or run_id in seen_runs:
                    continue
                seen_runs.add(run_id)
                updated = parse_time(run.get('updated_at'))
                if updated is not None and updated < earliest_reclaim:
                    continue
                if run.get('status') == 'completed' and run.get('conclusion') == 'cancelled':
                    continue
                for jpage in range(1, LATEST_JOB_PAGES + 1):
                    if not has_time(deadline):
                        break
                    jobs = github(
                        'GET',
                        f'/repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100&page={jpage}',
                        token,
                    ).get('jobs') or []
                    for job in jobs:
                        job_id = str(job.get('id') or '')
                        if not job_id or job_id in known:
                            continue
                        if job.get('status') != 'completed' or job.get('conclusion') not in RERUN_CONCLUSIONS:
                            continue
                        match = RUNNER_INSTANCE_NAME.fullmatch(str(job.get('runner_name') or ''))
                        if not match:
                            continue
                        iid = match.group(1)
                        host = spot_hosts.get(iid)
                        if not host:
                            continue
                        reclaim_dt = parse_time(host.get('reclaimed_at'))
                        ended_dt = parse_time(job.get('completed_at'))
                        if not (reclaim_dt and ended_dt):
                            continue
                        if reclaim_dt > ended_dt:
                            # Host was reclaimed only after the job ended: a real failure, never rerun.
                            emit(event='fcvm_spot_after_job_end', repo=repo, job_id=job_id, instance=iid,
                                 reclaimed_at=host.get('reclaimed_at'), completed_at=str(job.get('completed_at')))
                            known.add(job_id)
                            continue
                        attempt = int(job.get('run_attempt') or run.get('run_attempt') or 1)
                        parent = rerun_parent(repo, {'id': job_id, 'run_id': run_id, 'name': job.get('name')}, attempt)
                        if parent:
                            emit(event='fcvm_spot_already_rerun', repo=repo, job_id=job_id,
                                 parent_job_id=parent['job_id'], instance=iid)
                            known.add(job_id)
                            continue
                        rec = {
                            'job': job_id,
                            'job_id': job_id,
                            'run_id': str(run_id),
                            'run_attempt': attempt,
                            'name': str(job.get('name') or ''),
                            'instance': iid,
                            'region': str(host.get('region') or ''),
                            'reclaimed_at': str(host.get('reclaimed_at') or ''),
                            'conclusion': str(job.get('conclusion')),
                            'completed_at': str(job.get('completed_at') or ''),
                            'state': 'spot',
                            'first_seen': timestamp,
                            'called': False,
                        }
                        try:
                            dynamodb.put_item(
                                TableName=RERUNS_TABLE,
                                Item={
                                    'repo': {'S': repo},
                                    'ttl': {'N': str(timestamp + RERUN_RECORD_DAYS * 86400)},
                                    **{k: ddb(v) for k, v in rec.items()},
                                },
                                ConditionExpression='attribute_not_exists(job)',
                            )
                        except dynamodb.exceptions.ConditionalCheckFailedException:
                            known.add(job_id)
                            continue
                        known.add(job_id)
                        created.append(rec)
                        emit(event='fcvm_spot_job_lost', repo=repo, job_id=job_id, run_id=str(run_id),
                             instance=iid, region=rec['region'], reclaimed_at=rec['reclaimed_at'],
                             completed_at=rec['completed_at'])
                        count_spot(repo, 'SpotLost')
                    if len(jobs) < 100:
                        break
            if len(runs) < RUNS_PER_PAGE:
                break
    return created


def give_up(repo, rec, why):
    if move_rerun(repo, rec, 'failed'):
        emit(event='fcvm_spot_rerun_failed', repo=repo, job_id=rec['job_id'], reason=why)
        count_spot(repo, 'SpotRerunFailed')


def settle_rerun(repo, rec, token, deadline=None):
    """Advance one open 'spot' rerun record as far as it can go right now."""
    if rec['state'] != 'spot':
        return rec['state']
    t = now()
    run = github('GET', f"/repos/{repo}/actions/runs/{rec['run_id']}", token)
    if int(run.get('run_attempt') or 1) > rec['run_attempt'] and not still_latest(repo, rec, token):
        if rec.get('called'):
            if move_rerun(repo, rec, 'rerun'):
                count_spot(repo, 'SpotRerun')
        else:
            move_rerun(repo, rec, 'superseded')
            emit(event='fcvm_spot_rerun_superseded', repo=repo, job_id=rec['job_id'], reason='rerun-externally')
        return rec['state']
    if run.get('status') == 'completed' and run.get('conclusion') == 'cancelled':
        move_rerun(repo, rec, 'superseded')
        emit(event='fcvm_spot_rerun_superseded', repo=repo, job_id=rec['job_id'], reason='run-cancelled')
        return rec['state']
    expired = t - datetime.fromtimestamp(rec['first_seen'], timezone.utc) > RERUN_WINDOW
    if run.get('status') != 'completed':
        if expired:
            give_up(repo, rec, f"run still {run.get('status')} after {RERUN_WINDOW}")
        return rec['state']
    if not has_time(deadline):
        return rec['state']
    if not move_rerun(repo, rec, 'spot', called=True):
        return rec['state']
    try:
        github('POST', f"/repos/{repo}/actions/jobs/{rec['job_id']}/rerun", token, body={})
    except urllib.error.HTTPError as error:
        detail = error.read(300).decode('utf-8', 'replace') if hasattr(error, 'read') else ''
        emit(event='fcvm_spot_rerun_refused', repo=repo, job_id=rec['job_id'], status=error.code,
             detail=detail[:200])
        move_rerun(repo, rec, 'spot', called=False, error=str(error.code))
        if expired:
            give_up(repo, rec, f'GitHub refused rerun ({error.code}) for {RERUN_WINDOW}')
        return rec['state']
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        emit(event='fcvm_spot_rerun_no_answer', repo=repo, job_id=rec['job_id'], error=type(error).__name__)
        return rec['state']
    if move_rerun(repo, rec, 'rerun'):
        emit(event='fcvm_spot_rerun_triggered', repo=repo, job_id=rec['job_id'],
             run_id=rec['run_id'], run_attempt=rec['run_attempt'], instance=rec.get('instance', ''))
        count_spot(repo, 'SpotRerun')
    return rec['state']


def handler(event, context):
    if not RERUNS_TABLE:
        raise ValueError('RERUNS_TABLE must be set')
    regions = json.loads(os.environ.get('RUNNER_REGIONS', '[]'))
    if not isinstance(regions, list) or not regions or not all(isinstance(r, str) and re.fullmatch(r'[a-z0-9-]+', r) for r in regions):
        raise ValueError('RUNNER_REGIONS must list the runner regions')

    remaining_ms = getattr(context, 'get_remaining_time_in_millis', None)
    deadline = time.monotonic() + remaining_ms() / 1000 if callable(remaining_ms) else None

    recorded_hosts, failed_regions = scan_spot_reclaims(REPO, regions)
    cutoff = int((now() - SPOT_LOOKBACK).timestamp())
    spot_hosts = recent_spot_hosts(REPO, cutoff)
    pending = open_reruns(REPO)

    discovered, outcomes = [], {}
    if spot_hosts or pending:
        token = get_github_pat()
        if spot_hosts and has_time(deadline):
            discovered = discover_lost_jobs(REPO, spot_hosts, token, deadline=deadline)
            if discovered:
                pending = open_reruns(REPO)
        for rec in sorted(pending, key=lambda r: r.get('first_seen', 0)):
            if not has_time(deadline):
                break
            try:
                state = settle_rerun(REPO, rec, token, deadline=deadline)
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                emit(event='fcvm_spot_rerun_check_error', repo=REPO, job_id=rec.get('job_id'),
                     error=type(error).__name__)
                state = 'error'
            outcomes[state] = outcomes.get(state, 0) + 1

    if failed_regions:
        raise RuntimeError(f'Spot rerun EC2 scan failed in: {", ".join(failed_regions)}')

    result = {
        'recorded_hosts': len(recorded_hosts),
        'recent_spot_hosts': len(spot_hosts),
        'discovered_jobs': len(discovered),
        'outcomes': outcomes,
    }
    emit(event='fcvm_spot_rerun_tick', **result)
    return result
