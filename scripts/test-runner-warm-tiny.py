#!/usr/bin/env python3
"""Unit, bootstrap syntax, and Terraform boundary tests for runner-warm-tiny (#1292)."""

from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import types
import unittest


ROOT = Path(__file__).resolve().parent.parent
RECONCILE_PY = ROOT / 'runner-warm-tiny' / 'reconcile.py'
BOOTSTRAP_SH = ROOT / 'runner-warm-tiny' / 'bootstrap.sh'
WARM_TF = (ROOT / 'runner-warm-tiny.tf').read_text()


class FakePaginator:
    def __init__(self, instances):
        self.instances = instances

    def paginate(self, **kwargs):
        yield {'Reservations': [{'Instances': list(self.instances)}]}


class FakeEC2:
    def __init__(self, instances=(), images=(), fail_types=()):
        self.instances = list(instances)
        self.images = list(images)
        self.fail_types = set(fail_types)
        self.launched = []
        self.terminated = []
        self._seq = 0

    def get_paginator(self, name):
        assert name == 'describe_instances'
        return FakePaginator(self.instances)

    def describe_images(self, **kwargs):
        return {'Images': list(self.images)}

    def run_instances(self, **kwargs):
        itype = kwargs['InstanceType']
        if itype in self.fail_types:
            raise RuntimeError(f'InsufficientInstanceCapacity:{itype}')
        self._seq += 1
        iid = f'i-{self._seq:017x}'
        self.launched.append((iid, kwargs))
        return {'Instances': [{'InstanceId': iid}]}

    def terminate_instances(self, InstanceIds):
        self.terminated.extend(InstanceIds)


class FakeSSM:
    def __init__(self):
        self.puts = []
        self.deleted = []

    def get_parameter(self, Name):
        return {'Parameter': {'Value': 'ami-canonical'}}

    def put_parameter(self, **kwargs):
        # AWS SSM rejects Overwrite=True combined with Tags.
        assert not (kwargs.get('Overwrite') and kwargs.get('Tags')), kwargs
        self.puts.append(kwargs)

    def delete_parameter(self, Name):
        self.deleted.append(Name)


class FakeCloudWatch:
    def __init__(self):
        self.metrics = []

    def put_metric_data(self, Namespace, MetricData):
        for d in MetricData:
            self.metrics.append((Namespace, d['MetricName'], d['Value']))


class FakeSTS:
    def get_caller_identity(self):
        return {'Account': '123456789012'}


def make_host(iid, az, age_hours, *, now_dt):
    return {
        'InstanceId': iid,
        'LaunchTime': now_dt - timedelta(hours=age_hours),
        'Placement': {'AvailabilityZone': az},
        'Tags': [
            {'Key': 'Role', 'Value': 'github-warm-tiny-runner'},
            {'Key': 'Repo', 'Value': 'dolphin-labs-hq/dolphin-labs'},
        ],
    }


def load_module(ec2, clock):
    fake_boto3 = types.ModuleType('boto3')
    fake_boto3.client = lambda service, region_name=None: object()
    old_boto3 = sys.modules.get('boto3')
    env = {
        'REPO': 'dolphin-labs-hq/dolphin-labs',
        'LABELS': 'dolphin,tiny',
        'TARGET_HOSTS': '2',
        'SLOTS': '2',
        'IMAGE_NAME': 'dolphin-labs-runner',
        'RUNNER_APP_SECRET': 'github-app/runners',
        'INSTANCE_PROFILE': 'github-app-runner-profile',
        'SECURITY_GROUP_ID': 'sg-app',
        'LAUNCH_SUBNETS': json.dumps([
            {'subnet_id': 'subnet-a', 'availability_zone': 'us-west-1a'},
            {'subnet_id': 'subnet-c', 'availability_zone': 'us-west-1c'},
        ]),
        'INSTANCE_TYPES': json.dumps(['c6a.xlarge', 'c6i.xlarge', 'c7i.xlarge', 'c7a.xlarge']),
    }
    old_env = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    sys.modules['boto3'] = fake_boto3
    try:
        spec = importlib.util.spec_from_file_location('warm_tiny_under_test', RECONCILE_PY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old_boto3 is None:
            sys.modules.pop('boto3', None)
        else:
            sys.modules['boto3'] = old_boto3
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    mod.ec2 = ec2
    mod.ssm = FakeSSM()
    mod.cloudwatch = FakeCloudWatch()
    mod.sts = FakeSTS()
    mod._ACCOUNT = '123456789012'
    mod.now = lambda: clock
    mod.repo_token = lambda: 'app-tok'
    return mod


class WarmTinyReconcileTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 8, 6, 0, 0, tzinfo=timezone.utc)
        os.environ['TARGET_HOSTS'] = '2'
        os.environ['LAUNCH_SUBNETS'] = json.dumps([
            {'subnet_id': 'subnet-a', 'availability_zone': 'us-west-1a'},
            {'subnet_id': 'subnet-c', 'availability_zone': 'us-west-1c'},
        ])
        os.environ['INSTANCE_TYPES'] = json.dumps(['c6a.xlarge', 'c6i.xlarge', 'c7i.xlarge', 'c7a.xlarge'])
        os.environ['SECURITY_GROUP_ID'] = 'sg-app'
        os.environ['INSTANCE_PROFILE'] = 'github-app-runner-profile'

    def test_cold_start_launches_two_hosts_spread_across_both_azs_with_prebuilt_image(self):
        img = {
            'ImageId': 'ami-prebuilt', 'OwnerId': '123456789012', 'State': 'available',
            'CreationDate': '2026-12-07T00:00:00Z', 'RootDeviceName': '/dev/sda1',
            'Tags': [
                {'Key': 'Purpose', 'Value': 'github-app-runner-image'},
                {'Key': 'Image', 'Value': 'dolphin-labs-runner'},
                {'Key': 'Repo', 'Value': 'dolphin-labs-hq/dolphin-labs'},
            ],
        }
        ec2 = FakeEC2(images=[img], fail_types={'c6a.xlarge'})
        mod = load_module(ec2, self.now)

        def fake_github(method, path, token, body=None):
            if method == 'GET' and '/actions/runners' in path:
                return {'runners': []}
            if method == 'POST' and path.endswith('/registration-token'):
                return {'token': 'reg-secret'}
            raise AssertionError((method, path))

        mod.github = fake_github
        res = mod.handler({}, None)
        self.assertEqual(len(res['launched']), 2)
        self.assertEqual(res['live_hosts'], 2)
        self.assertEqual(len(ec2.launched), 2)
        subnets = [kw['NetworkInterfaces'][0]['SubnetId'] for _, kw in ec2.launched]
        self.assertEqual(sorted(subnets), ['subnet-a', 'subnet-c'])
        for _, kw in ec2.launched:
            self.assertEqual(kw['ImageId'], 'ami-prebuilt')
            self.assertEqual(kw['InstanceType'], 'c6i.xlarge')
            self.assertEqual(kw['MetadataOptions']['HttpTokens'], 'required')
        self.assertEqual(len(mod.ssm.puts), 2)
        self.assertTrue(all(p['Overwrite'] is False for p in mod.ssm.puts))

    def test_aging_host_launches_replacement_first_and_drains_only_when_idle_and_replacement_online(self):
        h_old = make_host('i-0000000000000001a', 'us-west-1a', 12.2, now_dt=self.now)
        h_ok = make_host('i-0000000000000002c', 'us-west-1c', 3.0, now_dt=self.now)
        ec2 = FakeEC2(instances=[h_old, h_ok])
        mod = load_module(ec2, self.now)
        deleted = []

        def fake_github(method, path, token, body=None):
            if method == 'GET' and '/actions/runners' in path:
                return {'runners': [
                    {'id': 11, 'name': 'warm-i-0000000000000001a-1', 'status': 'online', 'busy': False},
                    {'id': 12, 'name': 'warm-i-0000000000000001a-2', 'status': 'online', 'busy': False},
                    {'id': 21, 'name': 'warm-i-0000000000000002c-1', 'status': 'online', 'busy': False},
                    {'id': 22, 'name': 'warm-i-0000000000000002c-2', 'status': 'online', 'busy': False},
                ]}
            if method == 'POST' and path.endswith('/registration-token'):
                return {'token': 'reg-secret'}
            if method == 'DELETE':
                deleted.append(path)
                return {}
            raise AssertionError((method, path))

        mod.github = fake_github
        # Round 1: only 1 fresh host online -> launch replacement in us-west-1a, DO NOT terminate h_old yet!
        res1 = mod.handler({}, None)
        self.assertEqual(len(res1['launched']), 1)
        self.assertEqual(ec2.launched[0][1]['NetworkInterfaces'][0]['SubnetId'], 'subnet-a')
        self.assertEqual(ec2.terminated, [])
        self.assertEqual(deleted, [])

        # Round 2: replacement is now online -> h_old is idle, so deregister both slots and terminate h_old!
        h_new = make_host('i-0000000000000003a', 'us-west-1a', 0.1, now_dt=self.now)
        ec2.instances.append(h_new)

        def fake_github_2(method, path, token, body=None):
            if method == 'GET' and '/actions/runners' in path:
                return {'runners': [
                    {'id': 11, 'name': 'warm-i-0000000000000001a-1', 'status': 'online', 'busy': False},
                    {'id': 12, 'name': 'warm-i-0000000000000001a-2', 'status': 'online', 'busy': False},
                    {'id': 21, 'name': 'warm-i-0000000000000002c-1', 'status': 'online', 'busy': False},
                    {'id': 31, 'name': 'warm-i-0000000000000003a-1', 'status': 'online', 'busy': False},
                ]}
            if method == 'DELETE':
                deleted.append(path)
                return {}
            raise AssertionError((method, path))

        mod.github = fake_github_2
        res2 = mod.handler({}, None)
        self.assertEqual(res2['terminated'], ['i-0000000000000001a'])
        self.assertEqual(sorted(deleted), [
            '/repos/dolphin-labs-hq/dolphin-labs/actions/runners/11',
            '/repos/dolphin-labs-hq/dolphin-labs/actions/runners/12',
        ])

    def test_reaps_unregistered_host_after_boot_grace_and_removes_offline_orphans(self):
        stuck = make_host('i-0000000000000009a', 'us-west-1a', 0.25, now_dt=self.now)  # 15m > 10m BOOT_GRACE
        ok1 = make_host('i-0000000000000002a', 'us-west-1a', 1.0, now_dt=self.now)
        ok2 = make_host('i-0000000000000003c', 'us-west-1c', 1.0, now_dt=self.now)
        ec2 = FakeEC2(instances=[stuck, ok1, ok2])
        mod = load_module(ec2, self.now)
        deleted = []

        def fake_github(method, path, token, body=None):
            if method == 'GET' and '/actions/runners' in path:
                return {'runners': [
                    {'id': 99, 'name': 'warm-i-deadbeef000000001-1', 'status': 'offline', 'busy': False},
                    {'id': 21, 'name': 'warm-i-0000000000000002a-1', 'status': 'online', 'busy': False},
                    {'id': 31, 'name': 'warm-i-0000000000000003c-1', 'status': 'online', 'busy': False},
                ]}
            if method == 'DELETE':
                deleted.append(path)
                return {}
            raise AssertionError((method, path))

        mod.github = fake_github
        res = mod.handler({}, None)
        self.assertEqual(res['terminated'], ['i-0000000000000009a'])
        self.assertEqual(res['orphans_removed'], 1)
        self.assertEqual(deleted, ['/repos/dolphin-labs-hq/dolphin-labs/actions/runners/99'])
        self.assertIn('/github-runner/bootstrap/i-0000000000000009a', mod.ssm.deleted)

    def test_ohio_primary_launch_fallback_and_zero_downtime_migration(self):
        ohio_img = {
            'ImageId': 'ami-ohio-prebuilt', 'OwnerId': '123456789012', 'State': 'available',
            'CreationDate': '2026-12-15T00:00:00Z', 'RootDeviceName': '/dev/sda1',
            'Tags': [
                {'Key': 'Purpose', 'Value': 'github-app-runner-image'},
                {'Key': 'Image', 'Value': 'dolphin-labs-runner'},
                {'Key': 'Repo', 'Value': 'dolphin-labs-hq/dolphin-labs'},
            ],
        }
        west_h1 = make_host('i-0000000000000011a', 'us-west-1a', 3.0, now_dt=self.now)
        west_h2 = make_host('i-0000000000000012c', 'us-west-1c', 4.0, now_dt=self.now)
        ec2_ohio = FakeEC2(images=[ohio_img])
        ec2_west = FakeEC2(instances=[west_h1, west_h2])
        ssm_ohio = FakeSSM()
        mod = load_module(ec2_west, self.now)
        mod._EC2_BY_REGION = {'us-east-2': ec2_ohio, 'us-west-1': ec2_west}
        mod._SSM_BY_REGION = {'us-east-2': ssm_ohio, 'us-west-1': mod.ssm}
        os.environ['LAUNCH_NETWORKS'] = json.dumps([
            {'region': 'us-east-2', 'security_group_id': 'sg-ohio',
             'subnets': [['subnet-e2a', 'us-east-2a'], ['subnet-e2b', 'us-east-2b'], ['subnet-e2c', 'us-east-2c']]},
            {'region': 'us-west-1', 'security_group_id': 'sg-west',
             'subnets': [['subnet-w1a', 'us-west-1a'], ['subnet-w1c', 'us-west-1c']]},
        ])
        deleted = []
        try:
            def fake_github_1(method, path, token, body=None):
                if method == 'GET' and '/actions/runners' in path:
                    return {'runners': [
                        {'id': 11, 'name': 'warm-i-0000000000000011a-1', 'status': 'online', 'busy': False},
                        {'id': 12, 'name': 'warm-i-0000000000000012c-1', 'status': 'online', 'busy': False},
                    ]}
                if method == 'POST' and path.endswith('/registration-token'):
                    return {'token': 'reg-secret'}
                if method == 'DELETE':
                    deleted.append(path)
                    return {}
                raise AssertionError((method, path))

            mod.github = fake_github_1
            # Round 1: launches 2 Ohio replacements across 2 AZs with us-east-2 InstanceArns; keeps west hosts alive.
            res1 = mod.handler({}, None)
            self.assertEqual(len(res1['launched']), 2)
            self.assertEqual(len(ec2_ohio.launched), 2)
            self.assertEqual(ec2_west.launched, [])
            self.assertEqual(ec2_west.terminated, [])
            ohio_subnets = {kw['NetworkInterfaces'][0]['SubnetId'] for _, kw in ec2_ohio.launched}
            self.assertEqual(len(ohio_subnets), 2)
            for iid, kw in ec2_ohio.launched:
                self.assertEqual(kw['ImageId'], 'ami-ohio-prebuilt')
                self.assertEqual(kw['NetworkInterfaces'][0]['Groups'], ['sg-ohio'])
            arns = [dict((t['Key'], t['Value']) for t in p['Tags'])['InstanceArn'] for p in mod.ssm.puts]
            self.assertTrue(all(a.startswith('arn:aws:ec2:us-east-2:123456789012:instance/i-') for a in arns), arns)

            # Round 2: both Ohio hosts are now online -> drains & terminates both idle us-west-1 hosts.
            ec2_ohio.instances.extend([
                make_host(ec2_ohio.launched[0][0], 'us-east-2a', 0.05, now_dt=self.now),
                make_host(ec2_ohio.launched[1][0], 'us-east-2b', 0.05, now_dt=self.now),
            ])

            def fake_github_2(method, path, token, body=None):
                if method == 'GET' and '/actions/runners' in path:
                    return {'runners': [
                        {'id': 11, 'name': 'warm-i-0000000000000011a-1', 'status': 'online', 'busy': False},
                        {'id': 12, 'name': 'warm-i-0000000000000012c-1', 'status': 'online', 'busy': False},
                        {'id': 21, 'name': f'warm-{ec2_ohio.launched[0][0]}-1', 'status': 'online', 'busy': False},
                        {'id': 22, 'name': f'warm-{ec2_ohio.launched[1][0]}-1', 'status': 'online', 'busy': False},
                    ]}
                if method == 'DELETE':
                    deleted.append(path)
                    return {}
                raise AssertionError((method, path))

            mod.github = fake_github_2
            res2 = mod.handler({}, None)
            self.assertEqual(res2['launched'], [])
            self.assertEqual(sorted(res2['terminated']), ['i-0000000000000011a', 'i-0000000000000012c'])
            self.assertEqual(sorted(ec2_west.terminated), ['i-0000000000000011a', 'i-0000000000000012c'])
            self.assertEqual(ec2_ohio.terminated, [])

            # Fallback test: if Ohio refuses all types during cold start, falls back to us-west-1.
            ec2_ohio_full = FakeEC2(fail_types={'c6a.xlarge', 'c6i.xlarge', 'c7i.xlarge', 'c7a.xlarge'})
            ec2_west_fb = FakeEC2()
            mod2 = load_module(ec2_west_fb, self.now)
            mod2._EC2_BY_REGION = {'us-east-2': ec2_ohio_full, 'us-west-1': ec2_west_fb}
            mod2._SSM_BY_REGION = {'us-east-2': FakeSSM(), 'us-west-1': mod2.ssm}
            mod2.github = lambda m, p, t, b=None: {'runners': []} if m == 'GET' else {'token': 'reg-secret'}
            res_fb = mod2.handler({}, None)
            self.assertEqual(len(res_fb['launched']), 2)
            self.assertEqual(len(ec2_west_fb.launched), 2)
            self.assertEqual(ec2_ohio_full.launched, [])
        finally:
            os.environ.pop('LAUNCH_NETWORKS', None)


class WarmTinyInfraTests(unittest.TestCase):
    def test_bootstrap_script_parses_and_deletes_token_before_starting_runners(self):
        r = subprocess.run(['bash', '-n', str(BOOTSTRAP_SH)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        text = BOOTSTRAP_SH.read_text()
        self.assertLess(text.index('ssm.delete_parameter(Name=name)'), text.index('systemctl enable --now'))
        self.assertIn('ACTIONS_RUNNER_HOOK_JOB_COMPLETED=/usr/local/bin/warm-tiny-cleanup.sh', text)
        self.assertIn('--on-active=13h', text)

    def test_iam_and_launch_tags_are_isolated_to_warm_tiny_role(self):
        self.assertIn('"aws:RequestTag/Role" = "github-warm-tiny-runner"', WARM_TF)
        self.assertIn('"aws:ResourceTag/Role" = "github-warm-tiny-runner"', WARM_TF)
        self.assertIn('reserved_concurrent_executions = 1', WARM_TF)
        self.assertIn('DenyTagChangesOutsideLaunch', WARM_TF)
        self.assertIn('DenyPassingOtherRoles', WARM_TF)
        self.assertNotIn('"aws:ResourceTag/Role" = "github-app-runner"', WARM_TF)
        self.assertNotIn('"aws:ResourceTag/Role" = "github-runner"', WARM_TF)
        # Verify every tag key emitted by reconcile.py is permitted by TagOnlyDuringWarmTinyLaunch
        allowed = set(re.findall(r'"([^"]+)"', re.search(r'"aws:TagKeys"\s*=\s*\[([^\]]+)\]', WARM_TF).group(1)))
        self.assertTrue({'Name', 'Role', 'Repo', 'Size', 'Vcpus', 'InspectorEc2Exclusion'} <= allowed)
        # Verify multi-region Ohio-first wiring mirrors runner-app.tf
        self.assertIn('LAUNCH_NETWORKS   = jsonencode(local.runner_app_launch_networks)', WARM_TF)
        self.assertIn('"aws:RequestedRegion" = local.runner_app_regions', WARM_TF)
        self.assertIn('local.runner_app_subnet_arns', WARM_TF)
        self.assertIn('local.runner_app_sg_arns', WARM_TF)


if __name__ == '__main__':
    unittest.main(buffer=True)
