"""github-app-runner: ephemeral x86 spot runners for repos other than ejc3/fcvm.

ejc3/fcvm keeps its own controller (runner-autoscale.tf): bare metal, warm reuse, leases.
The repos served here need none of that. Their jobs are ordinary Node/Playwright/pytest work
on a stock Ubuntu VM that boots in about a minute, so the policy is the simplest one that is
correct:

  * ONE runner per queued job. A `queued` delivery launches a spot VM tagged with that job's
    id; a redelivered event finds the tag and launches nothing. The runner registers
    --ephemeral, takes one job (not necessarily that one; the count is what matters), and
    powers off, and InstanceInitiatedShutdownBehavior=terminate deletes it.
  * NO reuse, ever. Repository runners serve one repo; the Dolphin organization pool can
    serve any admitted repo. The Repo tag always identifies the job that sponsored the
    launch, not the job GitHub ultimately assigns. The cap is a number of hosts (`max`) and,
    where a repo sets one, a number of vCPUs (`max_vcpus`) as well: see ensure_runner(). A repo in a budget group
    (ejc3/imagine; the dolphin repos together) takes its caps from that group's leaky bucket of dollars: high ceilings
    while the bucket is healthy, its old caps once it would clip. See "budget buckets" below.
  * A reconcile every two minutes (EventBridge) re-derives the truth from GitHub and EC2: it
    launches for queued jobs that have no runner (a lost delivery, a spot refusal), and
    terminates hosts that never registered (BOOT_GRACE), sat idle (IDLE_LIMIT) or outlived
    any job (MAX_LIFETIME). Offline runner records left by dead hosts are deleted.
  * A list of open jobs, kept from GitHub's own events (a job queued, a job started, and on which machine), and a sweep
    every minute that launches a machine for each job on it that is short of one. The reconcile completes the list with
    what no event said. See "open jobs", at the end, which also says how to switch it off. The next point, and the
    reconcile's launches, are what then takes over.
  * A tick every minute (EventBridge, `{"tick": true}`) launches for queued jobs without any webhook: the jobs of the
    repos' queued runs, and the jobs the last reconcile found waiting (deferred at its time share, at a cap, refused).
    It takes each through deliver(), the webhook's own path, so a job the webhook already launched for is not launched
    for again, and every cap and the budget bucket apply. See tick().
  * A job that failed because AWS reclaimed its spot host mid-job is rerun once, when its run has finished: see
    "spot reruns". A real failure is never rerun.

Hosts run in the regions of LAUNCH_NETWORKS (runner-app.tf, local.runner_app_regions), Ohio first and us-west-1 after
it: a launch walks every pool of one region before the next (launch()), every read of the fleet covers every region and
fails closed (RegionalEC2), and the control plane (SSM, DynamoDB, Secrets Manager, CloudWatch) stays in CONTROL_REGION.

A host boots Canonical's Ubuntu 24.04, or, for a repo whose config names an `image`, the newest
build of that prebuilt image (runner-app-image.tf) in its region, falling back to Canonical's when no region has one:
see runner_images().

Deliveries run several at a time (runner-app.tf, ejc3/aws#1401), beside the reconcile and the tick in their own
function. A job's claim (a conditional write) means two invocations never both launch for one job, and each decision
-- read the claims and the fleet, check the caps and the budget, take the claim -- holds its cap scope's lock (see
"the decision lock"), so two decisions can never both find the last free place under a cap.

The registration token is brokered exactly as for fcvm: the controller launches first, then
writes /github-runner/bootstrap/<instance-id> tagged with that instance's ARN, and the runner
instance role can read and delete only the parameter tagged with its own ARN. The token never
appears in user data.
"""
import base64
import collections
import concurrent.futures
import contextlib
import gzip
import hashlib
import json
import math
import os
import random
import re
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import boto3
from botocore.config import Config

# Where the control plane lives, whatever region a host runs in: the bootstrap credentials (SSM), the claim, rerun and
# budget tables (DynamoDB), the controller tokens (Secrets Manager) and the metrics (CloudWatch). A host in any region
# reads its own bootstrap credential here (bootstrap.sh names this region explicitly).
CONTROL_REGION = 'us-west-1'
ROLE = 'github-app-runner'
DOLPHIN_ORG = 'dolphin-labs-hq'
DOLPHIN_GROUP_NAME = 'dolphin-linux'
PROD_REPO = 'dolphin-labs-hq/dolphin-labs'
PROD_WORKFLOW = '.github/workflows/cloudflare-stage.yml'
PROD_WORKFLOW_REF = f'{PROD_REPO}/{PROD_WORKFLOW}@refs/heads/main'
# The repos whose hosts boot with an instance profile of their own; every other repo's take the shared INSTANCE_PROFILE.
# dolphin-labs' also reads its CI store (dolphin-labs-ci-store.tf). Here and not in the environment, which is near its 4 KB.
REPO_PROFILES = {PROD_REPO: 'github-app-runner-dolphin-labs-profile'}
PROD_JOB = 'build and deploy dolphin-labs-prod'
PROD_SIZE = 'prod-l'
# `s` (2xlarge, 8 vCPUs) in the landing lane: the jobs of a merge queue batch, main's CI and a release that use a core
# or two (a queue tick, a deploy step, a payload check) and were launched on 32-vCPU `lq` hosts only for `lq`'s
# priority (dolphin-labs #5569). Launched for in `lq`'s turn (PRIORITY_ORDER). Derived from `s` here, as PROD_SIZE is
# from `l`, so the Lambda environment (4 KB, nearly full) does not carry another copy of the size's type list.
SMALL_PRIORITY_SIZE = 'sq'
# And `s` with `lp`'s rank: for a job that has to go before the batches and needs no 32 vCPUs. The merge queue's tick is
# that job: half of its two minutes are GitHub calls, one after the other.
SMALL_FIRST_SIZE = 'sp'
# Cross-Lambda mutex key in CLAIMS_TABLE for the single production lane: prevents a delivery
# (github-app-runner) and a reconcile/tick (github-app-runner-reconcile) from launching two
# production hosts concurrently for two different queued production jobs (#1258).
PROD_LANE_CLAIM = '__production__'
# Opt-in bare-metal arm64 KVM lane for dolphin-labs-hq/dolphin-labs (ejc3/aws#1380):
# serves explicit [self-hosted, linux, arm64, kvm, fcvm] workflows on Graviton3 bare-metal spot
# instances with local NVMe Btrfs scratch and delegated cgroup v2, using dolphin-labs' own
# repository registration credential (never ejc3/fcvm's /github-runner/pat or shared org group).
KVM_REPO = PROD_REPO
KVM_SIZE = 'fcvm-arm64'
KVM_TYPES = ('c7gd.metal', 'm7gd.metal', 'r7gd.metal')
KVM_VCPUS = 64
KVM_MAX_LIMIT = 4
KVM_IMAGE = 'dolphin-labs-fcvm-runner'
KVM_LANE_CLAIM = '__kvm__'
KVM_REQUIRED_LABELS = frozenset({'self-hosted', 'linux', 'arm64', 'kvm', 'fcvm'})
KVM_REGISTER_LABELS = ('kvm', 'fcvm')
KVM_BOOT_GRACE = timedelta(minutes=15)
# Opt-in x86 lane with nested virtualization on virtual machines (dolphin-labs #13147): [self-hosted, dolphin, nested].
# Off unless DOLPHIN_NESTED_MAX is set. One processor generation (a VM snapshot restores only on the processor type
# it was made on), each type with local NVMe for fcvm's btrfs store, launched only where AWS offers them.
NESTED_REPO = PROD_REPO
NESTED_SIZE = 'nested'
NESTED_TYPES = ('c8id.8xlarge', 'm8id.8xlarge', 'r8id.8xlarge')
NESTED_REGIONS = ('us-east-2',)
NESTED_VCPUS = 32
NESTED_MAX_LIMIT = 4
NESTED_IMAGE = 'dolphin-labs-nested-runner'
# Packing hosts (dolphin-labs #14508): one large machine that runs many jobs, each in a VM of its own, in place of a
# machine a job. packing.py has the rule for what fits, packing_host.py is the program on the host. Off at 0, the default;
# nothing launches one yet.
PACKING_REPO = PROD_REPO
PACKING_MAX_LIMIT = 4
PACKING_FILES = ('packing.py', 'packing_driver.py', 'packing_host.py', 'packing_vm.sh', 'packing_probe.sh')
# The events a production release's run may come from (dolphin-labs cloudflare-stage.yml's triggers, and a push).
PROD_EVENTS = ('push', 'workflow_dispatch', 'workflow_run', 'repository_dispatch')
# The Dolphin pool's absolute backstop, above every budget group's burst ceiling (runner-app.tf). Raised from 24 hosts
# and 768 vCPUs on 2026-12-04 (#1248): #1229 doubled the dolphin group's burst_max_vcpus to 1024 (owner: "our runners
# are clogged, double limits"), but this backstop still stopped the pool at 23 hosts with CI and the merge queue queued.
# 1024 vCPUs is the group's burst ceiling. The spot vCPU quota of each runner region (runner-app.tf, Ohio's in
# ohio-pbox.tf) is shared with the other app runners and fcvm's runners, so it can refuse first: the walk then goes on
# to the next region (launch()).
DOLPHIN_GROUP_MAX_HOSTS = 32
DOLPHIN_GROUP_MAX_VCPUS = 1024
ORG_GROUP_TAG = 'RunnerGroup'
ORG_RUNNERS_PATH = f'/orgs/{DOLPHIN_ORG}/actions/runners'
CANONICAL_AMI_PARAM = '/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id'
CANONICAL_ARM64_AMI_PARAM = '/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id'
# The tag runner-app-image.tf's pipeline puts on every image it builds, and the only own-account images the launch policy
# admits (runner-app.tf, LaunchPrebuiltRunnerImages).
IMAGE_PURPOSE = 'github-app-runner-image'
LIVE_STATES = ['pending', 'running']

BOOT_GRACE = timedelta(minutes=int(os.environ.get('BOOT_GRACE_MINUTES', '10')))
IDLE_LIMIT = timedelta(minutes=int(os.environ.get('IDLE_MINUTES', '10')))
MAX_LIFETIME = timedelta(minutes=int(os.environ.get('MAX_LIFETIME_MINUTES', '180')))
VOLUME_GB = int(os.environ.get('VOLUME_GB', '80'))
# GitHub calls one reconcile may spend listing runs and jobs (queued_jobs()). Every 2 minutes
# per repo, 120 calls is at most 3,600/hour, inside the token's 5,000.
SCAN_CALL_BUDGET = 120
MAX_RUN_PAGES = 10   # GitHub lists at most 1,000 runs for a status-filtered query
# GitHub requests this invocation made, whatever made them (github() counts): the tick publishes its own per repo.
GITHUB_CALLS = [0]

# Bounded clients: botocore's defaults (60 s reads, several retries) let one stalled call eat a
# repo's time share and the publishing reserve. Every call here fails in well under that.
BOUNDED = Config(connect_timeout=3, read_timeout=8, retries={'total_max_attempts': 1})


def runner_regions():
    """Where the hosts may run, in launch order, PRIMARY FIRST: the regions of LAUNCH_NETWORKS (runner-app.tf,
    local.runner_app_regions), or the control region alone for an environment from before region fallback. Every one
    of them is read whenever hosts are counted, reconciled or reaped, and a failed read in any of them fails that read:
    a host the controller cannot see would be neither counted against a cap nor reaped."""
    raw = os.environ.get('LAUNCH_NETWORKS')
    if not raw:
        return [CONTROL_REGION]
    try:
        regions = [entry['region'] for entry in json.loads(raw)]
    except (ValueError, TypeError, KeyError):
        raise RuntimeError('LAUNCH_NETWORKS is not a list of region networks; refusing to run') from None
    if not regions or len(set(regions)) != len(regions) or not all(isinstance(r, str) and r for r in regions):
        raise RuntimeError('LAUNCH_NETWORKS names no usable region; refusing to run')
    return regions


RUNNER_REGIONS = runner_regions()


class RegionalEC2:
    """The EC2 calls this file makes, across every runner region (the shape of runner-autoscale.tf's RegionalEC2).

    Reads fan out to every region, and an error in any region raises: counting, reconciling and reaping fail closed
    rather than act on a partial fleet. A call about one instance goes to the region that owns it, learned from a
    listing or a launch; an instance never seen is looked for in every region before it is written. Image calls name
    their region (client()). With one region every call is that region's client, unchanged."""
    NOT_FOUND = ('InvalidInstanceID.NotFound', 'InvalidInstanceID.Malformed')

    def __init__(self, regions, config):
        self.regions = list(regions)
        self.clients = {region: boto3.client('ec2', region_name=region, config=config) for region in self.regions}
        self.owner = {}

    def client(self, region):
        return self.clients[region]

    def note(self, instance_id, region):
        self.owner[instance_id] = region

    def _learn(self, region, response):
        for reservation in response.get('Reservations') or []:
            for instance in reservation.get('Instances') or []:
                if isinstance(instance, dict) and instance.get('InstanceId'):
                    self.owner[instance['InstanceId']] = region

    @staticmethod
    def _code(error):
        response = getattr(error, 'response', None)
        return response.get('Error', {}).get('Code') if isinstance(response, dict) else None

    def get_paginator(self, name):
        if name != 'describe_instances':
            raise ValueError(f'RegionalEC2 pages describe_instances only, not {name}')
        facade = self

        class Pages:
            def paginate(self, **kwargs):
                # Every region, in order; an error in any region propagates (fail closed).
                for region in facade.regions:
                    for page in facade.clients[region].get_paginator('describe_instances').paginate(**kwargs):
                        facade._learn(region, page)
                        yield page
        return Pages()

    def describe_instances(self, **kwargs):
        if len(self.regions) == 1:
            response = self.clients[self.regions[0]].describe_instances(**kwargs)
            self._learn(self.regions[0], response)
            return response
        reservations, missing = [], None
        for region in self.regions:
            try:
                response = self.clients[region].describe_instances(**kwargs)
            except Exception as error:
                # An id that lives in another region is not an error, unless NO region has it.
                if kwargs.get('InstanceIds') and self._code(error) in self.NOT_FOUND:
                    missing = error
                    continue
                raise
            self._learn(region, response)
            reservations.extend(response.get('Reservations') or [])
        if not reservations and missing is not None:
            raise missing
        return {'Reservations': reservations}

    def terminate_instances(self, InstanceIds, **kwargs):
        unknown = [i for i in InstanceIds if i not in self.owner]
        if unknown and len(self.regions) > 1:
            self.describe_instances(InstanceIds=unknown)
        response = None
        groups = {}
        for instance_id in InstanceIds:
            groups.setdefault(self.owner.get(instance_id, self.regions[0]), []).append(instance_id)
        for region, ids in groups.items():
            response = self.clients[region].terminate_instances(InstanceIds=ids, **kwargs)
        return response


ec2 = RegionalEC2(RUNNER_REGIONS, BOUNDED)
# RunInstances only, with botocore's own retries off, as in the metal controller
# (runner-autoscale.tf): a pool with no spot capacity answers InsufficientInstanceCapacity, and
# the default client retried that same pool with backoff for 7-15 seconds before launch() could
# move on. launch() walks the pools itself, and each attempt has its own ClientToken. One per runner region.
launch_ec2 = {region: boto3.client('ec2', region_name=region, config=Config(
    connect_timeout=3, read_timeout=10, retries={'total_max_attempts': 1})) for region in RUNNER_REGIONS}
# RunInstances at its worst (connect + read above). An attempt starts only if this much of the
# invocation's work budget is left and it is still the repo's turn to start a call.
LAUNCH_ATTEMPT_SECONDS = 3 + 10
ssm = boto3.client('ssm', region_name=CONTROL_REGION, config=BOUNDED)
secrets = boto3.client('secretsmanager', region_name=CONTROL_REGION, config=BOUNDED)
dynamodb = boto3.client('dynamodb', region_name=CONTROL_REGION, config=BOUNDED)
cloudwatch = boto3.client('cloudwatch', region_name=CONTROL_REGION, config=BOUNDED)
lambda_client = boto3.client('lambda', region_name=CONTROL_REGION, config=BOUNDED)
# Canonical's public image parameter, which names a different AMI in each region: the one SSM read made outside the
# control region. The control region's is the control client above.
image_ssm = {region: ssm if region == CONTROL_REGION else boto3.client('ssm', region_name=region, config=BOUNDED)
             for region in RUNNER_REGIONS}

# A launch claim per job (table CLAIMS_TABLE) makes "one host per job" hold across
# invocations. DescribeInstances is eventually consistent: a redelivery seconds after a launch
# may not see the new host by its JobId tag yet. The claim is a conditional write, strongly
# consistent, so exactly one invocation launches. Each claim carries a random nonce that
# prefixes the ClientToken of every RunInstances attempt it makes, so the claim is released only
# when THAT launch is listed, and settled (HOST_SETTLED_SECONDS) -- never by an older host of the same job. A definite failure
# releases it so the next round retries at once; an ambiguous one keeps it until CLAIM_SECONDS
# pass, by which time the host is listed if one did start.
CLAIM_SECONDS = 15 * 60
METRIC_NAMESPACE = 'GitHubAppRunner'

HERE = os.path.dirname(os.path.abspath(__file__))



# How launch() treats a RunInstances error:
#   capacity refusal   -> nothing created; try the next pool
#   ambiguous          -> may have created an instance (no response, throttling, 5xx); keep the
#                         job's claim and let a later round decide
#   anything else      -> definite refusal; raise LaunchRefused so the error alarm fires
CAPACITY_CODES = {'InsufficientInstanceCapacity', 'Unsupported', 'SpotMaxPriceTooLow',
                  'InsufficientCapacityOnHost', 'UnfulfillableCapacity', 'InsufficientFreeAddressesInSubnet'}
AMBIGUOUS_CODES = {'InternalError', 'InternalFailure', 'ServiceUnavailable', 'Unavailable',
                   'RequestLimitExceeded', 'Throttling', 'ThrottlingException', 'RequestTimeout',
                   'RequestTimeoutException'}

# Launches a limit refused, counted through one invocation and published once at its end (flush_refusals) as
# GitHubAppRunner/LaunchRefusals, by Reason (issue #1250: the pool queued twice, first at the Dolphin backstop, then at
# AWS's us-west-1 spot quota, and neither showed as a metric):
#   spot-quota  RunInstances answered MaxSpotInstanceCountExceeded in the last region a launch could try: the spot vCPU
#               quota, which every app pool and the fcvm runners share (runner-app.tf, app_runner_spot_quota; Ohio's
#               in ohio-pbox.tf), so the job waits
#   fallback-spot-quota  the same refusal in a region with another after it: the launch went on to the next region
#   fallback-refused     any other refusal of a whole region (an authorization, an image) the launch moved on from:
#               alarmed (github-app-runner-region-refused), since no later round will fix it
#   pool-hosts  the Dolphin pool's host backstop, DOLPHIN_GROUP_MAX_HOSTS
#   pool-vcpus  the Dolphin pool's vCPU backstop, DOLPHIN_GROUP_MAX_VCPUS (in burst; a throttled cap is the budget's)
# A job that waits is counted once per round it waits. Only reasons that occurred are published, so a missing point is 0.
QUOTA_CODE = 'MaxSpotInstanceCountExceeded'
REFUSALS = {}


def count_refusal(reason):
    REFUSALS[reason] = REFUSALS.get(reason, 0) + 1


def flush_refusals():
    counts = dict(REFUSALS)
    REFUSALS.clear()
    if not counts:
        return
    try:
        cloudwatch.put_metric_data(Namespace=METRIC_NAMESPACE, MetricData=[
            {'MetricName': 'LaunchRefusals', 'Dimensions': [{'Name': 'Reason', 'Value': reason}],
             'Value': n, 'Unit': 'Count'} for reason, n in sorted(counts.items())])
    except Exception as error:
        # A lost count must not fail the invocation (and page as a controller error); the log line keeps the count.
        print(f'launch refusals {counts} not published: {type(error).__name__}')


# A pool (instance type, AZ) that refused capacity goes to the back of the order for REFUSED_POOL_SECONDS, for every repo
# and round, so the next launch starts with a pool that has not just said no. Issue #991: c7a in us-west-1c refused about
# 108 launches in four hours, and every one of them tried it first before the c7i that then launched. One item in
# BUDGET_TABLE (REFUSED_POOLS_KEY: {"type@az": until}). Launches run in parallel (#1401), so a write first reads the
# item again and keeps what another launch stored since (remember_refused).
REFUSED_POOL_SECONDS = 10 * 60
REFUSED_POOLS_KEY = 'pools/refused'


class LaunchRefused(Exception):
    pass


def now():
    return datetime.now(timezone.utc)


def launch_networks():
    """Where a launch may go, in the order to try: [{region, security_group_id, subnets}], each subnet
    {subnet_id, availability_zone}, most preferred first.

    LAUNCH_NETWORKS is the JSON Terraform renders from local.runner_app_regions (runner-app.tf), one entry per region in
    launch order, each subnet a [subnet_id, availability_zone] pair (Lambda's environment is 4 KB in all). Without it,
    the environment of a controller from before region fallback, a launch goes to the control region alone through
    LAUNCH_SUBNETS and SECURITY_GROUP_ID. A malformed list, a subnet named twice or a region that is not a runner
    region raises before anything is minted or launched."""
    raw = os.environ.get('LAUNCH_NETWORKS')
    if not raw:
        return [{'region': CONTROL_REGION, 'security_group_id': os.environ['SECURITY_GROUP_ID'],
                 'subnets': json.loads(os.environ['LAUNCH_SUBNETS'])}]
    try:
        networks = [{'region': entry['region'], 'security_group_id': entry['security_group_id'],
                     'subnets': [{'subnet_id': subnet_id, 'availability_zone': az} for subnet_id, az in entry['subnets']]}
                    for entry in json.loads(raw)]
    except (ValueError, TypeError, KeyError):
        raise RuntimeError('LAUNCH_NETWORKS is not a list of region networks; refusing to launch') from None
    subnet_ids = [s['subnet_id'] for n in networks for s in n['subnets']]
    usable = networks and all(
        n['region'] in RUNNER_REGIONS and isinstance(n['security_group_id'], str) and n['security_group_id'] and n['subnets']
        and all(isinstance(v, str) and v for s in n['subnets'] for v in s.values())
        for n in networks)
    if not usable or [n['region'] for n in networks] != RUNNER_REGIONS or len(set(subnet_ids)) != len(subnet_ids):
        raise RuntimeError('LAUNCH_NETWORKS names no usable network; refusing to launch')
    return networks


def as_networks(subnets):
    """launch()'s `subnets` as networks: config()'s networks pass through; a bare list of subnets (an older caller) is
    the control region's, with SECURITY_GROUP_ID."""
    if subnets and all(isinstance(n, dict) and 'region' in n for n in subnets):
        return subnets
    return [{'region': CONTROL_REGION, 'security_group_id': os.environ['SECURITY_GROUP_ID'], 'subnets': list(subnets)}]


def config():
    """(repo => config, launch networks). Settings every repo shares (the size lists) arrive once, in REPO_SHARED, and are
    folded into each repo's config, so Lambda's 4 KB environment does not carry a copy per repo."""
    repos = json.loads(os.environ['REPOS'])
    shared = json.loads(os.environ.get('REPO_SHARED') or '{}')
    group_id = int(os.environ.get('DOLPHIN_POOL_GROUP_ID') or '0')
    members = set(json.loads(os.environ.get('DOLPHIN_POOL_REPOS') or '[]'))
    if group_id and (group_id < 1 or not members or not members <= repos.keys() or
                     any(not repo.startswith(DOLPHIN_ORG + '/') or repos[repo]['label'] != 'dolphin' or
                         repos[repo].get('budget_group') != 'dolphin' for repo in members)):
        raise RuntimeError('invalid Dolphin organization runner pool configuration')
    for repo, cfg in repos.items():
        for key, value in shared.items():
            cfg.setdefault(key, value)
        for small in (SMALL_PRIORITY_SIZE, SMALL_FIRST_SIZE):
            if 's' in cfg.get('sizes', {}) and small not in cfg['sizes']:
                # New dicts: REPO_SHARED's maps are one object shared by every repo.
                cfg['sizes'] = {**cfg['sizes'], small: cfg['sizes']['s']}
                cfg['vcpus'] = {**cfg['vcpus'], small: cfg['vcpus']['s']}
        if group_id and repo in members:
            cfg['org_group'] = group_id
            cfg['org_members'] = members
    prod_group = int(os.environ.get('DOLPHIN_PROD_GROUP_ID') or '0')
    if prod_group:
        if prod_group < 1 or prod_group == group_id or not group_id or PROD_REPO not in members:
            raise RuntimeError('invalid Dolphin production group configuration')
        cfg = repos[PROD_REPO]
        cfg['prod_group'] = prod_group
        cfg['sizes'] = {**cfg['sizes'], PROD_SIZE: cfg['sizes']['l']}
        cfg['vcpus'] = {**cfg['vcpus'], PROD_SIZE: cfg['vcpus']['l']}
    kvm_max = int(os.environ.get('DOLPHIN_KVM_MAX') or '0')
    if kvm_max < 0 or kvm_max > KVM_MAX_LIMIT:
        raise RuntimeError('invalid Dolphin KVM runner configuration')
    if kvm_max and KVM_REPO in repos:
        cfg = repos[KVM_REPO]
        cfg['kvm_max'] = kvm_max
        cfg['sizes'] = {**cfg['sizes'], KVM_SIZE: list(KVM_TYPES)}
        cfg['vcpus'] = {**cfg['vcpus'], KVM_SIZE: KVM_VCPUS}
    nested_max = int(os.environ.get('DOLPHIN_NESTED_MAX') or '0')
    if nested_max < 0 or nested_max > NESTED_MAX_LIMIT:
        raise RuntimeError('invalid Dolphin nested runner configuration')
    if nested_max and NESTED_REPO in repos:
        cfg = repos[NESTED_REPO]
        cfg['nested_max'] = nested_max
        cfg['sizes'] = {**cfg['sizes'], NESTED_SIZE: list(NESTED_TYPES)}
        cfg['vcpus'] = {**cfg['vcpus'], NESTED_SIZE: NESTED_VCPUS}
    packing_max = int(os.environ.get('DOLPHIN_PACKING_MAX') or '0')
    if packing_max < 0 or packing_max > PACKING_MAX_LIMIT:
        raise RuntimeError('invalid Dolphin packing host configuration')
    if packing_max and PACKING_REPO in repos:
        repos[PACKING_REPO]['packing_max'] = packing_max
    return repos, launch_networks()


# ---------------------------------------------------------------- GitHub
def github(method, path, pat, body=None):
    if not HANDOFF[0] and out_of_time():
        raise OutOfTime(f'GitHub {method} {path}')
    GITHUB_CALLS[0] += 1
    req = urllib.request.Request(
        'https://api.github.com' + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={'Authorization': f'Bearer {pat}', 'Accept': 'application/vnd.github+json',
                 'X-GitHub-Api-Version': '2022-11-28', 'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=8) as resp:
        raw = resp.read(4_000_000)
    return json.loads(raw) if raw else {}


# ---------------------------------------------------------------- the runners GitHub App
# A repo whose config names `app_repo` takes an installation token from the runners GitHub App (Secrets Manager
# RUNNER_APP_SECRET, JSON: app_id, private_key, installations {owner: id}) instead of a year-long PAT: minted here, narrowed
# to that one repository and to administration:write + actions:read, and expiring within the hour. A rerun after a spot loss
# (below) mints its own token, actions:write alone, so an app that lacks that grant loses only the reruns. The app's JWT is
# signed in pure Python (RSA PKCS#1 v1.5 over SHA-256, standard library only): the Lambda runtime has no openssl and no
# `cryptography`. Until the secret has a value, or when minting fails, the repo's own PAT is used and the reason logged.
RUNNER_APP_SECRET = os.environ.get('RUNNER_APP_SECRET', '')
APP_TOKEN_PERMISSIONS = {'administration': 'write', 'actions': 'read', 'metadata': 'read'}
RERUN_TOKEN_PERMISSIONS = {'actions': 'write', 'metadata': 'read'}
_APP_TOKENS = {}  # (repo, permissions) -> (token, expiry epoch seconds), reused while a warm Lambda keeps the module
_APP_SCOPE_OK = {}  # (installation id, owner) -> (expiry epoch seconds, refusal message or None) of its last scope check
_ORG_TOKENS = {}  # (group id, members) -> (token, expiry epoch sec, group policy checked until)
APP_SCOPE_PASS_SECONDS = 2700
_SHA256_DIGEST_INFO = bytes.fromhex('3031300d060960864801650304020105000420')


def _der(buf, i):
    """One DER element at buf[i]: (tag, contents, index after it)."""
    tag, length = buf[i], buf[i + 1]
    i += 2
    if length & 0x80:
        width = length & 0x7f
        length, i = int.from_bytes(buf[i:i + width], 'big'), i + width
    return tag, buf[i:i + length], i + length


def rsa_private_numbers(pem):
    """(n, d) from a PEM RSA private key, PKCS#1 ("RSA PRIVATE KEY", what GitHub issues) or PKCS#8 ("PRIVATE KEY")."""
    der = base64.b64decode(''.join(l for l in pem.strip().splitlines() if not l.startswith('-----')))
    _, seq, _ = _der(der, 0)
    if 'BEGIN PRIVATE KEY' in pem:
        _, _, i = _der(seq, 0)          # version
        _, _, i = _der(seq, i)          # algorithm
        _, inner, _ = _der(seq, i)      # OCTET STRING holding the PKCS#1 key
        _, seq, _ = _der(inner, 0)
    ints, i = [], 0
    while len(ints) < 4:
        _, value, i = _der(seq, i)
        ints.append(int.from_bytes(value, 'big'))
    _version, n, _e, d = ints
    return n, d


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


def app_credentials(owner):
    try:
        value = secrets.get_secret_value(SecretId=RUNNER_APP_SECRET)['SecretString']
    except Exception as error:
        if ((getattr(error, 'response', None) or {}).get('Error', {}).get('Code')) == 'ResourceNotFoundException':
            return None
        raise
    creds = json.loads(value) if value.strip() else {}
    installation = (creds.get('installations') or {}).get(owner)
    if not (creds.get('app_id') and creds.get('private_key') and installation):
        return None
    jwt = app_jwt(creds['app_id'], creds['private_key'])
    check_installation_scope(installation, owner, jwt)
    return installation, jwt


def app_token(repo, permissions=None):
    """An installation token for `repo` from the runners app, or None when the app is not set up for it."""
    permissions = permissions or APP_TOKEN_PERMISSIONS
    key = (repo, tuple(sorted(permissions.items())))
    cached = _APP_TOKENS.get(key)
    if cached and cached[1] - time.time() > 600:
        return cached[0]
    owner, name = repo.split('/', 1)
    pair = app_credentials(owner)
    if pair is None:
        return None
    installation, jwt = pair
    out = github('POST', f'/app/installations/{installation}/access_tokens', jwt,
                 body={'repositories': [name], 'permissions': permissions})
    token = out.get('token')
    if not isinstance(token, str) or not token.startswith('ghs_'):
        raise RuntimeError('GitHub returned no installation token')
    try:
        expires = datetime.fromisoformat(out['expires_at'].replace('Z', '+00:00')).timestamp()
    except Exception:
        expires = time.time() + 3000
    _APP_TOKENS[key] = (token, expires)
    return token


def org_group_path(cfg):
    return f"/orgs/{DOLPHIN_ORG}/actions/runner-groups/{cfg['org_group']}"


def production_group(cfg):
    return {**cfg, 'org_group': cfg['prod_group'], 'org_members': {PROD_REPO}}


def org_pool_token(cfg):
    """The runtime app's runner-only token. Never substitute a repo PAT or use the admin app."""
    key = (cfg['org_group'], frozenset(cfg['org_members']))
    ts = time.time()
    token, expires, checked_until = _ORG_TOKENS.get(key, ('', 0, 0))
    if expires - ts <= 600:
        pair = app_credentials(DOLPHIN_ORG)
        if pair is None:
            raise RuntimeError('Dolphin organization runner app is not configured')
        installation, jwt = pair
        out = github('POST', f'/app/installations/{installation}/access_tokens', jwt,
                     body={'permissions': {'organization_self_hosted_runners': 'write'}})
        token = out.get('token')
        if not isinstance(token, str) or not token.startswith('ghs_'):
            raise RuntimeError('Dolphin runner app returned no organization installation token')
        expires = datetime.fromisoformat(out['expires_at'].replace('Z', '+00:00')).timestamp()
        checked_until = 0
    if ts >= checked_until:
        path = org_group_path(cfg)
        group = github('GET', path, token)
        production = cfg['org_group'] == cfg.get('prod_group')
        name = 'dolphin-production' if production else DOLPHIN_GROUP_NAME
        if (group.get('id') != cfg['org_group'] or group.get('name') != name or
                group.get('visibility') != 'selected' or group.get('allows_public_repositories') is not False or
                group.get('default') is not False or group.get('inherited') is not False or
                group.get('restricted_to_workflows') is not production or
                (production and group.get('selected_workflows') != [PROD_WORKFLOW_REF])):
            raise RuntimeError('Dolphin Linux runner group does not match its private selected-repository policy')
        listing = github('GET', f'{path}/repositories?per_page=100', token)
        selected = listing.get('repositories') or []
        names = {r.get('full_name') for r in selected if r.get('private') is True and not r.get('archived')}
        if listing.get('total_count') != len(selected) or len(names) != len(selected) or names != cfg['org_members']:
            raise RuntimeError('Dolphin Linux runner group repository access differs from the controller allowlist')
        checked_until = ts + 300
    _ORG_TOKENS[key] = (token, expires, checked_until)
    return token


def org_jit_config(cfg, token, instance_id, size):
    out = github('POST', f'{ORG_RUNNERS_PATH}/generate-jitconfig', token, body={
        'name': instance_id, 'runner_group_id': cfg['org_group'],
        'labels': ['self-hosted', 'Linux', 'X64', cfg['label'], size],
        'work_folder': '/home/runner/work',
    })
    blob = out.get('encoded_jit_config')
    runner = out.get('runner') or {}
    if (runner.get('name') != instance_id or not isinstance(blob, str) or
            not re.fullmatch(r'[A-Za-z0-9+/]+={0,2}', blob) or len(blob) > 8192):
        raise RuntimeError('GitHub returned no usable single-runner JIT configuration')
    # JIT has no expires_at field. The host consumes this once; the parameter reaper has a
    # short upper bound for undelivered credentials, independent of GitHub's validity window.
    return blob, now() + (KVM_BOOT_GRACE if size == NESTED_SIZE else BOOT_GRACE)


def check_installation_scope(installation, owner, jwt):
    """Refuse an installation that is not `owner`'s or covers more than the repos the app is meant to cover there.

    The app's key can mint administration tokens for every repository its installation covers, and this Lambda handles
    webhook payloads, so an installation on "All repositories" (GitHub's default choice), one that also selects another
    repository, or another account's installation recorded by mistake must not be minted from. Checked against the
    installation itself, with a metadata-only token for the listing (revoked afterwards). A pass is remembered for an hour,
    a refusal for ten minutes; a refusal raises, and repo_pat logs it and uses the repo's own token. The allowed set is
    APP_INSTALLATION_REPOS (every repo the app is meant to cover), not REPOS, which leaves out repos whose gate is off.
    """
    key = (installation, owner.lower())  # a check is valid only for the owner it was made for
    until, refusal = _APP_SCOPE_OK.get(key, (0, None))
    if until > time.time():
        if refusal:
            raise RuntimeError(refusal)
        return

    def refuse(reason):
        message = f'the runners app installation {installation} {reason}; refusing it'
        _APP_SCOPE_OK[key] = (time.time() + 600, message)
        raise RuntimeError(message)

    info = github('GET', f'/app/installations/{installation}', jwt)
    account = ((info.get('account') or {}).get('login') or '').lower()
    if account != owner.lower():
        refuse(f'belongs to {account or "no account"}, not {owner}')
    if info.get('repository_selection') != 'selected':
        refuse(f'on {owner} covers all repositories (install it with "Only select repositories" and the served ones)')
    allowed = {repo.lower() for repo in json.loads(os.environ.get('APP_INSTALLATION_REPOS') or '[]')
               if repo.split('/', 1)[0].lower() == owner.lower()}
    probe = github('POST', f'/app/installations/{installation}/access_tokens', jwt, body={'permissions': {'metadata': 'read'}})
    token = probe.get('token') or ''
    if not token:
        refuse('gave no listing token')
    try:
        listing = github('GET', '/installation/repositories?per_page=100', token)
    finally:
        try:
            github('DELETE', '/installation/token', token)
        except OutOfTime:
            raise
        except Exception:
            pass  # it expires within the hour on its own and can only read metadata
    names = {(r.get('full_name') or '').lower() for r in listing.get('repositories') or []}
    if listing.get('total_count') != len(names):
        refuse('covers more repositories than one listing page')
    if not names <= allowed:
        refuse(f'on {owner} also covers {sorted(names - allowed)} (select only the served repositories)')
    # Shorter than a token's reuse (minted for an hour, reused until ten minutes are left), so every mint re-checks: a
    # broadened installation is noticed by the next token, not up to two tokens later.
    _APP_SCOPE_OK[key] = (time.time() + APP_SCOPE_PASS_SECONDS, None)


def repo_pat(cfg, permissions=None):
    """This repo's controller token, or None while it has none yet.

    With RUNNER_APP_SECRET set and the repo named in `app_repo`: an installation token from the runners app, with
    `permissions` (default APP_TOKEN_PERMISSIONS). Otherwise, or when the app is not set up or minting fails (logged), the
    repo's own PAT: a Terraform-managed CONTAINER with no Terraform-managed version (runner-repos.tf), so the token never
    enters state; its owner puts the value in by hand.
    """
    if RUNNER_APP_SECRET and cfg.get('app_repo'):
        try:
            token = app_token(cfg['app_repo'], permissions)
            if token:
                return token
            print(f"{cfg['app_repo']}: the runners app is not set up for it yet; using the repo's own token")
        except OutOfTime:
            raise
        except Exception as error:
            print(f"{cfg['app_repo']}: runners app token failed ({type(error).__name__}: {str(error)[:160]}); using the repo's own token")
    if not cfg.get('pat_secret'):
        return None
    try:
        value = secrets.get_secret_value(SecretId=cfg['pat_secret'])['SecretString']
    except Exception as error:
        # Only "no value yet" is expected. AccessDenied, a KMS failure or a network error must
        # propagate: returning None would skip the repo while every alarm stays green.
        code = (getattr(error, 'response', None) or {}).get('Error', {}).get('Code')
        if code == 'ResourceNotFoundException':
            print(f"no controller token in {cfg['pat_secret']} yet")
            return None
        raise
    return value.strip() or None


# ---------------------------------------------------------------- vCPUs
# runner-app.tf's runner_app_size_vcpus, passed in every repo's config as `vcpus`: the vCPUs of one host of each size.
# Every instance type listed under a size has that many (runner-app.tf checks it), so a size is enough to count a host.
def size_vcpus(cfg, size):
    """vCPUs of one `size` host. A size the map lacks is a configuration error, raised so the error alarm fires."""
    vcpus = cfg.get('vcpus') or {}
    if size not in vcpus:
        raise RuntimeError(f"no vCPU count for size {size!r} in the repo's config")
    return int(vcpus[size])


def largest_vcpus(cfg):
    """The vCPUs of the largest size: what a host or claim of unknown size counts as, the safe side of the cap."""
    vcpus = cfg.get('vcpus') or {}
    if not vcpus:
        raise RuntimeError("no vCPU counts in the repo's config")
    return max(int(v) for v in vcpus.values())


def known_vcpus(cfg, size):
    """vCPUs of one `size` host when the config has them, else None (a config from before `vcpus`)."""
    value = (cfg.get('vcpus') or {}).get(size)
    return None if value is None else int(value)


def host_vcpus(instance, cfg):
    """vCPUs of a host: its Vcpus tag (set at launch, so a later change to the sizes cannot miscount it), else its Size
    tag through the map (hosts launched before the Vcpus tag existed), else the largest size."""
    try:
        value = int(tag(instance, 'Vcpus') or 0)
        if value > 0:
            return value
    except ValueError:
        pass
    size = tag(instance, 'Size')
    if size in (cfg.get('vcpus') or {}):
        return int(cfg['vcpus'][size])
    return largest_vcpus(cfg)


# ---------------------------------------------------------------- budget buckets
# A repo whose config names a `budget_group` (runner-app.tf runner_budget_groups) draws on that group's leaky bucket of
# dollars, one DynamoDB item per group in BUDGET_TABLE: {level_usd, updated_at, rate_usd_h, throttled, spend, version}.
#
#   * Refill: daily_usd / 86400 per second, the level capped at capacity_days x daily_usd.
#   * Drain: what the group's hosts cost over the same interval, at VCPU_HOUR_USD per vCPU-hour plus HOST_HOUR_USD per
#     host-hour (its disk and public IPv4), or at its region's own two prices where REGION_COST has them. A host still
#     live is charged from the later of the last update and its launch; a host launched since the last update and gone
#     already is charged from its launch to now; a host that was live at the last update and is gone now is charged the
#     whole interval, through the burn rate stored then (rate_usd_h). Over, not under: a host that ended mid-interval is
#     charged to its end.
#   * The level never goes below zero. The 7-day spend (`spend`, hourly sums of the drain over the last 168 hours) is
#     kept with it, for its alarm.
#   * Mode: burst (the group's burst ceilings, per repo) or throttled (each repo's throttled_max hosts, and the group's
#     repos together throttled_vcpus vCPUs: the refill rate's worth, so throttled spend cannot outrun the refill; a
#     group holding nothing may still launch one host of any size, so no job waits forever). Burst turns throttled when the
#     level is under reserve_fraction of capacity, or would reach zero within lookahead_hours at the current burn
#     (counting the host about to be launched). Throttled turns burst only once the level is back to resume_fraction of
#     capacity and the projection is clear. Throttling only stops launches: nothing here terminates a host.
#   * Every update is a conditional write on the item's version. A writer that loses re-reads and recomputes from the
#     winner's state, so an interval is never counted twice; after BUCKET_WRITE_ATTEMPTS losses the launch defers.
#   * A missing item (the first round, or a deleted item) starts full. Time that moved backwards counts as no time, and
#     a gap longer than MAX_LIFETIME counts as MAX_LIFETIME: refill for a longer outage is lost (the safe side), and no
#     host outlives MAX_LIFETIME, so no host can be owed for longer.
BUDGET_TABLE = os.environ.get('BUDGET_TABLE', '')
VCPU_HOUR_USD = float(os.environ.get('VCPU_HOUR_USD') or 0)
HOST_HOUR_USD = float(os.environ.get('HOST_HOUR_USD') or 0)
# {region: [dollars per vCPU-hour, dollars per host-hour]}: the regions cheaper than the two prices above, which are the
# dearest region's and hold for every other host (runner-app.tf runner_cost).
REGION_COST = json.loads(os.environ.get('REGION_COST') or '{}')
BUCKET_WRITE_ATTEMPTS = 3
SPEND_WINDOW_HOURS = 7 * 24


class BucketBusy(Exception):
    """The bucket's conditional write lost BUCKET_WRITE_ATTEMPTS times in a row."""


def budget_policies():
    policies = json.loads(os.environ.get('BUDGET_GROUPS') or '{}')
    for policy in policies.values():
        window = policy.get('launch_week')
        if window:
            for bound in ('start', 'end'):
                window[bound] = datetime.fromisoformat(window[bound].replace('Z', '+00:00')).timestamp()
    return policies


def effective_budget(policy, at):
    window = policy.get('launch_week')
    if window and window['start'] <= at < window['end']:
        return {**policy, 'daily_usd': window['daily_usd'], 'throttled_vcpus': window['throttled_vcpus']}
    return policy


def budget_groups():
    at = now().timestamp()
    return {name: effective_budget(policy, at) for name, policy in budget_policies().items()}


def group_repos(group, repos):
    """The served repos (REPOS) that draw on `group`."""
    return sorted(repo for repo, cfg in repos.items() if cfg.get('budget_group') == group)


def capacity_usd(g):
    return float(g['daily_usd']) * float(g['capacity_days'])


def host_rate(instance, cfg):
    """Dollars an hour one host costs at the stated constants of the region it runs in."""
    region = ((instance.get('Placement') or {}).get('AvailabilityZone') or '')[:-1]   # us-east-2a: us-east-2
    vcpu_hour, host_hour = REGION_COST.get(region, (VCPU_HOUR_USD, HOST_HOUR_USD))
    return host_vcpus(instance, cfg) * vcpu_hour + host_hour


def size_rate(cfg, size):
    """The same for a host not launched yet: its region is not known, so the dearest region's price, as pending_rate()."""
    return size_vcpus(cfg, size) * VCPU_HOUR_USD + HOST_HOUR_USD


def would_throttle(level, throttled, burn_h, g):
    """The group's next mode: True for throttled. `burn_h` is dollars an hour, including any host about to launch."""
    capacity = capacity_usd(g)
    net_h = float(g['daily_usd']) / 24 - burn_h
    empties = net_h < 0 and level + net_h * float(g['lookahead_hours']) <= 0
    if throttled:
        return empties or level < float(g['resume_fraction']) * capacity
    return empties or level < float(g['reserve_fraction']) * capacity


def bucket_step(item, now_s, listed, cfg_of, policy, extra_h=0.0):
    """The bucket's state after refilling and draining up to `now_s`, from its stored `item` (None: start full).

    `listed` is every host of the group's repos EC2 lists, in any state; `cfg_of(instance)` is its repo's config.
    `extra_h` is the rate of a host about to be launched, which only the mode decision counts. Pure: no AWS call."""
    g = effective_budget(policy, now_s)
    window = policy.get('launch_week')
    capacity = capacity_usd(g)
    rates = [(i, host_rate(i, cfg_of(i)), i['LaunchTime'].timestamp()) for i in listed]
    live = [(i, r, t) for i, r, t in rates if i.get('State', {}).get('Name') in LIVE_STATES]
    live_ids = {i['InstanceId'] for i, _, _ in live}
    burn_h = sum(r for _, r, _ in live)
    # A listing read while EC2 launched can show a host from after `now_s`. The next step charges it from its launch, so
    # it is not part of the rate stored for `now_s`: it would then be charged as one gone from the listing as well.
    rate_h = sum(r for _, r, launched in live if launched <= now_s)
    if item is None:
        # The launch allowance is earned over time, including if this is the group's first observation.
        level = capacity_usd(policy)
        return {'level_usd': level, 'updated_at': now_s, 'rate_usd_h': rate_h, 'spend': {}, 'drained': 0.0,
                'elapsed': 0.0, 'burn_h': burn_h, 'version': 0, 'new': True,
                'window_start': window['start'] if window else None,
                'throttled': would_throttle(level, False, burn_h + extra_h, g)}
    elapsed = min(max(now_s - item['updated_at'], 0.0), MAX_LIFETIME.total_seconds())
    start = now_s - elapsed
    still = sum(r for _, r, launched in live if launched <= start)
    unlisted_rate = max(0.0, item['rate_usd_h'] - still)
    charged = [(r, launched) for i, r, launched in rates if i['InstanceId'] in live_ids or launched > start]
    # When first deployed into an existing interval, only credit the higher rate from the first write onward.
    # Once observed, split at both boundaries so neither spillover nor a missed reconcile creates extra credit.
    observed = window and item.get('window_start') == window['start']
    boundaries = [t for t in (window['start'], window['end']) if start < t < now_s] if observed else []
    level, drained, previous = item['level_usd'], 0.0, start
    for end in [*boundaries, now_s]:
        segment = effective_budget(policy, previous) if observed else policy
        seconds = end - previous
        cost = (unlisted_rate * seconds + sum(r * max(0.0, end - max(previous, launched))
                                              for r, launched in charged)) / 3600
        # Clamp when each rate takes effect, before crediting/draining the following interval.
        limit = capacity_usd(segment)
        level = min(limit, max(0.0, min(level, limit) + float(segment['daily_usd']) * seconds / 86400 - cost))
        drained += cost
        previous = end
    level = min(level, capacity)  # the new cap also applies exactly at the exclusive end
    hour = str(int(now_s // 3600 * 3600))
    spend = {h: v for h, v in item['spend'].items() if int(h) > now_s - SPEND_WINDOW_HOURS * 3600}
    if drained:
        spend[hour] = spend.get(hour, 0.0) + drained
    # now_s even when time moved backwards: at most that skew (milliseconds on Lambda) is then counted twice.
    return {'level_usd': level, 'updated_at': now_s, 'rate_usd_h': rate_h, 'spend': spend,
            'drained': drained, 'elapsed': elapsed, 'burn_h': burn_h, 'version': item['version'], 'new': False,
            'window_start': window['start'] if window else None,
            'throttled': would_throttle(level, item['throttled'], burn_h + extra_h, g)}


def read_bucket(group):
    got = dynamodb.get_item(TableName=BUDGET_TABLE, Key={'group': {'S': group}}, ConsistentRead=True).get('Item')
    if not got:
        return None
    return {'level_usd': float(got['level_usd']['N']), 'updated_at': float(got['updated_at']['N']),
            'rate_usd_h': float(got.get('rate_usd_h', {}).get('N', '0')), 'throttled': bool(got.get('throttled', {}).get('BOOL')),
            'spend': {h: float(v['N']) for h, v in (got.get('spend', {}).get('M') or {}).items()},
            'version': int(got.get('version', {}).get('N', '0')),
            'window_start': float(got['window_start']['N']) if 'window_start' in got else None}


def write_bucket(group, state):
    """Conditional on the version read (or on there being no item), so a concurrent writer makes this one fail."""
    num = lambda v: f'{v:.6f}'
    item = {'group': {'S': group}, 'level_usd': {'N': num(state['level_usd'])},
            'updated_at': {'N': f"{state['updated_at']:.3f}"}, 'rate_usd_h': {'N': num(state['rate_usd_h'])},
            'throttled': {'BOOL': bool(state['throttled'])},
            'spend': {'M': {h: {'N': num(v)} for h, v in state['spend'].items()}},
            'version': {'N': str(state['version'] + 1)}}
    if state.get('window_start') is not None:
        item['window_start'] = {'N': str(int(state['window_start']))}
    if state['new']:
        dynamodb.put_item(TableName=BUDGET_TABLE, Item=item, ConditionExpression='attribute_not_exists(#g)',
                          ExpressionAttributeNames={'#g': 'group'})
    else:
        dynamodb.put_item(TableName=BUDGET_TABLE, Item=item, ConditionExpression='#v = :v',
                          ExpressionAttributeNames={'#v': 'version'},
                          ExpressionAttributeValues={':v': {'N': str(state['version'])}})


def group_listing(group, repos):
    """Every host of the group's served repos that EC2 lists, in any state (terminated hosts stay listed about an hour)."""
    members = group_repos(group, repos)
    if not members:
        return []
    listed = ec2.get_paginator('describe_instances').paginate(Filters=[
        {'Name': 'tag:Role', 'Values': [ROLE]},
        {'Name': 'tag:Repo', 'Values': members},
    ])
    return [i for page in listed for r in page['Reservations'] for i in r['Instances']]


def update_bucket(group, repos, listed=None, extra_h=0.0, at=None):
    """Refill and drain `group`'s bucket to now and store it; the new state. Raises BucketBusy after losing every write.

    `at` is when `listed` was read, for a decision that read it before taking its lock: the bucket moves to that time, so
    its hosts are charged for exactly the time the listing knows about. A bucket another decision has moved past it
    already keeps its level, rate and time: the mode is judged from its level and this listing's burn, and only a change
    of mode is stored."""
    policy = budget_policies()[group]
    listed = group_listing(group, repos) if listed is None else listed
    cfg_of = lambda i: repos.get(tag(i, 'Repo')) or next(iter(repos.values()))
    for _ in range(BUCKET_WRITE_ATTEMPTS):
        item = read_bucket(group)
        passed = at is not None and item is not None and item['updated_at'] > at
        state = bucket_step(item, item['updated_at'] if passed else at or now().timestamp(), listed, cfg_of, policy, extra_h)
        if passed:
            state['rate_usd_h'] = item['rate_usd_h']
        try:
            if not passed or state['throttled'] != item['throttled']:
                write_bucket(group, state)
        except dynamodb.exceptions.ConditionalCheckFailedException:
            continue
        g = effective_budget(policy, state['updated_at'])
        state['daily_usd'] = g['daily_usd']
        state['group'], state['capacity'], state['spend_7d'] = group, capacity_usd(g), sum(state['spend'].values())
        return state
    raise BucketBusy(f'budget {group}: the bucket changed under {BUCKET_WRITE_ATTEMPTS} writes in a row')


def pending_rate(group, repos, claims, seen):
    """Dollars an hour of the group's accepted launches that EC2 does not list yet: every member's claim with no host of
    its own in `seen` (any state; its nonce prefixes the host's ClientToken). The mode decision counts them, so a run of
    launches before the first is listed cannot each see the same stale burn. Draining still waits for the listing."""
    tokens = {i.get('ClientToken') or '' for i in seen}
    rate = 0.0
    for member in group_repos(group, repos):
        mcfg = repos[member]
        for nonce, vcpus in claims[member].values():
            if not (nonce and any(tok.startswith(nonce + '-') for tok in tokens)):
                rate += (vcpus if vcpus is not None else largest_vcpus(mcfg)) * VCPU_HOUR_USD + HOST_HOUR_USD
    return rate


def limits(cfg, throttled):
    """(host cap, per-repo vCPU cap or None) for a repo in its group's mode. `max` and `max_vcpus` bound every mode."""
    g = budget_groups()[cfg['budget_group']]
    if throttled:
        # The group-wide throttled_vcpus is checked in ensure_runner(), across every repo of the group.
        hosts, vcpus = int(cfg['throttled_max']), None
    else:
        hosts, vcpus = int(g['burst_max']), g.get('burst_max_vcpus')
    hosts = min(hosts, int(cfg['max']))
    if cfg.get('max_vcpus') is not None:
        vcpus = int(cfg['max_vcpus']) if vcpus is None else min(int(vcpus), int(cfg['max_vcpus']))
    return hosts, None if vcpus is None else int(vcpus)


def describe_bucket(state):
    return (f"{'throttled' if state['throttled'] else 'burst'}, budget {state['group']} at "
            f"${state['level_usd']:.2f} of ${state['capacity']:.2f}")


def job_size(cfg, labels):
    """The size label a job asks for when the job is this repo's, else None.

    A job is ours only if EVERY label it requests is one our runners carry: self-hosted,
    linux, x64, the repo label and exactly one size label (or, for dolphin-labs when its
    opt-in KVM lane is enabled, the exact bare-metal selector [self-hosted, linux, arm64,
    kvm, fcvm]). So `[self-hosted, ARM64]` (fcvm's metal) and a size label alone never
    match, and a typo'd label is not silently served by a runner that lacks it.
    """
    want = {str(label).lower() for label in (labels or [])}
    if cfg.get('kvm_max') and KVM_SIZE in cfg.get('sizes', {}) and want == KVM_REQUIRED_LABELS:
        return KVM_SIZE
    sizes = {size.lower() for size in cfg['sizes'] if size != KVM_SIZE}
    if cfg['label'].lower() not in want:
        return None
    requested = want & sizes
    if len(requested) != 1:
        return None
    size = requested.pop()
    if not want <= {'self-hosted', 'linux', 'x64', cfg['label'].lower(), size}:
        return None
    return size


# Wall clock, not just call count, bounds a reconcile: github() may take up to its timeout per
# call. handler() gives each repo an equal share of the invocation's remaining time (minus a
# reserve for publishing counts), and a repo's scan stops at its share.
DEADLINE = [float('inf')]
RECONCILE_END = [None]  # Absolute work deadline shared by the round's repo turns.
RESERVE_SECONDS = 45


def out_of_time(need=0.0):
    """A call must start during its turn and fit before the invocation's reserve."""
    t = time.monotonic()
    work_end = DEADLINE[0] if RECONCILE_END[0] is None else RECONCILE_END[0]
    return t >= DEADLINE[0] or t + need >= work_end


# The deadline is enforced at the call, not only where each caller remembers to check: once a
# repo's share is spent, no AWS call (botocore's before-call event) and no GitHub request may
# start, and the reconcile stops with what it has. Every call is bounded (BOUNDED, github()'s
# timeout), so at most one call is in flight past the deadline. The exception is HANDOFF: the
# credential handoff and cleanup after EC2 accepted a launch, and releasing a claim, which must
# finish. RESERVE_SECONDS covers the longest of those past the deadline -- a handoff whose
# credential write fails, whose host is then terminated and whose claim is released (3 bounded
# calls; the parameter's tidy-up is skipped when late) -- plus publishing the counts: 4 x 11 s.
class OutOfTime(Exception):
    pass


HANDOFF = [False]


@contextlib.contextmanager
def handoff():
    HANDOFF[0] = True
    try:
        yield
    finally:
        HANDOFF[0] = False


def refuse_after_deadline(event_name=None, **_):
    if not HANDOFF[0] and out_of_time():
        raise OutOfTime(event_name or 'an AWS call')


for _client in {id(c): c for c in (*ec2.clients.values(), *launch_ec2.values(), *image_ssm.values(),
                                   ssm, secrets, dynamodb)}.values():
    _client.meta.events.register('before-call', refuse_after_deadline)


def pages(repo, path, key, pat, budget, complete=None):
    """Every item under `key` across a paginated GitHub list, 100 per page, while the shared
    call budget and this repo's time share last (budget is a one-element list so callers share it).
    `complete`, a one-element list when given, is set True once the last page was read."""
    page = 1
    while budget[0] > 0 and not out_of_time():
        budget[0] -= 1
        sep = '&' if '?' in path else '?'
        items = github('GET', f'{path}{sep}per_page=100&page={page}', pat).get(key) or []
        yield from items
        if len(items) < 100:
            if complete is not None:
                complete[0] = True
            return
        page += 1
    print(f'{repo}: queue scan stopped at its GitHub call budget or its time share')


def run_key(run):
    """A run's place in the oldest-first order."""
    return (run.get('created_at') or '', int(run['id']))


def runs_oldest_first(repo, status, pat, budget, after=None, complete=None):
    """This status's runs, OLDEST first, one page at a time. GitHub lists newest first, so page 1
    (read once, for total_count) holds the newest; walking back from the last page reaches the
    oldest runs first however many newer ones there are.

    `after`, a run_key where the previous round's scan stopped, rotates the order: the runs after it first, then the
    ones up to it from the oldest (they are on pages already read, so the wrap costs no call). `complete`, a one-element
    list when given, is set True once every run was yielded."""
    if budget[0] <= 0 or out_of_time():
        return
    path = f'/repos/{repo}/actions/runs?status={status}&per_page=100'
    budget[0] -= 1
    first = github('GET', f'{path}&page=1', pat)
    last = min(MAX_RUN_PAGES, max(1, math.ceil(int(first.get('total_count') or 0) / 100)))
    wrapped = []
    for page in range(last, 0, -1):
        if page == 1:
            body = first
        elif budget[0] <= 0 or out_of_time():
            return
        else:
            budget[0] -= 1
            body = github('GET', f'{path}&page={page}', pat)
        for run in sorted(body.get('workflow_runs') or [], key=run_key):
            if after is not None and run_key(run) <= after:
                wrapped.append(run)
            else:
                yield run
    yield from wrapped
    if complete is not None:
        complete[0] = True


# Sizes whose queued jobs are launched for first, ahead of older jobs of other sizes: `lq`, a
# merge queue's batch jobs and main's own CI runs (dolphin-labs #3755). They test what lands and
# releases, so they should not wait behind PR runs. A runner registers with its own size's label,
# so an `lq` host takes only `lq` jobs. A separate label is the only way to hold a host for a job class: a host
# launched for one job goes to whichever queued job with its labels GitHub picks (dolphin-labs #3749).
PRIORITY_SIZES = frozenset({'lq', 'lp', SMALL_PRIORITY_SIZE, SMALL_FIRST_SIZE})
# Their order among themselves: `lp` (dolphin-labs' data refresh validations and production releases, which go
# ahead of even a batch: a stale feed and an unshipped fix are felt by fans now) before `lq`; the rest after.
# `sq` is the same lane as `lq` on a smaller host, so it shares `lq`'s place (oldest first between them), as `sp` shares
# `lp`'s.
PRIORITY_ORDER = {'lp': 0, SMALL_FIRST_SIZE: 0, 'lq': 1, SMALL_PRIORITY_SIZE: 1}


def queued_production(repo, cfg, pat, budget):
    """Look directly in in-progress main deploys, even if a saturated CI run holds the normal scan cursor."""
    if not cfg.get('prod_group') or out_of_time():
        return []
    path = f"/repos/{repo}/actions/workflows/cloudflare-stage.yml/runs?branch=main&status=in_progress"
    budget[0] -= 1
    runs = github('GET', path + '&per_page=100', pat).get('workflow_runs') or []
    if not runs:
        return []
    # The production job has a stage prerequisite in the same run. Rotate through up to two active
    # runs each round, bounding API and time use independently of how long the CI queue is.
    offset = int(time.time() // 120) * 2 % len(runs)
    found = []
    for run in (runs[offset:] + runs[:offset])[:2]:
        for job in pages(repo, f"/repos/{repo}/actions/runs/{run['id']}/jobs?filter=latest", 'jobs', pat, budget):
            if job.get('status') == 'queued' and job.get('name') == PROD_JOB and job_size(cfg, job.get('labels')) == PROD_SIZE:
                found.append(job)
    return found


def queued_jobs(repo, cfg, pat, running_on=None):
    """[(job_id, size)] for this repo's queued jobs that ask for our labels.

    `running_on`, when given, is filled with the runner names the scanned in-progress jobs name: the runners known to be
    running some job. ensure_runner() treats only those busy hosts as taken by another job (see there).

    Queued and in-progress runs, OLDEST first, each run's jobs read as soon as the run is: a job
    whose delivery was lost or whose first launch was refused is the one most at risk of waiting,
    and it must be reached however many newer runs there are and however slowly GitHub answers.
    Reading every run page before any job could spend the whole share listing runs. Which status
    goes first alternates by round, so neither starves the other. Bounded by SCAN_CALL_BUDGET
    calls per reconcile (well inside 5,000/hour) and the repo's deadline.

    A scan that stops there resumes next round after the last run whose jobs it read completely (scan_cursor, one
    cursor per status), and wraps to the oldest run once it passes the newest, so a job far down a long list is still
    reached: within 2 x ceil(N / k) rounds for a status with N runs, k >= 1 of which a round reads (a status goes first
    every other round). Without that, every round read the same oldest runs again and a job past them was never seen
    (issue #991). The jobs found are still returned oldest run first. What the scan saw is left in SCANNED[repo] for
    reconcile_repo(), which moves the cursor only once the launches are done (next_cursor): past no run holding a job
    that still waits, so a job the round found but could not launch is read again first, before newer runs.
    """
    found, seen, runs_seen, budget = [], set(), set(), [SCAN_CALL_BUDGET]
    cursor, ages, runs, done, ended = scan_cursor(repo), {}, {}, {}, {}
    priority = queued_production(repo, cfg, pat, budget)
    for job in priority:
        seen.add(job['id'])
        ages[str(job['id'])] = queued_age(job)
    group = cfg.get('budget_group')
    reserved = 0
    if group and len(group_repos(group, repos := config()[0])) > 1 and not out_of_time():
        waiter = active_group_wait(group, repos)
        if waiter and waiter['repo']['S'] == repo and not out_of_time():
            job_id = waiter['job']['S']
            budget[0] -= 1
            job = queued_waiter(repo, job_id, pat)
            size = job_size(cfg, job.get('labels')) if job else None
            # Workflow creation order is not job creation order. Fetch the holder even
            # when this turn cannot reach its run or page, then use normal launch admission.
            seen.add(int(job_id))
            cap = int(budget_groups()[group]['throttled_vcpus'])
            if size and min(size_vcpus(cfg, size), cap) == int(waiter['vcpus']['N']):
                found.append((job_id, size))
                reserved = 1
                ages[job_id] = queued_age(job)
            else:
                # Definitive status or label change. Do not let a stale workflow listing
                # resurrect it this scan or let the old reservation keep other jobs out.
                dynamodb.put_item(TableName=BUDGET_TABLE, Item={'group': {'S': 'waiting/' + group}})
    statuses = ('queued', 'in_progress') if int(time.time() // 120) % 2 == 0 else ('in_progress', 'queued')
    for status in statuses:
        complete, every_run, batch, done[status] = [False], True, [], []
        for run in runs_oldest_first(repo, status, pat, budget, cursor.get(status), complete):
            if run['id'] in runs_seen:
                continue
            runs_seen.add(run['id'])
            if budget[0] <= 0 or out_of_time():
                every_run = False
                print(f'{repo}: queue scan stopped at its budget of {SCAN_CALL_BUDGET} GitHub calls or its time share; '
                      f'the next round resumes its {status} runs where it stopped')
                break
            listed = [False]
            for job in pages(repo, f"/repos/{repo}/actions/runs/{run['id']}/jobs?filter=latest", 'jobs', pat, budget, listed):
                if running_on is not None and job.get('status') == 'in_progress' and job.get('runner_name'):
                    running_on.add(job['runner_name'])
                if job.get('id') in seen or job.get('status') != 'queued':
                    continue
                seen.add(job.get('id'))
                size = job_size(cfg, job.get('labels'))
                if not size:
                    note_mac_job(job)
                if size:
                    batch.append((run_key(run), str(job['id']), size))
                    ages[str(job['id'])] = queued_age(job)
                    runs[str(job['id'])] = (status, run_key(run))
            if listed[0]:
                done[status].append(run_key(run))
            else:
                every_run = False
        ended[status] = complete[0] and every_run
        found += [(job_id, size) for _, job_id, size in sorted(batch, key=lambda b: b[0])]
    SCANNED[repo] = {'read': cursor, 'ages': ages, 'runs': runs, 'done': done, 'ended': ended}
    # A priority size's jobs first, oldest first among them; then the rest, oldest first. The group's reserved
    # waiter stays ahead of normal CI. Production has independent capacity and goes ahead of both.
    ordered = found[:reserved] + sorted(found[reserved:], key=lambda job: PRIORITY_ORDER.get(job[1], len(PRIORITY_ORDER)))
    if repo.startswith(DOLPHIN_ORG + '/'):
        # Only a scan that got this far: one that raised (a GitHub outage) must not make an unread Mac queue read 0
        # (Codex, #1276). The Mac jobs are the dolphin repos'; another repo's scan says nothing about them.
        MAC['scanned'] = True
    return [(str(job['id']), PROD_SIZE) for job in priority] + sorted(ordered, key=lambda job: job[1] != PROD_SIZE)


def next_cursor(scanned, waiting):
    """Where the next round's scan starts, per status: after the last run read completely, in this round's scan order,
    before the first run holding a job in `waiting` (found but not launched or covered: it waited at a cap, was deferred,
    or every pool refused it, or the round ended before it). A status read to its end with nothing waiting starts again
    from the oldest run; one whose first run read still holds a waiting job keeps its cursor."""
    cursor = dict(scanned['read'])
    held = {scanned['runs'][job] for job in waiting if job in scanned['runs']}
    for status, keys in scanned['done'].items():
        stop = next((i for i, key in enumerate(keys) if (status, key) in held), None)
        if stop is None and scanned['ended'].get(status):
            cursor.pop(status, None)
        elif stop is None and keys:
            cursor[status] = keys[-1]
        elif stop:
            cursor[status] = keys[stop - 1]
    return cursor


# Where each repo's last queue scan stopped, one item per repo in BUDGET_TABLE: {"queued": [created_at, run id], ...}.
SCAN_CURSOR_PREFIX = 'scan/'
SCANNED = {}  # repo -> what queued_jobs() saw this round; reconcile_repo() takes it

# The Mac pool's queue and runners (#1270). The Macs are self-hosted runners of the organization this controller does not
# launch, so nothing measured them: on 2026-12-05 21 Mac jobs queued for 40 minutes with every runner busy, and a dev box
# could not tell "all busy" from "one offline" (listing the organization's runners needs org admin). The queue scan
# already reads every queued job of the dolphin repos it reaches; the Mac ones are counted here by label set (the oldest
# queued age), and the reconcile of the pooled repo lists the organization's runners once with the token it already holds
# (mac_runner_state). publish_counts publishes both: MacQueuedSeconds {LabelSet}, MacRunnerOnline and MacRunnerBusy
# {Runner}, MacRunners {State}. Reset at the start of every reconcile.
MAC = {'queued': {}, 'scanned': False, 'runners': None}
MAC_STATE_KEY = 'mac/runners'
MAC_PENDING_MAX_AGE = 24 * 3600
MAC_PENDING_MAX_ITEMS = 100
MAC_LABEL_SETS = ('ios-pool', 'ios-pool+ios-simulator', 'bare-metal+ios-pool')   # published as 0 when none waits
MAC_MAX_LABEL_SETS = 10        # a series per label set: a job with unusual labels must not mint metrics without bound
MAC_IGNORED_LABELS = {'self-hosted', 'macos', 'arm64', 'x64'}


def mac_label_set(labels):
    """The label set a Mac job asks for, without the labels every Mac carries: 'ios-pool+ios-simulator'."""
    return '+'.join(sorted({str(l).lower() for l in labels or []} - MAC_IGNORED_LABELS))[:200]


def note_mac_job(job):
    """Count a queued job that asks for a Mac (its labels include macOS) toward MacQueuedSeconds."""
    labels = job.get('labels') or []
    if not any(str(l).lower() == 'macos' for l in labels):
        return
    key = mac_label_set(labels)
    queued = MAC['queued']
    if key not in queued and len(queued) >= MAC_MAX_LABEL_SETS:
        key = 'other'
    queued[key] = max(queued.get(key, 0), int(queued_age(job)))


def mac_runner_state(token):
    """The organization's Mac runners as [(name, online, busy)], read once a round; None when the listing failed."""
    if MAC['runners'] is not None:
        return MAC['runners']
    try:
        runners, complete = list_runners(DOLPHIN_ORG, token, path=ORG_RUNNERS_PATH)
    except OutOfTime:
        raise
    except Exception as error:
        print(f'mac runners: listing failed ({type(error).__name__}); no MacRunner metrics this round')
        return None
    if not complete:
        return None
    MAC['runners'] = sorted((name, r.get('status') == 'online', bool(r.get('busy')))
                            for name, r in runners.items()
                            if any(str((l or {}).get('name', '')).lower() == 'macos' for l in r.get('labels') or []))
    return MAC['runners']


def stage_mac_runner_drops(runners):
    """Track Mac runner (online, busy) state and pending drop transitions in BUDGET_TABLE (#1768).
    Persists newly observed online -> offline drops into a pending outbox with their original epoch timestamp
    BEFORE publishing to CloudWatch so:
      - a failed DynamoDB write emits nothing (no false double-counting);
      - a failed CloudWatch publish preserves the drop even if the runner recovers before the next round;
      - a retry or failed post-publish clear always carries the original Timestamp, landing in the same
        15-minute CloudWatch window rather than creating a second breaching window.
    Returns (pending_drops, snapshot) where pending_drops is [(name, was_busy, ts)]."""
    if not BUDGET_TABLE:
        return [], None
    try:
        item = dynamodb.get_item(TableName=BUDGET_TABLE, Key={'group': {'S': MAC_STATE_KEY}},
                                 ConsistentRead=True).get('Item') or {}
    except Exception as error:
        print(f'mac runners: could not read previous state ({type(error).__name__}); skipping drop check')
        return [], None
    now_ts = int(now().timestamp())
    prev = {}
    pending = []
    have_prev = False
    raw = item.get('state', {}).get('S')
    if raw:
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                r_map = loaded.get('runners', loaded) if 'runners' in loaded else loaded
                if isinstance(r_map, dict):
                    prev = {str(k): (bool(v[0]), bool(v[1])) for k, v in r_map.items()
                            if isinstance(v, list) and len(v) == 2}
                    have_prev = True
                raw_pending = loaded.get('pending', [])
                if isinstance(raw_pending, list):
                    for entry in raw_pending:
                        if isinstance(entry, list) and len(entry) == 3:
                            ts = int(entry[2])
                            if now_ts - MAC_PENDING_MAX_AGE <= ts <= now_ts + 300:
                                pending.append((str(entry[0]), bool(entry[1]), ts))
        except (TypeError, ValueError):
            print('mac runners: previous state unreadable; re-seeding')
    new_drops = []
    if have_prev:
        for name, online, _busy in runners:
            was_online, was_busy = prev.get(name, (False, False))
            if was_online and not online:
                new_drops.append((name, was_busy, now_ts))
    all_pending = (pending + new_drops)[-MAC_PENDING_MAX_ITEMS:]
    snapshot = {name: [bool(online), bool(busy)] for name, online, busy in runners}
    try:
        dynamodb.put_item(TableName=BUDGET_TABLE, Item={
            'group': {'S': MAC_STATE_KEY},
            'state': {'S': json.dumps({
                'runners': snapshot,
                'pending': [[n, b, t] for n, b, t in all_pending],
            }, sort_keys=True)},
        })
    except Exception as error:
        print(f'mac runners: could not store state ({type(error).__name__}); skipping drop metrics')
        return [], None
    for name, was_busy, _ts in new_drops:
        print(f'mac runner dropped: {name} (was busy={was_busy})')
    return all_pending, snapshot


def clear_mac_runner_pending(snapshot):
    """Clear the pending drop outbox in BUDGET_TABLE after CloudWatch put_metric_data succeeds."""
    if not BUDGET_TABLE or snapshot is None:
        return
    try:
        dynamodb.put_item(TableName=BUDGET_TABLE, Item={
            'group': {'S': MAC_STATE_KEY},
            'state': {'S': json.dumps({'runners': snapshot, 'pending': []}, sort_keys=True)},
        })
    except Exception as error:
        print(f'mac runners: could not clear pending drops ({type(error).__name__})')


def scan_cursor(repo):
    """{status: run_key} where this repo's previous queue scan stopped; {} for none or an unreadable item (start from the
    oldest run, as before cursors: a failed read must not cost the repo its round)."""
    if not BUDGET_TABLE or out_of_time():
        return {}
    try:
        item = dynamodb.get_item(TableName=BUDGET_TABLE, Key={'group': {'S': SCAN_CURSOR_PREFIX + repo}},
                                 ConsistentRead=True).get('Item') or {}
    except OutOfTime:
        raise
    except Exception as error:
        print(f'{repo}: could not read where the last queue scan stopped ({type(error).__name__}); starting at the oldest run')
        return {}
    try:
        return {status: (str(key[0]), int(key[1])) for status, key in json.loads(item['after']['S']).items()
                if status in ('queued', 'in_progress')}
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        return {}


def save_scan_cursor(repo, cursor):
    """Store where the scan stopped. Best effort: a lost write only makes the next round start from the oldest run."""
    if not BUDGET_TABLE or out_of_time():
        return
    try:
        dynamodb.put_item(TableName=BUDGET_TABLE, Item={'group': {'S': SCAN_CURSOR_PREFIX + repo},
                                                        'after': {'S': json.dumps({k: list(v) for k, v in cursor.items()})}})
    except Exception as error:
        print(f'{repo}: could not store where the queue scan stopped ({type(error).__name__})')


# What the last reconcile found queued and did not launch for, one item per repo in BUDGET_TABLE: {"at": epoch, "jobs":
# {job id: [size, created epoch]}}. The tick (below) launches these through deliver() between reconciles: on 2026-12-04
# the reconcile's turn for dolphin-labs ended at its time share on most rounds ("deferring queued launches for the next
# turn"), with 0 to 4 launches a round, while most of the invocation's time went unused. Outcomes that leave a job
# waiting: not reached (None), deferred, at a cap, or every pool refused ('failed'). Not one whose launch raised
# ('error'): it raises again, first in the tick's oldest-first order every minute; the reconcile keeps retrying it.
WAITING_PREFIX = 'queue/'
WAITING_OUTCOMES = (None, 'deferred', 'cap', 'kvm cap', 'nested cap', 'failed', 'host taken')
WAITING_MAX_AGE = 5 * 60   # two and a half reconciles: an older list is stale and the next reconcile writes a new one
WAITING_MAX_JOBS = 100     # bounds the item (DynamoDB's 400 KB) and the tick's work; the oldest are kept


def save_waiting(repo, waiting):
    """Store the jobs this round left waiting for the tick. Written after the repo's turn, as a handoff, while the
    invocation's work time lasts: the turn that runs out is the one whose jobs most need it. Best effort: without it the
    tick still finds the jobs of queued runs, and the next reconcile finds the rest."""
    if not BUDGET_TABLE:
        return
    end = RECONCILE_END[0] if RECONCILE_END[0] is not None else DEADLINE[0]
    if time.monotonic() + 11 >= end:   # one bounded call (connect 3 s, read 8 s) must not eat the invocation's reserve
        print(f'{repo}: no time left to store the {len(waiting)} jobs this round left waiting')
        return
    t = now().timestamp()
    oldest = sorted(
        waiting.items(),
        key=lambda kv: (kv[1][0] != PROD_SIZE, PRIORITY_ORDER.get(kv[1][0], len(PRIORITY_ORDER)), -kv[1][1]),
    )[:WAITING_MAX_JOBS]
    jobs = {job: [size, int(t - age)] for job, (size, age) in oldest}
    try:
        with handoff():
            dynamodb.put_item(TableName=BUDGET_TABLE, Item={'group': {'S': WAITING_PREFIX + repo},
                                                            'at': {'N': str(int(t))}, 'jobs': {'S': json.dumps(jobs)}})
    except Exception as error:
        print(f'{repo}: could not store the jobs this round left waiting ({type(error).__name__})')


def read_waiting(repo):
    """{job id: (size, created epoch)} the last reconcile left waiting, {} when none, stale or unreadable."""
    if not BUDGET_TABLE or out_of_time():
        return {}
    try:
        item = dynamodb.get_item(TableName=BUDGET_TABLE, Key={'group': {'S': WAITING_PREFIX + repo}},
                                 ConsistentRead=True).get('Item') or {}
    except OutOfTime:
        raise
    except Exception as error:
        print(f'{repo}: could not read the jobs the last reconcile left waiting ({type(error).__name__})')
        return {}
    try:
        if now().timestamp() - int(item['at']['N']) > WAITING_MAX_AGE:
            return {}
        return {str(job): (str(v[0]), int(v[1])) for job, v in json.loads(item['jobs']['S']).items()}
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        return {}


def prune_waiting(repo, handled):
    """Drop the jobs the tick handled (launched, or found running or gone) from the repo's waiting list, keeping its
    time, so the next tick does not take them through deliver() again ahead of newer work. The function runs one
    invocation at a time, so nothing writes the item between the read and this write. Best effort."""
    if not BUDGET_TABLE or not handled or time.monotonic() + 11 >= DEADLINE[0]:
        return
    key = {'group': {'S': WAITING_PREFIX + repo}}
    try:
        with handoff():
            item = dynamodb.get_item(TableName=BUDGET_TABLE, Key=key, ConsistentRead=True).get('Item') or {}
            jobs = json.loads(item['jobs']['S']) if item else {}
            kept = {job: v for job, v in jobs.items() if str(job) not in handled}
            if item and len(kept) < len(jobs):
                dynamodb.put_item(TableName=BUDGET_TABLE, Item={**key, 'at': item['at'], 'jobs': {'S': json.dumps(kept)}})
    except Exception as error:
        print(f'{repo}: could not drop the jobs the tick handled from its waiting list ({type(error).__name__})')


def queued_age(job):
    """Seconds since GitHub queued `job` (0 when its record has no creation time)."""
    created = parse_time(job.get('created_at'))
    return max(0.0, (now() - created).total_seconds()) if created else 0.0


def pool_assignments(repo, cfg, candidates):
    """Find positive evidence of a sibling repo using a sponsor's busy runner."""
    if not candidates:
        return set()
    repos = config()[0]
    budget, assigned = [20], set()
    for sibling in rotated(sorted(cfg['org_members'] - {repo}), int(time.time() // 120)):
        if budget[0] <= 0 or out_of_time() or assigned == candidates:
            break
        try:
            token = repo_pat(repos[sibling], {'actions': 'read', 'metadata': 'read'})
        except OutOfTime:
            break
        except Exception as error:
            # A sibling's unavailable credentials are not evidence that its runner is free.
            print(f'{repo}: could not read the pool assignment credential for {sibling} ({type(error).__name__})')
            continue
        if not token:
            continue
        try:
            for run in runs_oldest_first(sibling, 'in_progress', token, budget):
                for job in pages(sibling, f"/repos/{sibling}/actions/runs/{run['id']}/jobs?filter=latest", 'jobs', token, budget):
                    name = job.get('runner_name')
                    if job.get('status') == 'in_progress' and name in candidates:
                        assigned.add(name)
                        if assigned == candidates:
                            return assigned
        except OutOfTime:
            break
        except (OSError, ValueError) as error:
            print(f'{repo}: could not confirm pool assignments in {sibling} ({type(error).__name__})')
    return assigned


def list_runners(repo, pat, path=None):
    """({runner name: runner record}, complete) for this repo's self-hosted runners. `complete` is
    False when the listing stopped early -- at the repo's deadline, or past 500 runners -- and a
    host's absence from it then proves nothing."""
    path = path or f'/repos/{repo}/actions/runners'
    out = {}
    for page in range(1, 6):
        if out_of_time():
            return out, False
        body = github('GET', f'{path}?per_page=100&page={page}', pat)
        runners = body.get('runners') or []
        for runner in runners:
            out[runner.get('name')] = runner
        if len(runners) < 100:
            return out, True
    return out, False


def registered_now(repo, name, pat, path=None):
    """True if a runner called `name` is registered right now (GitHub filters by exact name)."""
    path = path or f'/repos/{repo}/actions/runners'
    body = github('GET', f'{path}?name={urllib.parse.quote(name)}', pat)
    return any(r.get('name') == name for r in body.get('runners') or [])


def registration_token(repo, pat):
    body = github('POST', f'/repos/{repo}/actions/runners/registration-token', pat, body={})
    token = body.get('token')
    expires = datetime.fromisoformat(str(body.get('expires_at', '')).replace('Z', '+00:00'))
    if not isinstance(token, str) or not token.strip() or len(token) > 4096:
        raise RuntimeError('GitHub returned no usable registration token')
    return token, expires


# ---------------------------------------------------------------- EC2
def tag(instance, key):
    return next((t['Value'] for t in instance.get('Tags', []) if t['Key'] == key), None)


def listed_instances(repo):
    """Every app runner EC2 still lists for this repo, in ANY state (terminated hosts stay listed
    for about an hour). Once a claim's own launch is listed, its claim no longer counts."""
    listed = ec2.get_paginator('describe_instances').paginate(Filters=[
        {'Name': 'tag:Role', 'Values': [ROLE]},
        {'Name': 'tag:Repo', 'Values': [repo]},
    ])
    return [i for page in listed for r in page['Reservations'] for i in r['Instances']]


def app_instances(repo):
    pages = ec2.get_paginator('describe_instances').paginate(Filters=[
        {'Name': 'tag:Role', 'Values': [ROLE]},
        {'Name': 'tag:Repo', 'Values': [repo]},
        {'Name': 'instance-state-name', 'Values': LIVE_STATES},
    ])
    return [i for page in pages for r in page['Reservations'] for i in r['Instances']]


def user_data(repo, labels, jit=False):
    with open(os.path.join(HERE, 'bootstrap.sh')) as f:
        script = f.read()
    return (script.replace('@@REPO@@', repo).replace('@@LABELS@@', labels)
            .replace('@@REGISTRATION@@', 'jit' if jit else 'repository'))


def packing_user_data(settings):
    """A packing host's user data: packing_boot.sh with the host's own files and settings in it. Lines that are only a
    comment stay here: EC2 takes 16 KiB (compressed, launch())."""
    def text(name):
        with open(os.path.join(HERE, name)) as f:
            return re.sub(r'(?m)^[ \t]*#(?!!|@@).*\n', '', f.read())
    files = ''.join(f"cat >\"$LIB/{name}\" <<'PACKING_FILE_END'\n{text(name)}PACKING_FILE_END\n" for name in PACKING_FILES)
    config = json.dumps(settings)
    if "'" in config:
        raise RuntimeError('a packing setting with a quote in it')
    return text('packing_boot.sh').replace('#@@FILES@@\n', files).replace('@@CONFIG@@', config)


def broker(instance_id, token, expires, region=CONTROL_REGION):
    """Write the host's credential in the CONTROL region, whatever region the host runs in, tagged with the host's own
    ARN (which names the host's region): the only parameter its instance role may read (runner-app.tf)."""
    account = os.environ['RUNNER_ACCOUNT_ID']
    ssm.put_parameter(
        Name=f'/github-runner/bootstrap/{instance_id}',
        Description='One-host GitHub Actions bootstrap credential',
        Type='SecureString', Value=token, Overwrite=False,
        **({'Tier': 'Advanced'} if len(token) > 4096 else {}),
        Tags=[
            # Role=github-runner so fcvm's cleanup also sweeps this parameter once it expires.
            {'Key': 'Role', 'Value': 'github-runner'},
            # Fleet: the only parameters this controller may delete (runner-app.tf), never fcvm's.
            {'Key': 'Fleet', 'Value': 'github-app-runner'},
            {'Key': 'InstanceArn', 'Value': f'arn:aws:ec2:{region}:{account}:instance/{instance_id}'},
            {'Key': 'CredentialExpiresAt', 'Value': expires.astimezone(timezone.utc).isoformat()},
        ])


def newest_image(repo, name, region=CONTROL_REGION, arch='x86_64'):
    """The newest available image of `name` and `arch` that this account's image pipeline built for `repo` in `region`
    (built in the control region, copied to the others by the same pipeline), or None."""
    account = os.environ['RUNNER_ACCOUNT_ID']
    listed = ec2.client(region).describe_images(Owners=[account], Filters=[
        {'Name': 'tag:Purpose', 'Values': [IMAGE_PURPOSE]},
        {'Name': 'tag:Image', 'Values': [name]},
        {'Name': 'tag:Repo', 'Values': [repo]},
        {'Name': 'state', 'Values': ['available']},
        {'Name': 'architecture', 'Values': [arch]},
    ])['Images']
    # The filters are the request; this is the rule. Never an image of another account, or one without the tags.
    ours = [i for i in listed if i.get('OwnerId') == account and i.get('State') == 'available'
            and i.get('Architecture') == arch and tag(i, 'Purpose') == IMAGE_PURPOSE
            and tag(i, 'Image') == name and tag(i, 'Repo') == repo]
    return max(ours, key=lambda i: i['CreationDate'], default=None)


def canonical_image(region, arch='x86_64'):
    """Canonical's Ubuntu 24.04 in `region` for `arch`, from that region's public parameter."""
    param = CANONICAL_ARM64_AMI_PARAM if arch == 'arm64' else CANONICAL_AMI_PARAM
    return image_ssm[region].get_parameter(Name=param)['Parameter']['Value'], '/dev/sda1'


def runner_images(repo, cfg, regions, arch='x86_64', image_name=None):
    """region -> (AMI id, root device) for `repo`'s next host, looked up when the launch walk first reaches the region
    (lookup(region)); None means the walk skips that region.

    A repo whose config names an `image` gets that prebuilt image's newest build IN THAT REGION. A region with no build
    of it (the copy is still on its way, or failed) is skipped while another listed region has one: a prebuilt image is
    what makes a host quick, so the walk goes on to where it is rather than boot Canonical's image here. Only when no
    listed region has a build (none was ever made, or none can be listed) does every region boot Canonical's Ubuntu
    24.04, as a repo without `image` always does. A host from Canonical's image installs what it lacks, so falling back
    is only slower. A region whose Canonical lookup fails is skipped too, as the fcvm launcher skips a region with no
    AMI."""
    name = (cfg.get('image') or '') if image_name is None else image_name
    listed, chosen = {}, {}

    def built(region):
        if region not in listed:
            try:
                listed[region] = newest_image(repo, name, region, arch=arch)
            except OutOfTime:
                raise
            except Exception as error:
                listed[region] = None
                print(f'{repo}: listing its {name} images failed ({type(error).__name__}: {error}) in {region}')
        return listed[region]

    def lookup(region):
        if region in chosen:
            return chosen[region]
        image = built(region) if name else None
        if image:
            print(f"{repo}: launching from {name} image {image['ImageId']} in {region} built {image['CreationDate']}")
            chosen[region] = image['ImageId'], image.get('RootDeviceName') or '/dev/sda1'
        elif name and any(built(other) for other in regions if other != region):
            print(f'{repo}: no available {name} image in {region} yet; skipping {region} for a region that has one')
            chosen[region] = None
        else:
            if name:
                print(f"{repo}: no available {name} image built by this account; launching Canonical's Ubuntu 24.04 instead")
            try:
                chosen[region] = canonical_image(region, arch=arch)
            except OutOfTime:
                raise
            except Exception as error:
                if len(regions) == 1:
                    raise
                print(f"{repo}: Canonical's image in {region} could not be read ({type(error).__name__}); skipping {region}")
                chosen[region] = None
        return chosen[region]
    return lookup


def runner_image(repo, cfg, region=CONTROL_REGION):
    """(AMI id, root device) for `repo`'s next host in `region` alone (see runner_images)."""
    return runner_images(repo, cfg, [region])(region)


def refused_pools():
    """{"type@az": until} for the pools that refused capacity in the last REFUSED_POOL_SECONDS; {} when there are none or
    the item cannot be read (every pool in its usual order: a failed read must not cost the launch)."""
    if not BUDGET_TABLE or out_of_time():
        return {}
    try:
        item = dynamodb.get_item(TableName=BUDGET_TABLE, Key={'group': {'S': REFUSED_POOLS_KEY}},
                                 ConsistentRead=True).get('Item') or {}
    except OutOfTime:
        raise
    except Exception as error:
        print(f'could not read the recently refused pools ({type(error).__name__}); trying every pool in order')
        return {}
    try:
        pools = {str(k): float(v) for k, v in json.loads(item['pools']['S']).items()}
    except (KeyError, TypeError, ValueError, AttributeError):
        return {}
    t = now().timestamp()
    return {k: v for k, v in pools.items() if v > t}


def remember_refused(refused, instance_type, az):
    """Put a refused pool at the back of the order for a while. Best effort: a lost write only means the next launch
    tries that pool first again, and it is skipped when the repo's turn is over."""
    refused[f'{instance_type}@{az}'] = now().timestamp() + REFUSED_POOL_SECONDS
    if not BUDGET_TABLE or out_of_time():
        return
    try:
        # Another launch may have stored a pool since this one read the item: keep it, and the later of two times.
        for pool, until in refused_pools().items():
            refused[pool] = max(until, refused.get(pool, 0))
        dynamodb.put_item(TableName=BUDGET_TABLE, Item={'group': {'S': REFUSED_POOLS_KEY},
                                                        'pools': {'S': json.dumps(refused, sort_keys=True)}})
    except Exception as error:
        print(f'could not record the refused pool {instance_type} in {az} ({type(error).__name__})')


def launch(repo, cfg, subnets, size, job_id, token, nonce):
    """One spot VM for `size`, trying each region, instance type and subnet in order, the pools that refused capacity
    in the last REFUSED_POOL_SECONDS last.

    A type is tried in every zone of the region before the next type is: in Ohio, from 2026-12-13 to 12-24, AWS
    reclaimed 0.3% of c7a.2xlarge hosts mid-job and 4% of the c7i.2xlarge ones a full c7a zone used to send us to.

    Regions in the order of `subnets` (config()'s networks, local.runner_app_regions): every pool of the primary region
    before any of the next region's, each region with its own image (runner_images: a region without a usable one is
    skipped), subnets and security group. The walk leaves a pool on a capacity refusal, as it always did, and leaves a
    whole REGION on a refusal that would refuse every pool there (its spot quota, an authorization, an image), going on
    to the next region; only in the last region the walk reaches is such a refusal raised (LaunchRefused), as it was
    with one region. A region left that way is counted (LaunchRefusals, Reason=fallback-spot-quota or
    fallback-refused), so a region that keeps refusing is seen even while the fallback launches."""
    kvm, nested = size == KVM_SIZE, size == NESTED_SIZE
    networks = [n for n in as_networks(subnets) if not nested or n['region'] in NESTED_REGIONS]
    regions = [n['region'] for n in networks]
    labels = ','.join(KVM_REGISTER_LABELS) if kvm else f"{cfg['label']},{size}"
    org_group = None if kvm else cfg.get('org_group')
    # EC2 accepts 16 KiB before base64 encoding. cloud-init decompresses these bytes at boot.
    data = gzip.compress(user_data(repo, labels, jit=bool(org_group)).encode(), mtime=0)
    vcpus = known_vcpus(cfg, size)
    last_error, attempt = None, 0
    refused = refused_pools()
    image_in = runner_images(repo, cfg, regions, arch='arm64' if kvm else 'x86_64',
                             image_name=KVM_IMAGE if kvm else NESTED_IMAGE if nested else None)
    pools = [(n['region'], n['security_group_id'], subnet, t) for n in networks for t in cfg['sizes'][size]
             for subnet in n['subnets']]
    # Only a nested host asks for the processor extensions; every other launch is as it was.
    options = {'CpuOptions': {'NestedVirtualization': 'enabled'}} if nested else {}
    # Stable: the refused pools keep their order among themselves, and so do the others; a refused pool goes behind
    # every other region's pools too, so a region whose pools just refused sends the next launch to the next region.
    pools.sort(key=lambda p: f"{p[3]}@{p[2]['availability_zone']}" in refused)
    left = set()      # regions this walk left: no usable image, or a refusal that holds for the whole region
    deferred = None   # (error, code, attempt) of a region-wide refusal the walk moved on from
    walking = None
    # Only these mean EC2 created nothing, so another pool is safe to try. Anything else -- a
    # timeout, a throttle, a 5xx -- may have launched an instance after all, so stop: the next
    # reconcile sees any host that did start (its JobId tag) and launches only if none did.
    for index, (region, group, subnet, instance_type) in enumerate(pools):
        if region in left:
            continue
        # Reserve one full bounded attempt before the invocation's cleanup time. It may
        # finish past this repo's turn, but the next pool may not start then.
        if out_of_time(LAUNCH_ATTEMPT_SECONDS):
            reason = ("repo turn ended" if time.monotonic() >= DEADLINE[0] else
                      f"less than {LAUNCH_ATTEMPT_SECONDS}s of invocation work time remains")
            print(f'{repo}: {reason}; deferring job {job_id} after {attempt} EC2 launch attempts')
            return None, True
        image = image_in(region)   # looked up when the walk first reaches the region
        if image is None:
            left.add(region)
            continue
        ami, root_device = image
        if region != walking:
            if walking is not None:
                print(f'{repo}: no {size} pool in {walking} launched job {job_id}; trying {region}')
            walking = region
        attempt += 1
        try:
            response = launch_ec2[region].run_instances(
                # botocore's own retries resend these exact arguments, so one token per
                # attempt makes a retried request return the instance it already created.
                # The claim's nonce prefixes it, which is how the claim finds its own host.
                ClientToken=f'{nonce}-{attempt}',
                MinCount=1, MaxCount=1, ImageId=ami, InstanceType=instance_type,
                NetworkInterfaces=[{
                    'DeviceIndex': 0, 'SubnetId': subnet['subnet_id'],
                    'Groups': [group],
                    'AssociatePublicIpAddress': True, 'Ipv6AddressCount': 1,
                }],
                IamInstanceProfile={'Name': REPO_PROFILES.get(repo) or os.environ['INSTANCE_PROFILE']},
                BlockDeviceMappings=[{'DeviceName': root_device, 'Ebs': {
                    'VolumeSize': VOLUME_GB, 'VolumeType': 'gp3', 'DeleteOnTermination': True, 'Encrypted': True}}],
                UserData=data,
                # InstanceMetadataTags: Inspector's SSM plugin reads InspectorEc2Exclusion from
                # instance metadata. Without it the tag only hides findings, and the plugin still
                # apt-installs its scanner mid-boot (GITHUB-RUNNERS.md, Inspector).
                MetadataOptions={'HttpTokens': 'required', 'HttpEndpoint': 'enabled', 'HttpPutResponseHopLimit': 1,
                                 'InstanceMetadataTags': 'enabled'},
                InstanceInitiatedShutdownBehavior='terminate',
                **options,
                InstanceMarketOptions={'MarketType': 'spot', 'SpotOptions': {'SpotInstanceType': 'one-time'}},
                TagSpecifications=[
                    {'ResourceType': 'instance', 'Tags': [
                        {'Key': 'Name', 'Value': f"{ROLE}-{cfg['label']}-{size}"},
                        {'Key': 'Role', 'Value': ROLE},
                        {'Key': 'Repo', 'Value': repo},
                        {'Key': 'Size', 'Value': size},
                        {'Key': 'JobId', 'Value': job_id},
                        {'Key': 'InspectorEc2Exclusion', 'Value': 'true'},
                    ] + ([{'Key': 'Vcpus', 'Value': str(vcpus)}] if vcpus is not None else [])
                      + ([{'Key': ORG_GROUP_TAG, 'Value': str(org_group)}] if org_group else [])},
                    {'ResourceType': 'volume', 'Tags': [{'Key': 'Role', 'Value': ROLE}]},
                    {'ResourceType': 'network-interface', 'Tags': [{'Key': 'Role', 'Value': ROLE}]},
                ])
        except OutOfTime:
            raise
        except Exception as error:
            last_error = error
            code = (getattr(error, 'response', None) or {}).get('Error', {}).get('Code')
            if nested and type(error).__name__ == 'ParamValidationError':
                code = 'ParamValidationError'   # this runtime's SDK lacks the field: nothing was sent, so say so loudly
            if code in CAPACITY_CODES:
                print(f"{repo}: {instance_type} in {subnet['availability_zone']} ({region}) refused: {code}")
                remember_refused(refused, instance_type, subnet['availability_zone'])
                continue
            if code is None or code in AMBIGUOUS_CODES:
                print(f"{repo}: launch for job {job_id} ended ambiguously ({type(error).__name__} {code}); "
                      'not trying another pool this round')
                return None, False
            # Definite (UnauthorizedOperation, InvalidAMIID.*, a quota ...): nothing was created,
            # and retrying other pools or later rounds will not help. Make it loud.
            # str(error) carries AWS's encoded authorization message for a denial; an
            # administrator decodes it with `aws sts decode-authorization-message`.
            # A region that refuses this way refuses every pool in it: the walk goes on to the next region, and only
            # the last region's refusal is raised.
            if any(r not in left and r != region for r, _, _, _ in pools[index + 1:]):
                left.add(region)
                deferred = error, code, attempt
                count_refusal('fallback-spot-quota' if code == QUOTA_CODE else 'fallback-refused')
                print(f'{repo}: {region} refused job {job_id} ({code}: {error}); leaving {region} for the next region')
                continue
            if code == QUOTA_CODE:
                count_refusal('spot-quota')
            raise LaunchRefused(f'{repo}: RunInstances refused job {job_id} in {region}: {code}: {error}') from error
        instance_id = response['Instances'][0]['InstanceId']
        ec2.note(instance_id, region)
        with handoff():
            return settle(repo, instance_id, instance_type, subnet, job_id, labels, token, region)
    if deferred and deferred[2] == attempt:
        # Every region after the refusing one was left without a launch attempt (no usable image): the refusal stands.
        error, code, _ = deferred
        if code == QUOTA_CODE:
            count_refusal('spot-quota')
        raise LaunchRefused(f'{repo}: RunInstances refused job {job_id}: {code}: {error}') from error
    if attempt == 0 and left == set(regions):
        raise LaunchRefused(f'{repo}: no region has an image to launch job {job_id} from')
    print(f'{repo}: every pool refused a {size} runner for job {job_id}: {last_error}')
    return None, True


def settle(repo, instance_id, instance_type, subnet, job_id, labels, token, region=CONTROL_REGION):
    """After EC2 accepted a launch in `region`: hand the host its credential, or terminate it."""
    try:
        broker(instance_id, *(token(instance_id) if callable(token) else token), region)
    except Exception as error:
        # EC2 accepted it; without its credential it can only idle. Never launch another
        # type for the same job: the reconcile retries once this one is gone.
        print(f'{repo}: bootstrap credential for {instance_id} failed ({type(error).__name__}); terminating')
        try:
            ec2.terminate_instances(InstanceIds=[instance_id])
        except Exception as cleanup:
            # The host may still be alive: an ambiguous outcome, so the claim must stay.
            print(f'{repo}: could not terminate {instance_id} ({type(cleanup).__name__}); keeping the claim')
            return None, False
        # Tidy-up only: the parameter is readable by that (now terminated) host alone, and
        # fcvm's cleanup sweeps it once expired. Past the deadline, leave it.
        if not out_of_time():
            try:
                ssm.delete_parameter(Name=f'/github-runner/bootstrap/{instance_id}')
            except Exception:
                pass
        if callable(token):
            raise RuntimeError(f'{repo}: could not provision a JIT runner for {instance_id}') from None
        return None, True
    print(f"{repo}: launched {instance_id} ({instance_type}, {subnet['availability_zone']}, {region}) for job {job_id} [{labels}]")
    return instance_id, False


# ---------------------------------------------------------------- policy
def claim(repo, job_id, vcpus, *, production=False, kvm=False, nested=False):
    """The claim's nonce if this invocation may launch for the job (see CLAIM_SECONDS), else None.

    The claim records the vCPUs of the host it launches, so a launch EC2 does not list yet counts its own size against
    the repo's vCPU cap (ensure_runner)."""
    t, nonce = int(now().timestamp()), uuid.uuid4().hex
    if production:
        nonce = 'prod-' + nonce  # the consistent claim identifies the single lane before EC2 lists the host
    elif kvm:
        nonce = 'kvm-' + nonce   # identifies in-flight KVM metal launches before EC2 lists the host
    elif nested:
        nonce = 'nv-' + nonce    # identifies in-flight nested launches for their cap
    try:
        dynamodb.put_item(
            TableName=os.environ['CLAIMS_TABLE'],
            Item={'repo': {'S': repo}, 'job': {'S': job_id}, 'nonce': {'S': nonce},
                  'expires_at': {'N': str(t + CLAIM_SECONDS)}, 'ttl': {'N': str(t + 86400)},
                  **({'vcpus': {'N': str(vcpus)}} if vcpus is not None else {})},
            ConditionExpression='attribute_not_exists(job) OR expires_at < :now',
            ExpressionAttributeValues={':now': {'N': str(t)}})
        return nonce
    except dynamodb.exceptions.ConditionalCheckFailedException:
        return None


def claim_items(repo):
    """This repo's claims as the table holds them now (a consistent read), expired ones included, the lanes' left out."""
    page = {}
    while True:
        response = dynamodb.query(
            TableName=os.environ['CLAIMS_TABLE'], ConsistentRead=True,
            KeyConditionExpression='repo = :repo', ExpressionAttributeValues={':repo': {'S': repo}}, **page)
        yield from (item for item in response.get('Items', []) if item['job']['S'] not in (PROD_LANE_CLAIM, KVM_LANE_CLAIM))
        if 'LastEvaluatedKey' not in response:
            return
        page = {'ExclusiveStartKey': response['LastEvaluatedKey']}


def active_claims(repo):
    """{job: (nonce, vcpus)} for the jobs this repo launched for (or is launching for) within
    CLAIM_SECONDS; vcpus is None for a claim made before claims recorded it. A consistent read:
    together with the decision lock (decision_lock) it makes the repo cap hold even when
    DescribeInstances has not caught up with a burst of launches."""
    t = int(now().timestamp())
    return {item['job']['S']: (item.get('nonce', {}).get('S', ''), int(item['vcpus']['N']) if 'vcpus' in item else None)
            for item in claim_items(repo) if int(item['expires_at']['N']) >= t}


def release(repo, job_id, nonce):
    """Delete the claim only while it is still the one `nonce` names. Invocations run in parallel (#1401): one whose
    claim was released and taken over by another (its host listed, the job claimed again) must not delete the new one."""
    try:
        with handoff():
            dynamodb.delete_item(TableName=os.environ['CLAIMS_TABLE'], Key={'repo': {'S': repo}, 'job': {'S': job_id}},
                                 ConditionExpression='#n = :nonce', ExpressionAttributeNames={'#n': 'nonce'},
                                 ExpressionAttributeValues={':nonce': {'S': nonce}})
    except dynamodb.exceptions.ConditionalCheckFailedException:
        print(f'{repo}: the claim for job {job_id} was already released or taken by another invocation')
    except Exception as error:  # the claim then just expires
        print(f'{repo}: could not release the claim for job {job_id}: {type(error).__name__}')


# ---------------------------------------------------------------- the decision lock
# github-app-runner ran one delivery at a time from 60f3782 (2026-02-27): two invocations each read the same count
# before launching, and together put up more hosts than the cap. At one at a time it could not keep up: on 2026-12-19
# it was busy up to 56 s of a minute, throttled 1,800 to 4,700 deliveries an hour and dropped 25 to 79 an hour at the
# 300-second event age (ejc3/aws#1401). So deliveries now run in parallel, and only the decision is serialized: from
# reading the claims and the fleet, through every cap, the budget bucket and the group's reservation, to taking the
# job's claim. That holds one lock per cap scope, a conditional write in the claims table. The launch after it, the
# slow part (RunInstances, the credential), runs outside the lock: the claim taken under it already counts the host
# against every cap until EC2 lists it. The reconcile and the tick decide under the same lock.
#
# The lock was still held 3 s a decision in busy hours: EC2 lists a host for about an hour after it ends, and every
# decision read all of them under it (415 listed, 29 live, on 2026-12-22; 1.2 s in quiet hours, 3.1 s after 220 launches
# in an hour). In a burst of 43 jobs that day 16 deliveries gave up on it (#1465). So the listing is now read before the
# lock, and only counting and claiming happen under it. That is safe because of two rules:
#   * a listing is used for at most LISTING_SECONDS;
#   * a claim is replaced for the same job only once its host is listed AND has ended (it then takes no place) or was
#     launched HOST_SETTLED_SECONDS ago. Every listing still in use was then started at least 40 s (HOST_SETTLED_SECONDS -
#     LISTING_SECONDS) after that launch, and this ASSUMES that EC2 lists a launch within those 40 s. Any other claim,
#     which costs no place once its host is listed, is dropped only CLAIM_DROP_SECONDS after a launch still live.
# So each host launched is in the listing a decision counts with, or has a claim it reads under the lock, or both (a
# claim whose host is listed is not counted twice).
LISTING_SECONDS = 20
LISTING_REUSE_SECONDS = 5     # by an invocation that decides for several jobs; a full wait for the lock still fits after it
LISTING_FRESH_SECONDS = 5     # a refusal with an older one is checked against a new one, once
HOST_SETTLED_SECONDS = 60
CLAIM_DROP_SECONDS = 5 * 60
CLAIMS_DROPPED = 3            # settled claims a decision drops after its launch: more than one, so that they cannot pile up
LISTINGS = {}                 # scope -> (monotonic, epoch, hosts): both clocks from before the listing began
DECISION_LOCKS = '__decide__'   # the locks' partition in the claims table; no repository has that name
# A lock outlives the longest invocation (both functions time out at 120 s, runner-app.tf), so it never lapses under a
# holder still deciding. One a crashed holder left lapses after this and is taken over.
LOCK_SECONDS = 120
# A decision waits at most LOCK_MAX_WAIT_SECONDS for its scope's lock (and stops earlier if the invocation has less
# than LAUNCH_ATTEMPT_SECONDS left), so burst waiters recycle webhook slots instead of holding all 10 for ~62 s
# (#1404). Past that it stops as at any deadline (OutOfTime), counted as LaunchRefusals Reason=decision-lock, and the
# tick/reconcile covers the job.
LOCK_MAX_WAIT_SECONDS = 15
# If a delivery waited longer than this for the lock, its pre-lock job record may be stale (a cancel-in-progress push
# may have cancelled the job while it waited): re-read GitHub's job record under the lock (#1404).
LOCK_STALE_RECORD_SECONDS = 5
LOCK_POLL_SECONDS = (0.1, 0.4)


def decision_scope(repo, cfg):
    """The caps a decision reads: a budget group's span its repos (its bucket, throttled vCPUs, reservation and the
    Dolphin pool's backstop), so its repos share one lock. A repo in no group has caps of its own."""
    group = cfg.get('budget_group') or ''
    return f'group:{group}' if group else f'repo:{repo}'


def fleet_listing(repo, cfg, fresh=False):
    """(monotonic, epoch, hosts): every host EC2 lists, in any state, of the repo's budget group (or of the repo, in
    none), with the times just before the listing began."""
    scope, group = decision_scope(repo, cfg), cfg.get('budget_group') or ''
    held = LISTINGS.get(scope)
    if fresh or held is None or time.monotonic() - held[0] > LISTING_REUSE_SECONDS:
        began = time.monotonic(), now().timestamp()
        held = LISTINGS[scope] = (*began, group_listing(group, config()[0]) if group else listed_instances(repo))
    return held


def settled(host, at, seconds):
    """Whether no decision needs the claim of this listed host any more at epoch `at`: it has ended, so it takes no place
    under a cap, or it was launched `seconds` ago, long enough that every listing still in use shows it."""
    return (host.get('State', {}).get('Name') not in LIVE_STATES
            or at - host['LaunchTime'].timestamp() >= seconds)


def claim_host(nonce, listed):
    """The listed host a claim's launch made: its nonce prefixes the host's ClientToken."""
    return next((i for i in listed if nonce and (i.get('ClientToken') or '').startswith(nonce + '-')), None)


def drop_settled_claims(repo, listing):
    """Delete a few claims no decision needs any more, outside the lock. Best effort: they do not count any more, and any
    left are found again."""
    try:
        at, dropped = now().timestamp(), 0
        for item in claim_items(repo):
            if dropped == CLAIMS_DROPPED or out_of_time():
                break
            nonce = item.get('nonce', {}).get('S', '')
            host = claim_host(nonce, listing[2])
            if nonce and (int(item['expires_at']['N']) < at or host and settled(host, at, CLAIM_DROP_SECONDS)):
                release(repo, item['job']['S'], nonce)
                dropped += 1
    except Exception as error:   # out of time too: the launch is made, and its answer matters more
        print(f'{repo}: could not drop settled claims ({type(error).__name__})')


def take_lock(scope):
    """The lock's nonce if this invocation now holds `scope`'s lock, else None."""
    t, nonce = int(now().timestamp()), uuid.uuid4().hex
    try:
        dynamodb.put_item(
            TableName=os.environ['CLAIMS_TABLE'],
            Item={'repo': {'S': DECISION_LOCKS}, 'job': {'S': scope}, 'nonce': {'S': nonce},
                  'expires_at': {'N': str(t + LOCK_SECONDS)}, 'ttl': {'N': str(t + 86400)}},
            ConditionExpression='attribute_not_exists(job) OR expires_at < :now',
            ExpressionAttributeValues={':now': {'N': str(t)}})
        return nonce
    except dynamodb.exceptions.ConditionalCheckFailedException:
        return None
    except Exception:
        # The write may have been stored with its answer lost (a read timeout): drop it, or it holds the scope for
        # LOCK_SECONDS with no holder. Only a lock still carrying this nonce is deleted.
        drop_lock(scope, nonce)
        raise


def drop_lock(scope, nonce):
    """Drop the lock only while it is still this holder's: one that lapsed and was taken over is the new holder's."""
    try:
        with handoff():
            dynamodb.delete_item(TableName=os.environ['CLAIMS_TABLE'],
                                 Key={'repo': {'S': DECISION_LOCKS}, 'job': {'S': scope}},
                                 ConditionExpression='#n = :nonce', ExpressionAttributeNames={'#n': 'nonce'},
                                 ExpressionAttributeValues={':nonce': {'S': nonce}})
    except dynamodb.exceptions.ConditionalCheckFailedException:
        print(f'decision lock {scope} had lapsed and been taken over before it was dropped')
    except Exception as error:   # it then lapses after LOCK_SECONDS
        print(f'could not drop the decision lock {scope}: {type(error).__name__}')


@contextlib.contextmanager
def decision_lock(scope, seconds, counted=True):
    """Hold `scope`'s lock for the block. Waits up to `seconds` while the invocation still has time for
    a launch after it, then raises OutOfTime so webhook slots recycle instead of sitting full (#1404); `counted` as a
    refusal, unless the caller has an answer already."""
    wait_until = time.monotonic() + seconds
    while True:
        nonce = take_lock(scope)
        if nonce:
            break
        if time.monotonic() >= wait_until or out_of_time(LAUNCH_ATTEMPT_SECONDS):
            if counted:
                count_refusal('decision-lock')
            raise OutOfTime(f'the decision lock {scope}')
        time.sleep(random.uniform(*LOCK_POLL_SECONDS))
    try:
        yield
    finally:
        drop_lock(scope, nonce)


def production_job(repo, cfg, job, pat):
    if (repo != PROD_REPO or not cfg.get('prod_group') or not job or job.get('name') != PROD_JOB
            or job_size(cfg, job.get('labels')) != PROD_SIZE or not isinstance(job.get('run_id'), int)):
        return False
    run = github('GET', f"/repos/{repo}/actions/runs/{job['run_id']}", pat)
    # workflow_run: dolphin-labs' releases run after main's CI and ship its newest green commit (dolphin-labs #3077).
    # repository_dispatch: its release kick (`main-ci-gates`, sent by ci.yml once main's Linux gates pass) starts the same
    # release before the whole CI run ends, and is often the run that reaches the deploy. Both run the workflow from main.
    return (run.get('event') in PROD_EVENTS and run.get('head_branch') == 'main'
            and run.get('path') == PROD_WORKFLOW and (run.get('head_repository') or {}).get('full_name') == repo)


def current(live, listed):
    """The live hosts: `live` (taken earlier in the invocation, and its own launches EC2 does not list yet) as the
    decision's listing has them, plus the listing's live hosts. A host that ended since that listing (LISTING_SECONDS at
    most) still counts; ensure_runner() looks once more before a refusal rests on an older one."""
    fresh = {i['InstanceId']: i for i in listed}
    return [i for i in [fresh.get(h['InstanceId'], h) for h in live] + list(listed)
            if i.get('State', {}).get('Name') in LIVE_STATES]


def ensure_runner(repo, cfg, subnets, pat, job_id, size, live, token=None, busy=frozenset(), record=None):
    """Launch for `job_id` unless it already has a host or the repo is at its cap.

    The cap is `max` hosts and, where the repo sets `max_vcpus`, that many vCPUs too: the job waits when the vCPUs of
    the repo's hosts in use, plus those of the launches not listed yet (each claim's own), plus the vCPUs of the size
    this job asks for, would pass it. A repo without `max_vcpus` is capped by hosts alone.

    A repo in a budget group is capped by its group's mode instead (limits()): burst gives the group's burst ceilings,
    throttled the repo's throttled caps, and `max` and `max_vcpus` still bound both. The bucket is refilled and drained
    first (update_bucket), and the mode decided counting the host this job would add. A full cap only makes the job
    wait; running hosts are never touched.

    A live host tagged for this job covers it, registered or not, idle or busy. `busy` names the hosts known to be
    running ANOTHER job: busy in the runner listing and named as the runner of an in-progress job. Only those leave the
    job uncovered (GitHub gave the host another job with the same labels, and an ephemeral runner takes only one). A
    host that is merely busy is not enough: GitHub's job listing can say "queued" for a job its own host is already
    running (2026-10-19, issue #531: for up to half an hour), and treating that host as taken launched a duplicate host
    for the job every round.

    A job that already had a host (one tagged for it is listed, in any state) and none covers it now is launched for
    again only once GitHub's own record of the job, asked directly, still says it is queued with no runner assigned.
    Its host may have run a sibling job and exited, which a stale listing cannot tell from this job still waiting.

    The decision (decide()) holds its cap scope's lock (decision_lock), so deliveries, the reconcile and the tick can
    run at once and still never both take the last place under a cap; the launch after it runs outside the lock, its
    claim already counting the host against every cap. `record` is GitHub's record of the job as deliver() read it just
    before: for an org-pool job it stands in for asking again under the lock (see decide()).

    The fleet is listed BEFORE the lock (#1465; fleet_listing()), except for the production and KVM lanes. What another
    decision launched since that listing is counted by its claim, which stays until every listing still in use must show
    its host (HOST_SETTLED_SECONDS)."""
    scope, asked = decision_scope(repo, cfg), time.monotonic()
    lanes = size in (PROD_SIZE, KVM_SIZE)
    answer, counted = None, dict(REFUSALS)   # a refusal that is being looked at once more, and what it counted
    for attempt in range(3):
        try:
            listing = None if lanes else fleet_listing(repo, cfg, fresh=attempt > 0)
            started = time.monotonic()
            with decision_lock(scope, LISTING_FRESH_SECONDS if answer else LOCK_MAX_WAIT_SECONDS, counted=not answer):
                got = time.monotonic()
                too_old = not lanes and got - listing[0] > LISTING_SECONDS
                if not too_old:   # else read it again, outside the lock
                    stale_record = record is not None and (got - asked) > LOCK_STALE_RECORD_SECONDS
                    outcome, nonce, need = decide(repo, cfg, pat, job_id, size, live, busy,
                                                  None if stale_record else record, recheck=stale_record, listing=listing)
        except Exception as error:
            if not answer:
                raise
            print(f'{repo}: no second look for job {job_id} ({type(error).__name__}: {error})')
            REFUSALS.update(counted)
            return answer, token   # no second look: the first answer stands
        held = time.monotonic() - got
        if too_old:
            continue
        # A host that ended since the listing still counts in it: look once more before leaving the job to wait.
        if outcome in ('cap', 'exists') and not lanes and got - listing[0] > LISTING_FRESH_SECONDS and not answer:
            answer = outcome
            before, counted = counted, dict(REFUSALS)
            REFUSALS.clear()
            REFUSALS.update(before)   # one refusal, counted by the look that settles it
            continue
        break
    else:
        if answer:
            REFUSALS.update(counted)
            return answer, token
        count_refusal('decision-lock')
        raise OutOfTime(f'a fleet listing fresh enough for the decision lock {scope}')
    if got - started >= 1 or held >= 1:   # how the lock is doing, where it costs anything (#1401)
        print(f'{repo}: decision lock {scope}: waited {got - started:.1f} s, held {held:.1f} s '
              f'for job {job_id} ({outcome or "launching"})')
    if outcome:
        return outcome, token
    production, kvm = size == PROD_SIZE, size == KVM_SIZE
    try:
        if cfg.get('org_group') and not kvm:
            if production:
                cfg = production_group(cfg)
            org_token = org_pool_token(cfg)
            bootstrap = lambda instance_id: org_jit_config(cfg, org_token, instance_id, size)
        else:
            token = token or registration_token(repo, pat)
            bootstrap = token
        instance_id, definite = launch(repo, cfg, subnets, size, job_id, bootstrap, nonce)
    except Exception:
        # Prelaunch/refusal errors did not create a host. A JIT handoff error reaches here only
        # after EC2 accepted termination; ambiguous creation or termination keeps the claim.
        # Free the job for the next round and let the error reach the alarm.
        release(repo, job_id, nonce)
        raise
    if not lanes:
        drop_settled_claims(repo, listing)
    if instance_id:
        live.append({'InstanceId': instance_id, 'Tags': [{'Key': 'JobId', 'Value': job_id}, {'Key': 'Size', 'Value': size}]
                     + ([{'Key': 'Vcpus', 'Value': str(need)}] if need is not None else []),
                     'LaunchTime': now(), 'State': {'Name': 'pending'}, 'ClientToken': f'{nonce}-local'})
        return 'launched', token
    if definite:
        release(repo, job_id, nonce)
    return 'failed', token


def decide(repo, cfg, pat, job_id, size, live, busy, record=None, *, recheck=False, listing=None):
    """ensure_runner()'s decision, under its scope's lock: (outcome, None, None) when the job waits or needs nothing,
    else (None, nonce, need) with the job's claim taken and the vCPUs it counts."""
    # Every launch is in the listing or has a claim read here, or both. With a listing from before the lock that holds by
    # the rules at LISTING_SECONDS; the lanes list the fleet here, after reading the claims. `live`, taken earlier in the
    # invocation, is only added to the listing, never trusted alone.
    budget = cfg.get('budget_group') or ''
    repos = config()[0] if budget else {}
    claims = {member: active_claims(member) for member in (group_repos(budget, repos) if budget else [repo])}
    claimed = claims[repo]
    listed_at = listing[1] if listing else None
    group_listed = listing[2] if listing else group_listing(budget, repos) if budget else listed_instances(repo)
    listed = [i for i in group_listed if tag(i, 'Repo') == repo] if budget else group_listed
    running = current(live, listed)
    if any(tag(i, 'JobId') == job_id and i['InstanceId'] not in busy for i in running):
        return 'exists', None, None
    # A claim stops counting once ITS OWN launch is listed, in any state (its nonce prefixes the host's ClientToken):
    # short jobs do not hold cap slots. A claim with no listed host of its own -- even if an older host of the same job is
    # listed -- counts. The job's own claim goes only once its host is settled: a decision with a listing from before
    # that host still counts by it.
    if job_id in claimed:
        nonce = claimed[job_id][0]
        host = claim_host(nonce, listed)
        if host is None:
            return 'claimed', None, None
        if not settled(host, now().timestamp(), HOST_SETTLED_SECONDS):
            return 'host taken', None, None   # by another job (else 'exists', above): it still waits, for the next round
        release(repo, job_id, nonce)
    tokens = {i.get('ClientToken') or '' for i in listed}
    for job, (nonce, _) in list(claimed.items()):
        if nonce and any(t.startswith(nonce + '-') for t in tokens):
            del claimed[job]
    queued = None
    if recheck or cfg.get('org_group') or any(tag(i, 'JobId') == job_id for i in listed + live):
        if record is not None and cfg.get('org_group'):
            # deliver() read this record just before the lock, so the lock is held for no GitHub call on the busiest
            # path. Any pool host may take any of the pool's jobs, so a job taken while this one waited for the lock
            # only means its host takes another (the count is what matters). After a long lock wait (`recheck`),
            # GitHub is asked again under the lock so cancelled jobs do not launch idle hosts (#1404).
            queued = record if record.get('status') == 'queued' and not record.get('runner_name') else None
            if not queued:
                print(f"{repo}: job {job_id} is queued on {record.get('runner_name')}; nothing to launch")
        else:
            queued = queued_waiter(repo, job_id, pat) if recheck else queued_job(repo, job_id, pat)
        if not queued:
            return 'not queued', None, None
    production = size == PROD_SIZE
    if production and not production_job(repo, cfg, queued, pat):
        return 'ineligible production job', None, None
    kvm = size == KVM_SIZE
    if kvm and (repo != KVM_REPO or not cfg.get('kvm_max')):
        return 'ineligible kvm job', None, None
    nested = size == NESTED_SIZE
    max_hosts, max_vcpus, mode = int(cfg['max']), cfg.get('max_vcpus'), ''
    if budget:
        # Refill and drain to now, and decide the mode counting the host this job would add.
        ids = {i['InstanceId'] for i in group_listed}
        try:
            state = update_bucket(budget, repos, group_listed + [i for i in live if i['InstanceId'] not in ids],
                                  size_rate(cfg, size) + pending_rate(budget, repos, claims, group_listed + live), at=listed_at)
        except BucketBusy as conflict:
            print(f'{repo}: {conflict}; job {job_id} waits for the next round')
            return 'deferred', None, None
        max_hosts, max_vcpus = limits(cfg, state['throttled'])
        mode = f' ({describe_bucket(state)})'
    # Hosts by instance (two hosts can carry one JobId, above), plus claims for launches not in
    # `running` at all. A launch this invocation made is in `live` (with its ClientToken) but not
    # yet listed: its claim must stay, but it is one slot, not two.
    held = {i.get('ClientToken') or '' for i in running}
    unseen = {job for job, (nonce, _) in claimed.items() if not (nonce and any(t.startswith(nonce + '-') for t in held))}
    in_use = {i['InstanceId'] for i in running} | unseen
    if production:
        if (any(tag(host, 'Size') == PROD_SIZE for host in running)
                or any(claimed[job][0].startswith('prod-') for job in unseen)):
            return 'production lane busy', None, None
        # Existing CI can still be above its throttled cap after switching from burst.
        # One production host is independent of that backlog, within the absolute backstops.
        max_hosts, max_vcpus = int(cfg['max']), cfg.get('max_vcpus')
    if kvm:
        kvm_hosts = {i['InstanceId'] for i in running if tag(i, 'Size') == KVM_SIZE}
        kvm_unseen = {job for job in unseen if claimed[job][0].startswith('kvm-')}
        if len(kvm_hosts) + len(kvm_unseen) >= int(cfg['kvm_max']):
            print(f"{repo}: at its KVM cap of {cfg['kvm_max']} runners; job {job_id} waits{mode}")
            count_refusal('kvm-hosts')
            return 'kvm cap', None, None
    if nested:
        # Decisions of one cap scope are serialized (decision_lock), so hosts plus unseen claims hold the cap.
        up = {i['InstanceId'] for i in running if tag(i, 'Size') == NESTED_SIZE}
        pending = {job for job in unseen if claimed[job][0].startswith('nv-')}
        if len(up) + len(pending) >= int(cfg.get('nested_max') or 0):
            print(f"{repo}: at its nested cap of {cfg.get('nested_max') or 0} runners; job {job_id} waits{mode}")
            return 'nested cap', None, None
    if len(in_use) >= max_hosts:
        print(f"{repo}: at its cap of {max_hosts} runners; job {job_id} waits{mode}")
        return 'cap', None, None
    capped = max_vcpus is not None
    need = size_vcpus(cfg, size) if capped else known_vcpus(cfg, size)
    if capped:
        # Each host once (`running` can list one twice: `live` and the fresh listing), by its own vCPUs; each unseen
        # launch by its claim's. A claim made before claims recorded vCPUs counts as the largest size: too high only
        # holds a job back until that claim's host is listed or the claim expires, where too low could pass the cap.
        hosts = {i['InstanceId']: i for i in running}
        used = (sum(host_vcpus(i, cfg) for i in hosts.values())
                + sum(claimed[job][1] if claimed[job][1] is not None else largest_vcpus(cfg) for job in unseen))
        if used + need > int(max_vcpus):
            print(f"{repo}: at its cap of {max_vcpus} vCPUs ({used} in use, an {size} runner needs {need}); "
                  f"job {job_id} waits{mode}")
            return 'cap', None, None
    if budget and (state['throttled'] or cfg.get('org_group')):
        outcome = group_capacity_check(repo, cfg, budget, repos, group_listed, running,
                                       unseen, claimed, size, job_id, mode, state['throttled'], pat, queued, claims)
        if outcome:
            return outcome, None, None
    if production:
        lane = claim(repo, PROD_LANE_CLAIM, None, production=True)
        if not lane:
            return 'production lane busy', None, None
        try:
            # A claim whose host is listed is judged by the host, above: it may outlive it (HOST_SETTLED_SECONDS).
            fresh_claims = active_claims(repo)
            if any(v[0].startswith('prod-') and not claim_host(v[0], listed) for v in fresh_claims.values()):
                return 'production lane busy', None, None
            nonce = claim(repo, job_id, need, production=True)
        finally:
            release(repo, PROD_LANE_CLAIM, lane)
    elif kvm:
        lane = claim(repo, KVM_LANE_CLAIM, None, kvm=True)
        if not lane:
            count_refusal('kvm-hosts')
            return 'kvm cap', None, None
        try:
            # Claims first, then a fresh EC2 listing while holding the mutex so a host
            # launched and claim-retired by a concurrent invocation cannot be missed.
            fresh_claims = active_claims(repo)
            fresh_listed = listed_instances(repo)
            fresh_running = current(live, fresh_listed)
            if any(tag(i, 'JobId') == job_id and i['InstanceId'] not in busy for i in fresh_running):
                return 'exists', None, None
            fresh_held = {i.get('ClientToken') or '' for i in fresh_listed + fresh_running}   # an ended host's claim too
            kvm_hosts = {i['InstanceId'] for i in fresh_running if tag(i, 'Size') == KVM_SIZE}
            fresh_kvm_unseen = {
                job for job, (c_nonce, _) in fresh_claims.items()
                if c_nonce.startswith('kvm-') and not any(t.startswith(c_nonce + '-') for t in fresh_held)
            }
            if len(kvm_hosts) + len(fresh_kvm_unseen) >= int(cfg['kvm_max']):
                print(f"{repo}: at its KVM cap of {cfg['kvm_max']} runners; job {job_id} waits{mode}")
                count_refusal('kvm-hosts')
                return 'kvm cap', None, None
            nonce = claim(repo, job_id, need, kvm=True)
        finally:
            release(repo, KVM_LANE_CLAIM, lane)
    else:
        nonce = claim(repo, job_id, need, production=False, nested=nested)
    if not nonce:
        return 'claimed', None, None
    return None, nonce, need

def queued_job(repo, job_id, pat):
    """The current GitHub record when the job is queued and has no assigned runner."""
    job = github('GET', f'/repos/{repo}/actions/jobs/{job_id}', pat)
    if job.get('status') == 'queued' and not job.get('runner_name'):
        return job
    print(f"{repo}: job {job_id} is listed as queued but its record says {job.get('status')} "
          f"on {job.get('runner_name') or 'no runner'}")
    return None


# Four two-minute reconciles can renew a genuine wait. If its repository stops being
# served or cannot reach GitHub, its reservation cannot keep other jobs out indefinitely.
GROUP_WAIT_SECONDS = 8 * 60


def active_group_wait(group, repos):
    key = {'group': {'S': 'waiting/' + group}}
    item = dynamodb.get_item(TableName=BUDGET_TABLE, Key=key, ConsistentRead=True).get('Item', {})
    if not item.get('repo'):
        return None
    try:
        owner = item['repo']['S']
        if (owner in repos and repos[owner].get('budget_group') == group
                and int(item['expires']['N']) > int(now().timestamp()) and int(item['created']['N']) >= 0
                and item['job']['S'].isascii() and item['job']['S'].isdigit() and int(item['vcpus']['N']) > 0):
            return item
    except (KeyError, ValueError, TypeError, AttributeError):
        pass
    return None


def queued_waiter(repo, job_id, pat):
    try:
        return queued_job(repo, job_id, pat)
    except urllib.error.HTTPError as error:
        if error.code not in (404, 410):
            raise
        return None


def waiting_for_group(group, repos, repo, job_id, need, free, cap, pat, queued):
    """Preserve headroom for the oldest observed eligible job blocked by a shared throttled cap."""
    key = {'group': {'S': 'waiting/' + group}}
    table = {'TableName': BUDGET_TABLE}
    item = active_group_wait(group, repos)
    now_s = int(now().timestamp())
    waiting = bool(item)
    owner = item['repo']['S'] if waiting else None
    own_wait = waiting and (owner, item['job']['S']) == (repo, job_id)
    # A younger job can run alongside the reserved size. A stale reservation is harmless here.
    if free >= need and not own_wait and (not waiting or free - need >= int(item['vcpus']['N'])):
        return None
    queued = queued or queued_job(repo, job_id, pat)
    if not queued:
        return 'not queued'
    created = parse_time(queued.get('created_at'))
    age_key = (int(created.timestamp()) if created else now_s, int(job_id))
    active = waiting
    if waiting and not own_wait and age_key >= (int(item['created']['N']), int(item['job']['S'])):
        # Check the reservation only when it would block this candidate. Completion,
        # cancellation or GitHub assigning a runner immediately gives the capacity back.
        token = pat if owner == repo else repo_pat(repos[owner])
        active = token and queued_waiter(owner, item['job']['S'], token)
        if active:
            print(f"{repo}: job {job_id} waits for {owner} job {item['job']['S']} ({item['vcpus']['N']} reserved vCPUs)")
            return 'cap'
    # Its group's decisions are serialized (decision_lock). This row is separate from the
    # spend bucket, so a refill cannot overwrite it. Only a fresh live job renews it.
    if free < need:
        dynamodb.put_item(**table, Item={**key, 'repo': {'S': repo}, 'job': {'S': job_id},
            'created': {'N': item['created']['N'] if own_wait else str(age_key[0])},
            'vcpus': {'N': str(min(need, cap))}, 'expires': {'N': str(now_s + GROUP_WAIT_SECONDS)}})
    elif waiting and (own_wait or not active):
        dynamodb.put_item(**table, Item=key)
    return None


def group_capacity_check(repo, cfg, group, repos, group_listed, running, unseen, claimed, size, job_id, mode, throttled, pat, queued, claims):
    """Count all sponsors' hosts and unseen claims before enforcing the group's shared limit.

    Counted like the per-repo vCPU cap, across the group: every live host of every member (each once, by its own
    vCPUs), this repo's launches not listed yet (by their claims) and the other members' too. A group holding nothing
    may launch one host of any size, so a job larger than the cap still runs, alone."""
    cap = int(budget_groups()[group]['throttled_vcpus']) if throttled else DOLPHIN_GROUP_MAX_VCPUS
    hosts = {i['InstanceId']: i for i in group_listed if i.get('State', {}).get('Name') in LIVE_STATES}
    hosts.update({i['InstanceId']: i for i in running})
    # A claim is backed once its own host is listed in ANY state, as decide() judges it: one whose host already ended
    # is not more vCPUs in use (counting it held the group back until its own repo next ran).
    tokens = {i.get('ClientToken') or '' for i in list(group_listed) + list(running)}
    used = sum(host_vcpus(i, repos.get(tag(i, 'Repo')) or cfg) for i in hosts.values())
    used += sum(claimed[job][1] if claimed[job][1] is not None else largest_vcpus(cfg) for job in unseen)
    others = 0
    lane_occupied = (any(tag(host, 'Size') == PROD_SIZE for host in hosts.values())
                     or any(claimed[job][0].startswith('prod-') for job in unseen))
    for member in group_repos(group, repos):
        if member == repo:
            continue
        for nonce, vcpus in claims[member].values():
            if not (nonce and any(t.startswith(nonce + '-') for t in tokens)):
                used += vcpus if vcpus is not None else largest_vcpus(cfg)
                others += 1
                if member == PROD_REPO and nonce.startswith('prod-'):
                    lane_occupied = True
    need = size_vcpus(cfg, size)
    # Keep one place at the shared hard ceiling for a production job even during a full burst.
    reserve = bool(cfg.get('org_group') and repos.get(PROD_REPO, {}).get('prod_group')
                   and not lane_occupied and size != PROD_SIZE)
    hard_hosts = DOLPHIN_GROUP_MAX_HOSTS - int(reserve)
    hard_vcpus = DOLPHIN_GROUP_MAX_VCPUS - (size_vcpus(repos[PROD_REPO], PROD_SIZE) if reserve else 0)
    cap = min(cap, hard_vcpus)
    if cfg.get('org_group') and len(hosts) + len(unseen) + others >= hard_hosts:
        print(f"{repo}: at its shared pool cap of {hard_hosts} hosts; job {job_id} waits{mode}")
        count_refusal('pool-hosts')
        return 'cap'
    empty = not hosts and not unseen and not others
    if size == PROD_SIZE:
        # The verified lane can borrow one L beyond the throttle, even when CI has a reservation.
        # The pool's absolute backstop still applies. CI includes this host in all future decisions.
        cap = hard_vcpus
    elif throttled and len(group_repos(group, repos)) > 1:
        # The empty-pool exception still admits an oversized job, but cannot
        # let a later job take the last room reserved for an older one.
        outcome = waiting_for_group(group, repos, repo, job_id, min(need, cap) if empty else need,
                                    cap - used, cap, pat, queued)
        if outcome:
            return outcome
    if not empty and used + need > cap:
        limit = 'throttled cap' if throttled else 'shared pool cap'
        print(f"{repo}: at its group's {limit} of {cap} vCPUs ({used} in use across budget {group}, an {size} "
              f"runner needs {need}); job {job_id} waits{mode}")
        if not throttled:
            count_refusal('pool-vcpus')
        return 'cap'
    return None


WITHOUT_JOB = collections.Counter()   # repo -> hosts this round ended for being idle or unregistered (HostsWithoutJob)


def reap(repo, cfg, pat, live, runners, complete=True, pooled_dead=None, sweep_offline=True):
    """Terminate hosts that never registered, sat idle or outlived any job; return survivors.

    Each terminate or DELETE is a request, so none starts after the repo's deadline: the rest
    wait for the next round and count as live until then. "Never registered" is judged only
    from a complete runner listing, or a busy host missing from a partial one would be killed."""
    # An offline JIT record can be created before EC2 listings show the new host.
    # Delete group records only when EC2 positively identifies that group host as dead.
    path = ORG_RUNNERS_PATH if pooled_dead is not None else f'/repos/{repo}/actions/runners'
    keep, t = [], now()
    for index, instance in enumerate(live):
        if out_of_time():
            print(f'{repo}: reaping stopped at its time share; {len(live) - index} hosts wait for the next round')
            keep += live[index:]
            break
        instance_id = instance['InstanceId']
        age = t - instance['LaunchTime']
        runner = runners.get(instance_id)
        reason, idle = None, False
        boot_grace = KVM_BOOT_GRACE if tag(instance, 'Size') in (KVM_SIZE, NESTED_SIZE) else BOOT_GRACE
        # Org JIT pre-creates an offline runner record at launch; do not reap it as idle before boot_grace expires.
        idle_limit = max(IDLE_LIMIT, boot_grace) if runner is not None and runner.get('status') == 'offline' else IDLE_LIMIT
        if age > MAX_LIFETIME:
            reason = f'older than {MAX_LIFETIME}'
        elif runner is None and complete and age > boot_grace and not registered_now(repo, instance_id, pat, path):
            # The listing is from the start of the round: a slow boot may have registered since,
            # and could be starting a job. Recheck this one name before killing it.
            reason = f'not registered after {boot_grace}'
        elif runner is not None and not runner.get('busy') and age > idle_limit:
            reason, idle = f'idle after {idle_limit}', True
        if reason and idle:
            # `busy` is from the listing at the start of the round: GitHub may have given this
            # runner a job since, and terminating first would kill it. Deregister FIRST --
            # GitHub refuses to remove a runner that is running a job -- and terminate only
            # once that succeeded. (Pattern B uses the same order, for the same reason.)
            try:
                github('DELETE', f"{path}/{runner['id']}", pat)
            except urllib.error.HTTPError as error:
                print(f'{repo}: keeping {instance_id}: GitHub refused to deregister its runner ({error.code})')
                keep.append(instance)
                continue
            runner = None
        if reason:
            print(f'{repo}: terminating {instance_id}: {reason}')
            WITHOUT_JOB[repo] += age <= MAX_LIFETIME
            ec2.terminate_instances(InstanceIds=[instance_id])
            # Past the deadline now, the record waits: next round its host is gone and the
            # offline-runner sweep below removes it.
            if runner is not None and not out_of_time():
                try:
                    github('DELETE', f"{path}/{runner['id']}", pat)
                except urllib.error.HTTPError as error:
                    print(f'{repo}: could not remove runner {instance_id}: {error.code}')
        else:
            keep.append(instance)
    if not sweep_offline:
        return keep
    live_ids = {i['InstanceId'] for i in keep}
    kvm_only = sweep_offline == 'kvm'
    for name, runner in runners.items():
        runner_labels = {str(l.get('name', '')).lower() for l in runner.get('labels') or []}
        is_kvm_runner = set(KVM_REGISTER_LABELS) <= runner_labels
        ours = is_kvm_runner if kvm_only else (cfg['label'].lower() in runner_labels or is_kvm_runner)
        dead = name not in live_ids if pooled_dead is None else name in pooled_dead
        if ours and str(name).startswith('i-') and dead and runner.get('status') == 'offline':
            if out_of_time():
                break
            print(f'{repo}: removing offline runner {name} (its host is gone)')
            try:
                github('DELETE', f"{path}/{runner['id']}", pat)
            except urllib.error.HTTPError as error:
                print(f'{repo}: could not remove runner {name}: {error.code}')
    return keep


def reconcile(repo, cfg, subnets):
    result = {'repo': repo}
    try:
        return reconcile_repo(repo, cfg, subnets, result)
    except OutOfTime as stop:
        print(f'{repo}: reconcile stopped at its time share, before {stop}')
        result['stopped'] = 'no time left'
        return result
    except Exception as error:
        # The round still publishes what its scan saw (OldestQueuedSeconds); nothing else of a failed repo is counted.
        # The label always goes with it: a repo that failed before its scan makes its label's queue age unknown this
        # round (publish_counts), rather than leaving its siblings' ages to stand for it (#1257).
        error.queued = {'label': cfg['label'], **{k: result[k] for k in ('oldest_queued_s',) if k in result}}
        raise


def reconcile_repo(repo, cfg, subnets, result):
    # An earlier repo may have used this one's share already: start nothing.
    if out_of_time():
        print(f'{repo}: reconcile skipped; its time share was already spent')
        return {'repo': repo, 'skipped': 'no time left'}
    pat = repo_pat(cfg)
    if not pat:
        return {'repo': repo, 'skipped': 'no controller token'}
    runners, complete = list_runners(repo, pat)
    if out_of_time():
        print(f'{repo}: reconcile stopped after the runner listing; its time share is spent')
        return {'repo': repo, 'skipped': 'no time left'}
    live = app_instances(repo)
    if cfg.get('org_group'):
        listed = group_listing('dolphin', config()[0])
        groups = [cfg]
        if cfg.get('prod_group') and any(tag(i, ORG_GROUP_TAG) == str(cfg['prod_group']) for i in listed + live):
            groups.append(production_group(cfg))
        pooled_hosts = {i['InstanceId'] for i in listed if tag(i, ORG_GROUP_TAG)}
        repo_runners = {name: r for name, r in runners.items() if not r.get('runner_group_id') and name not in pooled_hosts}
        legacy = [i for i in live if not tag(i, ORG_GROUP_TAG)]
        # An unconfigured group after rollback is still present and charged until its jobs finish.
        group_ids = {str(g['org_group']) for g in groups}
        survivors = [i for i in live if tag(i, ORG_GROUP_TAG) and tag(i, ORG_GROUP_TAG) not in group_ids]
        pool = []
        for group_cfg in groups:
            org_token = org_pool_token(group_cfg)
            pooled_runners, pooled_complete = list_runners(repo, org_token, path=f'{org_group_path(group_cfg)}/runners')
            group_id = str(group_cfg['org_group'])
            pooled_dead = {i['InstanceId'] for i in listed if tag(i, ORG_GROUP_TAG) == group_id
                           and i.get('State', {}).get('Name') in ('terminated', 'stopped')}
            group_live = [i for i in live if tag(i, ORG_GROUP_TAG) == group_id]
            survivors += reap(repo, group_cfg, org_token, group_live, pooled_runners, pooled_complete,
                              pooled_dead=pooled_dead)
            if group_cfg is cfg:  # only shared runners can be busy in a sibling repository
                pool = group_live
                mac_runner_state(org_token)
            for name in pooled_runners:
                repo_runners.pop(name, None)
            runners.update(pooled_runners)
            complete = complete and pooled_complete
        live = survivors + reap(repo, cfg, pat, legacy, repo_runners, complete,
                                sweep_offline='kvm' if cfg.get('kvm_max') or repo == KVM_REPO else False)
    else:
        # If the launch gate was shut with pooled jobs still running, a repository listing
        # cannot prove their registrations are absent. Leave those hosts to finish normally.
        pooled = [i for i in live if tag(i, ORG_GROUP_TAG)]
        pooled_names = {i['InstanceId'] for i in pooled}
        legacy_runners = {name: r for name, r in runners.items()
                          if name not in pooled_names and not r.get('runner_group_id')}
        live = reap(repo, cfg, pat, [i for i in live if not tag(i, ORG_GROUP_TAG)], legacy_runners, complete) + pooled
    outcomes, token = {}, None
    # From here on, a stop at the deadline still reports these (live grows with each launch).
    result['outcomes'] = outcomes
    result['live'] = len(live)
    if cfg.get('vcpus'):
        result['vcpus'] = sum(host_vcpus(i, cfg) for i in live)
    if cfg.get('kvm_max'):
        result['kvm_live'] = sum(1 for i in live if tag(i, 'Size') == KVM_SIZE)
    if listening():
        return reconcile_open(repo, cfg, pat, result)
    # The scan gets half the remaining share, so jobs it finds always have time to launch: a
    # queue big or slow enough to use the whole share would otherwise be found and dropped on
    # every round.
    share_end = DEADLINE[0]
    if share_end != float('inf'):
        DEADLINE[0] = time.monotonic() + max(0.0, share_end - time.monotonic()) / 2
    running_on = set()
    SCANNED.pop(repo, None)
    try:
        jobs = queued_jobs(repo, cfg, pat, running_on=running_on)
        if cfg.get('org_group') and jobs:
            queued_ids = {job_id for job_id, _ in jobs}
            candidates = {host['InstanceId'] for host in pool
                          if tag(host, 'JobId') in queued_ids and
                          runners.get(host['InstanceId'], {}).get('busy') and
                          host['InstanceId'] not in running_on}
            running_on.update(pool_assignments(repo, cfg, candidates))
    finally:
        DEADLINE[0] = share_end
    # Busy AND named by an in-progress job: running another job, so not covering the one it is tagged for.
    busy = frozenset(name for name, runner in runners.items() if runner.get('busy') and name in running_on)
    scanned, outcome_of = SCANNED.pop(repo, None), {}
    try:
        for job_id, size in jobs:
            # Each ensure_runner costs a DynamoDB query and an EC2 scan, so a backlog must not run
            # past this repo's time share. The cap is repo-wide: once hit, every later job waits too.
            # Under a vCPU cap a later, smaller job might still fit, but it waits as well: the jobs come
            # oldest first, and the one that waits keeps its turn for the room the next host frees.
            if out_of_time(LAUNCH_ATTEMPT_SECONDS):
                print(f'{repo}: deferring queued launches for the next turn: the repo turn ended or '
                      f'less than {LAUNCH_ATTEMPT_SECONDS}s of invocation work time remains')
                outcomes['deferred'] = outcomes.get('deferred', 0) + 1
                break
            try:
                outcome, token = ensure_runner(repo, cfg, subnets, pat, job_id, size, live, token, busy)
            except OutOfTime:
                raise   # the round ran out, not the job: it keeps its place
            except Exception:
                outcome_of[job_id] = 'error'   # this job, not the scan: it must not hold the cursor every round
                raise
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
            outcome_of[job_id] = outcome
            result['live'] = len(live)
            if cfg.get('vcpus'):
                result['vcpus'] = sum(host_vcpus(i, cfg) for i in live)
            if cfg.get('kvm_max'):
                result['kvm_live'] = sum(1 for i in live if tag(i, 'Size') == KVM_SIZE)
            if outcome in ('cap', 'deferred'):
                break
    finally:
        if scanned:
            record_scan(repo, cfg, scanned, jobs, outcome_of, live, busy, result)
    # Jobs lost with a reclaimed spot host, after the launches: a rerun can wait a round, a queued job should not.
    reruns = reconcile_reruns(repo, cfg)
    if reruns:
        result['reruns'] = reruns
        print(f'{repo}: spot reruns {reruns}')
    print(f'{repo}: reconcile {outcomes or "nothing queued"}; {len(live)} live')
    return result


def record_scan(repo, cfg, scanned, jobs, outcome_of, live, busy, result):
    """After the launches, even ones cut short by the time share or an error: store the scan cursor and the round's
    OldestQueuedSeconds. A job found but not reached (no outcome), or waiting at a cap, for its taken host's claim or deferred, holds the cursor
    (next_cursor); one that failed or raised does not, so a job no pool can ever serve cannot stop the scan for good.
    The cursor write is skipped once the repo's turn is over (save_scan_cursor), and the next round then re-reads from
    where this one started."""
    cursor = next_cursor(scanned, {job for job, _ in jobs if outcome_of.get(job) in (None, 'cap', 'kvm cap', 'nested cap', 'deferred', 'host taken')})
    if cursor != scanned['read']:
        save_scan_cursor(repo, cursor)
    save_waiting(repo, {job: (size, scanned['ages'].get(job, 0.0)) for job, size in jobs
                        if outcome_of.get(job) in WAITING_OUTCOMES})
    # The oldest queued job no live host covers (ensure_runner's 'exists' rule). A job GitHub still lists as queued while
    # its own host runs it (issue #531) is covered, so it does not count: no in-progress job names that host, so it is not
    # in `busy`, which holds only hosts running another job. Nor does one the listing still calls queued after its host
    # finished it, which ensure_runner found 'not queued' in GitHub's own record.
    covered = {tag(i, 'JobId') for i in live if i['InstanceId'] not in busy}
    result['label'] = cfg['label']
    result['oldest_queued_s'] = int(max([age for job, age in scanned['ages'].items()
                                         if job not in covered and outcome_of.get(job) != 'not queued'], default=0))
    at_cap = 'cap' in outcome_of.values()
    result['oldest_uncapped_lq_s'] = 0 if at_cap else int(max(
        [scanned['ages'].get(job, 0.0) for job, size in jobs
         if size == 'lq' and job not in covered and outcome_of.get(job) not in ('not queued', 'cap', 'host taken')],
        default=0))


def reconcile_buckets(repos):
    """Refill and drain every budget group's bucket once a round, whether or not anything launches; ([state], [failed
    group]). A bucket whose write keeps losing is skipped this round (the next launch decision or round catches up)."""
    states, failed = [], []
    for group in sorted(budget_groups()):
        if not group_repos(group, repos):
            continue
        try:
            state = update_bucket(group, repos)
        except BucketBusy as conflict:
            print(str(conflict))
            continue
        except Exception as error:
            failed.append(group)
            print(f'budget {group}: update failed: {type(error).__name__}: {error}')
            continue
        states.append(state)
        print(f"{describe_bucket(state)}; burning ${state['burn_h']:.2f}/h, refilling "
              f"${float(state['daily_usd']) / 24:.2f}/h; 7-day spend ${state['spend_7d']:.2f}")
    return states, failed


def publish_counts(results, buckets=()):
    """LiveRunners per repo, and in total when every repo was counted. The too-many and
    reconcile-silent alarms read this: AWS/EC2 has no per-tag instance count to alarm on. A total
    that silently counted a skipped or failed repo as zero would hide its hosts from the
    too-many alarm, so a round without every count publishes no total; rounds like that in a
    row trip reconcile-silent (missing = breaching), which is what they are.

    LiveVcpus, per repo, is the vCPUs of those same hosts: the per-repo vCPU alarm and Imagine's
    spend alarm read it (runner-app.tf). Nothing reads a vCPU total, so none is published.

    Per budget group: BucketLevelUsd, Throttled (0 or 1) and SpendUsd7d (the last 168 hours of the bucket's drain), which
    the throttled-hours and weekly-spend alarms read.

    Per runner label (the repos sharing one, the dolphin repos, together): OldestQueuedSeconds, the age of the oldest
    queued job the round's scans found with no host, 0 when none. The queued-too-long alarm reads it; it is the
    controller's own view, so it does not depend on anything in GitHub Actions running."""
    data = [{'MetricName': 'LiveRunners', 'Dimensions': [{'Name': 'Repo', 'Value': r['repo']}],
             'Value': r['live'], 'Unit': 'Count'} for r in results if 'live' in r]
    data += [{'MetricName': 'LiveVcpus', 'Dimensions': [{'Name': 'Repo', 'Value': r['repo']}],
              'Value': r['vcpus'], 'Unit': 'Count'} for r in results if 'vcpus' in r]
    data += [{'MetricName': 'LiveKvmRunners', 'Dimensions': [{'Name': 'Repo', 'Value': r['repo']}],
              'Value': r['kvm_live'], 'Unit': 'Count'} for r in results if 'kvm_live' in r]
    data += [{'MetricName': 'HostsWithoutJob', 'Dimensions': [{'Name': 'Repo', 'Value': r['repo']}],
              'Value': WITHOUT_JOB[r['repo']], 'Unit': 'Count'} for r in results if 'live' in r]
    if all('live' in r for r in results):
        data.append({'MetricName': 'LiveRunners', 'Dimensions': [{'Name': 'Repo', 'Value': 'ALL'}],
                     'Value': sum(r['live'] for r in results), 'Unit': 'Count'})
    # A label with a repo whose reconcile failed before its queue scan publishes no OldestQueuedSeconds this round: its
    # siblings' ages (0 on 2026-12-04 from 00:28 to 01:26, while dolphin-labs' scan timed out every round) would say
    # nothing waits. github-app-runner-queue-unread-<label> fires when the label goes 15 minutes without one (#1257).
    unread = {r['label'] for r in results if 'error' in r and 'label' in r and 'oldest_queued_s' not in r}
    oldest, oldest_lq = {}, {}
    for r in results:
        if 'oldest_queued_s' in r and r['label'] not in unread:
            oldest[r['label']] = max(oldest.get(r['label'], 0), r['oldest_queued_s'])
        if 'oldest_uncapped_lq_s' in r and r['label'] not in unread:
            oldest_lq[r['label']] = max(oldest_lq.get(r['label'], 0), r['oldest_uncapped_lq_s'])
    data += [{'MetricName': 'OldestQueuedSeconds', 'Dimensions': [{'Name': 'Label', 'Value': label}],
              'Value': seconds, 'Unit': 'Seconds'} for label, seconds in sorted(oldest.items())]
    data += [{'MetricName': 'OldestUncappedLqQueuedSeconds', 'Dimensions': [{'Name': 'Label', 'Value': label}],
              'Value': seconds, 'Unit': 'Seconds'} for label, seconds in sorted(oldest_lq.items())]
    if MAC['scanned']:
        ages = dict.fromkeys(MAC_LABEL_SETS, 0)
        ages.update(MAC['queued'])
        data += [{'MetricName': 'MacQueuedSeconds', 'Dimensions': [{'Name': 'LabelSet', 'Value': key}],
                  'Value': age, 'Unit': 'Seconds'} for key, age in sorted(ages.items())]
    mac_snapshot = None
    mac_drops = []
    if MAC['runners'] is not None:
        for name, online, busy in MAC['runners']:
            dims = [{'Name': 'Runner', 'Value': name}]
            data += [{'MetricName': 'MacRunnerOnline', 'Dimensions': dims, 'Value': int(online), 'Unit': 'Count'},
                     {'MetricName': 'MacRunnerBusy', 'Dimensions': dims, 'Value': int(busy), 'Unit': 'Count'}]
        mac_drops, mac_snapshot = stage_mac_runner_drops(MAC['runners'])
        for name, was_busy, drop_ts in mac_drops:
            dims = [{'Name': 'Runner', 'Value': name}]
            ts_dt = datetime.fromtimestamp(drop_ts, tz=timezone.utc)
            data.append({'MetricName': 'MacRunnerOfflineDrop', 'Dimensions': dims, 'Value': 1, 'Unit': 'Count', 'Timestamp': ts_dt})
            if was_busy:
                data.append({'MetricName': 'MacRunnerBusyDrop', 'Dimensions': dims, 'Value': 1, 'Unit': 'Count', 'Timestamp': ts_dt})
        counts = {'online': sum(o for _, o, _ in MAC['runners']), 'busy': sum(b for _, _, b in MAC['runners']),
                  'offline': sum(not o for _, o, _ in MAC['runners'])}
        data += [{'MetricName': 'MacRunners', 'Dimensions': [{'Name': 'State', 'Value': k}], 'Value': v, 'Unit': 'Count'}
                 for k, v in sorted(counts.items())]
    for state in buckets:
        dims = [{'Name': 'Group', 'Value': state['group']}]
        data += [{'MetricName': 'BucketLevelUsd', 'Dimensions': dims, 'Value': round(state['level_usd'], 4), 'Unit': 'None'},
                 {'MetricName': 'Throttled', 'Dimensions': dims, 'Value': 1 if state['throttled'] else 0, 'Unit': 'Count'},
                 {'MetricName': 'SpendUsd7d', 'Dimensions': dims, 'Value': round(state['spend_7d'], 4), 'Unit': 'None'}]
    if data:
        cloudwatch.put_metric_data(Namespace=METRIC_NAMESPACE, MetricData=data)
    if mac_drops and mac_snapshot is not None:
        clear_mac_runner_pending(mac_snapshot)


# ---------------------------------------------------------------- spot reruns
# A host is one-time spot. When AWS reclaims it mid-job the runner dies with it, GitHub fails the job about ten minutes
# later ("The self-hosted runner lost communication with the server"), and nothing queues it again: the runner was
# ephemeral. Measured on 2026-10-18: one of ejc3/imagine's hosts was reclaimed at 16:56:36 and its job failed at
# 17:05:47; another at 17:02:52, its job at 17:12:44. Both hosts read StateReason
# Server.SpotInstanceTermination, and both runs were still running other jobs when the job failed.
#
# So a failed or cancelled job whose runner was one of our hosts gets a record in RERUNS_TABLE, keyed by its job id (a
# job's display name need not be unique within a run), and moves through
#
#   pending   the host's fate is not known yet: it is still listed as running or has no state reason. Rechecked every
#             reconcile; after DECIDE_WINDOW it becomes `unknown`.
#   spot      EC2 says the host was reclaimed (Server.SpotInstanceTermination) BEFORE the job ended: counted once as
#             SpotLost. A rerun is asked for once the run has completed (GitHub refuses one while the run's other jobs
#             still run), retried every reconcile until RERUN_WINDOW, then `failed` (SpotRerunFailed).
#   rerun     GitHub accepted the rerun (SpotRerun), or the job was found rerun after a call whose answer was lost.
#   not-spot  the host ended for any other reason (it powered off after its job, or the reaper terminated it), or was
#             reclaimed only after the job had ended: a real result, never rerun.
#   superseded someone else reran this job first, or cancelled the run: left alone.
#
# Whether THIS job was rerun is read from the run's latest executions (`jobs?filter=latest`): once a job is rerun its
# newer execution replaces it there, while a job the rerun did not select keeps its own id. So when two jobs of one run
# were lost, rerunning the first moves the run to a new attempt but leaves the second to be rerun when that attempt
# finishes. A call whose answer was lost is never repeated: the next round finds the job replaced.
#
# At most one automatic rerun per logical job: a record is created once per job id (a conditional write), and a job
# whose run already holds a record of ours with the same name, an earlier attempt and a rerun call made is the rerun's
# own job (or a later one of the same name) and earns none. Every state change is a write conditional on the state it
# leaves.
RERUNS_TABLE = os.environ.get('RERUNS_TABLE', '')
RERUN_CONCLUSIONS = ('failure', 'cancelled')
SPOT_REASON = 'Server.SpotInstanceTermination'
DECIDE_WINDOW = timedelta(minutes=30)
RERUN_WINDOW = timedelta(hours=6)
RERUN_RECORD_DAYS = 7
LATEST_JOB_PAGES = 10


def parse_time(value):
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')) if value else None
    except ValueError:
        return None


def reclaimed_at(instance):
    """When EC2 ended the host, from StateTransitionReason ("Service initiated (2026-10-18 17:02:52 GMT)"), or None."""
    found = re.search(r'\((\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) GMT\)', instance.get('StateTransitionReason') or '')
    return datetime.strptime(found.group(1), '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc) if found else None


def spot_verdict(instance, completed_at):
    """'spot', 'not-spot', or None while EC2 cannot say yet (the host is still listed as up, or has no state reason)."""
    if instance.get('State', {}).get('Name') not in ('shutting-down', 'terminated'):
        return None
    code = (instance.get('StateReason') or {}).get('Code') or ''
    if not code:
        return None
    if code != SPOT_REASON:
        return 'not-spot'
    at, ended = reclaimed_at(instance), parse_time(completed_at)
    if not (at and ended):
        return 'not-spot'   # without both times nothing shows the host went first: a real failure is never rerun
    if at > ended:
        return 'not-spot'   # the job had already ended when AWS took the host: its result is its own
    return 'spot'


def our_host(repo, instance_id):
    """The EC2 host is sponsored by this repo or belongs to its explicitly admitted pool."""
    if not re.fullmatch(r'i-[0-9a-f]{8,17}', instance_id or ''):
        return None
    try:
        listed = ec2.describe_instances(InstanceIds=[instance_id])
    except OutOfTime:
        raise
    except Exception as error:
        if ((getattr(error, 'response', None) or {}).get('Error', {}).get('Code')) == 'InvalidInstanceID.NotFound':
            return None
        raise
    for reservation in listed.get('Reservations') or []:
        for instance in reservation.get('Instances') or []:
            if instance.get('InstanceId') != instance_id or tag(instance, 'Role') != ROLE:
                continue
            sponsor = tag(instance, 'Repo')
            if sponsor == repo:
                return instance
            group = tag(instance, ORG_GROUP_TAG)
            if group:
                cfg = config()[0].get(repo, {})
                if group == str(cfg.get('org_group')) and sponsor in cfg.get('org_members', ()):
                    return instance
    return None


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


def move_rerun(repo, rec, to, **fields):
    """Move `rec` from its state to `to`, setting `fields`; False when another writer moved it first."""
    names, values, sets = {'#s': 'state'}, {':from': {'S': rec['state']}, ':to': {'S': to}}, ['#s = :to']
    for i, (k, v) in enumerate(sorted(fields.items())):
        names[f'#f{i}'], values[f':f{i}'] = k, ddb(v)
        sets.append(f'#f{i} = :f{i}')
    try:
        with handoff():
            dynamodb.update_item(TableName=RERUNS_TABLE, Key={'repo': {'S': repo}, 'job': {'S': rec['job']}},
                                 UpdateExpression='SET ' + ', '.join(sets), ConditionExpression='#s = :from',
                                 ExpressionAttributeNames=names, ExpressionAttributeValues=values)
    except dynamodb.exceptions.ConditionalCheckFailedException:
        return False
    rec.update(fields, state=to)
    return True


def count_spot(repo, metric):
    """SpotLost, SpotRerun or SpotRerunFailed, per repo. Rare, and CloudWatch bills a series only in hours it gets data."""
    cloudwatch.put_metric_data(Namespace=METRIC_NAMESPACE, MetricData=[
        {'MetricName': metric, 'Dimensions': [{'Name': 'Repo', 'Value': repo}], 'Value': 1, 'Unit': 'Count'}])


def job_completed(repo, cfg, job):
    """A failed or cancelled job's completion: record it if one of our hosts ran it, then settle what can be settled."""
    if not RERUNS_TABLE:
        return {'ignored': 'reruns off'}
    if job.get('conclusion') not in RERUN_CONCLUSIONS:
        return {'ignored': 'conclusion'}
    if job.get('id') is None or job.get('run_id') is None:
        return {'ignored': 'job'}
    instance = our_host(repo, str(job.get('runner_name') or ''))
    if instance is None:
        return {'ignored': 'not our host'}
    t, attempt = int(now().timestamp()), int(job.get('run_attempt') or 1)
    parent = rerun_parent(repo, job, attempt)
    if parent:
        print(f"{repo}: job {job['id']} is a later execution of job {parent['job_id']}, already rerun once; not again")
        return {'repo': repo, 'job': job['id'], 'rerun': 'already rerun'}
    rec = {'job': str(job['id']), 'job_id': str(job['id']), 'run_id': str(job['run_id']), 'run_attempt': attempt,
           'name': str(job.get('name') or ''), 'instance': instance['InstanceId'], 'conclusion': job['conclusion'],
           'completed_at': str(job.get('completed_at') or ''), 'state': 'pending', 'first_seen': t, 'called': False}
    try:
        dynamodb.put_item(
            TableName=RERUNS_TABLE,
            Item={'repo': {'S': repo}, 'ttl': {'N': str(t + RERUN_RECORD_DAYS * 86400)}, **{k: ddb(v) for k, v in rec.items()}},
            ConditionExpression='attribute_not_exists(job)')
    except dynamodb.exceptions.ConditionalCheckFailedException:
        print(f"{repo}: job {job['id']} already has a rerun record; nothing more to do")
        return {'repo': repo, 'job': job['id'], 'rerun': 'already recorded'}
    print(f"{repo}: job {job['id']} ended {job['conclusion']} on {instance['InstanceId']}; checking whether AWS reclaimed it")
    return {'repo': repo, 'job': job['id'], 'rerun': settle_rerun(repo, cfg, rec, instance)}


def rerun_parent(repo, job, attempt):
    """The record of ours that already asked to rerun this logical job, or None: same run, same name, an earlier
    attempt, and a rerun call made. A name need not be unique, so this errs toward "already rerun" (no second rerun)."""
    if not job.get('name'):
        return None
    page = {}
    while True:
        response = dynamodb.query(
            TableName=RERUNS_TABLE, ConsistentRead=True, KeyConditionExpression='repo = :repo',
            # `called` is a DynamoDB reserved word: a bare one fails every query (ValidationException).
            FilterExpression='run_id = :run AND #called = :yes', ExpressionAttributeNames={'#called': 'called'},
            ExpressionAttributeValues={':repo': {'S': repo}, ':run': {'S': str(job['run_id'])}, ':yes': {'BOOL': True}},
            **page)
        for item in response.get('Items', []):
            rec = rerun_record(item)
            if rec.get('name') == job['name'] and rec.get('run_attempt', 0) < attempt and rec.get('job_id') != str(job['id']):
                return rec
        if 'LastEvaluatedKey' not in response:
            return None
        page = {'ExclusiveStartKey': response['LastEvaluatedKey']}


def still_latest(repo, rec, token):
    """True while the record's job is still its run's latest execution of that job (it has not been rerun)."""
    for page in range(1, LATEST_JOB_PAGES + 1):
        jobs = github('GET', f"/repos/{repo}/actions/runs/{rec['run_id']}/jobs?filter=latest&per_page=100&page={page}",
                      token).get('jobs') or []
        if any(str(j.get('id')) == rec['job_id'] for j in jobs):
            return True
        if len(jobs) < 100:
            return False
    return True   # a run too large to list: assume not rerun, and GitHub refuses a rerun of a job that was


def settle_rerun(repo, cfg, rec, instance=None, tokens=None):
    """Advance one record as far as it can go now; its state afterwards. `tokens` caches the repo's tokens for a round."""
    tokens = {} if tokens is None else tokens
    t = now()
    if rec['state'] == 'pending':
        instance = instance or our_host(repo, rec['instance'])
        verdict = spot_verdict(instance, rec.get('completed_at')) if instance else None
        if verdict is None:
            if instance is None or t - datetime.fromtimestamp(rec['first_seen'], timezone.utc) > DECIDE_WINDOW:
                move_rerun(repo, rec, 'unknown')
                print(f"{repo}: job {rec['job_id']}: could not tell how {rec['instance']} ended; not rerunning it")
            return rec['state']
        if verdict == 'not-spot':
            move_rerun(repo, rec, 'not-spot')
            return rec['state']
        if not move_rerun(repo, rec, 'spot'):
            return rec['state']
        print(f"{repo}: job {rec['job_id']} was lost with its spot host {rec['instance']} "
              f"({(instance.get('StateTransitionReason') or '').strip()}); it is rerun once its run has finished")
        count_spot(repo, 'SpotLost')
    if rec['state'] != 'spot':
        return rec['state']
    if 'read' not in tokens:
        tokens['read'] = repo_pat(cfg)
    if not tokens['read']:
        return rec['state']
    run = github('GET', f"/repos/{repo}/actions/runs/{rec['run_id']}", tokens['read'])
    # A newer attempt alone proves nothing about this job (a rerun of another job of the run makes one too): only this
    # job's own replacement among the run's latest executions does.
    if int(run.get('run_attempt') or 1) > rec['run_attempt'] and not still_latest(repo, rec, tokens['read']):
        # This job was rerun already: by a call of ours whose answer was lost, or by a person.
        if rec.get('called'):
            if move_rerun(repo, rec, 'rerun'):
                count_spot(repo, 'SpotRerun')
        else:
            move_rerun(repo, rec, 'superseded')
            print(f"{repo}: job {rec['job_id']}: it was rerun by someone else; leaving it")
        return rec['state']
    if run.get('status') == 'completed' and run.get('conclusion') == 'cancelled':
        move_rerun(repo, rec, 'superseded')
        print(f"{repo}: job {rec['job_id']}: its run was cancelled; not rerunning it")
        return rec['state']
    expired = t - datetime.fromtimestamp(rec['first_seen'], timezone.utc) > RERUN_WINDOW
    if run.get('status') != 'completed':
        if expired:
            give_up(repo, rec, f"its run was still {run.get('status')} after {RERUN_WINDOW}")
        return rec['state']
    if 'rerun' not in tokens:
        tokens['rerun'] = repo_pat(cfg, RERUN_TOKEN_PERMISSIONS)
    if not tokens['rerun']:
        return rec['state']
    if out_of_time():
        raise OutOfTime(f"rerun of job {rec['job_id']}")
    # Recorded before the call: if its answer is lost, the next round reads the run's attempt to learn what happened.
    if not move_rerun(repo, rec, 'spot', called=True):
        return rec['state']
    try:
        github('POST', f"/repos/{repo}/actions/jobs/{rec['job_id']}/rerun", tokens['rerun'], body={})
    except urllib.error.HTTPError as error:
        detail = error.read(300).decode('utf-8', 'replace') if hasattr(error, 'read') else ''
        print(f"{repo}: GitHub refused to rerun job {rec['job_id']} ({error.code}: {detail[:200]})")
        # A refusal is definite: nothing was rerun. (403 here is usually a token without Actions write.)
        move_rerun(repo, rec, 'spot', called=False, error=f'{error.code}')
        if expired:
            give_up(repo, rec, f'GitHub refused every rerun for {RERUN_WINDOW}')
        return rec['state']
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        print(f"{repo}: rerun of job {rec['job_id']} got no answer ({type(error).__name__}); the next round checks the run")
        return rec['state']
    if move_rerun(repo, rec, 'rerun'):
        print(f"{repo}: reran job {rec['job_id']} (run {rec['run_id']}, attempt {rec['run_attempt']}) after its spot host was lost")
        count_spot(repo, 'SpotRerun')
    return rec['state']


def give_up(repo, rec, why):
    if move_rerun(repo, rec, 'failed'):
        print(f"{repo}: job {rec['job_id']} lost with its spot host is NOT rerun: {why}")
        count_spot(repo, 'SpotRerunFailed')


def open_reruns(repo):
    """This repo's records still waiting on EC2 (pending) or on GitHub (spot)."""
    found, page = [], {}
    while True:
        response = dynamodb.query(
            TableName=RERUNS_TABLE, ConsistentRead=True, KeyConditionExpression='repo = :repo',
            FilterExpression='#s IN (:pending, :spot)', ExpressionAttributeNames={'#s': 'state'},
            ExpressionAttributeValues={':repo': {'S': repo}, ':pending': {'S': 'pending'}, ':spot': {'S': 'spot'}}, **page)
        found += [rerun_record(item) for item in response.get('Items', [])]
        if 'LastEvaluatedKey' not in response:
            return found
        page = {'ExclusiveStartKey': response['LastEvaluatedKey']}


def reconcile_reruns(repo, cfg):
    """Advance every open record of the repo, oldest first, within the repo's time share; {state: count}."""
    if not RERUNS_TABLE:
        return {}
    outcomes, tokens = {}, {}
    for rec in sorted(open_reruns(repo), key=lambda r: r.get('first_seen', 0)):
        if out_of_time():
            break
        try:
            state = settle_rerun(repo, cfg, rec, tokens=tokens)
        except urllib.error.URLError as error:
            print(f"{repo}: rerun check for job {rec.get('job_id')} failed ({type(error).__name__}); next round retries")
            state = 'error'
        outcomes[state] = outcomes.get(state, 0) + 1
    return outcomes


def rotated(order, round_no):
    """The repos for this round, starting one further along each round (the reconcile runs every two minutes), so every
    repo goes first in turn: a slow one cannot always take the time the others need, and with more than two repos a
    reversal alone would never put the middle one first."""
    if not order:
        return order
    start = round_no % len(order)
    return order[start:] + order[:start]


def handler(event, context):
    LISTINGS.clear()   # a listing is reused within one invocation only
    LISTENING[0] = None
    try:
        return handle(event, context)
    finally:
        LISTINGS.clear()
        flush_refusals()


def handle(event, context):
    started = time.monotonic()
    RECONCILE_END[0] = None
    DEADLINE[0] = float('inf')
    repos, subnets = config()
    if event.get('sweep'):
        try:
            return sweep(repos, context)
        except OutOfTime as stop:   # no heartbeat if it had published none: tick-silent then says so
            print(f'the sweep stopped at its time, before {stop}; the next one goes on from the list')
            return {'open jobs': 'out of time'}
        finally:
            DEADLINE[0] = float('inf')
    if event.get('tick'):
        if listening():
            return {'open jobs': 'on'}   # the sweep does the tick's work ("open jobs", below)
        try:
            return tick(repos, subnets, context)
        finally:
            RECONCILE_END[0] = None
            DEADLINE[0] = float('inf')
    if event.get('reconcile') or event.get('source') == 'aws.events':
        # Each repo on its own: one repo's revoked token or GitHub timeout must not stop the
        # other's launches and reaping. The invocation still fails afterwards, for the alarm.
        results = []
        MAC.update(queued={}, scanned=False, runners=None)
        WITHOUT_JOB.clear()
        # The Lambda clock already accounts for time spent. Take one work deadline before
        # the bucket reads; apportion only the time actually left when each repo starts.
        seconds = context.get_remaining_time_in_millis() / 1000 if context else 110
        work_end = time.monotonic() + seconds - RESERVE_SECONDS
        RECONCILE_END[0] = DEADLINE[0] = work_end
        buckets, failed = reconcile_buckets(repos)
        failed = [f'budget {group}' for group in failed]
        order = list(repos.items())
        order = rotated(order, int(time.time() // 120))
        if listening():
            # The repo with the most to read goes last: each share is of what is left, so it gets what the others do not use.
            try:
                open_jobs = collections.Counter(repo for repo, _ in read_open(repos)['jobs'])
                order.sort(key=lambda item: open_jobs[item[0]])
            except Exception as error:   # out of time too
                print(f'could not read the list of open jobs to order the repos by it ({type(error).__name__})')
        for index, (repo, cfg) in enumerate(order):
            t = time.monotonic()
            share = max(0.0, work_end - t) / (len(order) - index)
            DEADLINE[0] = t + share
            try:
                results.append(reconcile(repo, cfg, subnets))
            except Exception as error:
                failed.append(repo)
                print(f'{repo}: reconcile failed: {type(error).__name__}: {error}')
                results.append({'repo': repo, 'error': type(error).__name__, **getattr(error, 'queued', {})})
        RECONCILE_END[0] = None
        DEADLINE[0] = float('inf')
        publish_counts(results, buckets)
        if failed:
            raise RuntimeError(f'reconcile failed for {", ".join(failed)}')
        return results
    repo = event.get('repo')
    if repo not in repos:
        print(f'ignoring a delivery for {repo!r}: not a served repo')
        return {'ignored': 'repo'}
    action, cfg, job = event.get('action'), repos[repo], event.get('workflow_job') or {}
    if action == 'completed':
        # Ephemeral hosts power off after their job, so a completion matters only when the job failed or was cancelled
        # because AWS took its spot host (see "spot reruns"); the front forwards no other.
        DEADLINE[0] = started + (context.get_remaining_time_in_millis() / 1000 if context else 110) - RESERVE_SECONDS
        try:
            return job_completed(repo, cfg, job)
        except OutOfTime as stop:
            print(f"{repo}: completion of job {job.get('id')} stopped at the invocation's deadline, before {stop}; "
                  'the reconcile carries on from its record')
            return {'repo': repo, 'job': job.get('id'), 'rerun': 'out of time'}
        finally:
            DEADLINE[0] = float('inf')
    if action not in ('queued', 'in_progress', 'retry') or (action != 'queued' and not listening()):
        return {'ignored': 'action'}
    size = job_size(cfg, job.get('labels')) if action == 'queued' else None
    if action == 'queued' and (not size or job.get('id') is None):
        return {'ignored': 'labels'}
    # A delivery is bounded by the invocation too: stopping at a deadline releases its claim,
    # where a Lambda timeout would leave the job blocked until the claim expired.
    DEADLINE[0] = started + (context.get_remaining_time_in_millis() / 1000 if context else 110) - RESERVE_SECONDS
    try:
        if action == 'in_progress':
            return job_started(repos, subnets, repo, job)
        if action == 'retry':
            job = event['job']
            return deliver_open(repo, cfg, subnets, job, frozenset(event['busy']))
        if listening():
            # Its wait starts when the front got the event: an approval may have held it for days after `created_at`, and
            # this delivery may have waited in Lambda's queue.
            entry = new_entry(repo, job['id'], size, (event.get('delivery') or {}).get('received_at'), sent=int(now().timestamp()))
            if not save_entry(entry, new=True):   # on the list already (this event was sent twice): that entry goes on
                known = read_open(repos)['jobs'].get((repo, entry['id']))
                if known:
                    entry = {**known, 'sent': entry['sent']}
                    save_entry(entry)
            return deliver_open(repo, cfg, subnets, entry, frozenset(), estimated=False)
        return deliver(repo, cfg, subnets, job, size)
    except OutOfTime as stop:
        print(f"{repo}: delivery for job {job.get('id')} stopped at the invocation's deadline, before {stop}")
        return {'repo': repo, 'job': job.get('id'), 'size': size, 'outcome': 'out of time'}
    finally:
        DEADLINE[0] = float('inf')


def deliver(repo, cfg, subnets, job, size, busy=frozenset()):
    pat = repo_pat(cfg)
    if not pat:
        return {'skipped': 'no controller token'}
    # A delivery can wait in Lambda's async queue while the reconcile launches for its job, and a
    # short job can finish before the delivery runs: its event still says "queued". Ask GitHub.
    try:
        record = github('GET', f"/repos/{repo}/actions/jobs/{job['id']}", pat)
        status = record.get('status')
        job['created_at'] = record.get('created_at')   # for deliver_open(), however this ends
    except urllib.error.HTTPError as e:
        if e.code not in (404, 410):   # as queued_waiter: the job is gone
            raise
        # GitHub no longer shows this job to the repo's controller token (deleted with its run, or not this
        # token's to see): there is nothing it could launch for. A job that is really waiting is still found
        # by the reconcile, which reads the repo's queued runs; raising here only paged on a delivery.
        print(f"{repo}: delivery for job {job['id']} names a job GitHub does not show ({e.code}); nothing to launch")
        return {'ignored': 'job not found'}
    if status != 'queued':
        print(f"{repo}: delivery for job {job['id']} is stale (now {status}); nothing to launch")
        if listening() and status in STARTED:
            note_start(repo, job['id'], record.get('runner_name'))
        return {'ignored': 'no longer queued'}
    outcome, _ = ensure_runner(repo, cfg, subnets, pat, str(job['id']), size,
                               app_instances(repo) if size in (PROD_SIZE, KVM_SIZE) else [],   # else its listing has them
                               busy=busy, record=record)
    return {'repo': repo, 'job': job['id'], 'size': size, 'outcome': outcome}


# ---------------------------------------------------------------- the tick: launches without a webhook
# The owner, 2026-12-04: "Add a lambda poller that can tick the lambda without a GitHub web hook". That night (ejc3/aws
# #1250) the front received GitHub's deliveries, but this function runs one execution at a time: its asynchronous queue
# throttled them (up to 716 throttles in ten minutes), they waited up to 299 s, and up to 46 in ten minutes passed the
# 300-second event age and were dropped. The reconcile, the only other launcher, then launched 0 to 4 dolphin-labs hosts
# a round: its turn is a share of the invocation and ended at that share on most rounds.
#
# So every minute this lists each served repo's queued runs (one paged list) and the jobs of those runs, adds the jobs
# the last reconcile found waiting (save_waiting: those cover queued jobs of runs already in progress, which the tick does
# not list), and takes them through deliver(), the webhook's own launch path, oldest first with the priority sizes ahead,
# across every repo, until its work time ends. A job with a host already (the webhook's or an earlier tick's) comes back
# 'exists' or 'claimed' and launches nothing; every cap and the budget bucket apply as they do to a delivery.
# Of each minute, the tick takes at most TICK_FIND_SECONDS to find jobs, then starts launches for TICK_LAUNCH_SECONDS,
# the last of which may run its full LAUNCH_ATTEMPT_SECONDS: 29 s at worst, about 20 s when launches take their usual 2
# to 4 s. With the reconcile's up to 75 s every two minutes that stays under the minute this one-at-a-time function has,
# leaving the deliveries the rest. The launch window is its own, so a slow find can never leave too little time for a
# launch attempt (out_of_time(LAUNCH_ATTEMPT_SECONDS) would then refuse every one).
# Since #1258 the reconcile and tick share their own serialized function (runner_app_reconcile, 120 s timeout) with no
# webhook deliveries on it. Give the tick enough find and launch headroom to cover both queued and in-progress runs
# across every repo and launch multiple waiting jobs per minute (#1435, #1438).
TICK_FIND_SECONDS = 15
TICK_LAUNCH_SECONDS = 25
TICK_CALL_BUDGET = 30       # GitHub calls per repo per tick to find jobs: queued + in_progress runs and their job lists
TICK_HANDLED = ('launched', 'exists', 'claimed', 'host taken', 'not queued', 'ineligible production job', 'production lane busy', 'ineligible kvm job')
# Only remove a job from the waiting handoff list once GitHub confirms it is no longer queued or eligible (#1435):
# a job whose host was launched or booting may lose that host to a sibling job in a shared pool (#1438, #1433); while
# its host is still booting unbusy, tick_covered() skips deliver() at zero GitHub call cost.
TICK_PRUNE_OUTCOMES = ('not queued', 'ineligible production job', 'ineligible kvm job')
# Waiting at a limit that is working as designed: a repo's or the pool's cap, or the budget's group wait. Not counted in
# PollerQueuedUnlaunched (a burst at its cap is the cap working); LaunchRefusals and Throttled say when these bind.
TICK_AT_LIMIT = ('cap', 'kvm cap', 'nested cap', 'deferred')


# Quiet runs, one item per repo in the budget table (quiet/<repo>): {run id: [updated_at, read at, tried at]} of the runs the tick
# read to the end and found no unfinished job of ours in. The tick reads oldest first and starts over each minute, so
# without this the old runs at the head of GitHub's queued list took all its calls: on 2026-12-22 at least 71 stood there
# (Mac jobs waiting for a Mac, and runs weeks old with no job in them), and the tick reached neither the newer queued
# runs nor the in-progress ones that show which hosts were taken. A quiet run can still get a job of ours later, and
# GitHub does not always move its updated_at then. So only runs older than QUIET_AGE rest (a newer one is likely between
# two stages), and only while GitHub lists them as queued: a job that took another job's host puts its run in progress,
# and the tick must read that run to see it (a busy host alone does not show that it was taken: #531). Up to QUIET_CALLS
# a tick are read again, the longest untried first, after every other run; one of them goes ahead, after QUIET_AFTER
# other runs, once it is overdue, so that a long backlog cannot keep them waiting for ever.
QUIET_PREFIX = 'quiet/'
QUIET_AGE = 3600
QUIET_CALLS = 6
QUIET_AFTER = 3
QUIET_SECONDS = 30 * 60  # overdue; a queue with a run unread for longer was not read to the end (PollerQueuedUnlaunched)
QUIET_KEPT = 86400       # a run not read for a day has left the lists
QUIET_MAX_RUNS = 2000    # bounds the item (DynamoDB's 400 KB)


def read_quiet(repo):
    """The repo's quiet runs, or None when they could not be read: the tick then reads every run, and stores nothing over
    what it could not see."""
    if not BUDGET_TABLE or out_of_time():
        return None
    try:
        item = dynamodb.get_item(TableName=BUDGET_TABLE, Key={'group': {'S': QUIET_PREFIX + repo}},
                                 ConsistentRead=True).get('Item')
        t = now().timestamp()
        return {run: [changed, int(read), int(tried)] for run, (changed, read, tried) in
                (json.loads(item['runs']['S']) if item else {}).items() if t - read < QUIET_KEPT}
    except Exception as error:   # out of time too: the jobs already in hand are kept
        print(f'{repo}: could not read which runs are quiet ({type(error).__name__}); reading them all')
        return None


def save_quiet(repo, quiet):
    """Store them, also when the tick's time to find jobs has run out: that is when the next tick most needs them. One
    bounded write; best effort."""
    kept = dict(sorted(quiet.items(), key=lambda kv: -kv[1][1])[:QUIET_MAX_RUNS])
    try:
        with handoff():
            dynamodb.put_item(TableName=BUDGET_TABLE, Item={'group': {'S': QUIET_PREFIX + repo},
                                                            'runs': {'S': json.dumps(kept, separators=(',', ':'))}})
    except Exception as error:
        print(f'{repo}: could not store which runs are quiet ({type(error).__name__})')


def tick_jobs(repo, cfg, pat, complete, running_on=None):
    """{job id: (size, created epoch)}: queued jobs with our labels in this repo's queued and in-progress runs, plus
    the jobs its last reconcile left waiting. Queued runs are read oldest first, then in-progress runs oldest first
    within the remaining call budget and time share. When `running_on` (dict: runner_name -> job_id) is given, any
    in-progress job's assigned runner is recorded at zero extra API cost so tick_covered() and deliver() know when a
    host tagged for one queued job was taken by another (#1435, #1438, #1433). Quiet runs do not take their place in
    that order: a few are read each tick. `complete[0]` is set True only when every other queued and in-progress run was
    read, and every quiet one within QUIET_SECONDS."""
    found, stored = dict(read_waiting(repo)), read_quiet(repo)
    quiet = {run: list(entry) for run, entry in (stored or {}).items()}
    try:
        find_tick_jobs(repo, cfg, pat, complete, running_on, found, quiet)
    except OutOfTime as stop:
        print(f'{repo}: tick stopped finding jobs at its time, before {stop}; keeping the {len(found)} found')
    finally:
        if stored is not None and quiet != stored:
            save_quiet(repo, quiet)
    return found


def find_tick_jobs(repo, cfg, pat, complete, running_on, found, quiet):
    """tick_jobs()'s reads: adds to `found`, `running_on` and `quiet`."""
    budget = [TICK_CALL_BUDGET]

    def read_run(run, status):
        """True when the run's whole job list was read."""
        jobs_read, ours = [False], False
        for job in pages(repo, f"/repos/{repo}/actions/runs/{run['id']}/jobs?filter=latest", 'jobs', pat, budget,
                         complete=jobs_read):
            size = job_size(cfg, job.get('labels')) if job.get('status') != 'completed' else None
            on_host = job.get('runner_name') if job.get('status') == 'in_progress' else None
            if running_on is not None and on_host:
                running_on[on_host] = str(job['id'])
            # A host of ours may run a job whose labels name no size; it must be seen every tick all the same.
            if size or (on_host and str(on_host).startswith('i-')):
                ours = True
                quiet.pop(str(run['id']), None)   # at once: the rest of the list may not be read this tick
            if size and job.get('status') == 'queued' and job.get('id') is not None:
                created = parse_time(job.get('created_at'))
                found[str(job['id'])] = (size, int(created.timestamp()) if created else int(now().timestamp()))
        # A re-run keeps its first attempt's created_at.
        age = queued_age({'created_at': run.get('run_started_at') or run.get('created_at')})
        if status != 'queued' or age < QUIET_AGE:
            quiet.pop(str(run['id']), None)
        elif jobs_read[0] and not ours:
            t = int(now().timestamp())
            quiet[str(run['id'])] = [run.get('updated_at'), t, t]
        return jobs_read[0]

    all_read, seen, others, resting = True, set(), 0, {}   # resting: {run id: run}, quiet and not tried this tick
    untried = lambda run_id: quiet[run_id][2]

    def read_resting(count, overdue=False):
        for run_id in sorted(resting, key=untried)[:count]:
            if budget[0] <= 0 or out_of_time() or (overdue and now().timestamp() - untried(run_id) < QUIET_SECONDS):
                return
            quiet[run_id][2] = int(now().timestamp())   # first: one that fails or hangs goes to the back of the line
            try:
                read_run(resting.pop(run_id), 'queued')
            except OutOfTime:
                raise
            except Exception as error:   # the repo's other runs are still read
                print(f'{repo}: tick could not read quiet run {run_id} again ({type(error).__name__})')

    for status in ('queued', 'in_progress'):
        if budget[0] <= 0 or out_of_time():
            print(f'{repo}: tick stopped listing {status} runs at its budget of {TICK_CALL_BUDGET} GitHub calls or its time')
            return
        listed, reading = [False], []
        for run in runs_oldest_first(repo, status, pat, budget, complete=listed):
            run_id = str(run['id'])
            if run_id in seen:
                continue
            seen.add(run_id)
            if status == 'queued' and run_id in quiet and quiet[run_id][0] == run.get('updated_at'):
                resting[run_id] = run
            else:
                reading.append(run)
        for run in reading:   # after the whole list, so that every quiet run in it can be the overdue one
            if others == QUIET_AFTER:
                read_resting(1, overdue=True)
            others += 1
            if budget[0] <= 0 or out_of_time():
                print(f'{repo}: tick stopped listing {status} runs at its budget of {TICK_CALL_BUDGET} GitHub calls or its time')
                return
            if not read_run(run, status):   # its job list stopped part way: the queue was not read to the end
                return
        all_read = all_read and listed[0]
    read_resting(QUIET_CALLS)
    t = now().timestamp()
    complete[0] = (all_read and not out_of_time()
                   and all(t - quiet[run_id][1] < QUIET_SECONDS for run_id in seen if run_id in quiet))


def tick_covered(pending, running_on=None):
    """{(repo, job id)} of the pending jobs a live host is tagged for, from one listing of every repo with a pending
    job, EXCLUDING any host `running_on` positively shows is already running a DIFFERENT job (#1438, #1433):
    deliver() would answer 'exists' for each unbusy booting host, at a GitHub call or more apiece. Only a live host
    not running another job counts; a claim or a host stolen by another job still goes through deliver()."""
    repos = sorted({repo for repo, *_ in pending})
    if not repos:
        return set()
    running_on = running_on or {}
    try:
        pages = ec2.get_paginator('describe_instances').paginate(Filters=[
            {'Name': 'tag:Role', 'Values': [ROLE]},
            {'Name': 'tag:Repo', 'Values': repos},
            {'Name': 'instance-state-name', 'Values': LIVE_STATES},
        ])
        covered = set()
        for page in pages:
            for r in page['Reservations']:
                for i in r['Instances']:
                    iid = i['InstanceId']
                    jid = tag(i, 'JobId')
                    assigned = running_on.get(iid)
                    if assigned is not None and assigned != jid:
                        continue   # host was taken by another job; its original JobId is uncovered
                    covered.add((tag(i, 'Repo'), jid))
        return covered
    except OutOfTime as stop:
        print(f'tick did not list the live hosts in its time, before {stop}; every job goes through deliver()')
    except Exception as error:
        print(f'tick could not list the live hosts ({type(error).__name__}: {error}); every job goes through deliver()')
    return set()


def tick_order(item):
    """Production first, then `lp` and `lq`, then the rest; oldest first within each."""
    _, job_id, size, created = item
    return (size != PROD_SIZE, PRIORITY_ORDER.get(size, len(PRIORITY_ORDER)), created, job_id)


def tick(repos, subnets, context):
    started = time.monotonic()
    seconds = context.get_remaining_time_in_millis() / 1000 if context else 110
    hard_end = started + max(0.0, seconds - RESERVE_SECONDS)
    find_end = min(hard_end, started + TICK_FIND_SECONDS)
    RECONCILE_END[0] = DEADLINE[0] = find_end
    pending, failed, calls, running_on = [], [], {}, {}
    found = collections.Counter()
    labels = {cfg['label'] for cfg in repos.values()}
    unscanned = set()   # labels with a repo whose queue this tick did not read to the end
    order = rotated(list(repos.items()), int(time.time() // 60))
    # Find first, each repo in its share of TICK_FIND_SECONDS (as the reconcile shares its time), so a slow repo
    # cannot leave the later ones nothing; then launch across all of them in one order, so the time goes to the oldest
    # waiting jobs wherever they are rather than to an equal share of each repo.
    for index, (repo, cfg) in enumerate(order):
        t = time.monotonic()
        DEADLINE[0] = t + max(0.0, find_end - t) / (len(order) - index)
        before = GITHUB_CALLS[0]
        complete = [False]
        try:
            pat = repo_pat(cfg)
            if pat:
                pending += [(repo, job_id, size, created)
                            for job_id, (size, created) in tick_jobs(repo, cfg, pat, complete, running_on=running_on).items()]
            else:
                complete[0] = True   # not served: nothing of its to find
        except OutOfTime as stop:
            print(f'{repo}: tick stopped finding jobs at its time, before {stop}')
        except Exception as error:
            failed.append(repo)
            print(f'{repo}: tick failed to find jobs: {type(error).__name__}: {error}')
        if not complete[0]:
            unscanned.add(cfg['label'])
        calls[repo] = GITHUB_CALLS[0] - before
    work_end = min(hard_end, time.monotonic() + TICK_LAUNCH_SECONDS + LAUNCH_ATTEMPT_SECONDS)
    RECONCILE_END[0] = DEADLINE[0] = work_end
    launched, unlaunched, outcomes, stopped = collections.Counter(), collections.Counter(), {}, {}
    handled = collections.defaultdict(set)
    covered = tick_covered(pending, running_on)
    for repo, job_id, size, _ in sorted(pending, key=tick_order):
        cfg = repos[repo]
        # A job behind its repo's cap waits at that cap too; behind an EC2 refusal or the time, it is not reached.
        outcome = stopped.get(repo) if stopped.get(repo) in TICK_AT_LIMIT else None
        if (repo, str(job_id)) in covered:
            outcome = 'exists'   # its host is up or booting: nothing to launch, and none of the window spent
        elif repo not in stopped and not out_of_time(LAUNCH_ATTEMPT_SECONDS):
            before = GITHUB_CALLS[0]
            busy_other = frozenset(iid for iid, assigned in running_on.items() if assigned != str(job_id))
            try:
                result = deliver(repo, cfg, subnets, {'id': job_id}, size, busy=busy_other)
                outcome = result.get('outcome') or ('not queued' if result.get('ignored') else result.get('skipped'))
            except OutOfTime:
                outcome = None
            except LaunchRefused as error:
                # EC2 refused the launch itself (the region's spot quota, an authorization): every later launch of the
                # repo would be refused the same way.
                failed.append(repo)
                outcome = 'error'
                stopped[repo] = outcome
                print(f'{repo}: tick launch for job {job_id} failed: {type(error).__name__}: {error}')
            except Exception as error:
                # This job's own failure (its record, its claim): the repo's other jobs still go.
                failed.append(repo)
                outcome = 'error'
                print(f'{repo}: tick launch for job {job_id} failed: {type(error).__name__}: {error}')
            calls[repo] = calls.get(repo, 0) + GITHUB_CALLS[0] - before
        if outcome in ('cap', 'deferred') and repo not in stopped:
            stopped[repo] = outcome   # as the reconcile: once at a cap, every later job of the repo waits too
        if outcome in TICK_PRUNE_OUTCOMES:
            handled[repo].add(str(job_id))
        outcomes.setdefault(repo, collections.Counter())[outcome or 'not reached'] += 1
        if outcome == 'launched':
            launched[cfg['label']] += 1
        elif outcome not in TICK_HANDLED + TICK_AT_LIMIT:
            unlaunched[cfg['label']] += 1
        found[cfg['label']] += 1
    for repo, counts in outcomes.items():
        print(f'{repo}: tick {dict(counts)}; {calls.get(repo, 0)} GitHub calls')
    DEADLINE[0] = started + max(0.0, seconds - RESERVE_SECONDS)   # the pruning may use the reserve-free remainder
    for repo, jobs in handled.items():
        prune_waiting(repo, jobs)
    RECONCILE_END[0] = None
    DEADLINE[0] = float('inf')
    # Every label every tick, 0 when nothing waits: the alarm on PollerQueuedUnlaunched treats a missing tick as failing.
    # A label whose queue this tick did not read to the end gets no PollerQueuedUnlaunched unless it already counts a job
    # left waiting: a 0 would claim a queue nobody checked is empty, and one 0 in five minutes holds the alarm off.
    data = []
    for label in sorted(labels):
        dims = [{'Name': 'Label', 'Value': label}]
        data.append({'MetricName': 'PollerLaunched', 'Dimensions': dims, 'Value': launched[label], 'Unit': 'Count'})
        if label not in unscanned or unlaunched[label]:
            data.append({'MetricName': 'PollerQueuedUnlaunched', 'Dimensions': dims, 'Value': unlaunched[label], 'Unit': 'Count'})
    if unscanned:
        print(f"tick did not finish reading the queues of {', '.join(sorted(unscanned))}")
    data += [{'MetricName': 'PollerGitHubCalls', 'Dimensions': [{'Name': 'Repo', 'Value': repo}], 'Value': n, 'Unit': 'Count'}
             for repo, n in sorted(calls.items())]
    # The heartbeat: one per tick that got this far, whatever it found or read. Its alarm (github-app-runner-tick-silent)
    # sees a tick that stopped running; PollerQueuedUnlaunched's treats a missing point as unknown, not failing.
    data.append({'MetricName': 'PollerTicks', 'Value': 1, 'Unit': 'Count'})
    cloudwatch.put_metric_data(Namespace=METRIC_NAMESPACE, MetricData=data)
    if failed:
        raise RuntimeError(f'tick failed for {", ".join(sorted(set(failed)))}')
    return {'found': dict(found), 'launched': dict(launched), 'unlaunched': dict(unlaunched), 'calls': calls}


# ---------------------------------------------------------------- open jobs: hearing of a job's start instead of looking for it
# The tick above finds waiting jobs by reading GitHub's runs one at a time. With 60 to 80 runs listed it does not get
# through them in its 15 s, and it launches one job after another. On 2026-12-22 from 13:57 three jobs waited 17 minutes
# while 4 to 11 of the pool's 31 places stood empty: other jobs had taken their machines and nothing had noticed. GitHub sends an event
# when a job starts, naming the machine (68 of 68 checked that day, a median of 4 s after the start). So:
#
#   * The list. Every job GitHub says is queued goes on it (`queued`), and comes off when GitHub says that it started
#     (`in_progress`) or when its own record says that it is not queued. It is one partition of the claims table
#     (OPEN_JOBS): an item for each job, one for each machine that has started a job (RAN; a machine runs one in its
#     life), and one for each cap scope that was full (FULL).
#   * Who needs a machine is a count, for each pool and size: its open jobs, less its machines that have not started a
#     job, less the launches under way. GitHub gives a machine to any job of its size, so when a job's machine is taken it may
#     get the one launched for the taker; only a shortage launches. A lost event moves both sides of the count together.
#   * The sweep, every minute in the deliveries' function, hands each job in need, within the room there is, to a delivery
#     of its own (`retry`), so that they launch side by side. Each goes through deliver(): GitHub's record must still say
#     queued, and the claim, the caps, the budget and the decision lock hold as for any other. While something is left to
#     do it looks again every SWEEP_SECONDS.
#   * Lost events. The sweep asks GitHub about each job it has not heard of for CONFIRM_SECONDS. The reconcile reads the
#     runs (find_open_jobs()) for jobs and starts that nobody told us of, puts them on the list, and launches nothing.
#
# The switch: {"group": "switch/open-jobs", "state": "off"} in the budget table brings back the tick and the reconcile as
# they were, from the next invocation and without a deploy; the list is then neither read nor written.
OPEN_JOBS = '__open__'          # no repository has that name
RAN, FULL = 'ran#', 'full#'
SWITCH_KEY = 'switch/open-jobs'
LISTENING = [None, True]        # this invocation's answer, and the last one read
OPEN_SECONDS = 86400            # GitHub fails a job that has been queued for a day
RAN_SECONDS = 10 * 60           # an ended machine's item is kept this long, and
EXPIRED_SECONDS = 7 * 86400     # a job that left the list for its age stays off it, even if GitHub still calls it queued
ENDED_SECONDS = 15 * 60         # a started job's this long: what was read of GitHub before its start cannot list it again
SWEEP_PASSES, SWEEP_SECONDS = 6, 10
SENT_SECONDS = 60               # a job handed to a delivery, or launched for, is not handed on again within this
# Seconds from one launch for a job to the next, by how many it has had, none of them taken by another job: one whose
# machines all come up and find nothing costs less and less, until it leaves the list. A launch that fails (GitHub or EC2 is
# down, every pool refuses) is no such try: it says nothing about the job, which is tried again FAILED_SECONDS later.
RETRY_SECONDS = (60, 60, 60, 120, 240, 600, 1800)
CONFIRM_SECONDS, CONFIRM_CALLS = 4 * 60, 8   # as many as READERS: one round of calls, so GitHub holds a sweep up for 8 s at most
FAILED_SECONDS = 50             # so that the next minute's sweep tries it again
REFUSED_SECONDS = 30            # a job the sweep saw room for and decide() did not is not tried again within this
FREE_SECONDS = 3 * 60           # a machine up for longer has taken a job, or never will: no job waits 3 minutes beside a free one
PRUNED = 80                     # old items a sweep deletes at most, two for each job: more than 40 do not start in a minute
OPEN_GONE = ('not queued', 'ineligible production job', 'ineligible kvm job')
STARTED = ('in_progress', 'completed')   # GitHub's word that a job does not wait any more
LANES = (PROD_SIZE, KVM_SIZE, NESTED_SIZE)   # they wait for their own lane by design, whatever room the pool has


def listening():
    """Whether the list of open jobs decides what to launch (the switch above). An unreadable switch keeps its last state."""
    if LISTENING[0] is None:
        try:
            with handoff():
                item = dynamodb.get_item(TableName=BUDGET_TABLE, Key={'group': {'S': SWITCH_KEY}},
                                         ConsistentRead=True).get('Item') or {}
            LISTENING[1] = item.get('state', {}).get('S') != 'off'
        except Exception as error:
            print(f'could not read {SWITCH_KEY} ({type(error).__name__}); it stays {"on" if LISTENING[1] else "off"}')
        LISTENING[0] = LISTENING[1]
    return LISTENING[0]


def put_open(key, ttl, condition=None, **fields):
    """Store one item of the list; False when its condition fails. Any other failure is logged: the sweep's and the
    reconcile's reads of GitHub make up for a lost write."""
    try:
        with handoff():
            dynamodb.put_item(TableName=os.environ['CLAIMS_TABLE'], Item={
                'repo': {'S': OPEN_JOBS}, 'job': {'S': key}, 'ttl': {'N': str(int(now().timestamp()) + ttl)},
                **{k: {'S': str(v)} for k, v in fields.items()}}, **({'ConditionExpression': condition} if condition else {}))
        return True
    except dynamodb.exceptions.ConditionalCheckFailedException:
        return False
    except Exception as error:
        print(f'could not store {key} on the list of open jobs ({type(error).__name__})')
        return False


def delete_open(key, condition=None):
    try:
        with handoff():
            dynamodb.delete_item(TableName=os.environ['CLAIMS_TABLE'], Key={'repo': {'S': OPEN_JOBS}, 'job': {'S': key}},
                                 **({'ConditionExpression': condition} if condition else {}))
    except dynamodb.exceptions.ConditionalCheckFailedException:
        pass
    except Exception as error:
        print(f'could not take {key} off the list of open jobs ({type(error).__name__})')


ENTRY_NUMBERS = ('created', 'seen', 'sent', 'tries', 'failures', 'failed', 'asked', 'again', 'born')
WAITS = 'attribute_exists(job) AND attribute_not_exists(ended)'   # the job is on the list and has not started


def new_entry(repo, job_id, size, created=None, sent=0):
    """A job for the list.
    `created`: when its wait began (GitHub may have made it long before it was queued: `born`, which orders a throttled
    budget's reservations). `seen`: when GitHub last said that it is queued; `asked`: when it last failed to answer for it.
    `sent`: when it was last handed to a delivery or launched for (0: nothing is under way); `again`: not to be tried before.
    `tries`: the machines launched for it and not taken by another job. `failures`: the tries since the last launch that
    ended without one, though not for lack of room; `failed`: when the last of them did."""
    t = int(now().timestamp())
    created = int(created or t)
    return {'repo': repo, 'id': str(job_id), 'size': size, 'created': created, 'seen': t, 'sent': sent, 'tries': 0,
            'failures': 0, 'failed': 0, 'asked': 0, 'again': 0, 'born': created}


def save_entry(entry, new=False):
    """Store a job. An update never brings back one that has come off the list meanwhile, nor does a new entry one that has
    started: its item stays, marked `ended`, for ENDED_SECONDS."""
    return put_open(f"{entry['repo']}#{entry['id']}", OPEN_SECONDS, 'attribute_not_exists(job)' if new else WAITS,
                    **{k: entry[k] for k in ('size', *ENTRY_NUMBERS)})


def read_open(repos):
    """types: jobs {(repo, id): entry}, ran {machine: (job id, epoch)}, told {the machines note_taken() has dealt with},
    full {scope: when it was last full}, ended {key of a started job: epoch}."""
    book = {'jobs': {}, 'ran': {}, 'told': set(), 'full': {}, 'ended': {}}
    t = now().timestamp()
    for item in claim_items(OPEN_JOBS):
        key = item['job']['S']
        if key.startswith(RAN):
            book['ran'][key[len(RAN):]] = item['by']['S'], int(item['at']['S'])
            if 'told' in item:
                book['told'].add(key[len(RAN):])
        elif key.startswith(FULL):
            book['full'][key[len(FULL):]] = int(item['at']['S'])
        elif 'ended' in item:
            book['ended'][key] = int(item['ended']['S'])
        else:
            repo, _, job_id = key.rpartition('#')
            entry = {'repo': repo, 'id': job_id, 'size': item['size']['S'],
                     **{k: int(item[k]['S']) for k in ENTRY_NUMBERS}}
            if repo not in repos:
                delete_open(key)
            elif t - entry['created'] > OPEN_SECONDS:   # as one that has started: the reconcile does not list it again
                put_open(key, EXPIRED_SECONDS, WAITS, ended=int(t) + EXPIRED_SECONDS)
            elif entry['size'] not in (repos[repo].get('vcpus') or {}):   # a lane that was turned off: nothing to launch
                print(f"{repo}: job {job_id} waits for size {entry['size']!r}, which is no longer configured")
            else:
                book['jobs'][repo, job_id] = entry
    return book


def note_start(repo, job_id, host, book=None):
    """GitHub says that the job has started or ended, and on which machine (None: on none)."""
    t = int(now().timestamp())
    put_open(f'{repo}#{job_id}', ENDED_SECONDS, ended=t)
    ours = str(host or '').startswith('i-')
    if ours:   # the first record stays: a machine runs one job, and note_taken() marks it
        put_open(RAN + host, OPEN_SECONDS, 'attribute_not_exists(job)', by=job_id, at=t)
    if book is not None:
        book['jobs'].pop((repo, str(job_id)), None)
        if ours:
            book['ran'].setdefault(host, (str(job_id), t))


def note_taken(book, hosts):
    """For each machine that a job other than its own started on, once, whoever noted the start: the job it was launched for
    may be tried again at once, and that machine does not count as one of its tries. The machines dealt with here."""
    taken = []
    for host in hosts:
        iid, owner = host['InstanceId'], tag(host, 'JobId')
        by, at = book['ran'].get(iid, (owner, 0))
        if by == owner or iid in book['told'] or not put_open(
                RAN + iid, OPEN_SECONDS, 'attribute_exists(job) AND attribute_not_exists(told)', by=by, at=at, told=1):
            continue
        book['told'].add(iid)
        taken.append(iid)
        loser = book['jobs'].get((tag(host, 'Repo'), owner))
        if loser:
            # Handed on again since that machine was launched: that try is under way, and still counts.
            again = loser['sent'] > host['LaunchTime'].timestamp() + HOST_SETTLED_SECONDS
            loser.update(sent=loser['sent'] if again else 0, tries=int(again))
            save_entry(loser)
    return taken


def last_full(book, repo, cfg, size):
    """When there was last no room for a job of this size: in the whole scope, or for this repo and size alone."""
    return max(book['full'].get(decision_scope(repo, cfg), 0), book['full'].get(f'{repo}/{size}', 0))


def note_full(scope, book):
    """The scope (or `<repo>/<size>`, as last_full() reads them) has no room for a job that needs a machine."""
    t = int(now().timestamp())
    if t - book['full'].get(scope, 0) >= 30:
        book['full'][scope] = t
        put_open(FULL + scope, OPEN_SECONDS, at=t)


def live_hosts(repos):
    pages = ec2.get_paginator('describe_instances').paginate(Filters=[
        {'Name': 'tag:Role', 'Values': [ROLE]}, {'Name': 'tag:Repo', 'Values': sorted(repos)},
        {'Name': 'instance-state-name', 'Values': LIVE_STATES}])
    return [i for page in pages for r in page['Reservations'] for i in r['Instances']]


def taken_by_others(book, job_id):
    """The machines that a job other than this one started on: the proof a busy machine needs (#531)."""
    return sorted(host for host, (by, _) in book['ran'].items() if by != str(job_id))


def short_of_hosts(repos, book, hosts):
    """[entry], in tick_order: the open jobs that a machine must be launched for, by the count described above. Only
    jobs without a machine of their own are among them."""
    t = now().timestamp()
    pool = lambda repo, size: ((repos[repo].get('org_group') if size != KVM_SIZE else None) or repo, size)
    free, own = collections.Counter(), set()
    for host in hosts:
        repo, size, by = tag(host, 'Repo'), tag(host, 'Size'), book['ran'].get(host['InstanceId'], (None,))[0]
        boot = KVM_BOOT_GRACE.total_seconds() if size in (KVM_SIZE, NESTED_SIZE) else FREE_SECONDS
        if by is None and repo in repos and t - host['LaunchTime'].timestamp() < boot:
            free[pool(repo, size)] += 1
        if by in (None, tag(host, 'JobId')):
            own.add((repo, tag(host, 'JobId')))
    waiting = collections.defaultdict(list)
    for key, entry in book['jobs'].items():
        waiting[pool(entry['repo'], entry['size'])].append((key in own, entry))
    short = []
    for key, jobs in waiting.items():
        without = [e for hosted, e in jobs if not hosted]
        idle = [e for e in without if t - e['sent'] >= SENT_SECONDS]
        need = max(0, len(jobs) - free[key] - (len(without) - len(idle)))
        # A job that may be tried now comes before one that must wait for its next try.
        short += sorted(idle, key=lambda e: (not ready(e, book, hosts), entry_order(e)))[:need]
    return sorted(short, key=entry_order)


def entry_order(entry):
    return tick_order((entry['repo'], entry['id'], entry['size'], entry['created']))


def ready(entry, book, hosts):
    """Whether the job may be launched for now: not too soon after its last try, and not while decide() would still
    answer 'host taken' for a machine it lost (HOST_SETTLED_SECONDS)."""
    t = now().timestamp()
    return (t >= entry['again'] and t - entry['sent'] >= RETRY_SECONDS[min(entry['tries'], len(RETRY_SECONDS) - 1)]
            and not any(tag(h, 'JobId') == entry['id'] and tag(h, 'Repo') == entry['repo']
                        and t - h['LaunchTime'].timestamp() < HOST_SETTLED_SECONDS for h in hosts))


def with_room(repos, book, hosts, jobs, later=()):
    """The jobs of `jobs`, in order, that fit under the host and vCPU caps now, counting the launches under way. An
    estimate, so that few deliveries are sent in vain: decide() is what holds the caps. A lack of room is noted for the
    alarms, for these jobs and for `later` (jobs that may not be tried yet), but only when machines and launches fill it: a
    job whose tries have failed may fail again, and counts for the sending alone.
    Under a throttled budget the room reserved for the oldest job too large for it (waiting_for_group()) is not given to
    younger ones; that job itself comes last in the answer whenever its reservation needs decide() to make or renew it."""
    t = now().timestamp()
    used, real = collections.Counter(), collections.Counter()

    def count(counter, repo, size, vcpus):
        for scope in (repo, decision_scope(repo, repos[repo])):
            counter[scope, 'hosts'] += 1
            counter[scope, 'vcpus'] += vcpus
            counter[scope, size] += 1

    up = {(tag(h, 'Repo'), tag(h, 'JobId')) for h in hosts}
    taken = [(tag(h, 'Repo'), tag(h, 'Size'), host_vcpus(h, repos[tag(h, 'Repo')]), True) for h in hosts if tag(h, 'Repo') in repos]
    taken += [(e['repo'], e['size'], size_vcpus(repos[e['repo']], e['size']), not e['failures'])
              for key, e in book['jobs'].items() if key not in up and t - e['sent'] < SENT_SECONDS]
    for repo, size, vcpus, sure in taken:
        count(used, repo, size, vcpus)
        if sure:
            count(real, repo, size, vcpus)
    throttled, reserved, blocked = {}, {}, {}

    def room_for(e, counter):
        """(whether the job fits, whether its scope has no host left for a job of any size, whether a throttled budget
        is what holds it back)."""
        repo, size, cfg = e['repo'], e['size'], repos[e['repo']]
        scope, need, group = decision_scope(repo, cfg), size_vcpus(cfg, size), cfg.get('budget_group')
        if group and group not in throttled:
            throttled[group] = bool((read_bucket(group) or {}).get('throttled'))
            held = active_group_wait(group, repos) if throttled[group] else None
            if held:
                reserved[group] = ((int(held['created']['N']), int(held['job']['S'])), (held['repo']['S'], held['job']['S']),
                                   int(held['vcpus']['N']), int(held['expires']['N']))
        slow = bool(group and throttled[group] and size != PROD_SIZE)   # production does not wait for the budget
        most, vcpus = limits(cfg, slow) if group else (int(cfg['max']), cfg.get('max_vcpus'))
        room = (counter[repo, 'hosts'] < most and (vcpus is None or counter[repo, 'vcpus'] + need <= int(vcpus))
                and (size != KVM_SIZE or counter[repo, KVM_SIZE] < int(cfg.get('kvm_max') or 0))
                and (size != NESTED_SIZE or counter[repo, NESTED_SIZE] < int(cfg.get('nested_max') or 0)))
        budget_holds = False
        if room and slow:   # one host of any size may run alone, as in group_capacity_check()
            free = int(budget_groups()[group]['throttled_vcpus']) - counter[scope, 'vcpus']
            room = not counter[scope, 'hosts'] or need <= free
            first, owner, kept, _ = reserved.get(group, (None, None, 0, 0))
            if owner in book['jobs'] and owner != (repo, e['id']) and (e['born'], int(e['id'])) >= first:
                room = free - need >= kept
            budget_holds = not room
        full = counter[repo, 'hosts'] >= most and scope == f'repo:{repo}'
        if cfg.get('org_group'):
            # As group_capacity_check(): one place is kept for a production job while none runs.
            keep = int(bool(repos.get(PROD_REPO, {}).get('prod_group')) and size != PROD_SIZE and not counter[scope, PROD_SIZE])
            full = counter[scope, 'hosts'] >= DOLPHIN_GROUP_MAX_HOSTS - keep
            room = (room and not full and counter[scope, 'vcpus'] + need
                    <= DOLPHIN_GROUP_MAX_VCPUS - keep * (size_vcpus(repos[PROD_REPO], PROD_SIZE) if keep else 0))
        return room, full, budget_holds

    fits = []
    for e in jobs:
        room, _, budget_holds = room_for(e, used)
        if room:
            for counter in (used,) if e['failures'] else (used, real):
                count(counter, e['repo'], e['size'], size_vcpus(repos[e['repo']], e['size']))
            fits.append(e)
        elif budget_holds:
            group, age = repos[e['repo']]['budget_group'], (e['born'], int(e['id']))
            blocked[group] = min(blocked.get(group, (age, e)), (age, e), key=lambda b: b[0])
    sent = {id(e) for e in fits}
    for e in [e for e in [*jobs, *later] if id(e) not in sent]:
        room, full, _ = room_for(e, real)
        if not room and e['size'] not in LANES:
            note_full(decision_scope(e['repo'], repos[e['repo']]) if full else f"{e['repo']}/{e['size']}", book)
    for group, (age, e) in blocked.items():
        first, owner, _, expires = reserved.get(group, (None, None, 0, 0))
        if owner not in book['jobs'] or age < first or (owner == (e['repo'], e['id']) and expires - t < GROUP_WAIT_SECONDS / 2):
            fits.append(e)
    return fits


def deliver_open(repo, cfg, subnets, entry, busy, estimated=True):
    """deliver() for a job on the list, and what its answer means for the job's next try. `estimated`: with_room() saw room."""
    outcome, job = 'error', {'id': int(entry['id'])}
    try:
        result = deliver(repo, cfg, subnets, job, entry['size'], busy=busy)
        outcome = result.get('outcome') or ('not queued' if result.get('ignored') else 'skipped')
        return result
    except OutOfTime:
        outcome = 'out of time'
        raise
    finally:
        t, born = int(now().timestamp()), parse_time(job.get('created_at'))
        if born:
            entry = {**entry, 'born': int(born.timestamp())}
        if outcome in OPEN_GONE:
            delete_open(f"{repo}#{entry['id']}", WAITS)
        elif outcome == 'launched':
            save_entry({**entry, 'sent': t, 'tries': entry['tries'] + 1, 'failures': 0})
        elif outcome in ('cap', 'host taken'):
            # Not the job's doing: it may be tried again at once, unless the sweep's own estimate was what failed.
            save_entry({**entry, 'sent': 0, 'again': t + REFUSED_SECONDS if estimated and outcome == 'cap' else 0})
            if outcome == 'cap' and estimated and entry['size'] not in LANES:
                put_open(f"{FULL}{repo}/{entry['size']}", OPEN_SECONDS, at=t)
        elif outcome in ('failed', 'error', 'skipped', 'deferred', 'out of time'):
            # Nothing is under way for it: it takes no room in the sweep's estimate until it is sent again. One that only
            # waited too long for the decision lock may go sooner.
            wait = FAILED_SECONDS if outcome != 'out of time' else REFUSED_SECONDS if estimated else 0
            save_entry({**entry, 'sent': 0, 'failures': entry['failures'] + 1, 'failed': t, 'again': t + wait})
        # Any other answer (it has a machine or a launch under way, or waits its turn): after SENT_SECONDS.


def job_started(repos, subnets, repo, job):
    """GitHub's event that a job started. On another job's machine, that job may now be short of one: the first job in
    need is launched for here, at most one for each machine taken, and the sweep does any others."""
    host = str(job.get('runner_name') or '')
    if job.get('id') is None:
        return {'ignored': 'no job'}
    book = read_open(repos)
    note_start(repo, job['id'], host, book)
    if host in book['told'] or not host.startswith('i-'):
        return {'repo': repo, 'job': job['id'], 'started': host}
    hosts = live_hosts(repos)
    if not note_taken(book, [h for h in hosts if h['InstanceId'] == host]):   # its own, or this event came before
        return {'repo': repo, 'job': job['id'], 'started': host}
    print(f"{repo}: job {job['id']} started on {host}, launched for another job")
    jobs = [e for e in short_of_hosts(repos, book, hosts) if ready(e, book, hosts)]
    for entry in with_room(repos, book, hosts, jobs)[:1]:
        entry['sent'] = int(now().timestamp())
        save_entry(entry)
        return deliver_open(entry['repo'], repos[entry['repo']], subnets, entry, frozenset(taken_by_others(book, entry['id'])))
    return {'repo': repo, 'job': job['id'], 'started': host}


def confirm_open(repos, book, calls):
    """Ask GitHub about the jobs it has not said are queued for CONFIRM_SECONDS, the longest first, one round of calls a
    sweep: a start or a cancellation whose event was lost leaves the list, and its machine is noted. A job that a throttled
    budget's room is reserved for comes first, every minute: no event tells of its cancellation, and with_room() keeps the
    room from the others while it is on the list."""
    t, owners = int(now().timestamp()), set()
    for group in sorted({cfg['budget_group'] for cfg in repos.values() if cfg.get('budget_group')}):
        held = active_group_wait(group, repos)
        if held:
            owners.add((held['repo']['S'], held['job']['S']))
    old = sorted((e for key, e in book['jobs'].items() if t - e['seen'] >= (FAILED_SECONDS if key in owners else CONFIRM_SECONDS)),
                 key=lambda e: ((e['repo'], e['id']) not in owners, max(e['seen'], e['asked'])))
    tokens = {}
    for repo in sorted({e['repo'] for e in old}):
        try:
            tokens[repo] = repo_pat(repos[repo])
        except OutOfTime:
            return
        except Exception as error:
            print(f'{repo}: no token to confirm its open jobs with ({type(error).__name__})')

    def ask(entry):
        """GitHub's record, {} for none, or what went wrong. Only this runs in a thread: it changes nothing."""
        try:
            return github('GET', f"/repos/{entry['repo']}/actions/jobs/{entry['id']}", tokens[entry['repo']])
        except urllib.error.HTTPError as error:
            return {} if error.code in (404, 410) else str(error.code)
        except Exception as error:   # out of time too
            return type(error).__name__

    asked = [e for e in old if tokens.get(e['repo'])][:CONFIRM_CALLS]
    for entry, record in zip(asked, side_by_side(ask, asked)):
        repo = entry['repo']
        calls[repo] += 1
        if isinstance(record, str):
            print(f"{repo}: could not confirm that job {entry['id']} still waits ({record})")
            entry['asked'] = t   # the others come first next time
            save_entry(entry)
        elif record.get('status') == 'queued':
            born = parse_time(record.get('created_at'))
            entry.update(seen=t, born=int(born.timestamp()) if born else entry['born'])
            save_entry(entry)
        else:
            print(f"{repo}: job {entry['id']} is {record.get('status') or 'gone'}, which no event said; it leaves the list")
            if record.get('status') in STARTED:
                note_start(repo, entry['id'], record.get('runner_name'), book)
            else:
                delete_open(f"{repo}#{entry['id']}", WAITS)
                book['jobs'].pop((repo, entry['id']), None)


def sweep(repos, context):
    """Every minute: a machine for every open job that is short of one, as far as there is room."""
    if not listening():
        return {'open jobs': 'off'}
    seconds = context.get_remaining_time_in_millis() / 1000 if context else 110
    DEADLINE[0] = time.monotonic() + seconds - RESERVE_SECONDS
    sent, calls, hosts, failed = collections.Counter(), collections.Counter(), [], []
    for number in range(SWEEP_PASSES):
        if number:
            time.sleep(SWEEP_SECONDS)
        book, hosts = read_open(repos), live_hosts(repos)
        if not number:
            confirm_open(repos, book, calls)
        note_taken(book, hosts)
        short = short_of_hosts(repos, book, hosts)
        now_ready = [e for e in short if ready(e, book, hosts)]
        for entry in with_room(repos, book, hosts, now_ready, [e for e in short if e not in now_ready]):
            entry['sent'] = int(now().timestamp())
            save_entry(entry)
            try:
                lambda_client.invoke(FunctionName=os.environ['AWS_LAMBDA_FUNCTION_NAME'], InvocationType='Event', Payload=json.dumps(
                    {'repo': entry['repo'], 'action': 'retry', 'job': entry,
                     'busy': [h for h in taken_by_others(book, entry['id']) if any(i['InstanceId'] == h for i in hosts)]}))
                sent[repos[entry['repo']]['label']] += 1
            except OutOfTime:
                raise
            except Exception as error:   # the others still go
                failed.append(f"{entry['repo']}: could not hand on job {entry['id']} ({type(error).__name__}: {error})")
                print(failed[-1])
        if not number:
            publish_open(repos, book, short, sent, calls)
        if not short or out_of_time(SWEEP_SECONDS + LAUNCH_ATTEMPT_SECONDS):
            break
    live, t = {i['InstanceId'] for i in hosts}, now().timestamp()
    ended = [RAN + host for host, (_, at) in book['ran'].items() if host not in live and t - at > RAN_SECONDS]
    ended += [key for key, at in book['ended'].items() if t - at > ENDED_SECONDS]
    for key in ended[:PRUNED]:
        delete_open(key)
    print(f"sweep: {len(book['jobs'])} open jobs, {len(short)} short of a machine, {len(live)} live, sent {dict(sent)}, "
          f'{sum(calls.values())} GitHub calls')
    if failed:   # for the error alarm
        raise RuntimeError(f'the sweep could not hand on {len(failed)} jobs')
    return {'open': len(book['jobs']), 'sent': dict(sent)}


def publish_open(repos, book, short, sent, calls):
    """The tick's metrics, from the list. WaitingWithRoomSeconds: the longest wait of an open job, from when it was queued
    or, if later, there was last no room for it; a job with a machine on its way counts too, since another may take it. Only a
    job that GitHub lately said is queued counts, and not one that waits for its own lane."""
    t, waits = now().timestamp(), {}
    for e in book['jobs'].values():
        cfg = repos[e['repo']]
        seconds = t - max(e['created'], last_full(book, e['repo'], cfg, e['size']))
        if e['size'] not in LANES and t - e['seen'] < CONFIRM_SECONDS + 60:
            waits[cfg['label']] = max(waits.get(cfg['label'], (0, '')), (seconds, f"{e['repo']} job {e['id']}"))
    # More than one try lately that ended without a launch (every pool refused, it raised, it ran out of time at the decision
    # lock, the budget's bucket was busy, no token), or more than one machine that found no job. Not a job that only waits for room.
    unlaunched = [e for e in book['jobs'].values() if (e['failures'] > 1 and t - e['failed'] < CONFIRM_SECONDS) or (
        e['tries'] > 1 and e in short and t - last_full(book, e['repo'], repos[e['repo']], e['size']) >= 90)]
    data = [{'MetricName': 'PollerTicks', 'Value': 1, 'Unit': 'Count'}]
    for label in sorted({cfg['label'] for cfg in repos.values()}):
        seconds, job = waits.get(label, (0, ''))
        if seconds > CONFIRM_SECONDS:
            print(f'{job} has waited {seconds:.0f} s with room in the pool')
        of = lambda jobs: [e for e in jobs if repos[e['repo']]['label'] == label]
        for name, value, unit in (
                ('PollerLaunched', sent[label], 'Count'), ('OpenJobs', len(of(book['jobs'].values())), 'Count'),
                ('PollerQueuedUnlaunched', len(of(unlaunched)), 'Count'),
                ('WaitingWithRoomSeconds', max(0, seconds), 'Seconds')):
            data.append({'MetricName': name, 'Dimensions': [{'Name': 'Label', 'Value': label}], 'Value': value, 'Unit': unit})
    data += [{'MetricName': 'PollerGitHubCalls', 'Dimensions': [{'Name': 'Repo', 'Value': repo}], 'Value': calls[repo],
              'Unit': 'Count'} for repo in sorted(repos)]
    cloudwatch.put_metric_data(Namespace=METRIC_NAMESPACE, MetricData=data)


# The reconcile's search, when the list decides: every listed run, the one unread for the longest first, so that a round that
# runs out of time leaves the next one the rest and none waits longer than ceil(runs / runs a round reads) rounds. When
# each was read is kept in the budget table (runs/<repo>): {run id: [updated_at, read at, quiet, [Mac job, ...]]}. A quiet
# run (still queued, over QUIET_AGE old, unchanged, and nothing of ours in it) gives way to the others, but every
# QUIET_AFTER-th read is one of them. On 2026-12-22 about 70 of the 80 runs listed were quiet.
RUNS_PREFIX = 'runs/'
FIND_CALLS = 45                 # GitHub calls a repo and round
RESTS_SECONDS = 5 * 60          # a quiet run is read again after this
READERS = 8                     # runs read at once: at 2.5 s a call one after another, a round got through 2 to 6 of 65


def read_runs(repo):
    item = dynamodb.get_item(TableName=BUDGET_TABLE, Key={'group': {'S': RUNS_PREFIX + repo}}, ConsistentRead=True).get('Item')
    return json.loads(item['runs']['S']) if item else {}


def side_by_side(work, items):
    with concurrent.futures.ThreadPoolExecutor(READERS) as threads:
        return list(threads.map(work, items))


def find_open_jobs(repo, cfg, pat, book):
    """Read the repo's runs for what no event said: a queued job, or a start. Stops at its calls or the turn's time."""
    t = now().timestamp()
    try:
        runs = read_runs(repo)
    except OutOfTime:
        raise
    except Exception as error:
        print(f'{repo}: could not read when its runs were read ({type(error).__name__}); starting at the oldest')
        runs = {}
    budget, listed, ended, read = [FIND_CALLS], {}, [], set()
    try:
        for status in ('queued', 'in_progress'):
            complete = [False]
            for run in runs_oldest_first(repo, status, pat, budget, complete=complete):
                listed[str(run['id'])] = run, status
            ended.append(complete[0])
        rests = lambda i: listed[i][1] == 'queued' and i in runs and runs[i][2] and runs[i][0] == listed[i][0].get('updated_at')
        order = sorted(listed, key=lambda i: (runs[i][1] if i in runs else 0, run_key(listed[i][0])))
        busy, quiet = [i for i in order if not rests(i)], [i for i in order if rests(i) and t - runs[i][1] >= RESTS_SECONDS]
        merged = []
        while busy or quiet:
            merged += busy[:QUIET_AFTER] + quiet[:1]
            busy, quiet = busy[QUIET_AFTER:], quiet[1:]

        def jobs_of(run_id):
            """(the run's jobs; True: all of them, False: GitHub failed, None: the calls or the time ran out). Only this runs
            in a thread: it reads GitHub and changes nothing."""
            jobs, complete = [], [False]
            try:
                for job in pages(repo, f'/repos/{repo}/actions/runs/{run_id}/jobs?filter=latest', 'jobs', pat, budget, complete):
                    jobs.append(job)
            except OutOfTime:
                pass
            except Exception as error:   # the other runs are still read
                print(f'{repo}: could not read run {run_id} ({type(error).__name__})')
                return jobs, False
            return jobs, complete[0] or None

        while merged and budget[0] > 0 and not out_of_time():
            batch, merged = merged[:min(READERS, budget[0])], merged[min(READERS, budget[0]):]
            for run_id, (jobs, whole_run) in zip(batch, side_by_side(jobs_of, batch)):
                note_run(repo, cfg, book, runs, *listed[run_id], jobs, whole_run)
                if whole_run:
                    read.add(run_id)
    except OutOfTime as stop:
        print(f'{repo}: stopped reading runs at its time share, before {stop}')
    whole = ended == [True, True]
    if whole:
        runs = {i: r for i, r in runs.items() if i in listed}
    left = [i for i in listed if i not in read and not (i in runs and runs[i][2])]
    print(f"{repo}: read {len(read)} of {len(listed)} runs{'' if whole else ' listed so far'} in {FIND_CALLS - budget[0]} calls; "
          f'{len(left)} left for the next round')
    for i in runs:   # a queued Mac job does not start without its run leaving the queued list, so an old answer holds
        for labels, created in runs[i][3] if i in listed else []:
            note_mac_job({'labels': labels, 'created_at': created})
    if whole and repo.startswith(DOLPHIN_ORG + '/'):
        MAC['scanned'] = True
    try:
        with handoff():
            dynamodb.put_item(TableName=BUDGET_TABLE, Item={
                'group': {'S': RUNS_PREFIX + repo},
                'runs': {'S': json.dumps(dict(sorted(runs.items(), key=lambda kv: -kv[1][1])[:QUIET_MAX_RUNS]),
                                         separators=(',', ':'))}})
    except Exception as error:
        print(f'{repo}: could not store when its runs were read ({type(error).__name__})')


def note_run(repo, cfg, book, runs, run, status, jobs, whole):
    """What one run's jobs say that no event did. A run that GitHub failed to give goes behind the others too; one that the
    round had no calls or time left for (`whole` is None) keeps its place, first in the next round."""
    t, ours, macs = int(now().timestamp()), False, {}
    before = runs.get(str(run['id']))
    for job in jobs:
        key, state, host = (repo, str(job.get('id'))), job.get('status'), str(job.get('runner_name') or '')
        size = job_size(cfg, job.get('labels'))
        if state == 'queued' and size:
            ours = True
            created = parse_time(job.get('created_at'))
            born = int(created.timestamp()) if created else t
            # Its wait began after the run was last read, when it was not queued yet. A run not read before may have been held
            # as a whole (an approval, its concurrency group) and is in no list until its release, which `updated_at` tells.
            # And not a day ago, as it is queued now.
            moved = parse_time(run.get('updated_at'))
            began = max(born, before[1] if before else int(moved.timestamp()) if moved else 0)
            entry = {**new_entry(repo, job['id'], size, began if t - began < OPEN_SECONDS else t), 'born': born}
            if key not in book['jobs'] and save_entry(entry, new=True):
                book['jobs'][key] = entry
                if t - entry['created'] >= SENT_SECONDS:
                    print(f"{repo}: job {job['id']}, queued for {t - entry['created']} s, was not on the list")
        elif state == 'queued' and any(str(l).lower() == 'macos' for l in job.get('labels') or []):
            label, mac = mac_label_set(job['labels']), (job['labels'], job.get('created_at'))
            macs[label] = min(macs.get(label, mac), mac, key=lambda m: m[1] or '')
        elif state == 'in_progress' and host.startswith('i-'):
            ours = True
            if key in book['jobs'] or host not in book['ran']:
                note_start(repo, job['id'], host, book)
        elif state == 'completed' and key in book['jobs']:
            note_start(repo, job['id'], host, book)
    if whole is None:
        return
    quiet = whole and status == 'queued' and not ours and queued_age(
        {'created_at': run.get('run_started_at') or run.get('created_at')}) >= QUIET_AGE
    runs[str(run['id'])] = [run.get('updated_at'), t, int(quiet), list(macs.values()) if whole or not before else before[3]]


def reconcile_open(repo, cfg, pat, result):
    """The reconcile's second half when the list decides: complete the list, and say how long its jobs have waited."""
    repos = config()[0]
    book, turn_end = read_open(repos), DEADLINE[0]
    if turn_end != float('inf'):   # the reading stops in time for what comes after it
        DEADLINE[0] = turn_end - min(8.0, (turn_end - time.monotonic()) / 3)
    try:
        find_open_jobs(repo, cfg, pat, book)
    finally:
        DEADLINE[0] = turn_end
    hosts = live_hosts(repos)
    t = now().timestamp()
    for e in book['jobs'].values():   # one just sent has no machine yet: it counts
        e['sent'] = 0
    waits = [(t - e['created'], e['size'], t - last_full(book, repo, cfg, e['size']) < 150) for e in short_of_hosts(repos, book, hosts) if e['repo'] == repo]
    result['label'] = cfg['label']
    result['oldest_queued_s'] = int(max([s for s, _, _ in waits], default=0))
    result['oldest_uncapped_lq_s'] = int(max([s for s, size, full in waits if size == 'lq' and not full], default=0))
    reruns = reconcile_reruns(repo, cfg)
    if reruns:
        result['reruns'] = reruns
        print(f'{repo}: spot reruns {reruns}')
    return result
