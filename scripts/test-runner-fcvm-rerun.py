#!/usr/bin/env python3
"""Unit and Terraform boundary tests for ejc3/fcvm metal-runner spot reruns (#1277)."""

from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sys
import types
import unittest
import urllib.error
import urllib.parse


ROOT = Path(__file__).resolve().parent.parent
RERUN_PY = ROOT / 'runner-fcvm-rerun' / 'rerun.py'
RERUN_TF = (ROOT / 'runner-fcvm-rerun.tf').read_text()
VPC_TF = (ROOT / 'runner-vpc.tf').read_text()
AUTOSCALE_TF = (ROOT / 'runner-autoscale.tf').read_text()


class ConditionalCheckFailedException(Exception):
    pass


class FakeDynamo:
    class exceptions:
        ConditionalCheckFailedException = ConditionalCheckFailedException

    def __init__(self):
        self.items = {}  # (repo, job) -> ddb item

    def put_item(self, TableName, Item, ConditionExpression=None):
        key = (Item['repo']['S'], Item['job']['S'])
        if ConditionExpression == 'attribute_not_exists(job)' and key in self.items:
            raise ConditionalCheckFailedException()
        self.items[key] = json.loads(json.dumps(Item))

    def update_item(self, TableName, Key, UpdateExpression, ConditionExpression=None,
                    ExpressionAttributeNames=None, ExpressionAttributeValues=None):
        key = (Key['repo']['S'], Key['job']['S'])
        item = self.items.get(key)
        if item is None:
            raise ConditionalCheckFailedException()
        names = ExpressionAttributeNames or {}
        values = ExpressionAttributeValues or {}
        if ConditionExpression == '#s = :from':
            if item.get(names['#s']) != values[':from']:
                raise ConditionalCheckFailedException()
        assert UpdateExpression.startswith('SET ')
        for part in UpdateExpression[4:].split(', '):
            lhs, rhs = [x.strip() for x in part.split('=')]
            attr = names.get(lhs, lhs)
            item[attr] = json.loads(json.dumps(values[rhs]))

    def query(self, TableName, KeyConditionExpression, ExpressionAttributeValues,
              FilterExpression=None, ExpressionAttributeNames=None, ProjectionExpression=None,
              ConsistentRead=False):
        repo = ExpressionAttributeValues[':repo']['S']
        names = ExpressionAttributeNames or {}
        out = []
        for (r, _), item in sorted(self.items.items()):
            if r != repo:
                continue
            if FilterExpression == 'first_seen >= :cutoff':
                if int(item['first_seen']['N']) < int(ExpressionAttributeValues[':cutoff']['N']):
                    continue
            elif FilterExpression == '#s = :spot':
                if item.get(names['#s']) != ExpressionAttributeValues[':spot']:
                    continue
            elif FilterExpression == 'run_id = :run AND #called = :yes':
                if (item.get('run_id') != ExpressionAttributeValues[':run']
                        or item.get(names['#called']) != ExpressionAttributeValues[':yes']):
                    continue
            elif FilterExpression is not None:
                raise AssertionError(f'Unsupported FilterExpression: {FilterExpression}')
            if ProjectionExpression == 'job':
                out.append({'job': item['job']})
            else:
                out.append(json.loads(json.dumps(item)))
        return {'Items': out}


class FakePaginator:
    def __init__(self, instances, error=None):
        self.instances = instances
        self.error = error

    def paginate(self, **kwargs):
        if self.error is not None:
            raise self.error
        yield {'Reservations': [{'Instances': list(self.instances)}]}


class FakeEC2:
    def __init__(self, instances=(), error=None):
        self.instances = list(instances)
        self.error = error

    def get_paginator(self, name):
        assert name == 'describe_instances'
        return FakePaginator(self.instances, error=self.error)


class FakeSSM:
    def __init__(self, pat='test-pat'):
        self.pat = pat
        self.calls = 0

    def get_parameter(self, Name, WithDecryption=False):
        self.calls += 1
        return {'Parameter': {'Value': self.pat}}


class FakeCloudWatch:
    def __init__(self):
        self.metrics = []

    def put_metric_data(self, Namespace, MetricData):
        for datum in MetricData:
            self.metrics.append((Namespace, datum['MetricName'], datum['Dimensions']))


def make_instance(iid, *, name='github-runner-x86_64', role='github-runner', state='terminated',
                  code='Server.SpotInstanceTermination',
                  reason='Service initiated (2026-12-07 06:00:00 GMT)',
                  itype='r5d.metal', zone='us-east-2a'):
    return {
        'InstanceId': iid,
        'InstanceType': itype,
        'State': {'Name': state},
        'StateReason': {'Code': code} if code else {},
        'StateTransitionReason': reason,
        'Placement': {'AvailabilityZone': zone},
        'Tags': [{'Key': 'Role', 'Value': role}, {'Key': 'Name', 'Value': name}],
    }


def load_module(ec2_by_region=None, clock=None):
    fake_boto3 = types.ModuleType('boto3')
    fake_boto3.client = lambda service, region_name=None: object()
    fake_botocore = types.ModuleType('botocore')
    fake_exc = types.ModuleType('botocore.exceptions')
    fake_exc.BotoCoreError = type('BotoCoreError', (Exception,), {})
    fake_exc.ClientError = type('ClientError', (Exception,), {})
    fake_botocore.exceptions = fake_exc

    old = {k: sys.modules.get(k) for k in ('boto3', 'botocore', 'botocore.exceptions')}
    old_env = {k: os.environ.get(k) for k in ('REPO', 'RERUNS_TABLE', 'RUNNER_REGIONS', 'GITHUB_PAT_PARAM')}
    os.environ['REPO'] = 'ejc3/fcvm'
    os.environ['RERUNS_TABLE'] = 'github-app-runner-reruns'
    os.environ['RUNNER_REGIONS'] = json.dumps(['us-east-2', 'us-west-1'])
    os.environ['GITHUB_PAT_PARAM'] = '/github-runner/pat'
    sys.modules['boto3'] = fake_boto3
    sys.modules['botocore'] = fake_botocore
    sys.modules['botocore.exceptions'] = fake_exc
    try:
        spec = importlib.util.spec_from_file_location('fcvm_rerun_under_test', RERUN_PY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        for k, v in old.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    mod.dynamodb = FakeDynamo()
    mod.ssm = FakeSSM()
    mod.cloudwatch = FakeCloudWatch()
    clients = {'us-east-2': FakeEC2(), 'us-west-1': FakeEC2()}
    if ec2_by_region:
        clients.update(ec2_by_region)
    mod._ec2_clients = clients
    current = [clock or datetime(2026, 12, 7, 6, 15, 0, tzinfo=timezone.utc)]
    mod.now = lambda: current[0]
    return mod, current


class FcvmSpotRerunTests(unittest.TestCase):
    def setUp(self):
        os.environ['RUNNER_REGIONS'] = json.dumps(['us-east-2', 'us-west-1'])

    def test_quiet_tick_makes_no_github_or_ssm_calls(self):
        mod, _ = load_module()
        calls = []
        mod.github = lambda *a, **k: calls.append((a, k))
        res = mod.handler({'source': 'aws.events', 'detail-type': 'Scheduled Event'}, None)
        self.assertEqual(res, {'recorded_hosts': 0, 'recent_spot_hosts': 0, 'discovered_jobs': 0, 'outcomes': {}})
        self.assertEqual(calls, [])
        self.assertEqual(mod.ssm.calls, 0)

    def test_spot_reclaim_in_ohio_triggers_single_rerun_when_run_completes(self):
        inst = make_instance('i-0123456789abcdef0', reason='Service initiated (2026-12-07 06:00:00 GMT)')
        mod, clock = load_module({'us-east-2': FakeEC2([inst])})
        run_status = {'status': 'in_progress', 'conclusion': None, 'run_attempt': 1}
        reran = []

        def fake_github(method, path, token, body=None):
            if method == 'GET' and path.startswith('/repos/ejc3/fcvm/actions/runs?'):
                return {'workflow_runs': [{'id': 900, 'status': run_status['status'],
                                           'conclusion': run_status['conclusion'],
                                           'run_attempt': run_status['run_attempt'],
                                           'updated_at': '2026-12-07T06:10:00Z'}]}
            if method == 'GET' and path.startswith('/repos/ejc3/fcvm/actions/runs/900/jobs?'):
                return {'jobs': [{'id': 42, 'name': 'Host-x64', 'status': 'completed',
                                  'conclusion': 'failure', 'runner_name': 'runner-i-0123456789abcdef0',
                                  'completed_at': '2026-12-07T06:10:00Z', 'run_attempt': 1}]}
            if method == 'GET' and path == '/repos/ejc3/fcvm/actions/runs/900':
                return dict(run_status)
            if method == 'POST' and path == '/repos/ejc3/fcvm/actions/jobs/42/rerun':
                # called=True must already be written before POST
                item = mod.dynamodb.items[('ejc3/fcvm', '42')]
                self.assertEqual(item['called'], {'BOOL': True})
                reran.append(path)
                return {}
            raise AssertionError((method, path))

        mod.github = fake_github
        # Tick 1: run still in progress -> record created, SpotLost emitted, no POST yet
        res1 = mod.handler({}, None)
        self.assertEqual(res1['recorded_hosts'], 1)
        self.assertEqual(res1['discovered_jobs'], 1)
        self.assertEqual(res1['outcomes'], {'spot': 1})
        self.assertEqual(reran, [])
        self.assertEqual([m[1] for m in mod.cloudwatch.metrics], ['SpotLost'])

        # Simulate EC2 expiring the terminated instance (>1h later) and run completing
        mod._ec2_clients['us-east-2'] = FakeEC2([])
        clock[0] = datetime(2026, 12, 7, 7, 30, 0, tzinfo=timezone.utc)
        run_status.update(status='completed', conclusion='failure')

        # Tick 2: record survives EC2 expiry, triggers rerun once, emits SpotRerun
        res2 = mod.handler({}, None)
        self.assertEqual(res2['outcomes'], {'rerun': 1})
        self.assertEqual(reran, ['/repos/ejc3/fcvm/actions/jobs/42/rerun'])
        self.assertEqual([m[1] for m in mod.cloudwatch.metrics], ['SpotLost', 'SpotRerun'])

    def test_client_initiated_shutdown_is_never_rerun(self):
        # Issue #1277 job 144702928248: host powered itself off (Client.InstanceInitiatedShutdown).
        inst = make_instance('i-0aaaaaaaaaaaaaaaa', code='Client.InstanceInitiatedShutdown',
                             reason='User initiated (2026-12-07 06:00:00 GMT)')
        mod, _ = load_module({'us-east-2': FakeEC2([inst])})
        calls = []
        mod.github = lambda *a, **k: calls.append((a, k))
        res = mod.handler({}, None)
        self.assertEqual(res['recorded_hosts'], 0)
        self.assertEqual(calls, [])

    def test_reclaim_after_job_completed_is_never_rerun(self):
        inst = make_instance('i-0bbbbbbbbbbbbbbbb', reason='Service initiated (2026-12-07 06:11:00 GMT)')
        mod, _ = load_module({'us-west-1': FakeEC2([inst])})
        posted = []

        def fake_github(method, path, token, body=None):
            if path.startswith('/repos/ejc3/fcvm/actions/runs?'):
                return {'workflow_runs': [{'id': 901, 'status': 'completed', 'conclusion': 'failure',
                                           'run_attempt': 1, 'updated_at': '2026-12-07T06:12:00Z'}]}
            if path.startswith('/repos/ejc3/fcvm/actions/runs/901/jobs?'):
                return {'jobs': [{'id': 55, 'name': 'Host-Rootfs-arm64', 'status': 'completed',
                                  'conclusion': 'failure', 'runner_name': 'runner-i-0bbbbbbbbbbbbbbbb',
                                  'completed_at': '2026-12-07T06:10:00Z', 'run_attempt': 1}]}
            posted.append((method, path))
            return {}

        mod.github = fake_github
        res = mod.handler({}, None)
        self.assertEqual(res['discovered_jobs'], 0)
        self.assertEqual(posted, [])
        self.assertEqual(mod.cloudwatch.metrics, [])

    def test_second_spot_reclaim_on_rerun_attempt_is_not_rerun_again(self):
        inst2 = make_instance('i-0cccccccccccccccc', reason='Service initiated (2026-12-07 06:12:00 GMT)')
        mod, _ = load_module({'us-east-2': FakeEC2([inst2])})
        # Pre-seed attempt 1 rerun record (called=True)
        mod.dynamodb.put_item('github-app-runner-reruns', {
            'repo': {'S': 'ejc3/fcvm'}, 'job': {'S': '100'}, 'job_id': {'S': '100'},
            'run_id': {'S': '902'}, 'run_attempt': {'N': '1'}, 'name': {'S': 'Host-x64'},
            'state': {'S': 'rerun'}, 'called': {'BOOL': True}, 'first_seen': {'N': '1796623000'},
        })
        posted = []

        def fake_github(method, path, token, body=None):
            if path.startswith('/repos/ejc3/fcvm/actions/runs?'):
                return {'workflow_runs': [{'id': 902, 'status': 'completed', 'conclusion': 'failure',
                                           'run_attempt': 2, 'updated_at': '2026-12-07T06:14:00Z'}]}
            if path.startswith('/repos/ejc3/fcvm/actions/runs/902/jobs?'):
                return {'jobs': [{'id': 200, 'name': 'Host-x64', 'status': 'completed',
                                  'conclusion': 'failure', 'runner_name': 'runner-i-0cccccccccccccccc',
                                  'completed_at': '2026-12-07T06:14:00Z', 'run_attempt': 2}]}
            posted.append((method, path))
            return {}

        mod.github = fake_github
        res = mod.handler({}, None)
        self.assertEqual(res['discovered_jobs'], 0)
        self.assertEqual(posted, [])

    def test_lost_post_response_settles_via_latest_jobs_without_double_rerun(self):
        mod, _ = load_module()
        mod.dynamodb.put_item('github-app-runner-reruns', {
            'repo': {'S': 'ejc3/fcvm'}, 'job': {'S': '300'}, 'job_id': {'S': '300'},
            'run_id': {'S': '903'}, 'run_attempt': {'N': '1'}, 'name': {'S': 'Host-x64'},
            'instance': {'S': 'i-0dddddddddddddddd'}, 'state': {'S': 'spot'},
            'called': {'BOOL': False}, 'first_seen': {'N': str(int(mod.now().timestamp()))},
        })
        posts = []
        attempt = [1]
        latest = [[{'id': 300}]]

        def fake_github(method, path, token, body=None):
            if method == 'GET' and path == '/repos/ejc3/fcvm/actions/runs/903':
                return {'status': 'completed', 'conclusion': 'failure', 'run_attempt': attempt[0]}
            if method == 'GET' and path.startswith('/repos/ejc3/fcvm/actions/runs/903/jobs?'):
                return {'jobs': latest[0]}
            if method == 'POST' and path == '/repos/ejc3/fcvm/actions/jobs/300/rerun':
                posts.append(path)
                raise TimeoutError('timed out reading response')
            raise AssertionError((method, path))

        mod.github = fake_github
        res1 = mod.handler({}, None)
        self.assertEqual(res1['outcomes'], {'spot': 1})
        self.assertEqual(len(posts), 1)
        self.assertEqual(mod.dynamodb.items[('ejc3/fcvm', '300')]['called'], {'BOOL': True})

        # GitHub actually accepted the rerun: attempt moved to 2 and job 300 was replaced by 301
        attempt[0] = 2
        latest[0] = [{'id': 301}]
        res2 = mod.handler({}, None)
        self.assertEqual(res2['outcomes'], {'rerun': 1})
        self.assertEqual(len(posts), 1, 'must never POST a second time')
        self.assertEqual([m[1] for m in mod.cloudwatch.metrics], ['SpotRerun'])

    def test_403_refusal_clears_called_and_expires_after_rerun_window(self):
        mod, clock = load_module()
        t0 = int(clock[0].timestamp())
        mod.dynamodb.put_item('github-app-runner-reruns', {
            'repo': {'S': 'ejc3/fcvm'}, 'job': {'S': '400'}, 'job_id': {'S': '400'},
            'run_id': {'S': '904'}, 'run_attempt': {'N': '1'}, 'name': {'S': 'Host-x64'},
            'state': {'S': 'spot'}, 'called': {'BOOL': False}, 'first_seen': {'N': str(t0)},
        })

        def fake_github(method, path, token, body=None):
            if method == 'GET' and path == '/repos/ejc3/fcvm/actions/runs/904':
                return {'status': 'completed', 'conclusion': 'failure', 'run_attempt': 1}
            if method == 'POST':
                raise urllib.error.HTTPError(path, 403, 'Forbidden', {}, io.BytesIO(b'needs actions:write'))
            raise AssertionError((method, path))

        mod.github = fake_github
        res1 = mod.handler({}, None)
        self.assertEqual(res1['outcomes'], {'spot': 1})
        self.assertEqual(mod.dynamodb.items[('ejc3/fcvm', '400')]['called'], {'BOOL': False})
        self.assertEqual(mod.dynamodb.items[('ejc3/fcvm', '400')]['error'], {'S': '403'})

        # Past 6h RERUN_WINDOW -> transitions to failed and emits SpotRerunFailed
        clock[0] = clock[0] + timedelta(hours=6, minutes=1)
        res2 = mod.handler({}, None)
        self.assertEqual(res2['outcomes'], {'failed': 1})
        self.assertEqual([m[1] for m in mod.cloudwatch.metrics], ['SpotRerunFailed'])

    def test_human_rerun_and_cancelled_run_are_superseded(self):
        mod, _ = load_module()
        t0 = int(mod.now().timestamp())
        for jid, rid in (('501', '905'), ('502', '906')):
            mod.dynamodb.put_item('github-app-runner-reruns', {
                'repo': {'S': 'ejc3/fcvm'}, 'job': {'S': jid}, 'job_id': {'S': jid},
                'run_id': {'S': rid}, 'run_attempt': {'N': '1'}, 'name': {'S': 'Host-x64'},
                'state': {'S': 'spot'}, 'called': {'BOOL': False}, 'first_seen': {'N': str(t0)},
            })

        def fake_github(method, path, token, body=None):
            if path == '/repos/ejc3/fcvm/actions/runs/905':
                return {'status': 'in_progress', 'conclusion': None, 'run_attempt': 2}
            if path.startswith('/repos/ejc3/fcvm/actions/runs/905/jobs?'):
                return {'jobs': [{'id': 599}]}
            if path == '/repos/ejc3/fcvm/actions/runs/906':
                return {'status': 'completed', 'conclusion': 'cancelled', 'run_attempt': 1}
            raise AssertionError((method, path))

        mod.github = fake_github
        res = mod.handler({}, None)
        self.assertEqual(res['outcomes'], {'superseded': 2})
        self.assertEqual(mod.cloudwatch.metrics, [])

    def test_ec2_failure_in_one_region_still_scans_other_region_and_raises(self):
        inst = make_instance('i-0eeeeeeeeeeeeeeee', zone='us-west-1a')
        mod, _ = load_module({'us-west-1': FakeEC2([inst])})
        mod._ec2_clients['us-east-2'] = FakeEC2(error=mod.BotoCoreError('boom'))
        mod.github = lambda method, path, token, body=None: {'workflow_runs': []}
        with self.assertRaises(RuntimeError):
            mod.handler({}, None)
        self.assertIn(('ejc3/fcvm#spot', 'i-0eeeeeeeeeeeeeeee'), mod.dynamodb.items)

    def test_discovers_lost_job_in_older_run_behind_page_of_stale_runs(self):
        # Regression test for #1386: a rerun keeps its original created_at so it sits
        # behind a full page of runs whose updated_at is older than earliest_reclaim.
        inst = make_instance('i-088e61d4afdf21775', reason='Service initiated (2026-12-07 06:00:00 GMT)')
        mod, _ = load_module({'us-east-2': FakeEC2([inst])})
        stale_runs = [
            {'id': 80000 + i, 'status': 'completed', 'conclusion': 'failure',
             'run_attempt': 1, 'updated_at': '2026-12-06T12:00:00Z'}
            for i in range(120)
        ]
        target_run = {
            'id': 49939111049, 'status': 'completed', 'conclusion': 'failure',
            'run_attempt': 4, 'updated_at': '2026-12-07T06:10:00Z',
        }
        all_runs = stale_runs + [target_run]
        job_calls = []
        reran = []

        def fake_github(method, path, token, body=None):
            if method == 'GET' and path.startswith('/repos/ejc3/fcvm/actions/runs?'):
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
                per_page = int(qs.get('per_page', ['30'])[0])
                page = int(qs.get('page', ['1'])[0])
                status = qs.get('status', [None])[0]
                pool = [r for r in all_runs if status is None or r['status'] == status or r.get('conclusion') == status]
                start = (page - 1) * per_page
                return {'workflow_runs': pool[start:start + per_page]}
            if method == 'GET' and path.startswith('/repos/ejc3/fcvm/actions/runs/49939111049/jobs?'):
                job_calls.append(path)
                return {'jobs': [{'id': 777, 'name': 'Host-x64', 'status': 'completed',
                                  'conclusion': 'failure', 'runner_name': 'runner-i-088e61d4afdf21775',
                                  'completed_at': '2026-12-07T06:10:00Z', 'run_attempt': 4}]}
            if method == 'GET' and path == '/repos/ejc3/fcvm/actions/runs/49939111049':
                return dict(target_run)
            if method == 'POST' and path == '/repos/ejc3/fcvm/actions/jobs/777/rerun':
                reran.append(path)
                return {}
            raise AssertionError((method, path))

        mod.github = fake_github
        res = mod.handler({}, None)
        self.assertEqual(res['discovered_jobs'], 1)
        self.assertEqual(res['outcomes'], {'rerun': 1})
        self.assertEqual(reran, ['/repos/ejc3/fcvm/actions/jobs/777/rerun'])
        self.assertEqual(len(job_calls), 1, 'stale runs must not trigger /jobs fetches')

    def test_discovers_in_progress_old_run_and_deduplicates_across_status_lists(self):
        inst = make_instance('i-0830fe3b76af19d4d', reason='Service initiated (2026-12-07 06:00:00 GMT)')
        mod, _ = load_module({'us-east-2': FakeEC2([inst])})
        in_prog_run = {
            'id': 49958208159, 'status': 'in_progress', 'conclusion': None,
            'run_attempt': 3, 'updated_at': '2026-12-07T06:10:00Z',
        }
        job_calls = []

        def fake_github(method, path, token, body=None):
            if method == 'GET' and path.startswith('/repos/ejc3/fcvm/actions/runs?'):
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
                status = qs.get('status', [None])[0]
                # Simulate the run appearing in both status=in_progress and status=failure as it finishes.
                if status in ('in_progress', 'failure'):
                    return {'workflow_runs': [in_prog_run]}
                return {'workflow_runs': []}
            if method == 'GET' and path.startswith('/repos/ejc3/fcvm/actions/runs/49958208159/jobs?'):
                job_calls.append(path)
                return {'jobs': [{'id': 888, 'name': 'Host-Root-x64-SnapshotEnabled', 'status': 'completed',
                                  'conclusion': 'failure', 'runner_name': 'runner-i-0830fe3b76af19d4d',
                                  'completed_at': '2026-12-07T06:10:00Z', 'run_attempt': 3}]}
            if method == 'GET' and path == '/repos/ejc3/fcvm/actions/runs/49958208159':
                return dict(in_prog_run)
            raise AssertionError((method, path))

        mod.github = fake_github
        res = mod.handler({}, None)
        self.assertEqual(res['discovered_jobs'], 1)
        self.assertEqual(res['outcomes'], {'spot': 1})
        self.assertEqual(len(job_calls), 1, 'run seen in both status lists must be scanned once')


class FcvmSpotRerunInfraTests(unittest.TestCase):
    def test_least_privilege_iam_and_concurrency_for_fcvm_rerun_lambda(self):
        self.assertIn('reserved_concurrent_executions = 1', RERUN_TF)
        self.assertIn('schedule_expression = "rate(2 minutes)"', RERUN_TF)
        self.assertIn('"aws:RequestedRegion" = local.runner_regions', RERUN_TF)
        self.assertIn('"cloudwatch:namespace" = "GitHubRunners"', RERUN_TF)
        self.assertIn('aws_dynamodb_table.runner_app_reruns[0].arn', RERUN_TF)
        for forbidden in ('ec2:RunInstances', 'ec2:TerminateInstances', 'iam:PassRole', 'secretsmanager:'):
            self.assertNotIn(forbidden, RERUN_TF)

    def test_abnormal_exit_evidence_policy_is_write_only_and_instance_bound(self):
        self.assertIn('name              = "/aws/ec2/github-runner-exit"', RERUN_TF)
        report = re.search(r'Sid\s*=\s*"ReportRunnerExit".*?\n      \}', VPC_TF, re.S)
        self.assertIsNotNone(report)
        block = report.group()
        self.assertIn('["logs:CreateLogStream", "logs:PutLogEvents"]', block)
        self.assertIn('aws_cloudwatch_log_group.runner_exit[0].arn', block)
        self.assertIn('"ec2:SourceInstanceARN" = "false"', block)
        self.assertNotIn('logs:Get', block)
        self.assertNotIn('logs:Describe', block)
        self.assertIn('/aws/ec2/github-runner-exit', AUTOSCALE_TF)
        self.assertIn('runner_abnormal_exit', AUTOSCALE_TF)


if __name__ == '__main__':
    unittest.main(buffer=True)
