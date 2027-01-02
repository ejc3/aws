"""The desk of the virtual runners' keeper (runner-keeper.tf; dolphin-labs#14605). Two things, each needing the runners App:

  {"register": NAME}   from a keeper: one just-in-time registration of that name, for one job. A keeper never has the App's key,
                       so it can have no other kind of runner, no other label and no token.
  {"watch": true}      every minute: reads the keeper's table and GitHub's list of runners, from outside the keeper, and says what
                       is wrong. It cannot open a job's message: that is sealed with a key which it may not read.

A metric is paid for the hours in which it is sent, so the watch sends one only when something begins to look wrong. Each round's
figures are in its log. That the watch itself works is seen by AWS's own count of its rounds,
which are called by a name of their own (the alarm runner-keeper-watch).
"""
import json
import os
import re
import time

import boto3

import app_runner as app

NAMESPACE = 'RunnerKeeper'
NAME = re.compile(r'vr-[0-9a-f]{16}')
LABELS = ['self-hosted', 'Linux', 'ARM64', app.VIRTUAL_LABEL]
TURN = '#turn'
# States in which somebody owes an answer: the machine, its cloud, or GitHub (dolphin-ci/runner/job.json).
OWED = {'closing', 'ending_machine', 'asking', 'asking_unbegun', 'failing', 'clearing'}
# Nothing is sent below this: a minute is the time between two rounds.
QUIET_SECONDS = 60
NEVER = 86400

table = boto3.client('dynamodb', region_name=os.environ['KEEPER_REGION'], config=app.BOUNDED)


def pool():
    return {'org_group': int(os.environ['DOLPHIN_POOL_GROUP_ID']), 'org_members': set(json.loads(os.environ['DOLPHIN_POOL_REPOS']))}


def register(name):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError('not the name of a virtual runner')
    cfg = pool()
    out = app.github('POST', f'{app.ORG_RUNNERS_PATH}/generate-jitconfig', app.org_pool_token(cfg), body={
        'name': name, 'runner_group_id': cfg['org_group'], 'labels': LABELS, 'work_folder': '_work'})
    blob = out.get('encoded_jit_config')
    if (out.get('runner') or {}).get('name') != name or not isinstance(blob, str) or not re.fullmatch(r'[A-Za-z0-9+/]+={0,2}', blob):
        raise RuntimeError('GitHub returned no usable registration')
    return {'jit': blob}


def read_table():
    """(the turn or None, [(job, state, since in seconds or None)]), without what is sealed."""
    name = os.environ['KEEPER_TABLE']
    turn = table.get_item(TableName=name, Key={'job': {'S': TURN}}, ConsistentRead=True,
                          ProjectionExpression='job, epoch, beat, #at', ExpressionAttributeNames={'#at': 'at'}).get('Item')
    jobs, start = [], {}
    # A read that may be a second old costs half, and this one is paid for every item there is, each minute.
    while True:
        page = table.scan(TableName=name, ProjectionExpression='job, #state, plain', ExpressionAttributeNames={'#state': 'state'},
                          Select='SPECIFIC_ATTRIBUTES', **start)
        for row in page['Items']:
            if 'state' in row:
                since = json.loads(row['plain']['S']).get('since')
                jobs.append((row['job']['S'], row['state']['S'], since / 1000 if since else None))
        if not page.get('LastEvaluatedKey'):
            return turn, jobs
        start = {'ExclusiveStartKey': page['LastEvaluatedKey']}


def figures(turn, jobs, at):
    """What the table says, as seconds. A turn that nobody ever took stands still, and so does a job whose age is not written."""
    oldest = lambda states: max([at - since if since else NEVER for _, state, since in jobs if state in states], default=0)
    return {
        'TurnStillSeconds': at - int(turn['at']['N']) if turn and 'at' in turn else NEVER,
        'IntentSeconds': oldest({'intent'}),
        'OwedSeconds': oldest(OWED),
    }


def send(found):
    if found:
        app.cloudwatch.put_metric_data(Namespace=NAMESPACE, MetricData=[
            {'MetricName': name, 'Value': value, 'Unit': unit} for name, value, unit in found])


def watch():
    turn, jobs = read_table()
    said = figures(turn, jobs, time.time())
    print(json.dumps({'epoch': turn and turn['epoch']['N'], 'jobs': len(jobs), **{k: int(v) for k, v in said.items()}}))
    send([(name, value, 'Seconds') for name, value in said.items() if value >= QUIET_SECONDS])
    # After the table: GitHub away must not hide what the table says. It raises then, and that is counted.
    shown, whole = app.list_runners(app.PROD_REPO, app.org_pool_token(pool()), app.ORG_RUNNERS_PATH)
    waiting = [job for job, state, _ in jobs if state == 'none']
    ready = [job for job in waiting if (shown.get(job) or {}).get('status') == 'online']
    print(json.dumps({'waiting': len(waiting), 'online': len(ready), 'whole': whole}))
    if not ready:
        if not whole:
            raise RuntimeError("GitHub's list of runners was not whole")
        send([('NoRunnerReady', 1, 'Count')])
    return {'ready': len(ready)}


def handler(event, context):
    if not isinstance(event, dict):
        raise ValueError('event must be a mapping')
    invoked = getattr(context, 'invoked_function_arn', '') or ''
    is_watch = invoked.endswith(':watch')
    if 'register' in event:
        if is_watch:
            raise ValueError('registration is refused on the watch alias')
        return register(event['register'])
    if event.get('watch') is True:
        if not is_watch:
            raise ValueError('watch requires the watch alias')
        return watch()
    raise ValueError('neither a registration nor the watch')
