#!/usr/bin/env python3
"""The home of the virtual runners' keepers (runner-keeper.tf, modules/runner-keeper, runner-app/keeper_desk.py): the desk against a
stand-in GitHub, table and CloudWatch, and the keepers' start command in a real shell. Nothing here touches AWS or GitHub.

Run from the repo root:  python3 -S -B scripts/test-runner-keeper.py
"""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / 'modules' / 'runner-keeper'
NAME = 'vr-0123456789abcdef'
# What the desk is started with: desk.tf's own variables, and those that runner-keeper.tf passes on.
ENV = {'RUNNER_APP_SECRET': 'example', 'KEEPER_TABLE': 'runner-keeper', 'KEEPER_REGION': 'us-east-2', 'APP_INSTALLATION_REPOS': '{}',
       'DOLPHIN_POOL_GROUP_ID': '7', 'DOLPHIN_POOL_REPOS': '["example-org/example"]'}


class Table:
    """Pages of items, as DynamoDB hands them out, and what was asked for."""

    def __init__(self, turn, *pages):
        self.turn, self.pages, self.asked = turn, pages, []

    def get_item(self, **call):
        self.asked.append(call)
        return {'Item': self.turn} if self.turn else {}

    def scan(self, **call):
        self.asked.append(call)
        at = call.get('ExclusiveStartKey', 0)
        return {'Items': self.pages[at], **({'LastEvaluatedKey': at + 1} if at + 1 < len(self.pages) else {})}


def job(name, state, since=None):
    return {'job': {'S': name}, 'state': {'S': state}, 'plain': {'S': json.dumps({'since': since * 1000} if since else {})}}


def load():
    fake, config = types.ModuleType('boto3'), types.ModuleType('botocore.config')
    fake.client = lambda *_, **__: mock.MagicMock()
    config.Config = lambda **words: types.SimpleNamespace(**words)
    botocore = types.ModuleType('botocore')
    botocore.config = config
    modules = {'boto3': fake, 'botocore': botocore, 'botocore.config': config}
    path = str(ROOT / 'runner-app')
    with mock.patch.dict(sys.modules, modules), mock.patch.dict(os.environ, ENV, clear=True), mock.patch.object(sys, 'path', [path, *sys.path]):
        sys.modules.pop('app_runner', None)
        spec = importlib.util.spec_from_file_location('keeper_desk', ROOT / 'runner-app' / 'keeper_desk.py')
        desk = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(desk)
    return desk


class DeskTests(unittest.TestCase):
    def setUp(self):
        self.desk = load()
        self.sent, self.github, self.runners = [], [], ({}, True)
        self.answer = {'runner': {'name': NAME}, 'encoded_jit_config': 'eyJhIjoxfQ=='}
        app = self.desk.app
        app.org_pool_token = lambda cfg: self.github.append(cfg) or 'TOKEN'
        app.github = lambda *call, **words: self.github.append((call, words)) or self.answer
        app.list_runners = self.listed
        app.cloudwatch = types.SimpleNamespace(put_metric_data=lambda **call: self.sent.append(call))
        for patch in (mock.patch.dict(os.environ, ENV), contextlib.redirect_stdout(io.StringIO())):
            patch.__enter__()
            self.addCleanup(patch.__exit__, None, None, None)

    def listed(self, *_):
        if isinstance(self.runners, Exception):
            raise self.runners
        return self.runners

    def round(self, table):
        self.desk.table = table
        ctx = types.SimpleNamespace(invoked_function_arn='arn:aws:lambda:us-west-1:000000000000:function:runner-keeper-desk:watch')
        return self.desk.handler({'watch': True}, ctx)

    def figures(self):
        return {one['MetricName']: one['Value'] for call in self.sent for one in call['MetricData']}

    def turn(self, ago=1):
        return {'job': {'S': '#turn'}, 'epoch': {'N': '3'}, 'beat': {'N': '9'}, 'at': {'N': str(int(time.time()) - ago)}}

    def test_the_environment_here_is_the_functions_own(self):
        own = re.search(r'variables = merge\(var.desk_env, \{(.*?)\}\)', (MODULE / 'desk.tf').read_text(), re.S)[1]
        passed = re.search(r'desk_env\s+= \{ for name in (\[.*?\])', (ROOT / 'runner-keeper.tf').read_text())[1]
        self.assertEqual(set(ENV), {*re.findall(r'(\w+)\s+=', own), *json.loads(passed)})

    def test_a_registration_has_one_name_fixed_labels_and_our_group(self):
        self.assertEqual(self.desk.handler({'register': NAME}, None), {'jit': 'eyJhIjoxfQ=='})
        pool, (call, words) = self.github
        self.assertEqual(pool, {'org_group': 7, 'org_members': {'example-org/example'}})
        self.assertEqual(call[0], 'POST')
        self.assertTrue(call[1].endswith('/actions/runners/generate-jitconfig'))
        self.assertEqual(words['body'], {'name': NAME, 'runner_group_id': 7, 'work_folder': '_work',
                                         'labels': ['self-hosted', 'Linux', 'ARM64', 'dolphin-virtual']})

    def test_any_other_name_is_refused_before_github_is_asked(self):
        for name in ('', 'i-0123456789abcdef0', NAME + '\n', NAME.upper(), NAME + '0', None, ['x'], {'name': NAME}):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.desk.handler({'register': name}, None)
        for event in ({}, {'watch': 'yes'}, None, ['x'], 'register'):
            with self.subTest(event=event), self.assertRaises(ValueError):
                self.desk.handler(event, None)
        watch_ctx = types.SimpleNamespace(invoked_function_arn='arn:aws:lambda:us-west-1:000000000000:function:runner-keeper-desk:watch')
        plain_ctx = types.SimpleNamespace(invoked_function_arn='arn:aws:lambda:us-west-1:000000000000:function:runner-keeper-desk')
        with self.assertRaises(ValueError):
            self.desk.handler({'register': NAME}, watch_ctx)
        with self.assertRaises(ValueError):
            self.desk.handler({'watch': True}, plain_ctx)
        with self.assertRaises(ValueError):
            self.desk.handler({'watch': True}, None)
        self.assertEqual(self.github, [])

    def test_an_answer_for_another_runner_or_without_a_registration_is_refused(self):
        for answer in ({}, {**self.answer, 'runner': {'name': 'vr-other'}}, {**self.answer, 'encoded_jit_config': 'a b'}):
            self.answer = answer
            with self.subTest(answer=answer), self.assertRaises(RuntimeError):
                self.desk.handler({'register': NAME}, None)

    def test_a_quiet_round_sends_no_figure(self):
        self.runners = ({NAME: {'status': 'online'}}, True)
        self.assertEqual(self.round(Table(self.turn(), [job(NAME, 'none'), job('vr-a', 'running')])), {'ready': 1})
        self.assertEqual(self.sent, [])

    def test_what_stands_still_is_sent_from_every_page(self):
        now = time.time()
        self.runners = ({NAME: {'status': 'online'}}, True)
        table = Table(self.turn(ago=400), [job(NAME, 'none'), job('vr-a', 'intent', now - 310), self.turn()],
                      [job('vr-b', 'closing', now - 100), job('vr-c', 'asking_unbegun', now - 1000), job('vr-d', 'waiting', now - 5000)])
        self.round(table)
        got = self.figures()
        self.assertEqual(set(got), {'TurnStillSeconds', 'IntentSeconds', 'OwedSeconds'})
        for name, ago in (('TurnStillSeconds', 400), ('IntentSeconds', 310), ('OwedSeconds', 1000)):
            self.assertAlmostEqual(got[name], ago, delta=5)
        # The role refuses a read that does not name its attributes (desk.tf).
        self.assertNotIn('sealed', json.dumps(table.asked))
        self.assertTrue(all(call['ProjectionExpression'] for call in table.asked))

    def test_no_turn_and_an_age_that_is_not_written_are_trouble(self):
        self.runners = ({NAME: {'status': 'online'}}, True)
        self.round(Table(None, [job(NAME, 'none'), job('vr-a', 'failing')]))
        self.assertEqual(self.figures(), {'TurnStillSeconds': 86400, 'OwedSeconds': 86400})

    def test_no_runner_ready_is_said_only_of_a_whole_list(self):
        for listed in ({}, {NAME: {'status': 'offline'}}):
            self.sent, self.runners = [], (listed, True)
            self.round(Table(self.turn(), [job(NAME, 'none')]))
            self.assertEqual(self.figures(), {'NoRunnerReady': 1})
        self.sent, self.runners = [], ({}, False)
        with self.assertRaises(RuntimeError):
            self.round(Table(self.turn(), [job(NAME, 'none')]))
        self.assertEqual(self.sent, [])

    def test_github_away_fails_the_round_after_the_table_has_been_told(self):
        self.runners = TimeoutError('GitHub')
        with self.assertRaises(TimeoutError):
            self.round(Table(self.turn(ago=400), []))
        self.assertEqual(set(self.figures()), {'TurnStillSeconds'})


class AlarmTests(unittest.TestCase):
    def test_every_figure_that_is_sent_has_its_alarm(self):
        alarms = (MODULE / 'alarms.tf').read_text()
        sent = set(re.findall(r"'([A-Z]\w+(?:Seconds|Ready))'", (ROOT / 'runner-app' / 'keeper_desk.py').read_text()))
        self.assertEqual(sent, {'TurnStillSeconds', 'IntentSeconds', 'OwedSeconds', 'NoRunnerReady'})
        for name in sent:
            self.assertIn(f'metric = "{name}"', alarms)


class StartTests(unittest.TestCase):
    """The task's command, as Terraform renders it, in sh. `node` is a stand-in that tells what it was given."""

    def test_the_config_and_the_keys_reach_the_program_and_nothing_else_holds_them(self):
        text = re.search(r'start = <<-EOT\n(.*?)\n  EOT', (MODULE / 'main.tf').read_text(), re.S)[1]
        self.assertNotIn('${', text)
        start = re.sub(r'^    ', '', text, flags=re.M) + '\n'
        config = json.dumps({'end': ['sh', '-c', 'echo "$HOME" `id` $(id) \\ {id}'], 'long': 'x' * 20_000})
        with tempfile.TemporaryDirectory(prefix='runner-keeper-') as tmp:
            node = Path(tmp, 'node')
            node.write_text(f'#!{sys.executable} -S\nimport json, os, sys\nprint(json.dumps([sys.argv[1:], open(sys.argv[-1]).read(), '
                            'sys.stdin.read(), dict(os.environ)]))\n')
            node.chmod(0o755)
            out = subprocess.run(['sh', '-c', start], capture_output=True, text=True, check=True, timeout=60, env={
                'PATH': f'{tmp}:{os.environ["PATH"]}', 'RECORD_KEY': 'a2V5+/==', 'MACHINE_KEY': 'c3No+/==', 'KEEPER_CONFIG': config}).stdout
        args, read, said, env = json.loads(out)
        self.assertEqual(args, ['keeper.cjs', 'serve', '/dev/fd/3'])
        self.assertEqual(read, config + '\n')
        self.assertEqual(said, 'a2V5+/==\nc3No+/==\n')
        for held in ('a2V5', 'c3No'):
            self.assertNotIn(held, json.dumps(env))
        self.assertNotIn('KEEPER_CONFIG', env)


if __name__ == '__main__':
    unittest.main(buffer=True)
