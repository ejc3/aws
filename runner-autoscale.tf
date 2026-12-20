# GitHub Actions Runner Auto-scaling
# Launches spot instances when jobs are queued, stops when idle

locals {
  # Runner pool size, one cap per architecture. The webhook Lambda enforces it, the reuse
  # Lambda checks it before asking for a claim, and the cleanup Lambda bounds its queue scan
  # and its per-poll launch count by it. All three get it from this map (MAX_RUNNERS_ARM64,
  # MAX_RUNNERS_X86_64), so they cannot disagree about how large a pool is. too-many-runners
  # (cost-alerts.tf) alarms above the sum.
  #
  # The caps differ because the demand does. An ejc3/fcvm PR whose files reach the VM matrix
  # runs four arm64 jobs and one x64 job, and every merge to main runs the matrix again. At
  # four arm64 runners the arm64 pool served one PR at a time, and on 2026-10-24 PR runs
  # waited 3+ hours behind each other and behind main. Eight runs two PRs' arm64 jobs at
  # once. A larger cap runs the same jobs sooner; it does not add jobs, so the cost per job
  # is unchanged and only the peak concurrency rises.
  #
  # Each pool can hold LAUNCH_HEADROOM (2) more instances than its cap, so the spot vCPU
  # these can take in the primary runner region is (8 + 2) x 64 for arm64 (c7gd, m7gd and
  # r7gd.metal are all 64 vCPU) plus (4 + 2) x 96 for x86 (128 when m6id.metal is the type
  # that launched). That shares the Standard spot quota with the parallel boxes (ohio-pbox.tf).
  # Launches fall back to us-west-1 when Ohio refuses (runner_regions), where the same pools
  # can take 640 + 576 to 768 = 1,216 to 1,408 vCPU of that region's Standard spot quota
  # (1,600 vCPU granted on 2026-12-04 of the 3,072 app_runner_spot_quota asks for), which the app
  # runners share and can fill at their peaks. A full fallback then leaves them less while it lasts.
  runner_max_by_arch = {
    arm64  = 8
    x86_64 = 4
  }

  # Instances each pool may hold above its cap while replacements boot and finished hosts are
  # reaped. The webhook Lambda reads it as LAUNCH_HEADROOM, and too-many-runners (cost-alerts.tf)
  # alarms only above cap plus headroom, the most the launcher will ever hold.
  runner_launch_headroom = 2

  # MiB/s at which EBS fills a new runner's root volume from its AMI snapshot (provisioned
  # rate for volume initialization, 100 to 300), or 0 to leave it lazily loaded. The webhook
  # Lambda passes it in the launch's block device mapping as VolumeInitializationRate.
  #
  # Lazily loaded, each block comes from S3 on its first read. The x64 AMI snapshot holds
  # 92 GiB of data, including podman image layers that the first host-root test reads: those
  # reads ran at about 10 ms each and 4 to 6 MB/s with the volume 87 to 98% busy, and the first
  # podman image export of every fresh x64 Host-Root job took about 107 s (median) against 3 to
  # 8 s on arm64, so tests started together timed out together. At 200 MiB/s the 92 GiB is
  # written in about 8 minutes from launch; the first job starts about 5 minutes after launch
  # and reaches that export about 24 minutes later. The volume is usable throughout, so
  # registration does not wait for it.
  #
  # Billing is per GiB of snapshot data, once per volume: 0.0024 USD from 100 to 200 MiB/s and
  # 0.0036 USD from 201 to 300 in us-east-2, so 200 MiB/s is the fastest rate of the cheaper
  # tier and costs about 0.22 USD per x64 launch. arm64 stays at 0: its exports take 3 to 8 s.
  runner_root_volume_initialization_rate = {
    arm64  = 0
    x86_64 = 200
  }
  runner_registration_table_name = "github-runner-registration"
}

# Bootstrap and cleanup need one atomic answer to "may this instance start the
# runner service?". A conditional create on the instance ARN gives that answer:
# user data creates `registered`, or cleanup creates `reaping`, but never both.
# EC2 tags and GitHub's offset-paginated roster cannot provide that exclusion.
resource "aws_dynamodb_table" "runner_registration" {
  count        = var.enable_github_runner ? 1 : 0
  name         = local.runner_registration_table_name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "InstanceArn"

  # An absent row is how cleanup recognises a box that never registered, so
  # deleting this table (a rename, a hash_key change, an import mistake,
  # `enable_github_runner = false` while runners are live) removes the
  # registration evidence of every running instance at once. Nothing is reaped
  # for it - the lease phase holds an instance whose runner GitHub still lists
  # or whose RunnerSeenAt stamp is set - but every new boot then fails closed
  # and the fleet stops taking work. Tearing the fleet down deliberately means
  # setting this to false in its own apply first.
  deletion_protection_enabled = true

  attribute {
    name = "InstanceArn"
    type = "S"
  }

  tags = {
    Name = local.runner_registration_table_name
  }
}

# ============================================
# Lambda Function for Webhook Handler
# ============================================

data "archive_file" "runner_webhook" {
  type        = "zip"
  output_path = "${path.module}/.terraform/runner-webhook.zip"

  source {
    content  = <<-EOF
      import json
      import boto3
      import os
      import hmac
      import hashlib
      import base64
      import zlib
      import re
      import time
      import urllib.request
      from botocore.config import Config
      from datetime import datetime, timezone, timedelta

      # ------------------------------------------------------------------ runner regions
      # The control plane (SSM, DynamoDB, these Lambdas) never moves. The RUNNERS can: RUNNER_REGIONS is the ordered list
      # of regions they may run in, the PRIMARY first: a launch tries every pool there before the next region's (the
      # webhook's launch_runner). Hosts in every listed region are counted, reused and reaped. One region (the
      # default) behaves exactly as before: every call passes straight through to that region's client.
      CONTROL_REGION = 'us-west-1'
      RUNNER_REGIONS = json.loads(os.environ.get('RUNNER_REGIONS') or '["us-west-1"]')
      PRIMARY_REGION = RUNNER_REGIONS[0]

      class RegionalEC2:
          """EC2 across the runner regions behind the client calls the rest of this file already makes.

          Reads fan out to every region. A call about one instance goes to the region that owns it, learned from any
          read or launch and remembered; an instance never seen is looked for before it is written. Image lookups
          use the primary region.
          """
          NOT_FOUND = ('InvalidInstanceID.NotFound', 'InvalidInstanceID.Malformed')

          def __init__(self, regions, also=(), config=None):
              self.regions = list(regions)
              self.primary = self.regions[0]
              # `also` are regions that are never READ as part of the fleet but may still be written to: the AMI
              # builders always run in us-west-1, whichever regions the runners are in.
              self.clients = {region: boto3.client('ec2', region_name=region, **({'config': config} if config else {})) for region in dict.fromkeys(self.regions + list(also))}
              self.owner = {}

          def region_of(self, instance_id):
              return self.owner.get(instance_id, self.primary)

          def _learn(self, region, response):
              for reservation in response.get('Reservations', []):
                  for instance in reservation.get('Instances', []):
                      # a malformed record (no id) is the caller's to reject, never a crash here
                      if isinstance(instance, dict) and instance.get('InstanceId'):
                          self.owner[instance['InstanceId']] = region

          @staticmethod
          def _code(error):
              response = getattr(error, 'response', None)
              return response.get('Error', {}).get('Code') if isinstance(response, dict) else None

          def describe_instances(self, **kwargs):
              if len(self.regions) == 1:
                  response = self.clients[self.primary].describe_instances(**kwargs)
                  self._learn(self.primary, response)
                  return response
              reservations, missing = [], None
              for region in self.regions:
                  try:
                      response = self.clients[region].describe_instances(**kwargs)
                  except Exception as error:
                      # asking for an id that lives in the other region is not an error, unless NO region has it
                      if kwargs.get('InstanceIds') and self._code(error) in self.NOT_FOUND:
                          missing = error
                          continue
                      raise
                  self._learn(region, response)
                  reservations.extend(response.get('Reservations', []))
              if not reservations and missing is not None:
                  raise missing
              return {'Reservations': reservations}

          def _by_region(self, instance_ids):
              groups = {}
              for instance_id in instance_ids:
                  groups.setdefault(self.region_of(instance_id), []).append(instance_id)
              return groups

          def _locate(self, instance_ids):
              if len(self.regions) > 1 and any(i not in self.owner for i in instance_ids):
                  try:
                      self.describe_instances(InstanceIds=[i for i in instance_ids if i not in self.owner])
                  except Exception:
                      pass

          def create_tags(self, Resources, Tags, **kwargs):
              self._locate(Resources)
              response = None
              for region, ids in self._by_region(Resources).items():
                  response = self.clients[region].create_tags(Resources=ids, Tags=Tags, **kwargs)
              return response

          def terminate_instances(self, InstanceIds, runner_reason=None, **kwargs):
              self._locate(InstanceIds)
              response = None
              for region, ids in self._by_region(InstanceIds).items():
                  response = self.clients[region].terminate_instances(InstanceIds=ids, **kwargs)
                  changes = response.get('TerminatingInstances') if isinstance(response, dict) else None
                  if runner_reason and isinstance(changes, list):
                      # An idempotent repeat can succeed after somebody else has ended the host.
                      for change in changes:
                          match change:
                              case {'InstanceId': instance_id, 'PreviousState': {'Name': previous}, 'CurrentState': {'Name': current}}:
                                  if (instance_id in ids and previous in ('pending', 'running', 'stopping', 'stopped')
                                          and current in ('shutting-down', 'terminated')):
                                      print(json.dumps({'event': 'runner_termination_accepted', 'instance_id': instance_id,
                                                        'region': region, 'reason': runner_reason}))
              return response

          def __getattr__(self, name):
              return getattr(self.clients[self.primary], name)

      ec2 = RegionalEC2(RUNNER_REGIONS)
      # The launch's own calls (the AMI lookup and RunInstances), one client per runner
      # region, with botocore's own retries off. A spot pool with no capacity answers
      # InsufficientInstanceCapacity, and the default client retried that same pool
      # four times with backoff ("reached max retries: 4"): on 2026-09-13 one exhausted
      # pool cost 7 to 15 seconds, and two or three of them ran invocations into the
      # 30-second timeout while this function's one execution was held and the
      # deliveries arriving meanwhile were throttled. The launcher moves on to the next
      # pool itself.
      #
      # Bounded as well, so one call fits LAUNCH_CALL_SECONDS: the launcher starts a call
      # only while that much of the invocation, and LAUNCH_FINISH_SECONDS after it, is
      # left. In the webhook's log on 2026-11-12 an Ohio refusal took about 1.0 second and
      # a launch with its credential about 2.7, so 6 seconds is more than twice a whole
      # launch. An answer that has not come by then is an unknown outcome:
      # spot moves on to the next pool, as for any refusal, and on-demand stops. After
      # the last call: the credential, and at most one REFUSAL_MEMORY_CLIENT write.
      LAUNCH_CLIENT = Config(connect_timeout=2, read_timeout=6, retries={'total_max_attempts': 1})
      LAUNCH_CALL_SECONDS = 8
      LAUNCH_FINISH_SECONDS = 3
      launch_ec2 = {region: boto3.client('ec2', region_name=region, config=LAUNCH_CLIENT)
                    for region in RUNNER_REGIONS}
      ssm = boto3.client('ssm', region_name='us-west-1')
      dynamodb = boto3.client('dynamodb', region_name='us-west-1')
      # The refusal memory's own client (remembered_refusals): one attempt, 1 second to
      # connect and 1 to answer, so no call to it takes more than about 2 seconds. The
      # first call that fails turns it off for the rest of the invocation
      # (refusal_memory_state), so an unreachable table costs one such call per
      # invocation, not one per refusal; it never blocks a launch.
      REFUSAL_MEMORY_CLIENT = Config(connect_timeout=1, read_timeout=1, retries={'total_max_attempts': 1})
      refusal_memory = boto3.client('dynamodb', region_name='us-west-1', config=REFUSAL_MEMORY_CLIENT)
      # Set when a refusal-memory call fails; handler() clears it at the start of every
      # invocation, since a warm container keeps module state between invocations.
      refusal_memory_state = {'failed': False}
      lambda_client = boto3.client('lambda', region_name='us-west-1')

      REPO = 'ejc3/fcvm'

      # An instance younger than this counts toward the cap even though GitHub has
      # no registration for it yet. A *.metal instance spends several minutes in
      # hardware POST before user_data starts, and it only registers after that
      # script installs and configures the runner. The cleanup Lambda already
      # treats "younger than 10 minutes" as still-setting-up; 15 is that window
      # plus one 5-minute poll interval, so the two Lambdas can never disagree
      # about the same instance. Without the window a booting instance would be
      # invisible and every poll would launch another one on top of it.
      BOOT_GRACE_MINUTES = 15

      # Ceiling on non-terminated instances per architecture, regardless of health.
      # Health filtering is what lets scale-up step over a wedged runner, but if the
      # health signal is ever wrong in the "nothing is healthy" direction it would
      # launch metal spot instances without limit. Two spare slots absorb a poll's
      # worth of reaping lag and cap the blast radius of a bad signal at two extra
      # instances per architecture.
      LAUNCH_HEADROOM = int(os.environ.get('LAUNCH_HEADROOM', '2'))

      # A host whose runner exits cleanly after a job waits for its next
      # registration credential for the same 180 seconds user data gives a first
      # boot (fcvm-runner-job next). The controller hands one over only while
      # REUSE_WINDOW_SECONDS have not passed since the job's completed_at, and
      # only with CLAIM_MARGIN_SECONDS of that still to go. The host starts
      # waiting after its job completed, so no credential is written after it
      # stopped looking: the latest is written 90 seconds after completed_at,
      # against a wait that ends no sooner than 180 seconds after it.
      REUSE_WINDOW_SECONDS = 120
      CLAIM_MARGIN_SECONDS = 30
      # A claimed host counts toward the cap as starting for this long, like a
      # booting instance, so the next queued event does not launch metal for the
      # job a warm host is about to register for.
      CLAIM_GRACE_MINUTES = 5
      # Kept in step with MAX_INSTANCE_AGE_HOURS in the cleanup Lambda: a host past
      # the soft cap drains and is never handed another job.
      MAX_REUSE_AGE_HOURS = 12
      # The protocol tag on hosts whose user data registers again after a job.
      STREAM_PROTOCOL = 'ddb-v2'
      # Only a job that succeeded hands its host on. A failed job is the likeliest
      # to leave leaked VMs, D-state processes or a full disk behind: before
      # --ephemeral one bad host, runner-i-0ea78b39da373fcca on 2026-08-06, failed
      # every job it picked up. A fresh host for the job after a failure is the
      # cheaper mistake. A host whose job ended any other way gets no credential
      # and powers off when its wait ends.
      REUSABLE_CONCLUSIONS = ('success',)
      # Only a host whose finished job ran this repository's own main is offered another job (#1102).
      # A job from a pull request, or from any other branch, ran code nobody has reviewed, with
      # passwordless sudo, on a host whose /mnt/fcvm-btrfs, ~/.cargo and ~/.rustup the next job
      # inherits; the next one may hold contents: write (kernels.yml) or an environment's secrets.
      # Such a host powers itself off when its wait ends, so every job after it starts clean.
      TRUSTED_RUN_EVENTS = ('push', 'schedule', 'workflow_dispatch')
      TRUSTED_BRANCH = 'main'
      # The completed handler has no queue view of its own. It asks GitHub for at
      # most this long, and a look it did not finish hands out nothing.
      QUEUE_CHECK_BUDGET_SECONDS = 8
      # github-runner-webhook-front forwards verified GitHub deliveries through this
      # alias of this function, and IAM lets only the front invoke it. Whatever an
      # event arriving through it says, it is a public delivery: no launch_count, no
      # claim_only. The controller's own invokes - the cleanup poll and
      # github-runner-reuse - use the unqualified function and keep their trust.
      DELIVERY_ALIAS = 'delivery'

      def get_user_data():
          """Fetch user_data from SSM Parameter Store"""
          param_name = os.environ.get('USER_DATA_PARAM', '/github-runner/user-data')
          resp = ssm.get_parameter(Name=param_name)
          return resp['Parameter']['Value']

      def user_data_protocol(user_data):
          """Identify the exact fetched script, never a separately read version.

          During controller-first rollout the old script still reads its PAT.
          Mint an instance-bound token only for the broker script, and never tag
          legacy scripts as if they claimed DynamoDB registration. This keeps an
          additive controller rollout compatible without a job-host PAT fallback.
          """
          try:
              packed = base64.b64decode(user_data, validate=True)
              if len(packed) > 65536:
                  raise ValueError('oversize')
              if packed.startswith(b'\x1f\x8b'):
                  decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
                  unpacked = decoder.decompress(packed, 262145)
                  if len(unpacked) > 262144 or not decoder.eof or decoder.unused_data:
                      raise ValueError('invalid compressed document')
              else:
                  unpacked = packed
              script = unpacked.decode('utf-8')
              if not script.startswith('#!/bin/bash\n'):
                  raise ValueError('not a runner script')
          except (ValueError, TypeError, UnicodeError, zlib.error):
              raise RuntimeError('Invalid runner user-data document; refusing to launch') from None
          broker = '\nBOOTSTRAP_PARAM="/github-runner/bootstrap/$INSTANCE_ID"\n' in script
          claims = any(line.lstrip().startswith('REGISTRATION_TABLE=') for line in script.splitlines())
          if broker and not claims:
              raise RuntimeError('Broker user data must claim registration; refusing to launch')
          # The next-job unit is what makes a host register again after a job, so
          # only a document carrying it is tagged, and reused, as STREAM_PROTOCOL.
          stream = broker and 'ExecStart=/usr/local/sbin/fcvm-runner-job next' in script.splitlines()
          return broker, claims, stream

      def get_latest_runner_ami(arch='arm64', region=None):
          """The newest available runner AMI for arch in region (the primary by default), or None.

          Looked up in the region that will launch it: an AMI id is regional, and
          ami-replicator copies the images fcvm publishes in us-west-1 to Ohio.
          """
          response = launch_ec2[region or PRIMARY_REGION].describe_images(
              Owners=['self'],
              Filters=[
                  {'Name': 'tag:Purpose', 'Values': ['github-runner']},
                  {'Name': 'state', 'Values': ['available']},
                  {'Name': 'architecture', 'Values': [arch]}
              ]
          )
          if not response['Images']:
              return None
          # Sort by creation date, newest first
          images = sorted(response['Images'], key=lambda x: x['CreationDate'], reverse=True)
          return images[0]['ImageId']

      def verify_signature(payload, signature, secret):
          if not secret:
              return False  # Fail closed: no secret configured means reject, never accept
          expected = 'sha256=' + hmac.new(
              secret.encode(), payload.encode(), hashlib.sha256
          ).hexdigest()
          return hmac.compare_digest(expected, signature)

      def github_get(pat, url):
          """GET a GitHub API endpoint and return parsed JSON. Raises on failure."""
          req = urllib.request.Request(url, headers={
              'Authorization': f'token {pat}',
              'Accept': 'application/vnd.github.v3+json'
          })
          with urllib.request.urlopen(req, timeout=5) as resp:
              return json.loads(resp.read())

      def get_github_pat():
          """Read the runner PAT from SSM; None when unset or still the placeholder"""
          try:
              resp = ssm.get_parameter(Name='/github-runner/pat', WithDecryption=True)
              pat = resp['Parameter']['Value']
              if pat and pat != 'placeholder':
                  return pat
          except Exception as e:
              print(f'SSM get_parameter failed: {e}')
          return None

      class RunnerBootstrapError(Exception):
          """EC2 accepted a launch but its one-host credential could not be brokered."""

      class OnDemandCapacityUnavailable(Exception):
          """Every on-demand pool definitively refused the launch for capacity or quota."""

      ON_DEMAND_CAPACITY_REFUSALS = {'InsufficientInstanceCapacity', 'VcpuLimitExceeded', 'InstanceLimitExceeded'}

      def get_registration_token():
          """The reusable PAT stays in this controller, never on the job host."""
          pat = get_github_pat()
          if not pat:
              raise RuntimeError('No usable runner-controller PAT; refusing to launch')
          req = urllib.request.Request(
              f'https://api.github.com/repos/{REPO}/actions/runners/registration-token',
              data=b'{}', method='POST', headers={
                  'Authorization': f'token {pat}',
                  'Accept': 'application/vnd.github+json',
                  'Content-Type': 'application/json',
              })
          with urllib.request.urlopen(req, timeout=5) as resp:
              body = resp.read(16385)
          if len(body) > 16384:
              raise RuntimeError('GitHub returned an oversized registration response')
          payload = json.loads(body)
          if not isinstance(payload, dict):
              raise RuntimeError('GitHub returned an invalid registration response')
          token = payload.get('token')
          try:
              expires = datetime.fromisoformat(payload['expires_at'].replace('Z', '+00:00'))
              now = datetime.now(timezone.utc)
              # GitHub documents a one-hour token. Reject unexpected lifetimes
              # rather than turning this boundary into a durable credential.
              usable = now + timedelta(minutes=20) < expires <= now + timedelta(minutes=65)
          except (AttributeError, KeyError, TypeError, ValueError):
              usable = False
          if not isinstance(token, str) or not token.strip() or len(token) > 4096 or not usable:
              raise RuntimeError('GitHub returned no usable registration credential')
          return token, expires.astimezone(timezone.utc)

      def broker_registration_token(instance_id, token, expires):
          """Create only after launch so IAM can bind consumption to that instance."""
          account = os.environ['RUNNER_ACCOUNT_ID']
          ssm.put_parameter(
              Name=f'/github-runner/bootstrap/{instance_id}',
              Description='One-host GitHub registration credential; expires at GitHub after one hour',
              Type='SecureString', Value=token, Overwrite=False,
              Tags=[
                  {'Key': 'Role', 'Value': 'github-runner'},
                  {'Key': 'InstanceArn', 'Value': f'arn:aws:ec2:{ec2.region_of(instance_id)}:{account}:instance/{instance_id}'},
                  {'Key': 'CredentialExpiresAt', 'Value': expires.isoformat()},
              ])

      # Same two bounds as the cleanup Lambda's roster read, for the same reason.
      ROSTER_PAGE_LIMIT = 10
      ROSTER_PAGE_SIZE = 100

      def get_online_runners():
          """Runners GitHub can currently reach, as {name: busy}, or None if that is unknown.

          None is deliberately distinct from the empty set: it means GitHub could
          not be asked, and callers must fall back to counting instances instead of
          concluding that every instance is dead.

          A read that came back INCOMPLETE is unknown too. One page was taken as
          the whole roster, so an online runner past the page boundary counted as
          absent, `counted` fell below the cap and the launcher added metal to a
          pool that was already full. GitHub reports total_count beside the page,
          so short is detectable rather than silently partial - and a page that
          omits it, or carries it in a shape that cannot be compared, is a read
          whose completeness cannot be checked at all, which is unknown too.

          A record with no usable name or status makes the answer unknown, and
          does so inside the try. The set comprehension that read r['name']
          used to sit outside it, so one malformed entry took KeyError out of
          get_capacity and out of the handler, and nothing was launched - and
          GitHub delivers a workflow_job event once, without redelivery. It was
          then skipped instead, which took the runner it described out of the
          count.
          """
          pat = get_github_pat()
          if not pat:
              print('No usable PAT in SSM; runner health is unknown')
              return None
          online = {}
          seen_names = set()
          collected = 0
          total = None
          try:
              for page in range(1, ROSTER_PAGE_LIMIT + 1):
                  data = github_get(pat, f'https://api.github.com/repos/{REPO}/actions/runners?per_page={ROSTER_PAGE_SIZE}&page={page}')
                  batch = data.get('runners')
                  if not isinstance(batch, list):
                      print('Runner list carries no runners array; runner health is unknown')
                      return None
                  # total_count has to be an integer the check can compare, has
                  # to be the same on every page (a count that moved between
                  # pages is a roster that changed under the read), and has to
                  # be at least what the pages hold.
                  reported = data.get('total_count')
                  if (not isinstance(reported, int) or isinstance(reported, bool)
                          or reported < 0):
                      print(f'Runner list reports total_count={reported!r}, which cannot be '
                            f'compared with the pages read; runner health is unknown')
                      return None
                  if total is None:
                      total = reported
                  elif reported != total:
                      print(f'Runner list total_count changed from {total} to {reported} '
                            f'between pages; runner health is unknown')
                      return None
                  if collected + len(batch) > total:
                      print(f'Runner list holds more records than its total_count={total}; '
                            f'runner health is unknown')
                      return None
                  # A record without a usable name or status makes the whole answer
                  # unknown. Skipped, it is an online runner the cap cannot see: a
                  # full pool of four reads as three, `counted` falls below the cap,
                  # and metal is launched into it - the expensive mistake
                  # get_capacity() is written to fail away from. A missing status is
                  # not "offline" for the same reason; it is a field GitHub did not
                  # send. Unknown health degrades to the instance count.
                  #
                  # A name that repeats is the same answer: offset pagination can
                  # hand the same record out twice when a registration moves
                  # across a page boundary mid-read, and the runner it displaced
                  # is then missing from a read that still adds up to total_count.
                  for r in batch:
                      name = r.get('name') if isinstance(r, dict) else None
                      if (not isinstance(name, str) or not name.strip()
                              or not isinstance(r.get('status'), str)):
                          print('Runner list has a record with no usable name or status; '
                                'runner health is unknown')
                          return None
                      if name in seen_names:
                          print(f'Runner list repeats {name!r}; runner health is unknown')
                          return None
                      seen_names.add(name)
                      if r['status'] == 'online':
                          online[name] = r.get('busy')
                  collected += len(batch)
                  # Reaching total_count ends the read. A roster of exactly
                  # ROSTER_PAGE_LIMIT full pages otherwise fell out of the loop
                  # into the else below and was reported as unknown, on a read
                  # that had come back complete.
                  if collected == total:
                      break
                  if len(batch) < ROSTER_PAGE_SIZE:
                      break
              else:
                  print(f'Runner list runs past {ROSTER_PAGE_LIMIT} pages; runner health is unknown')
                  return None
          except Exception as e:
              print(f'Failed to list GitHub runners: {e}')
              return None
          if total is None or collected < total:
              print(f'Runner list came back with {collected} of the {total} GitHub reports; '
                    f'runner health is unknown')
              return None
          return online

      def get_online_runner_names():
          """Names of the runners get_online_runners() found online, or None."""
          runners = get_online_runners()
          return None if runners is None else set(runners)

      def get_capacity(arch, market=None):
          """Count runner instances for arch that can actually take work.

          `market` 'on-demand' counts only the hosts launched on-demand (tag Market),
          the ones that can take a job asking for the on-demand label.

          The cap has to be held by runners GitHub can hand a job to, not by EC2
          instances that merely exist. On 2026-08-07 two wedged ARM instances stayed
          'running' to EC2 and held 2 of the 4 ARM slots for 3.5 hours while CI
          queued. An instance counts when GitHub has it registered and online, or
          when it is still inside BOOT_GRACE_MINUTES and no registration is due yet.

          The boot-grace boundary is also the stalled-launch boundary: a launch
          still pending past STARTUP_TIMEOUT_MINUTES (== BOOT_GRACE_MINUTES) is a
          husk, not a runner - on 2026-08-07 three doomed c5d.metal launches sat
          pending while the old instance count answered "Max x86_64 runners (4)
          reached" until AWS terminated them at 20:31. Such an instance is neither
          online nor inside the grace window, so it stops counting here at exactly
          the moment the cleanup Lambda becomes willing to reap it.

          A warm STREAM_PROTOCOL host between jobs has no registration at all,
          so its row answers for it: claimed for a job inside CLAIM_GRACE_MINUTES
          counts as starting, and a reuse window with CLAIM_MARGIN_SECONDS left
          and no claim lists it under `available`, uncounted, for a queued job
          to claim. `idle` is the online runners GitHub reports holding no job.
          """
          filters = [
              {'Name': 'tag:Role', 'Values': ['github-runner']},
              {'Name': 'instance-state-name', 'Values': ['pending', 'running']}
          ]
          if arch:
              name_value = f'github-runner-{arch}'
              filters.append({'Name': 'tag:Name', 'Values': [name_value]})
          if market == 'on-demand':
              filters.append({'Name': 'tag:Market', 'Values': ['on-demand']})
          response = ec2.describe_instances(Filters=filters)
          instances = [i for r in response['Reservations'] for i in r['Instances']]
          if not instances:
              # Nothing to classify, so don't spend a GitHub call on it. This is the
              # cold-start case, which is also the one that must answer fastest.
              return {'counted': 0, 'instances': 0, 'online': 0, 'booting': 0, 'idle': 0,
                      'available': [], 'degraded': False}

          online_runners = get_online_runners()
          if online_runners is None:
              # Health is unknown, so degrade to the pre-2026-08-07 instance count.
              # Over-counting only delays CI and self-heals on the next poll;
              # under-counting launches metal spot instances on data we could not
              # verify. Fail toward the cheaper mistake.
              return {'counted': len(instances), 'instances': len(instances),
                      'online': 0, 'booting': 0, 'idle': 0, 'available': [], 'degraded': True}

          now = datetime.now(timezone.utc)
          now_epoch = int(now.timestamp())
          online = booting = idle = claimed = 0
          available, on_demand_available = [], []
          for inst in instances:
              name = f'runner-{inst["InstanceId"]}'
              if name in online_runners:
                  online += 1
                  if online_runners[name] is False:
                      idle += 1
              elif now - inst['LaunchTime'] < timedelta(minutes=BOOT_GRACE_MINUTES):
                  booting += 1
              elif get_tag(inst, 'RunnerRegistrationProtocol') == STREAM_PROTOCOL:
                  row = read_stream_row(inst['InstanceId'])
                  if row is None:
                      continue
                  if row['claimed_at'] is not None:
                      if now_epoch - row['claimed_at'] < CLAIM_GRACE_MINUTES * 60:
                          claimed += 1
                  elif (row['available_until'] is not None
                        and row['available_until'] >= now_epoch + CLAIM_MARGIN_SECONDS
                        and now - inst['LaunchTime'] < timedelta(hours=MAX_REUSE_AGE_HOURS)):
                      available.append(inst['InstanceId'])
                      if get_tag(inst, 'Market') == 'on-demand':
                          on_demand_available.append(inst['InstanceId'])
          return {'counted': online + booting + claimed, 'instances': len(instances),
                  'online': online, 'booting': booting + claimed, 'idle': idle,
                  'available': available, 'on_demand_available': on_demand_available, 'degraded': False}

      def emit_decision(arch, queued_jobs, capacity, max_runners, decision, detail):
          """One CloudWatch Embedded Metric Format line per scale-up decision.

          The only evidence that scale-up was gated for 3.5 hours on 2026-08-07 was
          an unstructured log line nobody was watching. EMF makes this line both
          greppable in Logs Insights and a real metric, with no PutMetricData call
          and no extra IAM.
          """
          # Work is queued and this decision refused to add capacity for it.
          #
          # Deliberately NOT gated on counted < max_runners, which is what this
          # started as. On 2026-08-07 both wedged ARM runners were GitHub-online, so
          # counted was 4 of 4 for the whole 3.5-hour window -- that gate pinned the
          # metric to 0 for precisely the incident it was written for. A metric that
          # reads 0 through its own motivating outage is worse than none: it gets
          # trusted.
          #
          # Ordinary saturation raises this too, and -- worth being straight about --
          # a single poll CANNOT separate the two. In the incident the wedged runners
          # reported busy=true to GitHub, which is exactly what a healthy runner mid-job
          # reports, so there is no field here that distinguishes "working" from "stuck
          # holding a job forever".
          #
          # So the alarm does not try. It is keyed on the queue failing to drain for two
          # hours, which is longer than several waves of the longest measured job
          # (43.5 min) and is worth a look whichever cause it turns out to be: a pool
          # that is wedged and a pool that is genuinely two hours behind are both
          # situations someone wants to know about. An earlier version claimed 60 min
          # separated them by comparing against a SINGLE job duration; it does not,
          # because consecutive waves keep the queue non-empty indefinitely.
          starved = 1 if decision == 'blocked' and queued_jobs > 0 else 0
          # Jobs are waiting and there is nothing that can take them: nothing online,
          # and nothing on the way either.
          #
          # `booting == 0` is load-bearing, not caution. A normal cold start emits a
          # successful launch decision with online == 0, and metal takes minutes to
          # register -- BOOT_GRACE_MINUTES allows 15 of them. Keying on `online` alone
          # would raise this on the poll after every cold start and page in ten minutes
          # while all requested capacity was arriving exactly as intended.
          #
          # Suppressed while degraded too: with GitHub unreachable `online` is 0 by
          # construction and this would be pure noise; runner-pat-unusable covers that.
          no_online = 1 if (queued_jobs > 0 and not capacity['degraded']
                            and capacity['online'] == 0 and capacity['booting'] == 0) else 0
          print(json.dumps({
              '_aws': {
                  'Timestamp': int(datetime.now(timezone.utc).timestamp() * 1000),
                  'CloudWatchMetrics': [{
                      'Namespace': 'GitHubRunners',
                      'Dimensions': [['Architecture']],
                      'Metrics': [
                          {'Name': 'QueuedJobs', 'Unit': 'Count'},
                          {'Name': 'HealthyRunners', 'Unit': 'Count'},
                          {'Name': 'OnlineRunners', 'Unit': 'Count'},
                          {'Name': 'InstancesCounted', 'Unit': 'Count'},
                          {'Name': 'ScaleUpStarved', 'Unit': 'Count'},
                          {'Name': 'ZeroOnlineRunners', 'Unit': 'Count'}
                      ]
                  }]
              },
              'event': 'runner_scale_decision',
              'Architecture': arch,
              'QueuedJobs': queued_jobs,
              'HealthyRunners': capacity['counted'],
              'InstancesCounted': capacity['instances'],
              'ScaleUpStarved': starved,
              # Promoted from the plain `online_runners` property to a real metric:
              # a value you can only reach by grepping logs is not something an alarm
              # can watch, and this is the number that says whether anything can
              # actually take a job.
              'OnlineRunners': capacity['online'],
              'ZeroOnlineRunners': no_online,
              'booting_runners': capacity['booting'],
              'max_runners': max_runners,
              'health_source': 'instances-only' if capacity['degraded'] else 'github',
              'decision': decision,
              'detail': detail
          }))

      def detect_architecture(labels):
          """Detect architecture from job labels, default to arm64"""
          labels_lower = [l.lower() for l in labels]
          if 'x64' in labels_lower or 'x86_64' in labels_lower or 'amd64' in labels_lower:
              return 'x86_64'
          # Default to arm64 (cheaper, faster for most workloads)
          return 'arm64'

      def max_runners_for(arch):
          """This architecture's runner cap, from local.runner_max_by_arch in Terraform.

          4, the cap both pools had before they were split, if the variable is absent.
          """
          return int(os.environ.get(f'MAX_RUNNERS_{arch.upper()}', '4'))

      # A launch that has not reached `running` by now is never going to. AWS accepts
      # run_instances for a metal spot instance it cannot place, hands back an
      # instance ID, and only reports the failure much later: on 2026-08-07 three
      # c5d.metal launches at 18:41, 18:46 and 18:51 were not marked
      # instance-terminated-no-capacity until 20:31, nearly two hours after the first.
      STARTUP_TIMEOUT_MINUTES = 15

      # EC2 state-reason codes meaning a launch never got the capacity it asked for.
      # Deliberately excludes Server.SpotInstanceTermination, which is ambiguous: it
      # covers the ordinary reclaim of a runner that worked fine for an hour, and
      # rotating on that would send ARM to c7g.metal - a type with no instance-store
      # NVMe, so user_data never builds /mnt/fcvm-btrfs - after every routine
      # interruption. Rotate on launches that failed, not on runners that were taken
      # back. A reclaim that does mean no capacity still gets caught, one poll later,
      # by the stall check below.
      CAPACITY_STATE_REASONS = (
          'Server.InsufficientInstanceCapacity',
          'Server.CapacityOversubscribed',
      )

      def get_tag(instance, key):
          """Get tag value from instance"""
          for tag in instance.get('Tags', []):
              if tag['Key'] == key:
                  return tag['Value']
          return None

      def describe_runner_instances(arch):
          """Every runner instance EC2 still knows about, terminated ones included.

          Deliberately unfiltered by state: EC2 keeps a terminated instance visible
          for about an hour, and that record is the only place the reason a launch
          died survives. Filtering to pending/running would discard exactly the
          evidence the launcher needs to pick a different instance type.
          """
          response = ec2.describe_instances(Filters=[
              {'Name': 'tag:Role', 'Values': ['github-runner']},
              {'Name': 'tag:Name', 'Values': [f'github-runner-{arch}']}
          ])
          return [i for r in response['Reservations'] for i in r['Instances']]

      def is_stalled_launch(instance, now):
          """Still pending long after a metal instance should have booted"""
          if instance['State']['Name'] != 'pending':
              return False
          return now - instance['LaunchTime'] >= timedelta(minutes=STARTUP_TIMEOUT_MINUTES)

      def capacity_failures(instances, now):
          """(availability zone, instance type) pairs whose recent launch died for want of capacity.

          Three signals, all read from the one instance record: AWS's own state
          reason, the CapacityFailedAt tag the cleanup Lambda stamps on a launch it
          reaps for never booting, and a launch that is stalling right now.

          Keyed by AZ as well as type, because a spot pool is one type in one AZ:
          us-west-1a running out of c7gd.metal says nothing about us-west-1c. The AZ
          comes from Placement, not SubnetId: a terminated instance's record, which
          is where the capacity verdict survives, keeps Placement and drops SubnetId.
          A record with no AZ gives None, which launch_candidates() matches to every AZ.
          """
          failed = set()
          for instance in instances:
              instance_type = instance.get('InstanceType')
              if not instance_type:
                  continue
              if (instance.get('StateReason', {}).get('Code') in CAPACITY_STATE_REASONS
                      or get_tag(instance, 'CapacityFailedAt')
                      or is_stalled_launch(instance, now)):
                  az = (instance.get('Placement') or {}).get('AvailabilityZone')
                  failed.add((az, instance_type))
          return failed

      def get_instance_types(arch):
          """Instance types to try for architecture, most preferred first.

          launch_candidates() walks this order within each subnet, and is what moves
          recent capacity failures to the back.
          """
          # ARM types must ALSO be Graviton3 or newer (family digit >= 7).
          # fcvm's nested-virtualisation tests need FEAT_NV2, which Graviton2
          # does not have, so a job landing on c6gd/m6gd.metal fails every
          # test_kvm case. That is exactly what happened on 2026-08-15: adding
          # c6gd.metal and m6gd.metal for spot availability turned main red
          # with 9 failures (nested KVM, NFS, reflink, copy_file_range) on
          # runner-i-01eb621cc8b41c0bf, a c6gd.metal. Storage is necessary,
          # not sufficient.
          #
          # Every type here must have instance storage - the 'd' families -
          # because THIS BOOTSTRAP builds /mnt/fcvm-btrfs only from instance-store
          # NVMe. fcvm itself does not need it (setup falls back to a loopback
          # btrfs image, src/setup/storage.rs); what fcvm requires is btrfs, for
          # reflink CoW. So a storeless type is unusable until user_data grows
          # that fallback, not unusable in principle. On 2026-08-15 a c7g.metal
          # spot instance came up, died in user_data at NVME_DEVS with no disk to
          # find, never registered, and sat there billing while jobs queued.
          # Verify additions with:
          #   aws ec2 describe-instance-types --instance-types <t> \
          #     --query 'InstanceTypes[].InstanceStorageSupported'
          #
          # x86 leads with r5d.metal: the same CPU generation, 96 vCPU and 4x900GB
          # NVMe as c5d.metal with 4x the RAM, and on 2026-09-13 its spot price was
          # 17-20% below c5d.metal's in both runner AZs.
          if arch == 'x86_64':
              return ['r5d.metal', 'c5d.metal', 'm5d.metal', 'm6id.metal']
          return ['c7gd.metal', 'm7gd.metal', 'r7gd.metal']

      def get_launch_subnets():
          """Runner subnets, most preferred first, as (subnet_id, availability_zone).

          LAUNCH_SUBNETS is the JSON list Terraform renders from
          local.runner_fcvm_launch_subnets. SUBNET_ID, the single subnet the previous
          controller was given, is still honoured as one subnet with no known AZ,
          for an environment that predates LAUNCH_SUBNETS. A malformed list raises
          before anything is fetched, minted or launched.
          """
          raw = os.environ.get('LAUNCH_SUBNETS')
          if not raw:
              return [(os.environ['SUBNET_ID'], None)]
          try:
              subnets = [(entry['subnet_id'], entry['availability_zone']) for entry in json.loads(raw)]
          except (ValueError, TypeError, KeyError):
              raise RuntimeError('LAUNCH_SUBNETS is not a list of subnets; refusing to launch') from None
          if not subnets or not all(isinstance(value, str) and value for pair in subnets for value in pair):
              raise RuntimeError('LAUNCH_SUBNETS names no usable subnet; refusing to launch')
          return subnets

      def get_launch_networks():
          """Where a launch may go, in the order to try: [(region, security_group_id, subnets)].

          LAUNCH_NETWORKS is the JSON list Terraform renders from
          local.runner_fcvm_launch_networks, one entry per region of
          local.runner_regions in its order, each with that region's security group and
          its subnets as (subnet_id, availability_zone), most preferred first. Without it,
          the environment of a controller from before region fallback, a launch goes to
          the primary region alone through LAUNCH_SUBNETS and SECURITY_GROUP_ID. A
          malformed list, a subnet named twice, or a region outside RUNNER_REGIONS (whose
          hosts this controller would neither count nor reap) raises before anything is
          fetched, minted or launched.
          """
          raw = os.environ.get('LAUNCH_NETWORKS')
          if not raw:
              return [(PRIMARY_REGION, os.environ['SECURITY_GROUP_ID'], get_launch_subnets())]
          try:
              networks = [(entry['region'], entry['security_group_id'],
                           [(subnet['subnet_id'], subnet['availability_zone']) for subnet in entry['subnets']])
                          for entry in json.loads(raw)]
          except (ValueError, TypeError, KeyError):
              raise RuntimeError('LAUNCH_NETWORKS is not a list of region networks; refusing to launch') from None
          usable = networks and all(
              isinstance(region, str) and region in RUNNER_REGIONS and isinstance(group, str) and group and subnets
              and all(isinstance(value, str) and value for pair in subnets for value in pair)
              for region, group, subnets in networks)
          regions = [region for region, _, _ in networks]
          subnet_ids = [subnet_id for _, _, subnets in networks for subnet_id, _ in subnets]
          if not usable or len(set(regions)) != len(regions) or len(set(subnet_ids)) != len(subnet_ids):
              raise RuntimeError('LAUNCH_NETWORKS names no usable network; refusing to launch')
          return networks

      def in_region_order(subnets, networks):
          """subnets with every region's before the next region's, in the order of networks.

          Stable, so whatever order the subnets of one region are in is kept: a
          reordering of one region's zones never moves another region's pools ahead.
          With no networks (the order of one region) the subnets come back as given.
          """
          rank = {subnet_id: index for index, (_, _, region_subnets) in enumerate(networks)
                  for subnet_id, _ in region_subnets}
          return sorted(subnets, key=lambda subnet: rank.get(subnet[0], len(networks)))

      def time_left_for_a_launch_call(deadline):
          """Whether one launch call, and the work after it, still fits before deadline.

          deadline is time.monotonic() when this invocation times out, or None when that
          is not known. A Lambda timeout cannot be caught: it would end the invocation in
          the middle of a launch, before its credential is brokered or its decision logged.
          """
          return deadline is None or time.monotonic() + LAUNCH_CALL_SECONDS + LAUNCH_FINISH_SECONDS <= deadline

      # RunInstances refusals a later invocation should know about: capacity (the pool) and
      # quota (the region, refused pool by pool). Any other error is not a verdict on the pool.
      REMEMBERED_REFUSALS = ON_DEMAND_CAPACITY_REFUSALS | {
          'MaxSpotInstanceCountExceeded', 'Unsupported', 'SpotMaxPriceTooLow',
          'InsufficientCapacityOnHost', 'UnfulfillableCapacity'}
      # How long a refused pool stays at the back. The app runners use the same 10 minutes
      # (runner-app/app_runner.py, issue #991): two cleanup polls, after which the first
      # launch asks the pool again.
      REFUSED_POOL_SECONDS = 10 * 60

      def refusal_memory_key(arch, market):
          return {'InstanceArn': {'S': f'refused-pools#{arch}#{market}'}}

      def remembered_refusals(arch, market):
          """(AZ, type) pools that refused arch's `market` launches in the last REFUSED_POOL_SECONDS.

          failed_here remembers a refusal for one invocation, and capacity_failures() reads
          only the records of instances EC2 accepted. Without this, every delivery and poll
          walked Ohio's refusing pools first, 12 for x86 at about a second each, which left
          time for one or two us-west-1 pools (2026-11-12). One row per architecture and
          market in the registration table (key refused-pools#ARCH#MARKET, beside the
          poll's queue-scan# rows; a runner's own grant reaches only its instance's row),
          one attribute per pool, "AZ|type", holding when its refusal expires. Only this
          function and remember_refusal() use it, and the webhook runs one execution at a
          time. A row that cannot be read is an empty set: today's order, never a refused
          launch. After a failed call the memory is not used again in this invocation.
          """
          table = os.environ.get('REGISTRATION_TABLE', '')
          if not table or refusal_memory_state['failed']:
              return set()
          try:
              item = refusal_memory.get_item(TableName=table, Key=refusal_memory_key(arch, market),
                                             ConsistentRead=True).get('Item') or {}
          except Exception as error:
              refusal_memory_state['failed'] = True
              print(f'Refusal memory unread ({type(error).__name__}); every pool in its usual order, '
                    f'and the memory left alone for the rest of this invocation')
              return set()
          now = datetime.now(timezone.utc).timestamp()
          pools = set()
          for name, value in item.items():
              az, _, instance_type = name.partition('|')
              try:
                  until = float(value['N'])
              except (KeyError, TypeError, ValueError):
                  continue
              if az and instance_type and until > now:
                  pools.add((az, instance_type))
          return pools

      def remember_refusal(arch, market, az, instance_type, error):
          """Keep a capacity or quota refusal of one pool for REFUSED_POOL_SECONDS. Best effort.

          Not for a pool with no known AZ (the SUBNET_ID environment), whose refusal would
          match every AZ, and not after a refusal-memory call failed in this invocation.
          """
          table = os.environ.get('REGISTRATION_TABLE', '')
          if (not table or not az or refusal_memory_state['failed']
                  or error_code(error) not in REMEMBERED_REFUSALS):
              return
          until = int(datetime.now(timezone.utc).timestamp()) + REFUSED_POOL_SECONDS
          try:
              refusal_memory.update_item(TableName=table, Key=refusal_memory_key(arch, market),
                                         UpdateExpression='SET #pool = :until',
                                         ExpressionAttributeNames={'#pool': f'{az}|{instance_type}'},
                                         ExpressionAttributeValues={':until': {'N': str(until)}})
          except Exception as write_error:
              refusal_memory_state['failed'] = True
              print(f'Refusal of {instance_type} in {az} not remembered ({type(write_error).__name__}); '
                    f'the memory left alone for the rest of this invocation')

      def launch_candidates(arch, subnets, failed=(), networks=()):
          """(subnet_id, availability_zone, instance_type) in the order to try them.

          Every type in the first subnet before any in the next, keeping the type
          order within each. launch_runner passes the subnets of every runner region
          and their networks, and every region's subnets come before the next
          region's whatever order they arrive in (in_region_order), so the primary
          region's pools are tried first and the next region's after them: a second
          AZ, and a second region, are what the type fallback alone could never
          provide.

          Reordering, never filtering: a (type, AZ) pair that just failed goes to
          the back, behind the other regions' pools too, but stays in the list, so
          a launch is still attempted when every pair has failed, and a failure in
          one AZ never holds back that type in another. An AZ unknown on either side
          matches, which is the old per-type backoff. The loop in launch_runner
          cannot discover a capacity failure on its own - run_instances returns an
          instance ID for a spot request AWS cannot fulfil and kills the instance
          afterwards, so no exception is ever raised to advance it. The previous
          attempt's outcome is what advances the list, which is why this takes the
          failures as an argument.
          """
          def recently_failed(az, instance_type):
              return any(failed_type == instance_type
                         and (failed_az is None or az is None or failed_az == az)
                         for failed_az, failed_type in failed)
          ordered = [(subnet_id, az, instance_type)
                     for subnet_id, az in in_region_order(subnets, networks)
                     for instance_type in get_instance_types(arch)]
          return ([c for c in ordered if not recently_failed(c[1], c[2])]
                  + [c for c in ordered if recently_failed(c[1], c[2])])

      # Spot launches EC2 accepted moments ago: instance id -> (architecture, AZ, when).
      # DescribeInstances is eventually consistent, so the launches of one batch may not
      # see each other, and a pool refilled after a reclaim is exactly such a batch.
      JUST_LAUNCHED = {}
      JUST_LAUNCHED_SECONDS = 120

      def spread_subnets(arch, subnets, instances, now):
          """The launch subnets, the AZ holding the fewest live spot runners first.

          A spot pool is one instance type in one AZ, and AWS reclaims a pool's
          instances together. With every launch starting at the first subnet the
          whole x86 pool sat in one AZ: on 2026-11-24 its five r5d.metal runners in
          us-east-2a were reclaimed in the same minute, and all 13 x86 reclaims that
          day were in that AZ while the five runners in us-east-2b ended normally.
          Starting each launch in the emptiest AZ splits the pool, so one reclaim
          takes the runners of one AZ. Ties keep Terraform's order, so a pool of one
          launches where it always did, and the type order within a subnet and the
          capacity-failure reordering in launch_candidates() are unchanged.
          """
          live, described = {}, set()
          for instance in instances:
              described.add(instance.get('InstanceId'))
              if instance.get('State', {}).get('Name') in ('pending', 'running'):
                  az = instance.get('Placement', {}).get('AvailabilityZone')
                  live[az] = live.get(az, 0) + 1
          for instance_id, (launched_arch, az, at) in list(JUST_LAUNCHED.items()):
              if (now - at).total_seconds() > JUST_LAUNCHED_SECONDS:
                  del JUST_LAUNCHED[instance_id]
              elif launched_arch == arch and instance_id not in described:
                  live[az] = live.get(az, 0) + 1
          return sorted(subnets, key=lambda subnet: live.get(subnet[1], 0))

      def root_volume_initialization_rate(arch):
          """MiB/s at which EBS fills this architecture's root volume from its AMI snapshot.

          From local.runner_root_volume_initialization_rate in Terraform, which says
          why. 0, or the variable absent, leaves the volume lazily loaded.
          """
          return int(os.environ.get(f'ROOT_VOLUME_INIT_RATE_{arch.upper()}', '0'))

      def initialization_refused(error, root_volume):
          """Whether run_instances refused the root volume's initialization rate.

          EBS refuses a rate it cannot deliver (capacity, or the per-region quota on
          the sum of rates in flight), and a botocore older than the parameter
          refuses it before sending. Either way the instance can still launch with
          a lazily loaded volume, which is what every runner did before the rate.
          """
          return 'VolumeInitializationRate' in root_volume and 'initializ' in str(error).lower()

      # Lease duration in minutes - runners auto-terminate after this unless renewed
      LEASE_DURATION_MINUTES = 60

      def get_lease_expiry():
          """Calculate lease expiry time (now + LEASE_DURATION_MINUTES)"""
          return (datetime.now(timezone.utc) + timedelta(minutes=LEASE_DURATION_MINUTES)).isoformat()

      # The label a job asks for when it must not run on spot capacity: fcvm's
      # ci.yml asks for it on a rerun, after a spot reclaim killed the first attempt
      # (fcvm #834). Only on-demand hosts register with it.
      ON_DEMAND_LABEL = 'on-demand'

      def job_market(labels):
          """'on-demand' for a job that asks for the on-demand label, else 'spot'."""
          return 'on-demand' if ON_DEMAND_LABEL in [str(l).lower() for l in labels] else 'spot'

      def launch_runner(arch='arm64', failed_here=None, rate_refused=None, market='spot', deadline=None, job_id=None):
          """Launch a new runner instance, trying each region, subnet and instance type.

          `market` 'spot' launches spot capacity, the default; 'on-demand' buys the
          launch on-demand, for a job that asked for the on-demand label.

          Regions in the order of LAUNCH_NETWORKS (local.runner_regions): every pool of
          the primary region before any of the next region's, each region with its own
          AMI, subnets and security group. A region with no AMI is skipped. The walk
          leaves a pool, and so a region, on the refusals it always moved on from: any
          refusal for spot, and only a capacity or quota refusal
          (ON_DEMAND_CAPACITY_REFUSALS) for on-demand.

          failed_here holds the (AZ, type) pairs whose run_instances raised in this
          invocation, and the handler passes one set to every launch in a batch. A
          refusal raised by run_instances leaves no instance record for the next
          launch to read, so without it each launch in a batch would retry every
          pair that had just refused, inside the 30-second function timeout.
          rate_refused, shared the same way, holds the architectures whose root
          volume initialization rate run_instances refused in this invocation. A
          capacity or quota refusal is also kept for REFUSED_POOL_SECONDS across
          invocations (remembered_refusals), and those pools go to the back too.

          deadline is time.monotonic() when the invocation times out, or None. No call
          starts without time for it and the work after it
          (time_left_for_a_launch_call), so a slow second region ends this launch's
          walk, never the invocation.
          """
          networks = get_launch_networks()
          where = {subnet_id: (region, group) for region, group, region_subnets in networks
                   for subnet_id, _ in region_subnets}
          subnets = [subnet for _, _, region_subnets in networks for subnet in region_subnets]
          if failed_here is None:
              failed_here = set()
          if rate_refused is None:
              rate_refused = set()

          # Which pools just failed decides where this attempt starts. Without it
          # every retry re-picks the head of the list: on 2026-08-07 the poll
          # launched c5d.metal at 18:41, 18:46 and 18:51 and never reached
          # c5.metal, c6i.metal or m5d.metal at all.
          in_market = [instance for instance in describe_runner_instances(arch)
              if (get_tag(instance, 'Market') or 'spot') == market]
          if market == 'spot':
              subnets = spread_subnets(arch, subnets, in_market, datetime.now(timezone.utc))
          recent = capacity_failures(in_market, datetime.now(timezone.utc))
          if recent:
              pools = sorted(f'{instance_type} in {az or "an unknown AZ"}' for az, instance_type in recent)
              print(f'Recent capacity failures on {pools}, trying other pools first')
          # And the refusals earlier invocations met: in a region that refuses, the next
          # launch starts in the next region instead of asking every pool again.
          remembered = remembered_refusals(arch, market)
          if remembered:
              pools = sorted(f'{instance_type} in {az}' for az, instance_type in remembered)
              print(f'Refusals remembered on {pools}, trying other pools first')
          candidates = launch_candidates(arch, subnets, recent | failed_here | remembered, networks)
          last_error = None
          out_of_time = False

          # Each region's AMI, looked up when the walk first reaches the region, so a
          # launch the primary takes makes no AMI lookup or RunInstances call in another
          # region (the fleet reads above go to every listed region). A region with none
          # (fcvm has not published one there, or ami-replicator has not copied it yet),
          # or whose lookup fails, is skipped, never the launch.
          images = {}

          def image_in(region):
              nonlocal out_of_time
              if region not in images:
                  if not time_left_for_a_launch_call(deadline):
                      out_of_time = True
                      return None
                  try:
                      images[region] = get_latest_runner_ami(arch, region)
                  except Exception as error:
                      print(f'Runner AMI lookup failed in {region}: {type(error).__name__}: {error}')
                      images[region] = None
                  if images[region] is None:
                      print(f'No {arch} runner AMI usable in {region}; skipping {region}')
              return images[region]

          # A region the walk reaches has an AMI before anything is fetched or minted:
          # normally one lookup, the first region's.
          walk_regions = dict.fromkeys(where[subnet_id][0] for subnet_id, _, _ in candidates)
          if not any(image_in(region) for region in walk_regions):
              if out_of_time:
                  raise Exception(f'No {arch} launch tried: too little of the invocation left')
              raise Exception(f"No runner AMI found for architecture: {arch}")

          # x86 AMI is from 300GB dev instance, ARM is smaller
          volume_size = 300 if arch == 'x86_64' else 100
          root_volume = {'VolumeSize': volume_size, 'VolumeType': 'gp3', 'DeleteOnTermination': True, 'Encrypted': True}
          initialization_rate = root_volume_initialization_rate(arch)
          if initialization_rate and arch not in rate_refused:
              root_volume['VolumeInitializationRate'] = initialization_rate

          # Set initial lease - runner will auto-terminate if not renewed
          lease_expiry = get_lease_expiry()
          # Fetch both inputs BEFORE launching. A GitHub/SSM outage must not
          # allocate metal that cannot bootstrap. Never interpolate the token
          # into user data: EC2 exposes that to the instance and control plane.
          user_data = get_user_data()
          broker, claims_registration, stream = user_data_protocol(user_data)
          registration_token = get_registration_token() if broker else None

          walking = None
          for subnet_id, az, instance_type in candidates:
              region, group = where[subnet_id]
              ami_id = image_in(region)  # a lookup only when the walk first reaches the region
              if ami_id and not time_left_for_a_launch_call(deadline):
                  out_of_time = True
              if out_of_time:
                  print(f'Stopped the {arch} launch walk before {instance_type} in {az or subnet_id}: '
                        f'too little of the invocation left')
                  break
              if not ami_id:
                  continue
              if region != walking:
                  if walking is not None:
                      print(f'No {arch} pool in {walking} launched; trying {region}')
                  walking = region
              try:
                  request = dict(
                      MinCount=1,
                      MaxCount=1,
                      ImageId=ami_id,
                      InstanceType=instance_type,
                      KeyName='fcvm-ec2',
                      NetworkInterfaces=[{
                          'DeviceIndex': 0,
                          'SubnetId': subnet_id,
                          'Groups': [group],
                          'AssociatePublicIpAddress': True,
                          'Ipv6PrefixCount': 1,
                      }],
                      IamInstanceProfile={'Name': os.environ['INSTANCE_PROFILE']},
                      BlockDeviceMappings=[{
                          'DeviceName': '/dev/sda1',
                          'Ebs': root_volume
                      }],
                      UserData=user_data,
                      # InstanceMetadataTags lets Inspector's SSM plugin read
                      # InspectorEc2Exclusion; without it the plugin still runs.
                      MetadataOptions={'HttpTokens': 'required', 'HttpEndpoint': 'enabled', 'HttpPutResponseHopLimit': 1,
                                       'InstanceMetadataTags': 'enabled'},
                      InstanceInitiatedShutdownBehavior='terminate',
                      TagSpecifications=[{
                          'ResourceType': 'instance',
                          'Tags': [
                              {'Key': 'Name', 'Value': f'github-runner-{arch}'},
                              {'Key': 'Role', 'Value': 'github-runner'},
                              {'Key': 'Repo', 'Value': REPO},
                              {'Key': 'Architecture', 'Value': arch},
                              {'Key': 'Market', 'Value': market},
                              {'Key': 'LeaseExpires', 'Value': lease_expiry},
                              # Keeps Amazon Inspector's SSM agent from installing its
                              # scanner with apt while this one-job host takes work.
                              {'Key': 'InspectorEc2Exclusion', 'Value': 'true'},
                              # Which registration handshake this instance's
                              # user data runs. It says nothing about whether
                              # registration succeeded; the cleanup Lambda reads
                              # that from the DynamoDB row this tag points at.
                          ] + ([{'Key': 'JobId', 'Value': str(job_id)}] if job_id is not None else [])
                            + ([{'Key': 'RunnerRegistrationProtocol',
                                 'Value': STREAM_PROTOCOL if stream else 'ddb-v1'}]
                               if claims_registration else [])
                      }, {
                          'ResourceType': 'volume',
                          'Tags': [{'Key': 'Role', 'Value': 'github-runner'}]
                      }, {
                          'ResourceType': 'network-interface',
                          'Tags': [{'Key': 'Role', 'Value': 'github-runner'}]
                      }]
                  )
                  if market == 'spot':
                      request['InstanceMarketOptions'] = {
                          'MarketType': 'spot',
                          'SpotOptions': {'SpotInstanceType': 'one-time'}
                      }
                  try:
                      response = launch_ec2[region].run_instances(**request)
                  except Exception as e:
                      if not initialization_refused(e, root_volume):
                          raise
                      # A slow root volume beats no runner: launch this pool again
                      # without the rate, and the rest of this invocation too.
                      print(f'Root volume initialization rate refused for {instance_type} in {az or subnet_id}: {e}; launching without it')
                      del root_volume['VolumeInitializationRate']
                      rate_refused.add(arch)
                      if not time_left_for_a_launch_call(deadline):
                          raise
                      response = launch_ec2[region].run_instances(**request)
              except Exception as e:
                  if market == 'on-demand' and error_code(e) not in ON_DEMAND_CAPACITY_REFUSALS:
                      raise  # Common failure or uncertain delivery: do not try another pool or market.
                  last_error = e
                  failed_here.add((az, instance_type))
                  remember_refusal(arch, market, az, instance_type, e)
                  print(f"Failed to launch {instance_type} in {az or subnet_id}: {e}, trying next...")
                  continue

              # Do not put this in the capacity-fallback try. Once EC2 accepted
              # a launch, a broker error must never launch another instance type.
              instance_id = response['Instances'][0]['InstanceId']
              ec2.owner[instance_id] = region
              if market == 'spot':
                  JUST_LAUNCHED[instance_id] = (arch, az, datetime.now(timezone.utc))
              print(f'Launched {instance_id} ({instance_type}) in {subnet_id} ({az or "unknown AZ"})')
              if not broker:
                  # Only the transitional, already-deployed script uses its old
                  # PAT grant. This controller never sends that PAT to the host.
                  return instance_id, instance_type
              try:
                  broker_registration_token(instance_id, *registration_token)
              except Exception as error:
                  print(f'BOOTSTRAP BROKER FAILED for {instance_id}: {type(error).__name__}')
                  try:
                      ec2.terminate_instances(InstanceIds=[instance_id], runner_reason='bootstrap-failure')
                  except Exception as terminate_error:
                      print(f'BOOTSTRAP TERMINATE FAILED for {instance_id}: {type(terminate_error).__name__}')
                  # A lost PutParameter response may have left the credential.
                  try:
                      ssm.delete_parameter(Name=f'/github-runner/bootstrap/{instance_id}')
                  except Exception:
                      pass
                  raise RunnerBootstrapError(f'Credential provisioning failed for {instance_id}; no launch retry') from None
              return instance_id, instance_type

          if market == 'on-demand' and last_error is not None:
              raise OnDemandCapacityUnavailable(f'On-demand {arch} capacity unavailable: {last_error}') from None
          if out_of_time and last_error is None:
              raise Exception(f'No {arch} launch tried: too little of the invocation left')
          raise last_error or Exception(f"All subnets and instance types failed for {arch}")

      # Warm hosts. A runner registers --ephemeral, so its registration ends with
      # its job; a STREAM_PROTOCOL host then waits for one more credential and
      # powers off without one. Its registration row is the only arbiter of who
      # gets it: `completed` opens a reuse window on the row, and one conditional
      # update claims the host for exactly one job.

      RUNNER_INSTANCE_NAME = re.compile(r'runner-(i-[0-9a-f]{8}(?:[0-9a-f]{9})?)')

      def registration_key(instance_id):
          """The registration row's key, or None without a usable account id."""
          account = os.environ.get('RUNNER_ACCOUNT_ID', '')
          if not re.fullmatch(r'[0-9]{12}', account):
              return None
          return {'InstanceArn': {'S': f'arn:aws:ec2:{ec2.region_of(instance_id)}:{account}:instance/{instance_id}'}}

      def error_code(error):
          response = getattr(error, 'response', None)
          return response.get('Error', {}).get('Code') if isinstance(response, dict) else None

      def read_stream_row(instance_id):
          """A warm host's registered row as {runner_id, available_until, claimed_at}, or None.

          None is an absent row, an unreadable table, or a row that is not this
          instance's registered row. None of those makes a host reusable or counts it.
          """
          table = os.environ.get('REGISTRATION_TABLE', '')
          key = registration_key(instance_id)
          if not table or key is None:
              return None
          try:
              item = dynamodb.get_item(TableName=table, Key=key, ConsistentRead=True).get('Item')
          except Exception as e:
              print(f'{instance_id}: registration row unread: {type(e).__name__}')
              return None
          if (not isinstance(item, dict) or item.get('State') != {'S': 'registered'}
                  or item.get('InstanceId') != {'S': instance_id}):
              return None

          def number(name):
              try:
                  return int(item[name]['N'])
              except (KeyError, TypeError, ValueError):
                  return None

          return {'runner_id': number('RunnerId'), 'available_until': number('AvailableUntil'),
                  'claimed_at': number('ClaimedAt')}

      def claim_host(instance_id, now_epoch):
          """Take one available host for one job. True only when this write won.

          The row must still be registered, its reuse window must have
          CLAIM_MARGIN_SECONDS left, and no claim may exist for this registration.
          The host's next registration replaces the row, which is what clears the
          claim for the job after it. A lost answer counts as lost: the host waits
          out its window and powers off, and a launch serves this slot instead.
          """
          try:
              dynamodb.update_item(
                  TableName=os.environ.get('REGISTRATION_TABLE', ''),
                  Key=registration_key(instance_id),
                  UpdateExpression='SET ClaimedAt = :now',
                  ConditionExpression=('#s = :registered AND AvailableUntil >= :deadline '
                                       'AND attribute_not_exists(ClaimedAt)'),
                  ExpressionAttributeNames={'#s': 'State'},
                  ExpressionAttributeValues={
                      ':now': {'N': str(now_epoch)},
                      ':registered': {'S': 'registered'},
                      ':deadline': {'N': str(now_epoch + CLAIM_MARGIN_SECONDS)},
                  })
              return True
          except Exception as e:
              print(f'{instance_id}: not claimed ({error_code(e) or type(e).__name__})')
              return False

      def open_reuse_window(instance_id, runner_id, until_epoch):
          """Record that this host's runner finished, so a queued job can claim the host.

          Only while the row still names the runner that finished and no window is
          open for that registration yet, so a duplicate or late completed event
          for an earlier registration of the same host changes nothing.
          """
          values = {':until': {'N': str(until_epoch)}, ':registered': {'S': 'registered'},
                    ':runner': {'N': str(runner_id)}}
          try:
              dynamodb.update_item(
                  TableName=os.environ.get('REGISTRATION_TABLE', ''),
                  Key=registration_key(instance_id),
                  UpdateExpression='SET AvailableUntil = :until',
                  ConditionExpression=('#s = :registered AND RunnerId = :runner '
                                       'AND attribute_not_exists(AvailableUntil)'),
                  ExpressionAttributeNames={'#s': 'State'},
                  ExpressionAttributeValues=values)
              return True
          except Exception as e:
              print(f'{instance_id}: reuse window not opened ({error_code(e) or type(e).__name__})')
              return False

      def queued_jobs_at_least(pat, arch, need, allow_on_demand):
          """True once GitHub shows `need` queued jobs the finished host can take.

          False when every in-progress and queued run was read and fewer were
          found. None when the look did not finish - a failed call, a listing
          longer than one page, or the time budget - and None hands out nothing.
          """
          deadline = time.monotonic() + QUEUE_CHECK_BUDGET_SECONDS
          found = 0
          try:
              run_ids = []
              for status in ('in_progress', 'queued'):
                  data = github_get(pat, f'https://api.github.com/repos/{REPO}/actions/runs'
                                         f'?status={status}&per_page=100')
                  runs = data.get('workflow_runs')
                  if not isinstance(runs, list) or data.get('total_count') != len(runs):
                      return None
                  run_ids.extend(run.get('id') for run in runs)
              for run_id in dict.fromkeys(run_ids):
                  if time.monotonic() >= deadline:
                      print(f'Queue check ran out of its {QUEUE_CHECK_BUDGET_SECONDS}s budget')
                      return None
                  data = github_get(pat, f'https://api.github.com/repos/{REPO}/actions/runs/'
                                         f'{run_id}/jobs?filter=latest&per_page=100')
                  jobs = data.get('jobs')
                  if not isinstance(jobs, list) or data.get('total_count') != len(jobs):
                      return None
                  for job in jobs:
                      labels = [str(label).lower() for label in job.get('labels', [])]
                      if (job.get('status') == 'queued' and 'self-hosted' in labels
                              and detect_architecture(labels) == arch
                              and (allow_on_demand or job_market(labels) == 'spot')):
                          found += 1
                          if found >= need:
                              return True
          except Exception as e:
              print(f'Queue check failed: {type(e).__name__}: {e}')
              return None
          return False

      def reusable_host(instance_id, arch, now):
          """The EC2 record of a running STREAM_PROTOCOL host of arch under the reuse age, or None."""
          try:
              reservations = ec2.describe_instances(InstanceIds=[instance_id])['Reservations']
          except Exception as e:
              print(f'{instance_id}: cannot read the instance: {type(e).__name__}')
              return None
          for reservation in reservations:
              for inst in reservation['Instances']:
                  if (inst.get('State', {}).get('Name') == 'running'
                          and get_tag(inst, 'Role') == 'github-runner'
                          and get_tag(inst, 'Name') == f'github-runner-{arch}'
                          and get_tag(inst, 'RunnerRegistrationProtocol') == STREAM_PROTOCOL
                          and now - inst['LaunchTime'] < timedelta(hours=MAX_REUSE_AGE_HOURS)):
                      return inst
          return None

      def broker_to_host(instance_id, registration_token):
          """Hand one claimed host the credential for its next registration."""
          try:
              broker_registration_token(instance_id, *registration_token)
          except Exception as error:
              print(f'REUSE BROKER FAILED for {instance_id}: {type(error).__name__}')
              # A lost PutParameter answer may have left the credential.
              try:
                  ssm.delete_parameter(Name=f'/github-runner/bootstrap/{instance_id}')
              except Exception:
                  pass
              raise RunnerBootstrapError(f'Credential provisioning failed for warm host {instance_id}') from None

      def defer_completed(payload):
          """Answer a completed delivery at once and hand the job to github-runner-reuse.

          Checking a host for reuse reads EC2, the runner roster, the registration
          row and up to QUEUE_CHECK_BUDGET_SECONDS of GitHub's queue. This function
          runs one execution at a time and every delivery waits behind it, so only
          the checks that need no call run here. A job whose reuse window closed
          while its delivery waited is not handed on at all.
          """
          job = payload.get('workflow_job')
          job = job if isinstance(job, dict) else {}
          name = job.get('runner_name')
          if (not isinstance(name, str) or not RUNNER_INSTANCE_NAME.fullmatch(name)
                  or job.get('conclusion') not in REUSABLE_CONCLUSIONS):
              return {'statusCode': 200, 'body': 'Ignoring completed job: not a successful runner-i-* job'}
          completed_at = parse_utc(job.get('completed_at'))
          if (completed_at is None or completed_at.timestamp() + REUSE_WINDOW_SECONDS
                  < datetime.now(timezone.utc).timestamp() + CLAIM_MARGIN_SECONDS):
              return {'statusCode': 200, 'body': f'Not reusing {name}: its reuse window has closed'}
          handoff = {'workflow_job': {key: job.get(key) for key in
                                      ('runner_name', 'runner_id', 'run_id', 'labels', 'conclusion',
                                       'completed_at')}}
          try:
              lambda_client.invoke(FunctionName=os.environ.get('REUSE_FUNCTION', ''),
                                   InvocationType='Event', Payload=json.dumps(handoff))
          except Exception as e:
              print(f'Could not hand {name} to the reuse function: {type(e).__name__}')
              return {'statusCode': 503, 'body': f'Not reusing {name}: the reuse function is unavailable'}
          return {'statusCode': 202, 'body': f'Checking {name} for reuse'}

      def trusted_run(pat, run_id):
          """None when run_id ran REPO's own TRUSTED_BRANCH from a TRUSTED_RUN_EVENTS event, else why not.

          Read from GitHub's run record, never from the delivery, and every failure is a no:
          a host is offered again only on proof that the job it ran was not someone's branch.
          """
          if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0:
              return 'the job names no workflow run'
          if not pat:
              return 'no GitHub token to read its workflow run'
          try:
              run = github_get(pat, f'https://api.github.com/repos/{REPO}/actions/runs/{run_id}')
          except Exception as e:
              return f'its workflow run could not be read ({type(e).__name__})'
          run = run if isinstance(run, dict) else {}
          head_repository = run.get('head_repository')
          head_repository = head_repository if isinstance(head_repository, dict) else {}
          if run.get('id') != run_id:
              return 'its workflow run could not be read (another run answered)'
          if run.get('event') not in TRUSTED_RUN_EVENTS:
              return f'its run came from a {run.get("event")!r} event'
          if run.get('head_branch') != TRUSTED_BRANCH or head_repository.get('full_name') != REPO:
              return f'its run was not {REPO} {TRUSTED_BRANCH}'
          return None

      def reuse_handler(event, context):
          """Entry point of github-runner-reuse, which runs this same source."""
          return handle_completed(event if isinstance(event, dict) else {})

      def forwarded_delivery(context):
          """Whether this invocation came through DELIVERY_ALIAS, which only the front may invoke."""
          arn = getattr(context, 'invoked_function_arn', None)
          return isinstance(arn, str) and arn.endswith(f':{DELIVERY_ALIAS}')

      def parse_utc(value):
          """A GitHub timestamp as an aware datetime, or None."""
          try:
              parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
          except ValueError:
              return None
          return parsed if parsed.tzinfo is not None else None

      def queue_scan_started_at(arch):
          """When the cleanup poll's latest complete queue scan for arch began, or None."""
          table = os.environ.get('REGISTRATION_TABLE', '')
          if not table:
              return None
          try:
              item = dynamodb.get_item(TableName=table, Key={'InstanceArn': {'S': f'queue-scan#{arch}'}},
                                       ConsistentRead=True).get('Item') or {}
              return float(item['ScanStartedAt']['N'])
          except Exception:
              return None

      def handle_completed(payload):
          """Check a finished runner-i-* job's host for reuse. Runs in github-runner-reuse.

          Opens the host's reuse window, so a queued event can claim it. When GitHub
          also shows more queued jobs for its architecture than idle and starting
          runners can take, it asks the webhook, asynchronously, for a claim_only
          request. The webhook is the one function that decides capacity, one
          execution at a time; this function launches nothing and claims nothing.
          Either way the host powers itself off when its wait ends with nothing.
          """
          job = payload.get('workflow_job')
          job = job if isinstance(job, dict) else {}
          name = job.get('runner_name')
          match = RUNNER_INSTANCE_NAME.fullmatch(name) if isinstance(name, str) else None
          labels = job.get('labels') if isinstance(job.get('labels'), list) else []
          labels = [str(label).lower() for label in labels]
          runner_id = job.get('runner_id')
          if (not match or 'self-hosted' not in labels or not isinstance(runner_id, int)
                  or isinstance(runner_id, bool) or runner_id <= 0):
              return {'statusCode': 200, 'body': 'Ignoring completed job: not a runner-i-* host'}
          if job.get('conclusion') not in REUSABLE_CONCLUSIONS:
              return {'statusCode': 200,
                      'body': f'Not reusing {name}: its job concluded {job.get("conclusion")!r}'}
          try:
              completed_at = datetime.fromisoformat(str(job.get('completed_at')).replace('Z', '+00:00'))
          except ValueError:
              completed_at = None
          if completed_at is None or completed_at.tzinfo is None:
              return {'statusCode': 200, 'body': f'Not reusing {name}: no usable completed_at'}
          now = datetime.now(timezone.utc)
          now_epoch = int(now.timestamp())
          until = int(completed_at.timestamp()) + REUSE_WINDOW_SECONDS
          if until < now_epoch + CLAIM_MARGIN_SECONDS:
              return {'statusCode': 200, 'body': f'Not reusing {name}: its reuse window has closed'}
          instance_id = match.group(1)
          arch = detect_architecture(labels)
          host = reusable_host(instance_id, arch, now)
          if host is None:
              return {'statusCode': 200, 'body': (f'Not reusing {name}: not a running {arch} '
                                                  f'{STREAM_PROTOCOL} host under {MAX_REUSE_AGE_HOURS}h')}

          pat = get_github_pat()
          untrusted = trusted_run(pat, job.get('run_id'))
          if untrusted:
              return {'statusCode': 200, 'body': f'Not reusing {name}: {untrusted}'}

          if not open_reuse_window(instance_id, runner_id, until):
              return {'statusCode': 200,
                      'body': f'Not reusing {name}: its registration moved on or is already held'}

          max_runners = max_runners_for(arch)
          capacity = get_capacity(arch)
          absorbable = capacity['idle'] + capacity['booting']
          on_demand_host = get_tag(host, 'Market') == 'on-demand'
          wanted = None
          if not capacity['degraded'] and capacity['counted'] < max_runners:
              if pat:
                  wanted = queued_jobs_at_least(pat, arch, absorbable + 1, on_demand_host)
          if wanted is not True:
              return {'statusCode': 200, 'body': (f'Holding {name} for a queued job until {until} '
                                                  f'(queue check: {wanted})')}
          claim_labels = ['self-hosted', 'Linux', 'X64' if arch == 'x86_64' else 'ARM64']
          if on_demand_host:
              claim_labels.append(ON_DEMAND_LABEL)
          request = {'body': json.dumps({
                         'action': 'queued',
                         'workflow_job': {'labels': claim_labels},
                         'queued_jobs': absorbable + 1,
                         'launch_count': 1,
                         'claim_only': True,
                     }),
                     'headers': {}}
          try:
              lambda_client.invoke(FunctionName=os.environ.get('WEBHOOK_FUNCTION', ''),
                                   InvocationType='Event', Payload=json.dumps(request))
          except Exception as e:
              print(f'Could not ask the webhook to claim a warm {arch} host: {type(e).__name__}')
              return {'statusCode': 503, 'body': f'Holding {name}, but the claim request failed'}
          return {'statusCode': 202, 'body': (f'Holding {name} and asked the webhook to hand a warm '
                                              f'{arch} host a queued job')}

      def handler(event, context):
          # When this invocation times out, which bounds the launch walk (launch_runner).
          # Unknown (None) on a direct call without a Lambda context.
          remaining_ms = getattr(context, 'get_remaining_time_in_millis', None)
          deadline = time.monotonic() + remaining_ms() / 1000 if callable(remaining_ms) else None
          # A refusal-memory failure in an earlier invocation does not carry over.
          refusal_memory_state['failed'] = False
          # Parse webhook
          body = event.get('body', '{}')
          # Case-insensitive header lookup. This line IS the webhook fix: the API
          # Gateway route uses payload format 1.0, which preserves original header
          # casing, and GitHub sends X-Hub-Signature-256 -- so a lowercase-only
          # lookup read the signature as absent and fail-closed 401'd EVERY real
          # delivery, regardless of any secret. (Format 2.0 lowercases headers,
          # which is how the bug hid in every lowercase-header test.)
          headers = {k.lower(): v for k, v in (event.get('headers') or {}).items()}

          # Requests via API Gateway carry requestContext (set by AWS, not the
          # caller) - that is the public, untrusted path, so it must pass HMAC
          # verification. The cleanup Lambda reaches us by direct lambda:Invoke
          # (IAM-authed, no requestContext) and is trusted without a forgeable header.
          if 'requestContext' in event:
              signature = headers.get('x-hub-signature-256', '')
              secret = os.environ.get('WEBHOOK_SECRET', '')
              if not verify_signature(body, signature, secret):
                  return {'statusCode': 401, 'body': 'Invalid signature'}

          # github-runner-webhook-front verified a forwarded delivery, stripped it to
          # the fields read here, and sent it through DELIVERY_ALIAS. It is told apart
          # by that alias, which only the front may invoke, never by anything in the
          # event, and it gets no more trust than a delivery from API Gateway.
          forwarded = forwarded_delivery(context)
          public = forwarded or 'requestContext' in event

          payload = json.loads(body)
          action = payload.get('action', '')

          # A finished job on one of these runners may hand its host the next job.
          # Every other action except queued is ignored, as it always was.
          if action == 'completed':
              return defer_completed(payload)
          if action != 'queued':
              return {'statusCode': 200, 'body': f'Ignoring action: {action}'}

          # Get job labels to detect architecture
          workflow_job = payload.get('workflow_job', {})
          labels = workflow_job.get('labels', [])
          arch = detect_architecture(labels)
          market = job_market(labels)

          # A forwarded delivery can wait in the async queue behind this function's one
          # execution. If a complete cleanup queue scan began after the job was queued,
          # that scan counted the job and asked for its runner, and launching here as
          # well would put up a second host for it.
          if forwarded:
              queued_at = parse_utc(workflow_job.get('created_at'))
              scanned_at = queue_scan_started_at(arch)
              if queued_at is not None and scanned_at is not None and queued_at.timestamp() < scanned_at:
                  detail = f'The {arch} queue scan begun at {scanned_at:.0f} already counted this job'
                  print(detail)
                  return {'statusCode': 200, 'body': detail}

          # Check per-architecture capacity. queued_jobs is supplied by the cleanup
          # Lambda's poll (it counts them); a real GitHub delivery is one job.
          max_runners = max_runners_for(arch)
          try:
              # Coerce: a non-numeric value would make the EMF line invalid and
              # silently drop every metric on it, including ScaleUpStarved.
              queued_jobs = int(payload.get('queued_jobs', 1))
          except (TypeError, ValueError):
              queued_jobs = 1
          # github-runner-reuse asks for a warm host this way when a finished job's
          # host should take queued work. Such a request claims a host or does
          # nothing: it never launches, and a miss is not reported as starvation.
          # Honoured only on the controller's own direct invokes, like launch_count.
          claim_only = not public and payload.get('claim_only') is True
          refused = 'reuse-missed' if claim_only else 'blocked'
          capacity = get_capacity(arch)
          # A job asking for on-demand capacity is absorbed only by on-demand hosts:
          # a spot host never registers with that label. The cap above it stays the
          # architecture's whole pool.
          serving = capacity if market == 'spot' else get_capacity(arch, 'on-demand')

          if capacity['counted'] >= max_runners:
              detail = f'Max {arch} runners ({max_runners}) reached'
              emit_decision(arch, queued_jobs, capacity, max_runners, refused, detail)
              return {'statusCode': 200, 'body': detail}

          # Reusing a warm host adds no instance, so the instance ceiling refuses
          # outright only when there is no warm host to hand the job to.
          if capacity['instances'] >= max_runners + LAUNCH_HEADROOM and not capacity['available']:
              detail = (f'{arch} instance ceiling ({max_runners + LAUNCH_HEADROOM}) reached '
                        f'with only {capacity["counted"]} able to take work')
              emit_decision(arch, queued_jobs, capacity, max_runners, refused, detail)
              return {'statusCode': 200, 'body': detail}

          # How many to launch in THIS invocation. A real GitHub delivery is always
          # one job -> one launch. The cleanup poll instead sends its whole deficit
          # as launch_count in a SINGLE invocation per architecture: DescribeInstances
          # is eventually consistent, so a burst of separate invocations - even
          # serialized by reserved concurrency 1 - can each miss the instance the
          # previous one just launched and overshoot the cap. Inside one invocation
          # the loop counts its own launches, which no consistency lag can hide.
          # launch_count is honored only on the controller's own direct invokes -
          # neither through API Gateway nor through DELIVERY_ALIAS - so a signed
          # public delivery cannot amplify.
          requested = 1
          if not public:
              try:
                  requested = max(1, min(int(payload.get('launch_count', 1)), max_runners))
              except (TypeError, ValueError):
                  requested = 1
          # The poll's queued_jobs is every queued job it found for the architecture,
          # including jobs something is already on its way to take. Launching for all
          # of them put a second host on a job whose runner was still booting whenever
          # the pool had room. So the poll's request is cut to what nothing will
          # absorb: runners launched but not yet registered and inside
          # BOOT_GRACE_MINUTES, warm hosts claimed inside CLAIM_GRACE_MINUTES
          # (get_capacity counts both as booting), and registered idle runners. A warm
          # host still waiting to be claimed is not subtracted: it takes a job only
          # once claimed, and the loop below claims it before launching anything. An
          # unreadable roster reports none of these, so nothing is cut then. Only a
          # request carrying the poll's count is cut: any other request is one job,
          # and a runner already starting or idle may be there for a different one.
          allocations = [(market, requested, serving)]
          if not public and not claim_only and 'queued_jobs' in payload:
              absorbing = serving['booting'] + serving['idle']
              try:
                  dedicated = max(0, min(int(payload.get('queued_on_demand', 0)), queued_jobs))
              except (TypeError, ValueError):
                  dedicated = 0
              if dedicated and market == 'spot':
                  on_demand = get_capacity(arch, 'on-demand')
                  # Reserve existing on-demand capacity for the jobs that need
                  # it. Only its surplus can also absorb ordinary jobs.
                  reserved = min(dedicated, absorbing, on_demand['booting'] + on_demand['idle'])
                  allocations = [
                      ('on-demand', dedicated - reserved, on_demand),
                      ('spot', max(queued_jobs - dedicated - (absorbing - reserved), 0), capacity),
                  ]
              else:
                  allocations = [(market, max(queued_jobs - absorbing, 0), serving)]
              if not any(deficit for _, deficit, _ in allocations):
                  detail = (f'{absorbing} starting or idle {arch} runner(s) already cover '
                            f'the {queued_jobs} queued job(s)')
                  emit_decision(arch, queued_jobs, capacity, max_runners, 'covered', detail)
                  return {'statusCode': 200, 'body': detail}
          # Slots are bounded by the healthy-capacity cap, checked >= 1 above. A
          # warm host fills a slot first: it serves the job without a cold boot and
          # adds no instance, so the instance ceiling bounds launches alone. A claim
          # that loses its race falls through to a launch.
          slots = min(requested, max_runners - capacity['counted'])
          launch_room = 0 if claim_only else max_runners + LAUNCH_HEADROOM - capacity['instances']

          reused_here = []
          launched_here = []
          launched_by_market = {}
          on_demand_failure = None
          # (AZ, type) pairs and initialization rates run_instances refused in this
          # invocation. A spot capacity refusal does not imply an on-demand refusal.
          rate_refused = set()
          try:
              for launch_market, deficit, eligible in allocations:
                  excluded = set(reused_here)
                  if claim_only and launch_market == 'spot':
                      excluded.update(capacity.get('on_demand_available', ()))
                  available = [host for host in eligible['available'] if host not in excluded]
                  failed_here = set()
                  for _ in range(min(deficit, slots - len(reused_here) - len(launched_here))):
                      host = None
                      if available:
                          # Fetch before claiming: a GitHub outage must not strand a host.
                          registration_token = get_registration_token()
                          now_epoch = int(datetime.now(timezone.utc).timestamp())
                          while available and host is None:
                              candidate = available.pop(0)
                              if claim_host(candidate, now_epoch):
                                  host = candidate
                      if host is not None:
                          broker_to_host(host, registration_token)
                          reused_here.append(host)
                          continue
                      if len(launched_here) >= launch_room:
                          break
                      launch_job_id = workflow_job.get('id') if requested == 1 else None
                      if not (isinstance(launch_job_id, int) and not isinstance(launch_job_id, bool) and launch_job_id > 0):
                          launch_job_id = None
                      try:
                          instance_id, instance_type = launch_runner(arch, failed_here, rate_refused, launch_market, deadline, job_id=launch_job_id)
                      except OnDemandCapacityUnavailable as e:
                          on_demand_failure = str(e)
                          break  # Ordinary jobs may still use Spot without consuming an extra slot.
                      launched_here.append(instance_id)
                      launched_by_market.setdefault(launch_market, []).append((instance_id, instance_type))
          except RunnerBootstrapError as e:
              emit_decision(arch, queued_jobs, capacity, max_runners, 'launch-failed', str(e))
              # A handled result also prevents asynchronous Lambda retries from
              # repeating an already accepted EC2 launch. Cleanup polls later.
              return {'statusCode': 503, 'body': str(e)}
          except Exception as e:
              emit_decision(arch, queued_jobs, capacity, max_runners, 'launch-failed',
                            f'{e} (after {len(launched_here)} launched this invocation)')
              if any(launch_market == 'on-demand' for launch_market, _, _ in allocations):
                  # Do not asynchronously replay an on-demand or mixed batch after an unknown outcome.
                  return {'statusCode': 503, 'body': str(e)}
              raise
          if not reused_here and not launched_here:
              if on_demand_failure:
                  emit_decision(arch, queued_jobs, capacity, max_runners, 'launch-failed', on_demand_failure)
                  return {'statusCode': 503, 'body': on_demand_failure}
              detail = (f'No warm {arch} host left to claim' if claim_only else
                        f'{arch} instance ceiling ({max_runners + LAUNCH_HEADROOM}) reached '
                        f'with only {capacity["counted"]} able to take work')
              emit_decision(arch, queued_jobs, capacity, max_runners, refused, detail)
              return {'statusCode': 200, 'body': detail}
          parts = []
          if reused_here:
              parts.append(f'Reused {len(reused_here)} warm {arch} host(s): {",".join(reused_here)}')
          for launch_market, launches in launched_by_market.items():
              kind = arch if launch_market == 'spot' else f'{launch_market} {arch}'
              parts.append(f'Launched {len(launches)} {kind} runner(s) ({launches[-1][1]}): '
                           f'{",".join(instance_id for instance_id, _ in launches)}')
          if on_demand_failure:
              parts.append(on_demand_failure)
          detail = '; '.join(parts)
          emit_decision(arch, queued_jobs, capacity, max_runners,
                        'launched' if launched_here else 'reused', detail)
          return {'statusCode': 200, 'body': detail}
    EOF
    filename = "lambda_function.py"
  }
}

resource "aws_lambda_function" "runner_webhook" {
  count            = var.enable_github_runner ? 1 : 0
  filename         = data.archive_file.runner_webhook.output_path
  source_code_hash = data.archive_file.runner_webhook.output_base64sha256
  function_name    = "github-runner-webhook"
  role             = aws_iam_role.runner_lambda[0].arn
  handler          = "lambda_function.handler"
  runtime          = "python3.12"
  timeout          = 30

  # Serialize webhook processing to prevent race condition where concurrent
  # invocations all read the same runner count and over-launch instances
  reserved_concurrent_executions = 1

  environment {
    variables = {
      # Every runner region's launch network, in local.runner_regions order: [{region, security_group_id,
      # subnets = [{subnet_id, availability_zone}]}]. The launcher walks them in that order and needs each subnet's AZ
      # because it keys capacity backoff by AZ.
      LAUNCH_NETWORKS = jsonencode(local.runner_fcvm_launch_networks)
      # The PRIMARY region's alone, as the controller before region fallback reads them: the provider updates
      # configuration before code, so the old code still reads these (and SUBNET_ID) during the apply.
      LAUNCH_SUBNETS    = jsonencode([for subnet in local.runner_fcvm_launch_subnets : { subnet_id = subnet.id, availability_zone = subnet.availability_zone }])
      SUBNET_ID         = local.runner_fcvm_launch_subnets[0].id
      SECURITY_GROUP_ID = local.runner_fcvm_security_group.id
      RUNNER_REGIONS    = jsonencode(local.runner_regions)
      # Completed jobs are checked for reuse there; the runner_reuse resource says why.
      REUSE_FUNCTION = aws_lambda_function.runner_reuse[0].function_name
      # Warm-host reuse reads and claims hosts through their registration rows.
      REGISTRATION_TABLE = aws_dynamodb_table.runner_registration[0].name
      INSTANCE_PROFILE   = aws_iam_instance_profile.runner[0].name
      # Constant breaks the old inverse dependency. A new controller must be
      # active before the parameter begins requesting broker credentials.
      USER_DATA_PARAM   = "/github-runner/user-data"
      RUNNER_ACCOUNT_ID = data.aws_caller_identity.current.account_id
      # Per architecture, from local.runner_max_by_arch.
      MAX_RUNNERS_ARM64  = tostring(local.runner_max_by_arch.arm64)
      MAX_RUNNERS_X86_64 = tostring(local.runner_max_by_arch.x86_64)
      LAUNCH_HEADROOM    = tostring(local.runner_launch_headroom)
      WEBHOOK_SECRET     = random_password.github_webhook[0].result
      # Per architecture, from local.runner_root_volume_initialization_rate.
      ROOT_VOLUME_INIT_RATE_ARM64  = tostring(local.runner_root_volume_initialization_rate.arm64)
      ROOT_VOLUME_INIT_RATE_X86_64 = tostring(local.runner_root_volume_initialization_rate.x86_64)
    }
  }

  tags = {
    Name = "github-runner-webhook"
  }

  # Additive grants and cleanup come first, controller second, broker user data
  # third, removal of the old PAT grants last. The controller recognizes the
  # actual fetched script, so a producer-only full apply can retain old user data.
  depends_on = [
    aws_dynamodb_table.runner_registration,
    aws_iam_role_policy.runner_lambda,
    aws_iam_role_policy.runner_bootstrap,
    aws_iam_role_policy.runner_bootstrap_controller,
    aws_lambda_function.runner_cleanup,
    aws_cloudwatch_log_subscription_filter.runner_loss_controller,
    # A runner launched into us-west-1c before its route exists can reach nothing,
    # and one launched before the IPv6 grant covers that subnet fails the IPv6 gate.
    aws_route_table_association.runner_us_west_1c,
    aws_iam_role_policy.runner,
  ]
}

# ============================================
# IAM Role for Lambda
# ============================================

resource "aws_iam_role" "runner_lambda" {
  count = var.enable_github_runner ? 1 : 0
  name  = "github-runner-lambda-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "runner_lambda" {
  count = var.enable_github_runner ? 1 : 0
  name  = "github-runner-lambda-policy"
  role  = aws_iam_role.runner_lambda[0].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = flatten([for name in ["github-runner-webhook", "github-runner-cleanup", "github-runner-reuse"] : [
          "arn:aws:logs:us-west-1:${data.aws_caller_identity.current.account_id}:log-group:/aws/lambda/${name}",
          "arn:aws:logs:us-west-1:${data.aws_caller_identity.current.account_id}:log-group:/aws/lambda/${name}:*",
        ]])
      },
      {
        # DescribeSnapshots: the cleanup function looks for snapshots of runner images that no longer exist.
        Effect   = "Allow"
        Action   = ["ec2:DescribeImages", "ec2:DescribeInstances", "ec2:DescribeSnapshots"]
        Resource = "*"
      },
      {
        Sid      = "LaunchApprovedRunnerImages"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = [for r in local.runner_regions : "arn:aws:ec2:${r}::image/*"]
        Condition = {
          StringEquals = {
            "ec2:Owner"               = data.aws_caller_identity.current.account_id
            "aws:ResourceTag/Purpose" = "github-runner"
          }
        }
      },
      {
        Sid    = "LaunchExactRunnerNetwork"
        Effect = "Allow"
        Action = "ec2:RunInstances"
        Resource = concat(local.runner_fcvm_subnet_arns, local.runner_fcvm_sg_arns,
        [for r in local.runner_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:key-pair/fcvm-ec2"])
      },
      {
        Sid      = "LaunchTaggedRunnerInstance"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = [for r in local.runner_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:instance/*"]
        Condition = {
          StringEquals = { "aws:RequestTag/Role" = "github-runner", "ec2:MetadataHttpTokens" = "required" }
          ArnEquals    = { "ec2:InstanceProfile" = aws_iam_instance_profile.runner[0].arn }
        }
      },
      {
        Sid      = "LaunchTaggedRunnerENI"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = [for r in local.runner_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:network-interface/*"]
        Condition = {
          StringEquals = { "aws:RequestTag/Role" = "github-runner" }
          ArnEquals    = { "ec2:Subnet" = local.runner_fcvm_subnet_arns }
        }
      },
      {
        Sid      = "LaunchEncryptedRunnerVolume"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = [for r in local.runner_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:volume/*"]
        Condition = {
          StringEquals = { "aws:RequestTag/Role" = "github-runner" }
          Bool         = { "ec2:Encrypted" = "true" }
        }
      },
      {
        Sid      = "TagOnlyDuringRunnerLaunch"
        Effect   = "Allow"
        Action   = "ec2:CreateTags"
        Resource = flatten([for r in local.runner_regions : [for kind in ["instance", "volume", "network-interface"] : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:${kind}/*"]])
        Condition = {
          StringEquals                = { "ec2:CreateAction" = "RunInstances", "aws:RequestTag/Role" = "github-runner" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["Name", "Role", "Repo", "JobId", "Architecture", "Market", "LeaseExpires", "InspectorEc2Exclusion", "RunnerRegistrationProtocol"] }
        }
      },
      {
        Sid      = "UpdateRunnerLeaseOnly"
        Effect   = "Allow"
        Action   = "ec2:CreateTags"
        Resource = [for r in local.runner_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:instance/*"]
        Condition = {
          StringEquals                = { "aws:ResourceTag/Role" = "github-runner" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["LeaseExpires", "RunnerSeenAt", "CapacityFailedAt"] }
        }
      },
      {
        # Even an additive broad tag Allow cannot make the controller adopt a
        # dev/admin host or AMI builder. Deny every non-lease key, including
        # case variants of Name/Role (resource-tag condition keys ignore case).
        Sid      = "DenyNonLeaseTagChangesOutsideLaunch"
        Effect   = "Deny"
        Action   = "ec2:CreateTags"
        Resource = "*"
        Condition = {
          StringNotEqualsIfExists       = { "ec2:CreateAction" = "RunInstances" }
          "ForAnyValue:StringNotEquals" = { "aws:TagKeys" = ["LeaseExpires", "RunnerSeenAt", "CapacityFailedAt"] }
        }
      },
      {
        Sid      = "TerminateRunnerOnly"
        Effect   = "Allow"
        Action   = "ec2:TerminateInstances"
        Resource = [for r in local.runner_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:instance/*"]
        Condition = {
          StringEquals = { "aws:ResourceTag/Role" = "github-runner" }
        }
      },
      {
        # The existing cleanup function also reaps failed AMI builders. It never
        # tags this Name, so retaining that narrow reaper is not an adoption path.
        Sid      = "ReapExistingTemporaryAMIBuilder"
        Effect   = "Allow"
        Action   = "ec2:TerminateInstances"
        Resource = "arn:aws:ec2:us-west-1:${data.aws_caller_identity.current.account_id}:instance/*" # builders only ever run in us-west-1a
        Condition = {
          StringEquals = { "aws:ResourceTag/Name" = "ami-builder-temp" }
        }
      },
      {
        # The cleanup function also prunes the runner images the builder never published: a candidate no run
        # judged, or an image a run rejected (ejc3/fcvm scripts/build-ami.sh). The builder role cannot
        # deregister. Never a published image: Purpose=github-runner is not in the list.
        Sid      = "PruneUnpublishedRunnerImage"
        Effect   = "Allow"
        Action   = "ec2:DeregisterImage"
        Resource = "arn:aws:ec2:us-west-1::image/*" # images are built in us-west-1 only
        Condition = {
          StringEquals = { "aws:ResourceTag/Purpose" = ["github-runner-candidate", "github-runner-failed"] }
        }
      },
      {
        # The snapshot of a pruned image, at once or on a later poll as an orphan. The builder tags every runner
        # image's snapshot Purpose=github-runner, published or not, and EC2 refuses to delete a snapshot a
        # registered image uses, so this removes the snapshot of an image that is already gone and no other.
        Sid      = "DeletePrunedRunnerImageSnapshot"
        Effect   = "Allow"
        Action   = "ec2:DeleteSnapshot"
        Resource = "arn:aws:ec2:us-west-1::snapshot/*" # images are built in us-west-1 only
        Condition = {
          StringEquals = { "aws:ResourceTag/Purpose" = "github-runner" }
        }
      },
      {
        # Every controller launch uses github-runner-profile. This restriction
        # is independent of the later user-data and EC2 tag-policy migration.
        Sid      = "PassRunnerRoleToEC2Only"
        Effect   = "Allow"
        Action   = "iam:PassRole"
        Resource = aws_iam_role.runner[0].arn
        Condition = {
          StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" }
        }
      },
      {
        # A future additive Allow must not restore an admin-profile launch path.
        Sid         = "DenyPassingOtherRoles"
        Effect      = "Deny"
        Action      = "iam:PassRole"
        NotResource = aws_iam_role.runner[0].arn
      },
      {
        Sid      = "DenyPassingRunnerRoleOutsideEC2"
        Effect   = "Deny"
        Action   = "iam:PassRole"
        Resource = aws_iam_role.runner[0].arn
        Condition = {
          StringNotEqualsIfExists = { "iam:PassedToService" = "ec2.amazonaws.com" }
        }
      },
      {
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = [for name in ["pat", "user-data"] : "arn:aws:ssm:us-west-1:${data.aws_caller_identity.current.account_id}:parameter/github-runner/${name}"]
      },
      {
        Effect   = "Allow"
        Action   = ["lambda:InvokeFunction"]
        Resource = [for name in ["github-runner-webhook", "github-runner-reuse"] : "arn:aws:lambda:us-west-1:928413605543:function:${name}"]
      },
      {
        Effect = "Allow"
        # GetItem and PutItem for the cleanup claim; UpdateItem for the webhook's
        # conditional reuse window and one-job claim on a warm host's row.
        Action = [
          "dynamodb:GetItem",
          "dynamodb:PutItem",
          "dynamodb:UpdateItem"
        ]
        Resource = aws_dynamodb_table.runner_registration[0].arn
      }
    ]
  })
}

# ============================================
# API Gateway for Webhook
# ============================================

resource "aws_apigatewayv2_api" "runner_webhook" {
  count         = var.enable_github_runner ? 1 : 0
  name          = "github-runner-webhook"
  protocol_type = "HTTP"
}

resource "aws_apigatewayv2_stage" "runner_webhook" {
  count       = var.enable_github_runner ? 1 : 0
  api_id      = aws_apigatewayv2_api.runner_webhook[0].id
  name        = "$default"
  auto_deploy = true
}

# Deliveries go to github-runner-webhook-front (runner-webhook-front.tf), which verifies them
# and queues them for the webhook. integration_uri updates this integration in place, so the
# route, its target and the URL GitHub posts to are unchanged; depends_on puts API Gateway's
# permission to invoke the front in place before any request can reach it.
resource "aws_apigatewayv2_integration" "runner_webhook" {
  count              = var.enable_github_runner ? 1 : 0
  api_id             = aws_apigatewayv2_api.runner_webhook[0].id
  integration_type   = "AWS_PROXY"
  integration_uri    = aws_lambda_function.runner_webhook_front[0].invoke_arn
  integration_method = "POST"

  depends_on = [aws_lambda_permission.runner_webhook_front]
}

resource "aws_apigatewayv2_route" "runner_webhook" {
  count     = var.enable_github_runner ? 1 : 0
  api_id    = aws_apigatewayv2_api.runner_webhook[0].id
  route_key = "POST /webhook"
  target    = "integrations/${aws_apigatewayv2_integration.runner_webhook[0].id}"
}

# API Gateway has no permission to invoke the webhook itself. Deliveries reach it only through
# github-runner-webhook-front and its delivery alias. The permission that let API Gateway call
# the webhook directly was removed one apply after the integration moved to the front: in the
# same apply, its deletion and the integration update have no ordering between them, and a
# delivery could have met the old integration without the permission.

# ============================================
# Variables
# ============================================

variable "enable_github_runner" {
  description = "Enable GitHub Actions runner infrastructure"
  type        = bool
  default     = true
}

# ============================================
# Webhook HMAC secret -- generated once, written to both sides
# ============================================
#
# The secret GitHub signs `workflow_job` deliveries with, and the secret the Lambda
# verifies them against, are now the same Terraform-generated value. They used to be two
# hand-carried copies: an operator pasted one string into GitHub's webhook form and a
# matching one into the gitignored `terraform.tfvars` as `github_webhook_secret`. Nothing
# checked that the copies still agreed, and at some point they stopped agreeing.
#
# `verify_signature` fails closed, so the mismatch was total: every one of the 5,026
# deliveries GitHub still retains for hook 589197362 (2026-08-05T21:11Z through
# 2026-08-07T22:49Z) returned 401 or 503 and not one returned 200. Event-driven scale-up
# was dead for two days -- the pool survived only on the five-minute cleanup poll, which
# contributed to a multi-hour runner-pool collapse on 2026-08-07.
#
# No human chooses, transcribes, or stores this value now, so the two halves cannot drift.

resource "random_password" "github_webhook" {
  count = var.enable_github_runner ? 1 : 0

  # Alphanumeric on purpose. An HMAC-SHA256 key gains nothing from punctuation, and the
  # value passes through a Lambda environment variable, a JSON API body and whatever
  # someone eventually pastes into a shell to debug it. 64 chars is ~380 bits.
  length  = 64
  special = false
}

# ============================================
# GitHub side of the webhook
# ============================================
#
# CREDENTIALS: a dedicated fine-grained PAT in Secrets Manager, the same shape as the
# Cloudflare token in `cloudflare.tf` -- minted by hand, never in the repo, and readable
# only by the administrator roles that run Terraform. It needs exactly one repository
# permission on `ejc3/fcvm`: **Webhooks: Read and write** (the classic-PAT equivalent is
# `admin:repo_hook`). Nothing else.
#
# Why a third token rather than reusing one of the two that already exist: measured on
# 2026-08-07, neither can do this. `github-pat-ejc3` (Secrets Manager, readable by
# `dev-server-role` on both metal boxes) and `/github-runner/pat` (SSM, readable by the
# runner instance role, i.e. by CI jobs) are both fine-grained PATs without the Webhooks
# permission -- each returns 403 "Resource not accessible by personal access token" on
# `GET /repos/ejc3/fcvm/hooks`. Adding the permission to either would let any dev box, or
# any job running on a self-hosted runner, repoint or disable the CI webhook. This account
# already keeps GitHub PATs scoped one per purpose; this is the third.

# Gated so that disabling the runner stack (or losing the secret) can never break
# unrelated plans: an ungated data source is read on EVERY plan, and a missing
# secret would fail the documented one-flip teardown along with everything else.
data "aws_secretsmanager_secret_version" "github_webhook_admin_pat" {
  count     = var.enable_github_runner ? 1 : 0
  secret_id = "github-webhook-admin-pat"
}

provider "github" {
  owner = "ejc3"
  token = var.enable_github_runner ? data.aws_secretsmanager_secret_version.github_webhook_admin_pat[0].secret_string : null
}

# The pre-existing hook is 589197362 and MUST be imported before the first apply, or this
# creates a second hook delivering to the same URL:
#
#   terraform import 'github_repository_webhook.runner[0]' fcvm/589197362
#
# Not a declarative `import` block: this resource is count-gated, and an import block whose
# `to` is `...runner[0]` fails to resolve the moment `enable_github_runner` goes false,
# which would break the documented one-flip teardown. Cloudflare's resources were adopted
# with the same CLI import, so this matches how the rest of the repo was reconciled.
#
# Its live configuration already matches every attribute below, so the import is clean and
# in-place: only `repository` is ForceNew, and GitHub never returns the secret. The first
# plan after import therefore shows no replacement of the hook -- just the in-place
# `configuration.secret` change from the API's "********" placeholder to the generated
# value, alongside the creation of `random_password.github_webhook[0]` itself and the
# webhook Lambda's WEBHOOK_SECRET env update that consumes it. The hook keeps its id.
resource "github_repository_webhook" "runner" {
  count      = var.enable_github_runner ? 1 : 0
  repository = "fcvm"
  events     = ["workflow_job"]
  active     = true

  configuration {
    url          = "${aws_apigatewayv2_api.runner_webhook[0].api_endpoint}/webhook"
    content_type = "json"
    insecure_ssl = false
    secret       = random_password.github_webhook[0].result
  }

  # Only the API Gateway is referenced above, so without this the hook could be created
  # before the Lambda behind that route exists. Ordering it after the function means
  # GitHub is never pointed at a live URL with nothing to answer it, and it fixes the
  # direction of a rotation window: Lambda takes the new secret first, GitHub second.
  #
  # Rotation (`terraform apply -replace='random_password.github_webhook[0]'`) changes both
  # halves in one apply, but not atomically -- for the seconds between the two API calls
  # GitHub still signs with the old value and deliveries 401. That is the fail-closed
  # direction and the five-minute cleanup poll picks up anything missed, so it is fine.
  depends_on = [aws_lambda_function.runner_webhook]
}

# ============================================
# Outputs
# ============================================

output "runner_webhook_url" {
  description = "URL for GitHub webhook"
  value       = var.enable_github_runner ? "${aws_apigatewayv2_api.runner_webhook[0].api_endpoint}/webhook" : null
}

# ============================================
# Shared user data for runners
# ============================================

locals {
  # User data for pre-baked AMI - just set permissions and register runner
  # NOTE: Heredoc content starts at column 0 because <<-EOF only strips tabs, not spaces
  runner_user_data = <<-EOF
#!/bin/bash
set -euxo pipefail

# Disable apt auto-updates (daemon-reexec kills runner services)
systemctl stop apt-daily.timer apt-daily-upgrade.timer || true
systemctl disable apt-daily.timer apt-daily-upgrade.timer || true
systemctl mask apt-daily.service apt-daily-upgrade.service || true

# Console logging
cat >> /etc/rsyslog.d/50-console.conf << 'RSYSLOG'
*.emerg;*.alert;*.crit;*.err /dev/ttyS0
kern.* /dev/ttyS0
RSYSLOG
systemctl restart rsyslog || true
sysctl -w kernel.printk="7 4 1 7" || true

# Mount NVMe as btrfs RAID0 at /mnt/fcvm-btrfs
ROOT_DEV=$(lsblk -no PKNAME $(findmnt -no SOURCE /) | head -1)
# `|| true`: on a storeless instance type grep matches nothing and returns 1,
# which under `set -e` killed the whole bootstrap right here -- before the
# NVME_COUNT check below could report anything, before the IPv6 gate, and before
# registration. The box then sat billing, unregistered, with the real reason
# only visible in its console log.
NVME_DEVS=$(lsblk -dn -o NAME,TYPE | awk '$2=="disk" && /^nvme/ {print $1}' | grep -v "^$ROOT_DEV$" || true)
NVME_COUNT=$(echo "$NVME_DEVS" | wc -w)
if [ "$NVME_COUNT" -eq 0 ]; then
  echo "FATAL: no instance-store NVMe on this instance type; /mnt/fcvm-btrfs cannot be built, refusing to register this runner"
  lsblk -dn -o NAME,TYPE,SIZE || true
  exit 1
fi
if [ "$NVME_COUNT" -gt 0 ]; then
  CURRENT_MOUNT=$(findmnt -no SOURCE /mnt/fcvm-btrfs 2>/dev/null || true)
  BTRFS_DEVS=$(btrfs filesystem show /mnt/fcvm-btrfs 2>/dev/null | grep -c 'devid' || echo 0)
  if [[ "$CURRENT_MOUNT" == /dev/nvme* ]] && [ "$BTRFS_DEVS" -ge "$NVME_COUNT" ]; then
    echo "RAID0 already mounted ($BTRFS_DEVS devices), skipping"
    # user_subvol_rm_allowed: fcvm deletes a clone's disk subvolume whole without root (see the mounts below).
    mount -o remount,user_subvol_rm_allowed /mnt/fcvm-btrfs || echo "WARNING: could not add user_subvol_rm_allowed to /mnt/fcvm-btrfs"
  else
    # Unmount existing (loop from AMI or single-NVMe from old service)
    mountpoint -q /mnt/fcvm-btrfs && umount /mnt/fcvm-btrfs || true
    which mkfs.btrfs || apt-get install -y btrfs-progs
    mkdir -p /mnt/fcvm-btrfs
    if [ "$NVME_COUNT" -ge 2 ]; then
      NVME_PATHS=$(echo "$NVME_DEVS" | sed 's|^|/dev/|' | tr '\n' ' ')
      echo "RAID0 across $NVME_COUNT NVMe: $NVME_PATHS"
      mkfs.btrfs -f -d raid0 -m raid0 $NVME_PATHS
      mount -o user_subvol_rm_allowed $(echo "$NVME_PATHS" | awk '{print $1}') /mnt/fcvm-btrfs
    else
      NVME_DEV=$(echo "$NVME_DEVS" | head -1)
      echo "Setting up NVMe as btrfs: /dev/$NVME_DEV"
      mkfs.btrfs -f /dev/$NVME_DEV
      mount -o user_subvol_rm_allowed /dev/$NVME_DEV /mnt/fcvm-btrfs
    fi
    chmod 1777 /mnt/fcvm-btrfs
  fi

  mkdir -p /mnt/fcvm-btrfs/{kernels,rootfs,initrd,state,snapshots,vm-disks,cache,image-cache,containers,cargo-target}
  chown -R ubuntu:ubuntu /mnt/fcvm-btrfs
  mkdir -p /home/ubuntu/.local/share
  ln -sf /mnt/fcvm-btrfs/containers /home/ubuntu/.local/share/containers
  chown -R ubuntu:ubuntu /home/ubuntu/.local
  echo 'export CARGO_TARGET_DIR=/mnt/fcvm-btrfs/cargo-target' >> /home/ubuntu/.bashrc
fi

# Runtime permissions
chmod 666 /dev/kvm
[ -e /dev/userfaultfd ] || mknod /dev/userfaultfd c 10 126
chmod 666 /dev/userfaultfd
sysctl -w vm.unprivileged_userfaultfd=1
sysctl -w kernel.unprivileged_userns_clone=1 || true
# Ubuntu 24.04's AppArmor default refuses unprivileged user namespaces; Buck2 checks need them (dolphin-labs#7230).
sysctl -w kernel.apparmor_restrict_unprivileged_userns=0 || true
iptables -P FORWARD ACCEPT || true

# Assign a global IPv6 address, make the OS acquire it, and PROVE it before
# this runner is allowed to register.
#
# AWS run_instances can't set both Ipv6AddressCount and Ipv6PrefixCount in the same
# NetworkInterfaces entry, so we assign the IPv6 address post-launch. Assigning it
# to the ENI is only half the job: the guest still has to pick it up over DHCPv6,
# on its own schedule. On 2026-08-15 a job ran on a runner whose ENI already held
# 2600:1f1c:208:c01::baca while the OS had no global IPv6 at all; every routed and
# IPv6 test failed with "No global IPv6 address found on host", which reads as a
# code flake rather than the runner defect it is. A runner that cannot run the
# suite must not take jobs, so this fails closed: no address, no registration.

# Same rule fcvm uses (detect_host_ipv6 in src/network/routed.rs): a
# non-deprecated scope-global inet6 that is not a ULA, either carrying a /64
# prefix or a /128 backed by an on-link /64 route.
have_global_v6() {
  local addrs a p
  addrs=$(ip -6 addr show scope global 2>/dev/null | awk '/inet6 /&&!/deprecated/{print $2}' | grep -v '^fd') || return 1
  [ -n "$addrs" ] || return 1
  if echo "$addrs" | grep -q '/64$'; then return 0; fi
  for a in $addrs; do
    p=$(echo "$a" | cut -d/ -f1 | awk -F: '{printf "%s:%s:%s:%s", $1,$2,$3,$4}')
    if ip -6 route show | grep -q "^$p::/64 "; then return 0; fi
  done
  return 1
}

# An IMDSv2 session token must not reach xtrace, which cloud-init copies into its log,
# the journal and the serial console: not its assignment, and not the curl header
# lines that carry it. Tracing pauses while a token is held and resumes only if the
# caller had it on; the values the trace used to show are echoed instead.
case $- in *x*) IMDS_XTRACE=1 ;; *) IMDS_XTRACE= ;; esac
{ set +x; } 2>/dev/null
TOKEN6=$(curl -s -X PUT "http://169.254.169.254/latest/api/token" -H "X-aws-ec2-metadata-token-ttl-seconds: 21600")
MAC=$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN6" http://169.254.169.254/latest/meta-data/mac)
ENI_ID=$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN6" "http://169.254.169.254/latest/meta-data/network/interfaces/macs/$MAC/interface-id")
REGION=$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN6" http://169.254.169.254/latest/meta-data/placement/region)
unset TOKEN6
echo "IMDS: MAC=$MAC ENI_ID=$ENI_ID REGION=$REGION"
if [ -n "$IMDS_XTRACE" ]; then set -x; fi

# Idempotent: only add an address if the ENI has none, and retry the API rather
# than letting one throttled call decide the fate of the instance.
ENI_V6=$(aws ec2 describe-network-interfaces --network-interface-ids "$ENI_ID" --region "$REGION" \
  --query 'NetworkInterfaces[0].Ipv6Addresses[*].Ipv6Address' --output text 2>/dev/null || true)
if [ -z "$ENI_V6" ]; then
  for attempt in 1 2 3 4 5; do
    if aws ec2 assign-ipv6-addresses --network-interface-id "$ENI_ID" --ipv6-address-count 1 --region "$REGION"; then
      echo "IPv6 address assigned to $ENI_ID"
      break
    fi
    sleep $((attempt * 3))
  done
else
  echo "ENI $ENI_ID already holds IPv6: $ENI_V6"
fi

# Ask the OS for it now instead of waiting for the next DHCPv6 renew.
V6_IFACE=$(ip -o -4 route show to default | awk '{print $5; exit}')
for round in 1 2 3; do
  if have_global_v6; then break; fi
  netplan apply || true
  networkctl renew "$V6_IFACE" || true
  for i in $(seq 1 15); do
    if have_global_v6; then break; fi
    sleep 2
  done
done

if ! have_global_v6; then
  echo "FATAL: no global IPv6 on $V6_IFACE after assign+renew; refusing to register this runner"
  ip -6 addr show || true
  ip -6 route show || true
  exit 1
fi
echo "global IPv6 ready on $V6_IFACE:"
ip -6 addr show scope global

# Raise dirty_ratio to prevent writeback throttling during snapshot creation
sysctl -w vm.dirty_ratio=80
sysctl -w vm.dirty_background_ratio=50

# Fix podman rootless, enable linger, SSH keys
sort -u /etc/subuid > /tmp/subuid && mv /tmp/subuid /etc/subuid
sort -u /etc/subgid > /tmp/subgid && mv /tmp/subgid /etc/subgid
loginctl enable-linger ubuntu
mkdir -p /home/ubuntu/.ssh
echo "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINwtXjjTCVgT9OR3qrnz3zDkV2GveuCBlWFXSOBG2joe fcvm-ec2" >> /home/ubuntu/.ssh/authorized_keys
echo "${trimspace(tls_private_key.dev_to_runner.public_key_openssh)}" >> /home/ubuntu/.ssh/authorized_keys
chown -R ubuntu:ubuntu /home/ubuntu/.ssh
chmod 700 /home/ubuntu/.ssh
chmod 600 /home/ubuntu/.ssh/authorized_keys

snap start amazon-ssm-agent || true
case $- in *x*) IMDS_XTRACE=1 ;; *) IMDS_XTRACE= ;; esac
{ set +x; } 2>/dev/null
TOKEN=$(curl -s -X PUT "http://169.254.169.254/latest/api/token" -H "X-aws-ec2-metadata-token-ttl-seconds: 21600")
INSTANCE_ID=$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/instance-id)
# An on-demand host also registers with the on-demand label, the one a rerun asks
# for (ON_DEMAND_LABEL in the webhook): a spot reclaim cannot end it again.
INSTANCE_LIFE_CYCLE=$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/instance-life-cycle)
unset TOKEN
echo "IMDS: INSTANCE_ID=$INSTANCE_ID INSTANCE_LIFE_CYCLE=$INSTANCE_LIFE_CYCLE"
if [ -n "$IMDS_XTRACE" ]; then set -x; fi
ARCH=$(uname -m)

if [ "$ARCH" = "aarch64" ]; then
  RUNNER_ARCH="arm64"
  RUNNER_LABEL="ARM64"
else
  RUNNER_ARCH="x64"
  RUNNER_LABEL="X64"
fi

# Keep this release and its official asset digests with the verified wrapper
# contract in GITHUB-RUNNERS.md; updates are reviewed, not discovered at boot.
RUNNER_VERSION="2.338.2"
case "$RUNNER_ARCH" in
  arm64) RUNNER_SHA256="670adb2f268fe21dcbb58b3db0e0aa9d5b3bddfe2c651481336e561ff86de945" ;;
  x64) RUNNER_SHA256="baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40" ;;
  *) echo "FATAL: unverified runner architecture $RUNNER_ARCH"; exit 1 ;;
esac
RUNNER_URL="https://github.com/actions/runner/releases/download/v$${RUNNER_VERSION}/actions-runner-linux-$${RUNNER_ARCH}-$${RUNNER_VERSION}.tar.gz"
mkdir -p /opt/actions-runner
cd /opt/actions-runner
if ! curl -fLsS --connect-timeout 10 --max-time 300 --retry 2 "$RUNNER_URL" -o runner.tar.gz; then
  echo "FATAL: verified runner package download failed; refusing to register"
  exit 1
fi
if ! printf '%s  %s\n' "$RUNNER_SHA256" runner.tar.gz | sha256sum --check --status; then
  echo "FATAL: runner package checksum mismatch; refusing to extract or register"
  exit 1
fi
tar xzf runner.tar.gz
rm runner.tar.gz
chown -R ubuntu:ubuntu /opt/actions-runner

# A runner must not take a job while a package install is running: a CI job's
# apt-get fails at once on a held lock. On 2026-09-13 three fcvm jobs lost
# "Install dependencies" to Amazon Inspector's SSM agent running
# `apt install ./inspector-vm-scanner.deb` about 90 s after boot. Runners carry
# InspectorEc2Exclusion; this gate covers any other install the agent pushes.
#
# apt_locks_busy reports whether any process has an apt or dpkg lock file open,
# read from /proc so it depends on no tool the image might lack.
apt_locks_busy() {
  local root=$${1:-/proc} fd target
  for fd in "$root"/[0-9]*/fd/*; do
    target=$(readlink "$fd" 2>/dev/null) || continue
    case "$target" in
      /var/lib/dpkg/lock-frontend|/var/lib/dpkg/lock|/var/lib/apt/lists/lock|/var/cache/apt/archives/lock) return 0 ;;
    esac
  done
  return 1
}
# wait_for_apt_quiet QUIET_CHECKS DEADLINE_S: 0 once the locks have been free for
# QUIET_CHECKS consecutive one-second checks, 1 if the deadline passes first.
wait_for_apt_quiet() {
  local quiet=0 deadline=$((SECONDS + $2))
  while [ "$SECONDS" -lt "$deadline" ]; do
    if apt_locks_busy; then quiet=0; else quiet=$((quiet + 1)); fi
    if [ "$quiet" -ge "$1" ]; then return 0; fi
    sleep 1
  done
  return 1
}
# The check reads every open file descriptor each second; keep that out of xtrace.
set +x
if ! wait_for_apt_quiet 20 600; then
  echo "FATAL: apt or dpkg is still installing after 600 s; refusing to register this runner"
  exit 1
fi
set -x

# Do not xtrace either token into cloud-init or the serial console.
set +x
# fcvm-runner-job registers this host for one job at a time: `first` at boot,
# `next` after a job whose runner exited cleanly, and `after`, the runner
# service's ExecStopPost, picks between `next` and poweroff. Any failure, or no
# credential inside the wait, powers the host off, which terminates it.
# REGION (from IMDS above) is where THIS host is: EC2 calls about its own network and its ARN. The control plane (the SSM
# bootstrap credential, the DynamoDB registration table) does not move with the runners: CONTROL_REGION stays put.
CONTROL_REGION="${local.runner_control_region}"
if [ "$INSTANCE_LIFE_CYCLE" = on-demand ]; then RUNNER_LABELS="$RUNNER_LABEL,on-demand"; else RUNNER_LABELS="$RUNNER_LABEL"; fi
printf 'INSTANCE_ID=%s\nREGION=%s\nCONTROL_REGION=%s\nRUNNER_LABEL=%s\nRUNNER_LABELS=%s\n' "$INSTANCE_ID" "$REGION" "$CONTROL_REGION" "$RUNNER_LABEL" "$RUNNER_LABELS" > /etc/fcvm-runner.env
cat > /etc/systemd/system/fcvm-runner-next.service <<'NEXT_JOB_SERVICE'
[Unit]
Description=Register this runner host for its next job, or power it off
FailureAction=poweroff
[Service]
Type=oneshot
EnvironmentFile=/etc/fcvm-runner.env
ExecStart=/usr/local/sbin/fcvm-runner-job next
TimeoutStartSec=600
NEXT_JOB_SERVICE
cat > /usr/local/sbin/fcvm-runner-job <<'RUNNER_JOB'
#!/bin/bash
set -euo pipefail
MODE=$1
if [ "$MODE" = after ]; then
  if [ "$${SERVICE_RESULT:-}" = success ]; then
    exec systemctl --no-block start fcvm-runner-next.service
  fi
  echo "runner service ended with result $${SERVICE_RESULT:-unknown}; not taking another job"
  [ -r /etc/fcvm-runner.env ] && . /etc/fcvm-runner.env || true
  if [ -n "$${INSTANCE_ID:-}" ] && command -v aws >/dev/null 2>&1; then
    S=$(tr -d '\r\n' < /opt/actions-runner/.service 2>/dev/null || true)
    G=/aws/ec2/github-runner-exit
    R=$${CONTROL_REGION:-us-west-1}
    M=$(jq -cn --arg i "$INSTANCE_ID" --arg r "$${REGION:-}" --arg s "$${SERVICE_RESULT:-unknown}" \
      --arg c "$${EXIT_CODE:-}/$${EXIT_STATUS:-}" --arg l "$(cat /proc/loadavg 2>/dev/null || true)" \
      --arg j "$([ -n "$S" ] && journalctl -u "$S" --no-pager -n 40 2>/dev/null | tail -c 16000 || true)" \
      '[{timestamp:(now*1000|floor),message:({event:"runner_abnormal_exit",instance_id:$i,region:$r,result:$s,exit:$c,loadavg:$l,journal:$j}|tojson)}]' 2>/dev/null || true)
    if [ -n "$M" ]; then
      AWS_MAX_ATTEMPTS=1 timeout -k 2 6 aws logs create-log-stream --region "$R" --log-group-name "$G" --log-stream-name "$INSTANCE_ID" >/dev/null 2>&1 || true
      AWS_MAX_ATTEMPTS=1 timeout -k 2 6 aws logs put-log-events --region "$R" --log-group-name "$G" --log-stream-name "$INSTANCE_ID" --log-events "$M" >/dev/null 2>&1 || true
    fi
  fi
  exec systemctl --no-block poweroff
fi
cd /opt/actions-runner
BOOTSTRAP_PARAM="/github-runner/bootstrap/$INSTANCE_ID"
REG_TOKEN=""
bootstrap_ssm() {
  # Bound credential operations, including SDK credential discovery and retry.
  AWS_MAX_ATTEMPTS=1 timeout --kill-after=2 12 aws ssm "$@" \
    --region "$${CONTROL_REGION:-$REGION}" --cli-connect-timeout 3 --cli-read-timeout 5
}
runner_bootstrap_exit() {
  local status=$?
  trap - EXIT
  unset REG_TOKEN
  if [ "$status" -ne 0 ]; then
    echo "FATAL: runner bootstrap failed; deleting its credential and requesting disposable-host shutdown"
    bootstrap_ssm delete-parameter --name "$BOOTSTRAP_PARAM" >/dev/null 2>&1 || true
    systemctl --no-block poweroff || true
  fi
  exit "$status"
}
trap runner_bootstrap_exit EXIT
case "$MODE" in
  first|next) ;;
  *) echo "FATAL: unknown fcvm-runner-job mode $MODE"; exit 1 ;;
esac

# This script holds two secrets: an IMDSv2 session token here, and the registration
# credential below. Neither reaches xtrace, even when the script runs under bash -x or
# with SHELLOPTS=xtrace; tracing resumes as the caller had it once each is unset.
case $- in *x*) JOB_XTRACE=1 ;; *) JOB_XTRACE= ;; esac
{ set +x; } 2>/dev/null
TOKEN=$(curl -fsS -X PUT "http://169.254.169.254/latest/api/token" \
  -H "X-aws-ec2-metadata-token-ttl-seconds: 300")
IDENTITY_DOCUMENT=$(curl -fsS -H "X-aws-ec2-metadata-token: $TOKEN" \
  http://169.254.169.254/latest/dynamic/instance-identity/document)
unset TOKEN
if [ -n "$JOB_XTRACE" ]; then set -x; fi
ACCOUNT_ID=$(printf '%s' "$IDENTITY_DOCUMENT" | jq -er \
  '.accountId | select(type == "string" and test("^[0-9]{12}$"))')
IDENTITY_REGION=$(printf '%s' "$IDENTITY_DOCUMENT" | jq -er \
  '.region | select(type == "string" and length > 0)')
if [ "$IDENTITY_REGION" != "$REGION" ]; then
  echo "FATAL: instance identity region $IDENTITY_REGION does not match $REGION; refusing to register this runner"
  exit 1
fi
INSTANCE_ARN="arn:aws:ec2:$REGION:$ACCOUNT_ID:instance/$INSTANCE_ID"
REGISTRATION_TABLE="${local.runner_registration_table_name}"
RUNNER_NAME="runner-$INSTANCE_ID"
REGISTRATION_KEY=$(jq -cn --arg arn "$INSTANCE_ARN" '{InstanceArn: {S: $arn}}')

# At boot, bootstrap and cleanup both conditionally create this row. A next job
# replaces it only while it still names this host's previous runner.
CLAIM=(--condition-expression 'attribute_not_exists(InstanceArn)')
if [ "$MODE" = next ]; then
  # GitHub removed the ephemeral registration when its job ended, and config.sh
  # refuses to configure over the local files that registration left.
  rm -f .runner .credentials .credentials_rsaparams
  if ! PREVIOUS_RUNNER_ID=$(aws dynamodb get-item --table-name "$REGISTRATION_TABLE" \
      --key "$REGISTRATION_KEY" --consistent-read --region "$${CONTROL_REGION:-$REGION}" --output json \
      | jq -er --arg arn "$INSTANCE_ARN" --arg instance_id "$INSTANCE_ID" \
        --arg runner_name "$RUNNER_NAME" '.Item | select(.InstanceArn.S == $arn
        and .State.S == "registered" and .InstanceId.S == $instance_id
        and .RunnerName.S == $runner_name) | .RunnerId.N'); then
    echo "FATAL: registration row does not name this host's previous runner; refusing to take another job"
    exit 1
  fi
  CLAIM=(--condition-expression '#s = :registered AND RunnerId = :previous'
    --expression-attribute-names '{"#s":"State"}'
    --expression-attribute-values "$(jq -cn --arg id "$PREVIOUS_RUNNER_ID" \
      '{":registered": {S: "registered"}, ":previous": {N: $id}}')")
fi

# The controller can only tag a credential after RunInstances returns the id,
# and brokers a next job's only while this host can still be waiting for it.
case $- in *x*) JOB_XTRACE=1 ;; *) JOB_XTRACE= ;; esac
{ set +x; } 2>/dev/null
BOOTSTRAP_DEADLINE=$((SECONDS + 180))
for BOOTSTRAP_ATTEMPT in $(seq 1 36); do
  if [ "$SECONDS" -ge "$BOOTSTRAP_DEADLINE" ]; then break; fi
  REG_TOKEN=$(bootstrap_ssm get-parameter --name "$BOOTSTRAP_PARAM" --with-decryption \
    --query 'Parameter.Value' --output text 2>/dev/null || true)
  if [ -n "$REG_TOKEN" ] && [ "$REG_TOKEN" != "None" ]; then
    break
  fi
  sleep 5
done
if [ -z "$REG_TOKEN" ] || [ "$REG_TOKEN" = "None" ]; then
  echo "FATAL: no instance-bound registration credential; refusing to register this runner"
  exit 1
fi
# The credential goes on no command line. sudo logs the command it runs as COMMAND=
# in auth.log and the journal, which the job user reads through adm, and ps shows
# every process's arguments to every user. So it crosses sudo on stdin, and the
# unprivileged shell hands it to config.sh as ACTIONS_RUNNER_INPUT_TOKEN, which the
# runner reads when --token is absent and removes from its own environment. sudo
# still resets the environment, so the runner's .env and .path do not change.
sudo -u ubuntu bash -c 'ACTIONS_RUNNER_INPUT_TOKEN=$(cat) exec ./config.sh --url https://github.com/ejc3/fcvm "$@"' config \
  --name "$RUNNER_NAME" --labels "self-hosted,Linux,$${RUNNER_LABELS:-$RUNNER_LABEL}" --unattended --replace --ephemeral --disableupdate <<<"$REG_TOKEN"
unset REG_TOKEN
if [ -n "$JOB_XTRACE" ]; then set -x; fi

# `.runner` is the identity GitHub assigned, written by config.sh with
# camelCase keys (the runner serialises RunnerSettings through
# VssCamelCasePropertyNamesContractResolver). Refuse to start when config
# wrote anything other than this instance's name, or no positive id.
if ! RUNNER_ID=$(jq -er --arg expected "$RUNNER_NAME" '
  select(.agentName == $expected)
  | .agentId
  | select(type == "number" and . > 0 and floor == .)
' .runner); then
  echo "FATAL: configured runner identity does not match this instance; refusing to start runner service"
  exit 1
fi
REGISTERED_AT=$(date --utc +%Y-%m-%dT%H:%M:%S.%NZ)
REGISTRATION_ITEM=$(jq -cn \
  --arg arn "$INSTANCE_ARN" \
  --arg instance_id "$INSTANCE_ID" \
  --arg runner_name "$RUNNER_NAME" \
  --arg runner_id "$RUNNER_ID" \
  --arg registered_at "$REGISTERED_AT" \
  '{InstanceArn: {S: $arn}, State: {S: "registered"},
    InstanceId: {S: $instance_id}, RunnerName: {S: $runner_name},
    RunnerId: {N: $runner_id}, RegisteredAt: {S: $registered_at}}')

# Start the service only when this write won, or when a consistent read proves
# that a PutItem whose answer was lost did in fact write this exact identity.
if ! aws dynamodb put-item \
    --table-name "$REGISTRATION_TABLE" \
    --item "$REGISTRATION_ITEM" \
    "$${CLAIM[@]}" \
    --region "$${CONTROL_REGION:-$REGION}"; then
  REGISTRATION_ROW=$(aws dynamodb get-item \
    --table-name "$REGISTRATION_TABLE" \
    --key "$REGISTRATION_KEY" \
    --consistent-read \
    --region "$${CONTROL_REGION:-$REGION}" \
    --output json 2>/dev/null || true)
  if ! printf '%s' "$REGISTRATION_ROW" | jq -e \
      --arg arn "$INSTANCE_ARN" \
      --arg instance_id "$INSTANCE_ID" \
      --arg runner_name "$RUNNER_NAME" \
      --arg runner_id "$RUNNER_ID" \
      '.Item.InstanceArn.S == $arn
       and .Item.State.S == "registered"
       and .Item.InstanceId.S == $instance_id
       and .Item.RunnerName.S == $runner_name
       and .Item.RunnerId.N == $runner_id' >/dev/null; then
    echo "FATAL: cleanup won or registration ownership is unknown; refusing to start runner service"
    # The controller owns GitHub deregistration; no PAT is available on the
    # job host. Its cleanup pass removes the offline orphan after reap.
    exit 1
  fi
fi

# Jobs must never inherit a still-readable registration credential. Failure
# to delete is a hard gate, not a warning followed by service startup.
if ! bootstrap_ssm delete-parameter --name "$BOOTSTRAP_PARAM"; then
  echo "FATAL: bootstrap credential deletion failed; refusing to start runner service"
  exit 1
fi
if [ "$MODE" = first ]; then
  ./svc.sh install ubuntu
fi
RUNNER_SERVICE=$(tr -d '\r\n' < .service)
if [[ ! "$RUNNER_SERVICE" =~ ^actions\.runner\.[A-Za-z0-9_.-]+\.service$ ]]; then
  echo "FATAL: invalid runner service identity; refusing to start runner service"
  exit 1
fi
if [ "$MODE" = first ]; then
  mkdir -p "/etc/systemd/system/$RUNNER_SERVICE.d"
  cat > "/etc/systemd/system/$RUNNER_SERVICE.d/ephemeral.conf" <<'EPHEMERAL_SERVICE'
[Service]
Restart=no
Environment=GITHUB_ACTIONS_SERVICE_EXIT_AFTER_N_FAILURES=1
ExecStopPost=+/usr/local/sbin/fcvm-runner-job after
EPHEMERAL_SERVICE
  systemctl daemon-reload
fi
./svc.sh start
trap - EXIT
RUNNER_JOB
chmod 755 /usr/local/sbin/fcvm-runner-job
INSTANCE_ID="$INSTANCE_ID" REGION="$REGION" CONTROL_REGION="$CONTROL_REGION" RUNNER_LABEL="$RUNNER_LABEL" RUNNER_LABELS="$RUNNER_LABELS" /usr/local/sbin/fcvm-runner-job first
EOF

  # EC2 receives the script above without its whole-line comments. They stay here for
  # readers; shipped, they no longer fit. Once the next-job loop moved into the script,
  # Terraform's base64gzip of it measured about 8,740 characters against the 8,192 the
  # Advanced tier allows, and about 6,436 without comments. Pausing xtrace around the
  # IMDSv2 and registration tokens took the stripped script to about 6,624. A `#!` line
  # is not a comment and is kept. No line in the script carries data that starts with
  # `#`, and scripts/test-runner-userdata.sh checks that the stripped document still
  # parses.
  runner_user_data_document = join("\n", [
    for line in split("\n", local.runner_user_data) : line
    if !startswith(trimspace(line), "#") || startswith(line, "#!")
  ])
}

# SSM Parameter to store user_data (avoids Lambda 4KB env var limit)
#
# GZIPPED, not just base64. The two runner gates pushed this script from 5,482 to 8,386
# characters, and base64 inflates by a third: 11,184 against a hard ceiling of 8,192.
# Advanced is the largest SSM tier, so the apply failed outright --
#
#   ValidationException: The specified parameter value is too large.
#   Advanced-tier parameters support a maximum parameter value of 8192 characters.
#
# base64gzip brought it to 4,712; the registration claim took it to about 6,100. The
# next-job loop took the commented script past the limit again, so the value is now
# base64gzip of local.runner_user_data_document, the script without its whole-line
# comments: about 6,600 characters. What reads back from SSM has no comments.
#
# Safe because BOTH decoders are already in the path, and neither is new behaviour:
#   - cloud-init's EC2 datasource calls util.maybe_b64decode on the raw user-data
#     (sources/DataSourceEc2.py), which validates and decodes, or passes it through
#     untouched. That is why the existing double-encoding works at all: botocore
#     base64-encodes UserData again in before-parameter-build.ec2.RunInstances.
#   - cloud-init then calls util.decomp_gzip (user_data.py) on the payload.
#
# Anything that reads this parameter back must gunzip as well as decode:
#   aws ssm get-parameter ... --output text | base64 -d | gunzip
resource "aws_ssm_parameter" "runner_user_data" {
  count = var.enable_github_runner ? 1 : 0
  name  = "/github-runner/user-data"
  type  = "String"
  tier  = "Advanced"
  value = base64gzip(local.runner_user_data_document)
  tags = {
    Name = "github-runner-user-data"
  }

  # Never publish a broker-only document until its compatible controller and
  # instance-bound credential/claim grants exist. PAT/SSM retirement remains a
  # separate apply after trusted CI acceptance and old-boot drain: a dependency
  # graph cannot observe cloud-init or prove a runner finished its job.
  depends_on = [
    aws_dynamodb_table.runner_registration,
    aws_iam_role_policy.runner_bootstrap,
    aws_lambda_function.runner_webhook,
    aws_iam_role_policy.runner,
  ]
}

# ============================================
# Idle Runner Cleanup (runs every 5 minutes)
# ============================================

data "archive_file" "runner_cleanup" {
  type        = "zip"
  output_path = "${path.module}/.terraform/runner-cleanup.zip"

  source {
    content  = <<-EOF
      import boto3
      import urllib.request
      import json
      import os
      import re
      import time
      from botocore.config import Config
      from datetime import datetime, timezone, timedelta

      # ------------------------------------------------------------------ runner regions
      # The control plane (SSM, DynamoDB, these Lambdas) never moves. The RUNNERS can: RUNNER_REGIONS is the ordered list
      # of regions they may run in, the PRIMARY first: a launch tries every pool there before the next region's (the
      # webhook's launch_runner). Hosts in every listed region are counted, reused and reaped. One region (the
      # default) behaves exactly as before: every call passes straight through to that region's client.
      CONTROL_REGION = 'us-west-1'
      RUNNER_REGIONS = json.loads(os.environ.get('RUNNER_REGIONS') or '["us-west-1"]')
      PRIMARY_REGION = RUNNER_REGIONS[0]

      class RegionalEC2:
          """EC2 across the runner regions behind the client calls the rest of this file already makes.

          Reads fan out to every region. A call about one instance goes to the region that owns it, learned from any
          read or launch and remembered; an instance never seen is looked for before it is written. Image lookups
          use the primary region.
          """
          NOT_FOUND = ('InvalidInstanceID.NotFound', 'InvalidInstanceID.Malformed')

          def __init__(self, regions, also=(), config=None):
              self.regions = list(regions)
              self.primary = self.regions[0]
              # `also` are regions that are never READ as part of the fleet but may still be written to: the AMI
              # builders always run in us-west-1, whichever regions the runners are in.
              self.clients = {region: boto3.client('ec2', region_name=region, **({'config': config} if config else {})) for region in dict.fromkeys(self.regions + list(also))}
              self.owner = {}

          def region_of(self, instance_id):
              return self.owner.get(instance_id, self.primary)

          def _learn(self, region, response):
              for reservation in response.get('Reservations', []):
                  for instance in reservation.get('Instances', []):
                      # a malformed record (no id) is the caller's to reject, never a crash here
                      if isinstance(instance, dict) and instance.get('InstanceId'):
                          self.owner[instance['InstanceId']] = region

          @staticmethod
          def _code(error):
              response = getattr(error, 'response', None)
              return response.get('Error', {}).get('Code') if isinstance(response, dict) else None

          def describe_instances(self, **kwargs):
              if len(self.regions) == 1:
                  response = self.clients[self.primary].describe_instances(**kwargs)
                  self._learn(self.primary, response)
                  return response
              reservations, missing = [], None
              for region in self.regions:
                  try:
                      response = self.clients[region].describe_instances(**kwargs)
                  except Exception as error:
                      # asking for an id that lives in the other region is not an error, unless NO region has it
                      if kwargs.get('InstanceIds') and self._code(error) in self.NOT_FOUND:
                          missing = error
                          continue
                      raise
                  self._learn(region, response)
                  reservations.extend(response.get('Reservations', []))
              if not reservations and missing is not None:
                  raise missing
              return {'Reservations': reservations}

          def _by_region(self, instance_ids):
              groups = {}
              for instance_id in instance_ids:
                  groups.setdefault(self.region_of(instance_id), []).append(instance_id)
              return groups

          def _locate(self, instance_ids):
              if len(self.regions) > 1 and any(i not in self.owner for i in instance_ids):
                  try:
                      self.describe_instances(InstanceIds=[i for i in instance_ids if i not in self.owner])
                  except Exception:
                      pass

          def create_tags(self, Resources, Tags, **kwargs):
              self._locate(Resources)
              response = None
              for region, ids in self._by_region(Resources).items():
                  response = self.clients[region].create_tags(Resources=ids, Tags=Tags, **kwargs)
              return response

          def terminate_instances(self, InstanceIds, runner_reason=None, **kwargs):
              self._locate(InstanceIds)
              response = None
              for region, ids in self._by_region(InstanceIds).items():
                  response = self.clients[region].terminate_instances(InstanceIds=ids, **kwargs)
                  changes = response.get('TerminatingInstances') if isinstance(response, dict) else None
                  if runner_reason and isinstance(changes, list):
                      # An idempotent repeat can succeed after somebody else has ended the host.
                      for change in changes:
                          match change:
                              case {'InstanceId': instance_id, 'PreviousState': {'Name': previous}, 'CurrentState': {'Name': current}}:
                                  if (instance_id in ids and previous in ('pending', 'running', 'stopping', 'stopped')
                                          and current in ('shutting-down', 'terminated')):
                                      print(json.dumps({'event': 'runner_termination_accepted', 'instance_id': instance_id,
                                                        'region': region, 'reason': runner_reason}))
              return response

          def __getattr__(self, name):
              return getattr(self.clients[self.primary], name)

      # The temporary AMI builders (github-ami-builder.tf) only ever run in us-west-1a, whichever regions the runners are in,
      # so their sweep keeps its own region: after the runners have left us-west-1 it must still find and reap them.
      BUILDER_REGION = 'us-west-1'
      # The app runners (runner-app.tf) have not moved and stay in us-west-1 whichever regions the fcvm runners are in.
      APP_RUNNER_REGION = 'us-west-1'
      # Every client the sweep uses is bounded (issue #47): with the SDK's defaults (60 s connect, 60 s read, legacy retries)
      # one stalled CreateTags or TerminateInstances could take most of the 240 s budget, and a Lambda timeout cannot be
      # caught, so every instance after it went unswept that poll. Now one call costs at most about 2 x (3 + 8) seconds.
      SWEEP_CLIENT = Config(connect_timeout=3, read_timeout=8, retries={'mode': 'standard', 'total_max_attempts': 2})
      ec2 = RegionalEC2(RUNNER_REGIONS, also=[BUILDER_REGION], config=SWEEP_CLIENT)
      ssm = boto3.client('ssm', region_name='us-west-1', config=SWEEP_CLIENT)
      lambda_client = boto3.client('lambda', region_name='us-west-1', config=SWEEP_CLIENT)
      dynamodb = boto3.client('dynamodb', region_name='us-west-1', config=SWEEP_CLIENT)
      # This optional metadata-only sweep must not inherit SDK's minute-long
      # timeouts/retries and consume the lifecycle controller's whole budget.
      bootstrap_ssm = boto3.client('ssm', region_name='us-west-1', config=Config(
          connect_timeout=2, read_timeout=2, retries={'total_max_attempts': 1}))

      REPO = 'ejc3/fcvm'
      # A runner's region: the one that owns it (learned from the instance reads), else the primary. The control plane
      # (SSM, DynamoDB, Lambda) stays in CONTROL_REGION.
      def instance_region(instance_id):
          return ec2.region_of(instance_id)

      def bootstrap_instance_arns(instance_id, account):
          """Every ARN an instance's bootstrap credential may legitimately name: one per configured fcvm runner region, and
          the app runners' fixed region (runner-app.tf, not moving; their credentials are swept here too)."""
          return {f'arn:aws:ec2:{region}:{account}:instance/{instance_id}'
                  for region in list(RUNNER_REGIONS) + [APP_RUNNER_REGION]}
      # The launcher tags every instance with the registration handshake its
      # user data runs. Only this value has a DynamoDB row to read.
      PROTOCOL_TAG = 'RunnerRegistrationProtocol'
      # ddb-v2 is ddb-v1 that registers again after each job on the same host
      # (fcvm-runner-job next in user data), replacing its row with the new
      # runner id. Cleanup judges both by that row.
      REGISTRATION_PROTOCOLS = ('ddb-v1', 'ddb-v2')
      # Lease duration - busy runners get extended, idle runners expire
      LEASE_DURATION_MINUTES = 60

      # A runner instance's life is bounded in two steps: a SOFT CAP where it stops
      # being useful and starts draining, and a HARD CEILING it can never outlive.
      #
      # Why a bound exists at all: renewal is only safe while 'busy' means "making
      # progress". A wedged host (leaked VMs, load average in the hundreds,
      # unkillable D-state processes) keeps its assigned job forever, so GitHub keeps
      # reporting busy=true and the renewal loop below never lets the lease expire -
      # the broken instance becomes immortal and permanently occupies one of
      # its architecture's MAX_RUNNERS_<ARCH> slots (ejc3/fcvm#871).
      #
      # 12h is a deliberate LOCAL policy, not a platform limit. GitHub allows a
      # self-hosted job to run for up to 5 days (the 6h cap is for GitHub-hosted
      # runners only). These runners register with --ephemeral, one registration
      # per job. A host whose runner exits cleanly waits a few minutes for the
      # webhook Lambda to hand it the next queued job and otherwise powers off,
      # which terminates it, so an instance chains jobs only while work keeps
      # arriving for it. The webhook Lambda hands no job to a host past this age
      # (MAX_REUSE_AGE_HOURS). Every ejc3/fcvm CI job finishes in well under 2
      # hours, so past 12h an instance is finishing the last job it was given, or
      # it is wedged.
      #
      # Past this age the instance DRAINS rather than dying: it is terminated on the
      # first poll that observes it idle, and a job already in flight is left to
      # finish. See DRAIN_GRACE_MINUTES for the bound that keeps that from being
      # open-ended.
      MAX_INSTANCE_AGE_HOURS = 12

      # Grace added on top of the soft cap. MAX_INSTANCE_AGE_HOURS + this is the HARD
      # CEILING - 13h30m, the absolute maximum lifetime of a runner instance - and it
      # is enforced regardless of busy state, regardless of whether GitHub answered,
      # regardless of anything else. It is evaluated on the 5-minute poll, so the
      # observed maximum is 13h30m plus at most one poll interval.
      #
      # Why the cap alone was wrong: it terminated the instance whatever it was
      # doing. On 2026-08-28/29 it killed i-09fff3a7d97fd4066 at 12.07h and
      # i-02fefa9deeb59e9c8 at 12.02h with jobs in flight. EC2 recorded "User
      # initiated" and the spot request said instance-terminated-by-user, but on
      # GitHub both jobs read as "The self-hosted runner lost communication with the
      # server" - indistinguishable from a spot reclaim. That cost six reruns in one
      # night, and a rerun can land on another near-cap runner and die the same way
      # (ejc3/fcvm#884; the symptom was first recorded in ejc3/fcvm#834).
      #
      # Why 90 minutes: it covers the job that is in flight AT the moment a runner
      # crosses the soft cap, plus the poll that notices it finished. The longest
      # legitimate self-hosted job measured on this fleet is 43.5 minutes
      # (Host-Root-arm64-SnapshotEnabled) and a full matrix is about 35, so 90 is a
      # little over 2x that with the poll interval included. It also keeps the
      # absolute lifetime at 13h30m, well inside the property ejc3/fcvm#871 needs:
      # a wedged host dies on a schedule nothing broken can extend.
      #
      # Be clear about what it does NOT cover. A job still running when the grace
      # runs out is cut short at the ceiling, and no value of this constant
      # prevents that - only an on-box graceful shutdown would, which this Lambda
      # has no channel to request. What a draining host cannot do is pick up a
      # fresh job: its registration is ephemeral and ends with the job it holds,
      # and the webhook Lambda hands no host past the soft cap another one. A
      # registration past the soft cap that is still waiting for its job is the
      # TERMINATE_IDLE case. The drain removes the guaranteed kill of every job in
      # flight at 12h; it does not make the ceiling harmless.
      #
      # If fcvm ever gains a legitimately long job, raise the SOFT CAP, not this.
      # This number is sized to one job, not to a working day.
      DRAIN_GRACE_MINUTES = 90

      # A runner whose current job has been executing this long is stuck by
      # definition. Across five recent green CI runs the longest legitimate
      # self-hosted job was 43.5 minutes (Host-Root-arm64-SnapshotEnabled), so 180
      # leaves better than 4x headroom and cannot reap healthy work. Nothing else
      # bounds it: GitHub enforces no server-side job-execution limit for
      # self-hosted runners, and the runner-side timeout-minutes default (360) is
      # enforced by the runner process on the box - exactly what a wedged host
      # cannot do. On 2026-08-07 a job sat in_progress for 5h18m on a box with load
      # 523 while GitHub still reported that runner online and busy, so neither the
      # lease nor a liveness check can see it. The job's own age is the one
      # server-side signal that separates "holds a job" from "makes progress".
      MAX_JOB_RUNTIME_MINUTES = 180

      # Cap on per-run job lookups in a single poll, so a backlog of stale
      # in-progress runs cannot walk this Lambda into its timeout.
      MAX_STUCK_SCAN_RUNS = 10

      def github_get(pat, url):
          """GET a GitHub API endpoint and return parsed JSON. Raises on failure."""
          req = urllib.request.Request(url, headers={
              'Authorization': f'token {pat}',
              'Accept': 'application/vnd.github.v3+json'
          })
          with urllib.request.urlopen(req, timeout=5) as resp:
              return json.loads(resp.read())

      def parse_ts(value):
          """Parse a GitHub ISO-8601 timestamp as UTC-aware; None if unusable.

          The result is compared against an aware `now`, and mixing the two raises
          TypeError - out of get_stuck_runners, out of the handler, and out of the
          whole poll, so NOTHING gets reaped that invocation, the hard age ceiling
          included. A timestamp carrying no offset is therefore stamped UTC rather
          than returned naive: GitHub documents these fields as UTC, and a value
          that cannot be made comparable is worth less than the poll it would kill.
          """
          if not value:
              return None
          try:
              parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
          except Exception:
              return None
          return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

      def get_stuck_runners(pat, now):
          """Runners whose in-progress job started over MAX_JOB_RUNTIME_MINUTES ago.

          Returns {runner_name: (job_name, minutes_running)}.

          Fail-safe: every GitHub error yields no candidates, so an outage or rate
          limit reaps nothing, and a runner is only named when GitHub itself says
          that runner is still executing that job.

          Cheap: a job cannot have started before its run did, so a run that started
          inside the ceiling is skipped without a jobs call. In steady state that is
          one list call per poll and no per-run calls at all.
          """
          cutoff = now - timedelta(minutes=MAX_JOB_RUNTIME_MINUTES)
          stuck = {}
          try:
              runs = github_get(pat, f'https://api.github.com/repos/{REPO}/actions/runs?status=in_progress&per_page=50')
          except Exception as e:
              print(f'Stuck-job scan: cannot list in-progress runs: {e}')
              return stuck

          candidates = []
          for run in runs.get('workflow_runs', []):
              started = parse_ts(run.get('run_started_at') or run.get('created_at'))
              # Unparseable start time: keep it as a candidate. Checking costs one
              # call and reaping still needs per-job evidence below.
              if started is not None and started > cutoff:
                  continue
              candidates.append((started or cutoff, run))
          candidates.sort(key=lambda c: c[0])

          # Rotate the scan WINDOW across polls instead of pinning the same
          # oldest-first prefix: with more than MAX_STUCK_SCAN_RUNS over-age runs,
          # a fixed prefix of stale hosted-only runs would starve a wedged
          # self-hosted runner in position N+1 forever. The window index is derived
          # from wall clock (stateless -- Lambda invocations share nothing) and
          # advances by a WHOLE window per 5-minute poll, so consecutive polls
          # select disjoint chunks and every candidate is inspected within
          # ceil(N / MAX_STUCK_SCAN_RUNS) polls. (Advancing the offset by one
          # candidate per poll would overlap windows and stretch full coverage to
          # N polls.)
          if len(candidates) > MAX_STUCK_SCAN_RUNS:
              num_windows = -(-len(candidates) // MAX_STUCK_SCAN_RUNS)  # ceil
              start = (int(now.timestamp() // 300) % num_windows) * MAX_STUCK_SCAN_RUNS
              window = candidates[start:start + MAX_STUCK_SCAN_RUNS]
          else:
              window = candidates

          for _, run in window:
              try:
                  jobs = github_get(pat, f'https://api.github.com/repos/{REPO}/actions/runs/{run["id"]}/jobs?per_page=50')
              except Exception as e:
                  print(f'Stuck-job scan: cannot list jobs for run {run.get("id")}: {e}')
                  continue
              for job in jobs.get('jobs', []):
                  if job.get('status') != 'in_progress':
                      continue
                  started = parse_ts(job.get('started_at'))
                  if started is None or started > cutoff:
                      continue
                  name = job.get('runner_name') or ''
                  if name.startswith('runner-i-'):
                      stuck[name] = (job.get('name'), (now - started).total_seconds() / 60)
          return stuck

      def get_github_pat():
          """Get GitHub PAT from SSM"""
          try:
              resp = ssm.get_parameter(Name='/github-runner/pat', WithDecryption=True)
              pat = resp['Parameter']['Value']
              if pat and pat != 'placeholder':
                  return pat
          except Exception as e:
              print(f'SSM get_parameter failed: {e}')
          return None

      # How many pages of the runner roster one poll will follow, and how big a
      # page it asks for. The repo holds at most MAX_RUNNERS_<ARCH> per architecture
      # plus whatever registrations the orphan phase has not cleaned up yet, so
      # one page is the steady state; the bound is here so a runaway list cannot
      # walk this Lambda into its timeout.
      ROSTER_PAGE_LIMIT = 10
      ROSTER_PAGE_SIZE = 100

      def read_roster_once(pat):
          """One complete pass over the runner roster, or None if it was not one.

          Incomplete counts as unread, in these shapes. The call raises. The
          payload carries no runners array. The pages come back short of the
          total_count GitHub reports beside them - which reads exactly like
          "that runner is not registered", the same fail-open arriving through
          pagination instead of through an exception; per_page was already
          raised from the default 30 to 100 for that reason, and a bigger page
          is not a completeness check. total_count is missing, not an integer,
          negative, or differs between pages, so the completeness check cannot
          run or the roster moved under the read. The pages hold more records
          than total_count. A record cannot be represented: no usable name, or
          an id that is not a positive integer (a bool is an int in Python,
          and neither True nor 0 is a runner id a DELETE URL can carry). Or an
          identity repeats: offset pagination hands the same record out twice
          when a registration moves across a page boundary mid-read, and the
          runner it displaced is then absent from a read that still adds up.

          A record that cannot be represented used to be dropped and the rest
          kept, but it still counted toward total_count, so the read passed as
          complete and simply did not list that runner - and a roster that
          does not list a runner is what lease_verdict() reads as "never
          registered" for an instance without RunnerSeenAt.
          """
          roster = {}
          seen_ids = set()
          collected = 0
          total = None
          try:
              for page in range(1, ROSTER_PAGE_LIMIT + 1):
                  url = (f'https://api.github.com/repos/{REPO}/actions/runners'
                         f'?per_page={ROSTER_PAGE_SIZE}&page={page}')
                  req = urllib.request.Request(url, headers={
                      'Authorization': f'token {pat}',
                      'Accept': 'application/vnd.github.v3+json'
                  })
                  with urllib.request.urlopen(req, timeout=10) as resp:
                      data = json.loads(resp.read())
                  batch = data.get('runners')
                  if not isinstance(batch, list):
                      print('ROSTER UNREAD: the runners response carries no runners array')
                      return None
                  reported = data.get('total_count')
                  if (not isinstance(reported, int) or isinstance(reported, bool)
                          or reported < 0):
                      print(f'ROSTER UNREAD: total_count={reported!r} cannot be compared '
                            f'with the pages read')
                      return None
                  if total is None:
                      total = reported
                  elif reported != total:
                      print(f'ROSTER UNREAD: total_count changed from {total} to '
                            f'{reported} between pages')
                      return None
                  if collected + len(batch) > total:
                      print(f'ROSTER UNREAD: more records than total_count={total}')
                      return None
                  # status is preserved as-absent when GitHub omits it: a missing
                  # status must never count as online, or a wedged busy runner
                  # with a flaky API response is renewed forever again.
                  # lease_verdict() holds on it rather than expiring.
                  #
                  # A record without a usable name or id makes the WHOLE roster
                  # unread. It used to be dropped and the rest kept, but a
                  # dropped record still counted toward total_count, so the read
                  # passed the completeness check and simply did not list that
                  # runner. lease_verdict() reads a readable roster that omits a
                  # runner as "never registered" for any instance without
                  # RunnerSeenAt - every instance on the first poll after that
                  # tag ships - and an expired lease then terminates a working
                  # runner on a field GitHub did not send. Unread holds every
                  # lease instead, and the age ceiling remains the bound.
                  #
                  # Name: the orphan phase calls .startswith() on every key, and
                  # a nameless record could be any instance's. Id: every action
                  # taken on a runner needs it - the orphan phase's DELETE URL,
                  # the idle path's fresh re-read.
                  for r in batch:
                      if not isinstance(r, dict):
                          print(f'ROSTER UNREAD: a runner record is {type(r).__name__}, not an object')
                          return None
                      name = r.get('name')
                      runner_id = r.get('id')
                      if (not isinstance(name, str) or not name.strip()
                              or not isinstance(runner_id, int)
                              or isinstance(runner_id, bool) or runner_id <= 0):
                          print(f'ROSTER UNREAD: a runner record has no usable name or id '
                                f'(name={name!r} id={runner_id!r})')
                          return None
                      if name in roster or runner_id in seen_ids:
                          print(f'ROSTER UNREAD: a runner identity repeats '
                                f'(name={name!r} id={runner_id!r})')
                          return None
                      seen_ids.add(runner_id)
                      roster[name] = {'id': runner_id, 'busy': r.get('busy'),
                                      'status': r.get('status')}
                  collected += len(batch)
                  # Reaching total_count ends the read. A roster of exactly
                  # ROSTER_PAGE_LIMIT full pages otherwise fell out of the loop
                  # into the else below and was reported unread, on a read that
                  # had come back complete.
                  if collected == total:
                      break
                  if len(batch) < ROSTER_PAGE_SIZE:
                      break
              else:
                  print(f'ROSTER UNREAD: more than {ROSTER_PAGE_LIMIT} pages of runners')
                  return None
          except Exception as e:
              print(f'ROSTER UNREAD: {type(e).__name__}: {e}')
              return None
          if total is None or collected < total:
              print(f'ROSTER UNREAD: read {collected} of the {total} registrations '
                    f'GitHub reports')
              return None
          return roster

      def get_runners(pat):
          """The registered runners as {name: {id, busy, status}}, or None.

          None means the roster could not be READ, and it is deliberately
          distinct from {} ("GitHub answered, and nothing is registered").
          Callers act on that difference: an unread roster is not evidence that
          any runner is idle, and reading it as one is what terminated runners
          mid-job under the soft cap during a GitHub outage (ejc3/aws#45).

          Two complete passes, and they have to agree. One pass that adds up
          to total_count with no repeated identity can still be wrong about
          which runners it lists: a registration that moves across a page
          boundary between two page requests shifts a different record off
          the read, and nothing inside that pass can see it. A roster that
          differs between two passes was changing while it was read, and a
          read of a changing roster is not evidence of absence. Two GitHub
          calls per poll in the steady state, against a five-minute schedule.
          """
          first = read_roster_once(pat)
          if first is None:
              return None
          second = read_roster_once(pat)
          if second is None:
              return None
          if first != second:
              print('ROSTER UNREAD: the roster changed between two complete reads')
              return None
          return first

      def exact_runner(runner_id, runner_name, pat):
          """Read one runner by id and confirm it is the runner expected, or None.

          GET /actions/runners/{id} answers for whichever registration holds
          that id. The id is immutable for the life of a registration, but a
          registration this Lambda read from a DynamoDB row or an earlier
          roster can have been replaced since, so the answer counts only when
          both id and name match what was asked for. None means not proven:
          the call failed, the record is malformed, or it describes another
          runner. Nothing is decided on None.

          A 404 is folded into None with every other failure. GitHub returns
          it both for a runner that no longer exists and for a PAT without
          repo admin scope, and the two are not separable from here, so a
          deregistered ddb-v1 runner holds until the ceiling instead of
          expiring at its lease. That costs an idle instance for up to 12.5
          hours; reading a 404 as EXPIRE would cost a working fleet on a
          scope change.
          """
          if not pat:
              return None
          try:
              record = github_get(
                  pat, f'https://api.github.com/repos/{REPO}/actions/runners/{runner_id}')
          except Exception as e:
              print(f'Cannot read runner {runner_id}: {type(e).__name__}: {e}')
              return None
          returned_id = record.get('id') if isinstance(record, dict) else None
          returned_name = record.get('name') if isinstance(record, dict) else None
          if (not isinstance(returned_id, int) or isinstance(returned_id, bool)
                  or returned_id != runner_id or returned_name != runner_name):
              print(f'Runner {runner_id} is not {runner_name}: got id={returned_id!r} '
                    f'name={returned_name!r}')
              return None
          return {'id': returned_id, 'busy': record.get('busy'),
                  'status': record.get('status')}

      def still_idle(runner_id, runner_name, pat):
          """Re-read ONE runner and confirm GitHub still says it holds no job.

          The busy flags this poll acts on were read at the top of the handler,
          before the orphan scan's per-runner EC2 lookups and the stuck-job scan,
          which between them can spend tens of seconds. GitHub hands out jobs
          throughout, so terminating on that snapshot destroys whatever the runner
          picked up in the gap - and does it on the quiet path, where nothing is
          recorded as a possible loss.

          Fails safe in both directions: unanswerable means "not confirmed idle",
          so the caller drains instead of terminating, and the hard ceiling still
          bounds how long that can last.
          """
          record = exact_runner(runner_id, runner_name, pat)
          return record is not None and record.get('busy') is False

      def deregister_runner(runner_id, pat):
          """Remove runner from GitHub by ID"""
          try:
              del_url = f'https://api.github.com/repos/{REPO}/actions/runners/{runner_id}'
              del_req = urllib.request.Request(del_url, method='DELETE', headers={
                  'Authorization': f'token {pat}',
                  'Accept': 'application/vnd.github.v3+json'
              })
              urllib.request.urlopen(del_req, timeout=10)
              return True
          except Exception as e:
              print(f'Failed to deregister runner {runner_id}: {e}')
          return False

      def get_instance_state(instance_id):
          """The instance's state, 'gone' when EC2 says there is no such instance,
          or None when EC2 could not be asked.

          None has to be distinct from 'gone'. The orphan phase deregisters a runner whose
          instance has disappeared, and GitHub documents that DELETE as forcing the
          removal - so reading one transient DescribeInstances failure as "gone"
          forces out a HEALTHY runner in the middle of a job. That is work
          destroyed on absent evidence, the same defect as ejc3/fcvm#884 wearing a
          different phase.

          "Gone" genuinely arrives as an exception: a terminated instance drops out
          of DescribeInstances about an hour later and the call then raises
          InvalidInstanceID.NotFound. The error code is what separates the two, so
          orphans are still cleaned up.
          """
          try:
              resp = ec2.describe_instances(InstanceIds=[instance_id])
          except Exception as e:
              code = getattr(e, 'response', {}).get('Error', {}).get('Code')
              if code in ('InvalidInstanceID.NotFound', 'InvalidInstanceID.Malformed'):
                  return 'gone'
              print(f'Cannot read the state of {instance_id}: {type(e).__name__}: {e}')
              return None
          for res in resp['Reservations']:
              for inst in res['Instances']:
                  return inst['State']['Name']
          return 'gone'

      def get_tag(instance, key):
          """Get tag value from instance"""
          for tag in instance.get('Tags', []):
              if tag['Key'] == key:
                  return tag['Value']
          return None

      # The registration row for a ddb-v1 instance, read three ways. None is
      # a consistent read that found no item: bootstrap has not claimed
      # registration. A dict is a well-formed row, `registered` or `reaping`.
      # REGISTRATION_UNREAD is everything else - the table could not be read,
      # the configuration to address it is missing, or the row does not
      # describe this instance - and nothing destructive is decided on it.
      REGISTRATION_UNREAD = object()

      def registration_arn(instance_id):
          account_id = os.environ.get('RUNNER_ACCOUNT_ID', '')
          if not account_id.isdigit() or len(account_id) != 12:
              return None
          return f'arn:aws:ec2:{instance_region(instance_id)}:{account_id}:instance/{instance_id}'

      def parse_registration(instance_id, item):
          """Validate one registration row and return its typed identity."""
          expected_arn = registration_arn(instance_id)
          if not expected_arn or not isinstance(item, dict):
              return REGISTRATION_UNREAD

          def string_attr(name):
              attr = item.get(name)
              value = attr.get('S') if isinstance(attr, dict) else None
              return value if isinstance(value, str) and value else None

          if string_attr('InstanceArn') != expected_arn:
              return REGISTRATION_UNREAD
          if string_attr('InstanceId') != instance_id:
              return REGISTRATION_UNREAD
          state = string_attr('State')
          if state == 'reaping':
              if not string_attr('ReapingAt'):
                  return REGISTRATION_UNREAD
              return {'state': state, 'instance_arn': expected_arn}
          if state != 'registered':
              return REGISTRATION_UNREAD
          runner_name = string_attr('RunnerName')
          registered_at = string_attr('RegisteredAt')
          runner_id_attr = item.get('RunnerId')
          runner_id_text = (runner_id_attr.get('N')
                            if isinstance(runner_id_attr, dict) else None)
          try:
              runner_id = int(runner_id_text)
          except (TypeError, ValueError):
              return REGISTRATION_UNREAD
          if (runner_name != f'runner-{instance_id}' or not registered_at
                  or runner_id <= 0 or str(runner_id) != runner_id_text):
              return REGISTRATION_UNREAD
          return {'state': state, 'instance_arn': expected_arn,
                  'runner_name': runner_name, 'runner_id': runner_id}

      def read_registration(instance_id):
          """Consistent read of one row. None is proven absence; the sentinel is unknown."""
          table = os.environ.get('REGISTRATION_TABLE', '')
          instance_arn = registration_arn(instance_id)
          if not table or not instance_arn:
              print(f'{instance_id}: REGISTRATION UNREAD: table or account id not configured')
              return REGISTRATION_UNREAD
          try:
              response = dynamodb.get_item(
                  TableName=table,
                  Key={'InstanceArn': {'S': instance_arn}},
                  ConsistentRead=True,
              )
          except Exception as e:
              print(f'{instance_id}: REGISTRATION UNREAD: {type(e).__name__}: {e}')
              return REGISTRATION_UNREAD
          if not isinstance(response, dict):
              print(f'{instance_id}: REGISTRATION UNREAD: GetItem returned '
                    f'{type(response).__name__}')
              return REGISTRATION_UNREAD
          item = response.get('Item')
          if item is None:
              return None
          parsed = parse_registration(instance_id, item)
          if parsed is REGISTRATION_UNREAD:
              print(f'{instance_id}: REGISTRATION UNREAD: row does not describe this instance')
          return parsed

      def claim_reaping(instance_id, now):
          """Create the `reaping` row, so bootstrap can no longer create `registered`.

          True only when this instance's row is `reaping` at the end of the
          call. A ConditionalCheckFailedException means a row already exists,
          and any other error means the outcome of the write is unknown; both
          are resolved the same way, by a consistent read of what is actually
          there. A `registered` row loses, and so does an unreadable table.
          """
          table = os.environ.get('REGISTRATION_TABLE', '')
          instance_arn = registration_arn(instance_id)
          if not table or not instance_arn:
              return False
          item = {
              'InstanceArn': {'S': instance_arn},
              'State': {'S': 'reaping'},
              'InstanceId': {'S': instance_id},
              'ReapingAt': {'S': now.isoformat()},
          }
          try:
              dynamodb.put_item(
                  TableName=table,
                  Item=item,
                  ConditionExpression='attribute_not_exists(InstanceArn)',
              )
              return True
          except Exception as e:
              code = getattr(e, 'response', {}).get('Error', {}).get('Code') \
                  if isinstance(getattr(e, 'response', None), dict) else None
              if code == 'ConditionalCheckFailedException':
                  print(f'{instance_id}: reaping claim refused, a row already exists; reading it')
              else:
                  print(f'{instance_id}: reaping claim outcome unknown: '
                        f'{type(e).__name__}: {e}; reading the row')
          registration = read_registration(instance_id)
          return (isinstance(registration, dict)
                  and registration.get('state') == 'reaping')

      # A runner instance that has not left `pending` by now is a failed launch, not
      # a runner. AWS accepts run_instances for a metal spot instance it cannot place
      # and only reports instance-terminated-no-capacity much later - on 2026-08-07
      # three c5d.metal launches waited nearly two hours for that verdict. Nothing
      # else reaps them: the lease phase only walks instances in `running`, so a husk
      # that never boots is never terminated and keeps occupying a slot.
      # Kept in step with STARTUP_TIMEOUT_MINUTES in the webhook Lambda, which uses
      # the same window to decide an instance type has just failed.
      STARTUP_TIMEOUT_MINUTES = 15

      def reap_stalled_launch(instance, now):
          """Record why this launch died, then terminate it.

          The tag has to be written before the terminate call. Once we terminate,
          the instance's state reason becomes Client.UserInitiatedShutdown and
          nothing records that capacity was the problem, so the webhook Lambda would
          pick the same instance type again on the next poll - which is exactly the
          loop that pinned x86 to c5d.metal for three consecutive attempts.
          """
          instance_id = instance['InstanceId']
          try:
              ec2.create_tags(
                  Resources=[instance_id],
                  Tags=[{'Key': 'CapacityFailedAt', 'Value': now.isoformat()}]
              )
          except Exception as e:
              # Do NOT terminate on a failed tag: terminating rewrites the state
              # reason and the capacity evidence is gone forever, so the launcher
              # would re-pick the same doomed type - the exact loop this function
              # exists to break. The instance stays pending; the next poll retries
              # both the tag and the terminate.
              print(f'Failed to tag {instance_id} as a capacity failure: {e}; deferring the terminate')
              return False
          return terminate(instance, 'stalled-launch')

      def terminate(instance, reason):
          """Terminate one instance; True only if EC2 accepted the call.

          The per-instance guard in the sweep must not absorb this. A rejected
          terminate (an IAM change, DisableApiTermination, a transient 5xx) leaves
          the instance RUNNING, and an invocation that swallowed it would report
          success while the fleet's only lifetime bound quietly did nothing - and,
          worse, would log the cause as an unreadable EC2 record. The next poll
          retries; the age it is judged on only grows.
          """
          instance_id = instance['InstanceId']
          # The reaper also owns AMI builders. Only fcvm runner launches belong in its dev-readable record.
          tags = instance.get('Tags')
          identity = {tag['Key']: tag.get('Value') for tag in tags
                      if isinstance(tag, dict) and tag.get('Key') in ('Role', 'Name')} if isinstance(tags, list) else {}
          is_runner = (identity.get('Role') == 'github-runner'
                       and identity.get('Name') in ('github-runner-x86_64', 'github-runner-arm64'))
          try:
              ec2.terminate_instances(InstanceIds=[instance_id], runner_reason=reason if is_runner else None)
              return True
          except Exception as e:
              print(f'TERMINATE FAILED: {instance_id} ({reason}) is STILL RUNNING: '
                    f'{type(e).__name__}: {e}. Retried on the next poll.')
          return False

      def renew_lease(instance_id, now, seen=False):
          """Extend the lease by LEASE_DURATION_MINUTES.

          With seen=True the same write carries RunnerSeenAt, so a runner
          whose lease was ever renewed is marked seen by construction: one
          CreateTags call, one fate. The lease phase renews only on a roster
          that listed the runner online and busy, which is exactly the fact
          the stamp records. The legacy path that gives an untagged instance
          its first lease has not seen anything and leaves seen=False.
          """
          new_expiry = (now + timedelta(minutes=LEASE_DURATION_MINUTES)).isoformat()
          tags = [{'Key': 'LeaseExpires', 'Value': new_expiry}]
          if seen:
              tags.append({'Key': SEEN_TAG, 'Value': now.isoformat()})
          try:
              ec2.create_tags(Resources=[instance_id], Tags=tags)
              return new_expiry
          except Exception as e:
              print(f'Failed to renew lease on {instance_id}: {e}')
          return None

      # The four things the age phase can decide. Named constants rather than bare
      # strings so a typo is a NameError at import, not a termination that silently
      # stops happening.
      KEEP = 'keep'
      DRAIN = 'drain'
      TERMINATE_IDLE = 'terminate_idle'
      TERMINATE_CEILING = 'terminate_ceiling'

      def observed_idle(runner_info):
          """True only when GitHub answered AND says this runner holds no job.

          Anything else - no record for the instance, no 'busy' key, an exception
          get_runners() swallowed into an empty dict - is absence of evidence, and
          absence of evidence must never be read as idle. Reading it that way is
          how a healthy in-flight job gets destroyed on a GitHub blip.
          """
          return bool(runner_info) and runner_info.get('busy') is False

      def age_policy(now, launch_time, runner_info):
          """What the age phase does with one running runner instance. Pure.

          (clock, launch time, GitHub's record for this runner) in, one action out.
          No AWS or GitHub calls, so scripts/test-runner-lambdas.py pins every
          branch, including the ones that only occur during a GitHub outage.

          TERMINATE_CEILING is derived from launch_time ALONE. No busy flag, no
          missing runner record and no failed API call can defer it, because the
          property ejc3/fcvm#871 needs is that a wedged host dies on a schedule
          nothing broken can extend. TERMINATE_IDLE requires positive evidence of idleness.
          Everything else past the soft cap drains.

          This reads `busy` WITHOUT the status == 'online' qualifier the lease phase
          uses. There, treating an offline-but-busy runner as idle is what stops a
          wedged host renewing its lease forever. Here the same reading would kill
          the job of a runner whose connection blipped for one poll, and it buys
          nothing: the ceiling bounds the wedge, and the stuck-job phase reaps a
          job running past MAX_JOB_RUNTIME_MINUTES at any age.
          """
          age = now - launch_time
          if age >= timedelta(hours=MAX_INSTANCE_AGE_HOURS, minutes=DRAIN_GRACE_MINUTES):
              return TERMINATE_CEILING
          if age <= timedelta(hours=MAX_INSTANCE_AGE_HOURS):
              return KEEP
          return TERMINATE_IDLE if observed_idle(runner_info) else DRAIN

      # What GitHub's roster says about ONE runner, and therefore what the lease
      # phase may do with its instance. Named constants for the same reason as
      # the age policy's: a typo is a NameError at import rather than a
      # termination that quietly stops happening.
      RENEW = 'renew'
      EXPIRE = 'expire'
      HOLD = 'hold'

      # Stamped on an instance on every poll where GitHub's roster listed its
      # runner. Two jobs, and both need a recorded fact rather than an inference:
      #
      #  - it separates "GitHub answered and does not list this runner" from
      #    "this runner has never been registered at all". The first is
      #    ambiguous: a real deregistration and an answer that dropped records
      #    look identical from here. The second is a box that booted and never
      #    joined - user_data refuses to register without a global IPv6 address,
      #    and skips registration entirely when the PAT does not read back from
      #    SSM - and the lease is the only thing that reaps one of those. It sits
      #    in `running`, where the stalled-launch phase (which walks `pending`)
      #    cannot see it.
      #  - it dates an outage. This Lambda is stateless and polls every 5
      #    minutes, so without a timestamp a held lease logs the same line
      #    forever and a blip is indistinguishable from a three-hour outage.
      #
      # The stamp is a write, and a write can fail. A failed standalone
      # CreateTags used to be swallowed with nothing else recording the fact,
      # so an instance whose stamp never landed was indistinguishable from a
      # box that never joined: the next readable roster that omitted it, once
      # its lease had lapsed, took the never-registered EXPIRE and terminated
      # a runner that had been working. Two things keep a single failed write
      # from deciding that. The lease renewal carries the stamp in the same
      # CreateTags call (renew_lease), so a runner whose lease was ever
      # renewed is marked seen by construction. And lease_was_renewed() reads
      # registration off LeaseExpires itself, evidence that needs no separate
      # write at all and that every busy runner has, including the ones that
      # were busy before this tag shipped. What remains is an instance whose
      # every CreateTags failed since it registered: it has no renewed lease
      # either, so it reads as never registered, and dies at its lease.
      SEEN_TAG = 'RunnerSeenAt'

      def mark_seen(instance_id, now):
          """Record that GitHub's roster listed this instance's runner."""
          try:
              ec2.create_tags(Resources=[instance_id],
                              Tags=[{'Key': SEEN_TAG, 'Value': now.isoformat()}])
          except Exception as e:
              print(f'Failed to stamp {SEEN_TAG} on {instance_id}: {e}')

      def lease_was_renewed(launch_time, lease_expires_str):
          """Whether LeaseExpires has moved past the launcher's initial expiry.

          The launcher computes the initial expiry at request time plus
          LEASE_DURATION_MINUTES, before RunInstances, so it is always earlier
          than launch_time plus that duration. Anything later was written by
          renew_lease(), which the lease phase calls only when GitHub listed
          the runner online and busy. That is registration evidence which
          does not depend on the RunnerSeenAt write having succeeded, and
          which every instance busy before that tag existed already carries.
          An instance that arrived with no lease tag is given one dated from
          the poll and reads as renewed from then on; those are not launcher
          instances, and holding one to the ceiling costs an idle box.
          """
          lease_expires = parse_ts(lease_expires_str)
          return (lease_expires is not None
                  and lease_expires > launch_time + timedelta(minutes=LEASE_DURATION_MINUTES))

      def lease_verdict(roster, runner_name, registered_before):
          """What GitHub's answer lets the lease phase do with one runner. Pure.

          RENEW  GitHub reports the runner online and holding a job, so the
                 lease is extended.
          EXPIRE GitHub answered with something that cannot mean "working". The
                 lease is allowed to lapse, and the instance is terminated once
                 it has.
          HOLD   GitHub said nothing usable about this runner. The lease stays
                 exactly where it is - not renewed, because a wedged host must
                 still reach the age ceiling, and not acted on when it expires,
                 because absence of evidence is not idleness.

          HOLD is what ejc3/aws#45 added. Before it, every answer that was not
          an explicit busy+online took the idle path, so a GitHub outage lasting
          longer than the remaining lease reaped runners that were executing
          jobs, up to 60 minutes in, while still under the soft cap.

          The `status == 'online'` qualifier on a busy record is kept: a host
          that wedges mid-job reports busy=true and goes offline, and renewing
          on that made it immortal (ejc3/fcvm#871). Busy with an explicit
          `offline` therefore still lets the lease lapse. That is GitHub
          telling us something about the runner, not failing to. Busy with no
          status, or one GitHub does not document, is the other kind, and is
          held: nothing is renewed, so the ceiling still bounds a wedge, and
          nothing expires on a field that did not arrive.
          """
          if roster is None:
              return HOLD
          record = roster.get(runner_name)
          if record is None:
              # A roster we could read is authoritative about REGISTRATION. If it
              # has never once listed this runner, the box never joined and cannot
              # be holding a job GitHub handed out, so the lease reaps it as it
              # always has. If it listed the runner before and does not now, the
              # two explanations are not separable here, so hold and let the
              # ceiling bound it. `registered_before` is either the RunnerSeenAt
              # stamp or a renewed lease; see lease_was_renewed().
              return HOLD if registered_before else EXPIRE
          busy = record.get('busy')
          if busy is True:
              status = record.get('status')
              if status == 'online':
                  return RENEW
              if status == 'offline':
                  return EXPIRE
              return HOLD
          if busy is False:
              return EXPIRE
          # A record with no usable busy flag. `.get('busy', False)` used to read
          # the missing key as "holds no job", which is a termination decided out
          # of a field GitHub did not send.
          return HOLD

      # The queue scan is bounded by what the pool could serve, not by a fixed sample
      # of runs. Sampling the newest few runs with status=queued hides real work two
      # ways. A run that is `in_progress` still holds queued jobs, and the runs query
      # does not return it at all: on 2026-08-07 run 31202629167 went in_progress at
      # 17:40 and kept two arm64 jobs queued until 18:25, invisible for 45 minutes.
      # And ejc3/fcvm carries six runs from 2026-08-06 that are permanently
      # status=queued with zero jobs and cannot be cancelled, force-cancelled or
      # deleted through the API. The runs endpoint returns newest first, so those six
      # sit ahead of any older real work and a five-run sample can be nothing but
      # undrainable phantoms.
      # Applied PER STATUS, never to the concatenated list: a combined cap would
      # let permanently-queued phantom runs (which sort ahead of real work) evict
      # every in_progress run from the scan. Worst-case runtime is governed by the
      # time budget below, not by this count.
      QUEUE_SCAN_MAX_RUNS = 200

      # Hard wall-clock budget for the queue scan. The worst case without it is
      # one 5s-timeout GitHub call per scanned run - far beyond the Lambda
      # timeout, which is not catchable, so a long scan would kill the whole poll
      # and launch NOTHING. A truncated scan under-counts demand, which the next
      # poll corrects; a dead poll corrects nothing.
      #
      # The 240s invocation is not all this scan's. The lease sweep ahead of it
      # makes two full roster passes (up to ROSTER_PAGE_LIMIT pages each at a
      # 10s timeout) plus one 5s by-id read per registered ddb-v1 instance and
      # one more per lease expiry. At a pool of 8 that is about 40s of by-id
      # reads. Raising the page limit or the pool size spends the same 240s, so
      # check this budget against them.
      QUEUE_SCAN_TIME_BUDGET_SECONDS = 120

      def github_get(pat, url):
          """GET a GitHub API endpoint and return parsed JSON. Raises on failure."""
          req = urllib.request.Request(url, headers={
              'Authorization': f'token {pat}',
              'Accept': 'application/vnd.github.v3+json'
          })
          with urllib.request.urlopen(req, timeout=5) as resp:
              return json.loads(resp.read())

      def list_run_ids(pat, status, limit):
          """Run IDs with the given status, newest first, paged up to limit"""
          run_ids = []
          page = 1
          while len(run_ids) < limit:
              data = github_get(pat, f'https://api.github.com/repos/{REPO}/actions/runs?status={status}&per_page=100&page={page}')
              runs = data.get('workflow_runs', [])
              if not runs:
                  break
              run_ids.extend(run['id'] for run in runs)
              page += 1
          return run_ids[:limit]

      def queued_self_hosted_jobs(pat, run_id):
          """Queued self-hosted jobs in one run, following every page.

          The jobs endpoint returns 30 per page by default. A run with more jobs
          than that would silently hide every queued job past the page boundary.
          """
          jobs = []
          for page in range(1, 11):
              data = github_get(pat, f'https://api.github.com/repos/{REPO}/actions/runs/{run_id}/jobs?filter=latest&per_page=100&page={page}')
              batch = data.get('jobs', [])
              jobs.extend(batch)
              if len(batch) < 100:
                  break
          return [j for j in jobs
                  if j.get('status') == 'queued'
                  and 'self-hosted' in [l.lower() for l in j.get('labels', [])]]

      def max_runners_for(arch):
          """This architecture's runner cap, as the webhook reads it (local.runner_max_by_arch)."""
          return int(os.environ.get(f'MAX_RUNNERS_{arch.upper()}', '4'))

      # As in the webhook: the label a rerun asks for so only an on-demand host takes it.
      ON_DEMAND_LABEL = 'on-demand'

      def job_market(labels):
          """'on-demand' for a job that asks for the on-demand label, else 'spot'."""
          return 'on-demand' if ON_DEMAND_LABEL in [str(l).lower() for l in labels] else 'spot'

      def queued_demand(pat, caps, scan=None):
          """Count queued self-hosted jobs per architecture.

          Three bounds, each reported when it fires: the saturation exit (both
          architectures already want at least as many runners as their pool holds,
          `caps` by architecture, so more scanning cannot change what gets
          launched), QUEUE_SCAN_MAX_RUNS
          per status (per status so phantom queued runs can never evict the
          in_progress runs from the scan), and a wall-clock budget (a Lambda
          timeout is not catchable and would kill the whole poll). Truncation
          under-counts demand; the next poll corrects it. A run with no queued
          jobs contributes nothing rather than consuming a sample slot.

          `scan`, when given, gets `complete`: True only when every run the
          listings returned was read. Zero after an early exit is a lower bound,
          not evidence that nothing is queued.
          """
          demand = {'arm64': 0, 'x86_64': 0}
          on_demand = {'arm64': 0, 'x86_64': 0}
          scan_start = datetime.now(timezone.utc)
          queued_runs = list_run_ids(pat, 'queued', QUEUE_SCAN_MAX_RUNS)
          in_progress_runs = list_run_ids(pat, 'in_progress', QUEUE_SCAN_MAX_RUNS)
          run_ids = list(dict.fromkeys(queued_runs + in_progress_runs))
          # A listing that reached its cap may have more runs behind it.
          complete = (len(queued_runs) < QUEUE_SCAN_MAX_RUNS
                      and len(in_progress_runs) < QUEUE_SCAN_MAX_RUNS)
          for scanned, run_id in enumerate(run_ids):
              if all(demand[arch] >= caps[arch] for arch in demand):
                  print(f'Queue scan satisfied after {scanned} of {len(run_ids)} runs')
                  complete = False
                  break
              elapsed = (datetime.now(timezone.utc) - scan_start).total_seconds()
              if elapsed > QUEUE_SCAN_TIME_BUDGET_SECONDS:
                  print(f'Queue scan hit its {QUEUE_SCAN_TIME_BUDGET_SECONDS}s budget after {scanned} of {len(run_ids)} runs; demand is a lower bound')
                  complete = False
                  break
              for job in queued_self_hosted_jobs(pat, run_id):
                  labels = [l.lower() for l in job.get('labels', [])]
                  arch = 'x86_64' if ('x64' in labels or 'x86_64' in labels or 'amd64' in labels) else 'arm64'
                  demand[arch] += 1
                  if job_market(labels) == 'on-demand':
                      on_demand[arch] += 1
          if scan is not None:
              scan['complete'] = complete
              scan['started_at'] = scan_start.timestamp()
              # Of `demand`, the jobs only an on-demand host can take.
              scan['on_demand'] = on_demand
          return demand

      def cleanup_expired_bootstrap_parameters(now):
          """Remove expired, positively identified controller credentials only.

          An instance may lose Spot capacity or fail before its bootstrap ever
          reads/deletes the parameter. Do not infer that from a missing EC2 row:
          the exact GitHub expiry, recorded atomically with the token, is enough.
          No parameter value is read. Valid credentials and IAM canaries stay.
          """
          result = {'deleted': [], 'errors': 0, 'truncated': False}
          account = os.environ.get('RUNNER_ACCOUNT_ID', '')
          if not re.fullmatch(r'[0-9]{12}', account):
              result['errors'] = 1
              return result
          deadline = time.monotonic() + 10
          query = {
              'ParameterFilters': [{'Key': 'Name', 'Option': 'BeginsWith',
                                    'Values': ['/github-runner/bootstrap/']}],
              'MaxResults': 50,
          }
          # Two pages / 100 metadata records / 10s admission budget per poll.
          # Requests use 2s connect/read timeouts and no retry; an in-flight
          # request may finish after the admission deadline.
          # The next five-minute poll retries after timeouts or partial scans.
          for _ in range(2):
              if time.monotonic() >= deadline:
                  result['truncated'] = True
                  break
              try:
                  page = bootstrap_ssm.describe_parameters(**query)
              except Exception as error:
                  print(f'BOOTSTRAP METADATA SCAN FAILED: {type(error).__name__}')
                  result['errors'] += 1
                  break
              for metadata in page.get('Parameters', [])[:50]:
                  if time.monotonic() >= deadline:
                      result['truncated'] = True
                      return result
                  name = metadata.get('Name', '')
                  match = re.fullmatch(r'/github-runner/bootstrap/(i-[0-9a-f]{8}(?:[0-9a-f]{9})?)', name)
                  if not match or metadata.get('Type') != 'SecureString':
                      continue
                  # The parameter's own InstanceArn tag names the region its runner lived in, and a runner that died
                  # before it was ever read is not in the instance reads: judge the tag against every region the
                  # runners may be in, never against "the primary".
                  expected_arns = bootstrap_instance_arns(match.group(1), account)
                  try:
                      tags = {tag['Key']: tag['Value'] for tag in bootstrap_ssm.list_tags_for_resource(
                          ResourceType='Parameter', ResourceId=name)['TagList']}
                      expires = datetime.fromisoformat(tags.get('CredentialExpiresAt', '').replace('Z', '+00:00'))
                      if tags.get('Role') != 'github-runner' or tags.get('InstanceArn') not in expected_arns:
                          continue
                      # Naive/malformed times, absent provenance and live tokens
                      # never provide authority to delete a parameter.
                      if expires.tzinfo is None or expires > now:
                          continue
                      if time.monotonic() >= deadline:
                          result['truncated'] = True
                          return result
                      bootstrap_ssm.delete_parameter(Name=name)
                      result['deleted'].append(name)
                  except Exception as error:
                      if getattr(error, 'response', {}).get('Error', {}).get('Code') == 'ParameterNotFound':
                          continue  # The owning bootstrap already deleted it.
                      print(f'BOOTSTRAP CLEANUP HELD {name}: {type(error).__name__}')
                      result['errors'] += 1
              token = page.get('NextToken')
              if not token:
                  break
              query['NextToken'] = token
          else:
              result['truncated'] = True
          return result

      def record_queue_scan(arch, started_at, queued):
          """Tell the webhook a complete scan counted every arch job queued before started_at.

          Deliveries from github-runner-webhook-front can wait in the webhook's async
          queue. The webhook skips a forwarded queued job created before this, because
          this scan already counted it and this poll already asked for its runner.
          """
          table = os.environ.get('REGISTRATION_TABLE', '')
          if not table:
              return
          try:
              dynamodb.update_item(
                  TableName=table,
                  Key={'InstanceArn': {'S': f'queue-scan#{arch}'}},
                  UpdateExpression='SET ScanStartedAt = :started, QueuedJobs = :queued',
                  ExpressionAttributeValues={':started': {'N': f'{started_at:.3f}'},
                                             ':queued': {'N': str(queued)}})
          except Exception as e:
              print(f'Could not record the {arch} queue scan: {type(e).__name__}')

      # Runner images the builder never published (ejc3/fcvm scripts/build-ami.sh): a candidate whose run ended
      # before its boot test gave a verdict, or an image a run rejected. Each keeps a 40 GB snapshot, and the
      # builder role cannot deregister, so they are pruned here a day after they were created, well past the
      # longest build. An image tagged Purpose=github-runner is never touched: the tag is read again from each
      # record, whatever the filter returned, and IAM allows DeregisterImage on the two unpublished values only.
      UNPUBLISHED_IMAGE_PURPOSES = ('github-runner-candidate', 'github-runner-failed')
      UNPUBLISHED_IMAGE_MAX_AGE_HOURS = 24
      # Each image costs up to three bounded calls; the rest wait for the next poll. The same bound holds for
      # the orphan snapshots below.
      UNPUBLISHED_IMAGE_PRUNES_PER_POLL = 3

      def prune_unpublished_runner_images(now):
          result = {'deregistered': [], 'snapshots_deleted': [], 'orphan_snapshots_deleted': [], 'errors': 0}
          attempted = set()
          client = ec2.clients[BUILDER_REGION]
          images = client.describe_images(Owners=['self'], Filters=[
              {'Name': 'tag:Purpose', 'Values': list(UNPUBLISHED_IMAGE_PURPOSES)}]).get('Images', [])
          for image in images:
              if len(result['deregistered']) + result['errors'] >= UNPUBLISHED_IMAGE_PRUNES_PER_POLL:
                  break
              image_id = image.get('ImageId') if isinstance(image, dict) else None
              try:
                  tags = {tag.get('Key'): tag.get('Value') for tag in image.get('Tags', [])}
                  if tags.get('Purpose') not in UNPUBLISHED_IMAGE_PURPOSES:
                      continue
                  created = datetime.strptime(image['CreationDate'][:19], '%Y-%m-%dT%H:%M:%S').replace(tzinfo=timezone.utc)
                  if (now - created).total_seconds() < UNPUBLISHED_IMAGE_MAX_AGE_HOURS * 3600:
                      continue
                  snapshots = [mapping['Ebs']['SnapshotId'] for mapping in image.get('BlockDeviceMappings', [])
                               if isinstance(mapping.get('Ebs'), dict) and mapping['Ebs'].get('SnapshotId')]
                  client.deregister_image(ImageId=image_id)  # a refusal is counted against this poll's bound
                  result['deregistered'].append(image_id)
                  for snapshot in snapshots:
                      attempted.add(snapshot)
                      try:
                          client.delete_snapshot(SnapshotId=snapshot)
                          result['snapshots_deleted'].append(snapshot)
                      except Exception as error:
                          # The image is gone, so this snapshot is no longer found through it. The orphan
                          # pass below finds it by its tag on a later poll.
                          result['errors'] += 1
                          print(f'IMAGE PRUNE LEFT SNAPSHOT {snapshot} of {image_id}: {type(error).__name__}')
              except Exception as error:
                  result['errors'] += 1
                  print(f'IMAGE PRUNE FAILED for {image_id}: {type(error).__name__}')

          # Orphans: a snapshot whose delete failed after its image was deregistered, on this poll or any
          # earlier one, has no image left to lead to it. It is one that carries the runner image tag (read
          # from the record again), is at least a day old, and that no image of this account names. A day
          # also keeps this away from an image still being created, whose record names no snapshot yet. A
          # snapshot an image does use is never asked for, and EC2 would refuse it.
          try:
              old = []
              for snapshot in client.describe_snapshots(OwnerIds=['self'], Filters=[
                      {'Name': 'tag:Purpose', 'Values': ['github-runner']}]).get('Snapshots', []):
                  tags = {tag.get('Key'): tag.get('Value') for tag in snapshot.get('Tags', [])}
                  if tags.get('Purpose') != 'github-runner' or snapshot.get('SnapshotId') in attempted:
                      continue
                  if (now - snapshot['StartTime']).total_seconds() >= UNPUBLISHED_IMAGE_MAX_AGE_HOURS * 3600:
                      old.append(snapshot['SnapshotId'])
              if old:
                  # A disabled image still uses its snapshot, and DescribeImages leaves it out unless asked.
                  in_use = {mapping['Ebs']['SnapshotId']
                            for image in client.describe_images(Owners=['self'], IncludeDisabled=True).get('Images', [])
                            for mapping in image.get('BlockDeviceMappings', [])
                            if isinstance(mapping.get('Ebs'), dict) and mapping['Ebs'].get('SnapshotId')}
                  tried = 0
                  for snapshot in sorted(old):
                      if snapshot in in_use:
                          continue
                      if tried >= UNPUBLISHED_IMAGE_PRUNES_PER_POLL:
                          break
                      tried += 1
                      try:
                          client.delete_snapshot(SnapshotId=snapshot)
                          result['orphan_snapshots_deleted'].append(snapshot)
                      except Exception as error:
                          # Counted and passed: one snapshot refused on every poll must not hold back the rest.
                          result['errors'] += 1
                          code = getattr(error, 'response', {}).get('Error', {}).get('Code', type(error).__name__)
                          print(f'ORPHAN SNAPSHOT {snapshot} NOT DELETED: {code}')
          except Exception as error:
              result['errors'] += 1
              print(f'ORPHAN SNAPSHOT PRUNE FAILED: {type(error).__name__}')
          return result

      def handler(event, context):
          now = datetime.now(timezone.utc)

          # Phase 1: the lifetime bound - the ceiling pass, then the lease sweep
          # and the age policy.
          #
          # FIRST on purpose. Every other phase here is optional work that can
          # spend the 240-second budget: per-runner EC2 describes, GitHub DELETEs
          # at a 10-second timeout, a stuck-job scan of up to eleven 5-second
          # calls. A Lambda timeout is not catchable, so running any of that ahead
          # of the sweep means a slow poll never reaches the age check at all and
          # the hard ceiling silently does not happen.
          #
          # - Busy runners: renew lease (extend expiry)
          # - Idle runners: don't renew (let lease expire)
          # - Expired lease: terminate
          # - Runners GitHub said nothing usable about: hold the lease where it
          #   is, terminating nothing, until the age ceiling
          # - Past MAX_INSTANCE_AGE_HOURS: drain, then the hard ceiling
          response = ec2.describe_instances(
              Filters=[
                  {'Name': 'tag:Role', 'Values': ['github-runner']},
                  {'Name': 'instance-state-name', 'Values': ['running']}
              ]
          )

          # Fleet size and the oldest host, as EMF (no IAM needed), emitted FIRST so a poll that
          # times out later still reports. The alarms too-many-runners, runner-long-running and
          # runner-cleanup-silent (cost-alerts.tf) read these: AWS/EC2 has no per-tag instance
          # count, and the query they used before could never return data.
          # Never allowed to break the sweep below: an instance without a readable LaunchTime
          # counts toward LiveRunners but not the age.
          fleet = [i for r in response.get('Reservations', []) for i in r.get('Instances', [])]
          oldest_minutes = 0
          for i in fleet:
              try:
                  oldest_minutes = max(oldest_minutes, (now - i['LaunchTime']).total_seconds() / 60)
              except Exception:
                  pass
          print(json.dumps({
              '_aws': {
                  'Timestamp': int(now.timestamp() * 1000),
                  'CloudWatchMetrics': [{
                      'Namespace': 'GitHubRunners',
                      'Dimensions': [[]],
                      'Metrics': [{'Name': 'LiveRunners', 'Unit': 'Count'},
                                  {'Name': 'OldestRunnerAgeMinutes', 'Unit': 'None'}]
                  }]
              },
              'LiveRunners': len(fleet),
              'OldestRunnerAgeMinutes': round(oldest_minutes, 1),
          }))

          terminated = []
          renewed = []
          expired = []
          over_age = []
          # Instances past the soft cap that were left alive to finish work, and
          # instances the hard ceiling killed without ever seeing them idle. The
          # second list is the count that matters: it is work we may have destroyed.
          draining = []
          hard_killed = []
          # Instances whose lease was neither renewed nor allowed to expire,
          # because GitHub said nothing usable about them this poll.
          held = []
          # How long the longest-held of them has gone without a usable answer: its seen stamp, else its launch
          # (issue #48). Emitted with the held count as EMF at the end of the poll, so a sustained GitHub outage,
          # which can stretch a lease to the 13h30m ceiling, is an alarm rather than a log line.
          held_unobserved_minutes = [0.0]

          def hold(instance, instance_id, github_silent=False):
              # Only a hold BECAUSE GitHub said nothing usable feeds the outage timer. Holds for a missing registration
              # row or a failed lease write are not GitHub's silence, and an old runner held for one of those must not
              # read as an outage.
              if github_silent:
                  try:
                      since = parse_ts(get_tag(instance, SEEN_TAG)) or instance['LaunchTime']
                      held_unobserved_minutes[0] = max(held_unobserved_minutes[0], (now - since).total_seconds() / 60)
                  except Exception:
                      pass   # never let the measurement break the sweep
              held.append(instance_id)
          # Instances EC2 refused to terminate. They are STILL RUNNING, so they must
          # never appear in `terminated`, and the poll must not read as a clean sweep.
          terminate_failed = []
          # Registered runners GitHub reported online and idle inside their lease,
          # as (instance id, Name tag, runner id, runner name). Phase 7 ends the
          # ones whose architecture has nothing queued.
          idle_candidates = []

          # The ceiling pass. It walks the whole fleet reading nothing but
          # InstanceId and LaunchTime and terminates every instance over the
          # ceiling, before the PAT is read, before GitHub is asked anything
          # and before any tag is written. age_policy() derives
          # TERMINATE_CEILING from launch_time alone, so nothing here waits
          # on an answer. Ordering the writes per instance was not enough: a
          # CreateTags for a younger instance earlier in the response can
          # stall for the rest of the budget (boto3 retries a 60s read
          # timeout), so can the SSM read or a slow roster page, a Lambda
          # timeout is not catchable, and an older instance later in the
          # response then never reaches its check.
          ceiling_instances = set()
          ceiling_terminated = []
          for reservation in response['Reservations']:
              for instance in reservation['Instances']:
                  # One unreadable record must cost that instance, not the pass.
                  # This is the only thing enforcing the fleet's absolute
                  # lifetime bound, and an exception raised part-way through it
                  # skips every instance AFTER the failing one - so a single
                  # malformed field could let an over-ceiling runner live forever,
                  # invisibly (nothing in this account alarms on Lambda errors).
                  # An instance whose age cannot be computed has no safe verdict,
                  # so it is named and skipped; the next poll retries it.
                  try:
                      instance_id = instance['InstanceId']
                      launch_time = instance['LaunchTime']
                      if age_policy(now, launch_time, {}) != TERMINATE_CEILING:
                          continue
                      # Whatever terminate() answers, the sweep below leaves this
                      # instance alone: an instance over the ceiling gets no
                      # optional write after EC2 has refused the required one.
                      ceiling_instances.add(instance_id)
                      if not terminate(instance, 'hard-ceiling'):
                          terminate_failed.append(instance_id)
                          continue
                      terminated.append(instance_id)
                      over_age.append(instance_id)
                      ceiling_terminated.append(
                          (instance_id, (now - launch_time).total_seconds() / 3600))
                  except Exception as e:
                      broken = instance.get('InstanceId') if isinstance(instance, dict) else None
                      print(f'UNREADABLE INSTANCE RECORD ({broken or "no InstanceId"}) in the '
                            f'ceiling pass: {type(e).__name__}: {e}. Its age cannot be '
                            f'computed, so there is no safe verdict and it is skipped - '
                            f'this instance is NOT covered by the lifetime bound until its '
                            f'record reads cleanly. Every other instance is still checked.')

          # Every ceiling termination has been attempted. Only now may optional
          # bounded credential cleanup run, the PAT be read, or GitHub be asked.
          # Never put a parameter read/tag/delete into terminate(): that would
          # place optional I/O ahead of the next instance's required ceiling.
          try:
              bootstrap_cleanup = cleanup_expired_bootstrap_parameters(now)
          except Exception as error:
              print(f'BOOTSTRAP CLEANUP FAILED: {type(error).__name__}')
              bootstrap_cleanup = {'deleted': [], 'errors': 1, 'truncated': False}
          print(json.dumps({'event': 'runner_bootstrap_cleanup', **bootstrap_cleanup}))
          pat = get_github_pat()
          print(f'PAT available: {bool(pat)}')
          # `roster is None` means the answer never arrived: the call failed, the
          # payload was unusable, the read was short of GitHub's own total_count,
          # a record in it could not be represented, the roster changed between
          # two reads, or there was no PAT to ask with. It is NOT the same as
          # an empty roster, and every decision below that ends an instance on
          # roster evidence goes through lease_verdict() or observed_idle(),
          # both of which can tell the two apart. (The stuck-job phase ends
          # instances too, but on per-job evidence, and it reaps nothing when
          # GitHub does not answer.) `runners` is the same thing flattened for
          # the phases that only iterate it.
          roster = get_runners(pat) if pat else None
          if roster is None:
              print('ROSTER UNREAD this poll: no lease may lapse on the roster. A '
                    'ddb-v1 instance with a registration row is still judged by its '
                    'own by-id read; for everything else the age ceiling is the only '
                    'bound still in force')
          else:
              print(f'Found {len(roster)} runners from GitHub')
          runners = roster if roster is not None else {}

          # Deregister the ceiling terminations and log what happened to each.
          # Terminate ran BEFORE deregister on purpose. Deregistering first and
          # then failing to terminate is the worst of both outcomes: GitHub
          # documents that DELETE as forcing the runner out, which is how a job
          # in flight dies, and the instance is still running afterwards. The
          # next poll would then find no GitHub record for it, read it as
          # unknown, drain it to the ceiling and finally report it as work we
          # may have destroyed - all on our own doing.
          ceiling_hours = MAX_INSTANCE_AGE_HOURS + DRAIN_GRACE_MINUTES / 60
          for instance_id, age_hours in ceiling_terminated:
              runner_info = runners.get(f'runner-{instance_id}', {})
              if runner_info.get('id'):
                  deregister_runner(runner_info['id'], pat)
              if observed_idle(runner_info):
                  print(f'Terminating over-age: {instance_id} (age={age_hours:.2f}h '
                        f'>= ceiling {ceiling_hours:.2f}h, GitHub reports it idle)')
              else:
                  # LOUD on purpose. A running job just died here, and this
                  # line is the only record that the loss was OURS. On GitHub
                  # it renders exactly like an AWS spot reclaim, which cost a
                  # night of misattributed reruns (ejc3/fcvm#884). Printed
                  # after the terminate is accepted, so it never claims a job
                  # is dead on a poll where the instance survived.
                  hard_killed.append(instance_id)
                  print(f'HARD-CEILING KILL: {instance_id} terminated at '
                        f'age={age_hours:.2f}h (ceiling {ceiling_hours:.2f}h = '
                        f'{MAX_INSTANCE_AGE_HOURS}h + {DRAIN_GRACE_MINUTES}m) without '
                        f'ever being observed idle (github '
                        f'busy={runner_info.get("busy")} '
                        f'status={runner_info.get("status")}). Any job it was running '
                        f'is now dead, and GitHub will report "The self-hosted runner '
                        f'lost communication with the server" for it - that is THIS '
                        f'termination, not an AWS spot reclaim.')

          for reservation in response['Reservations']:
              for instance in reservation['Instances']:
                  # One unreadable record must cost that instance, not the sweep.
                  # An exception raised part-way through this loop skips every
                  # instance AFTER the failing one, so it is named and skipped
                  # and the next poll retries it. The ceiling pass above has
                  # already decided every instance it could read; the ones it
                  # decided are not touched again here.
                  try:
                      instance_id = instance['InstanceId']
                      if instance_id in ceiling_instances:
                          continue
                      launch_time = instance['LaunchTime']
                      runner_name = f'runner-{instance_id}'
                      lease_expires_str = get_tag(instance, 'LeaseExpires')

                      # Skip if launched less than 10 minutes ago (initial setup time)
                      if now - launch_time < timedelta(minutes=10):
                          print(f'{instance_id}: launched {(now - launch_time).seconds // 60}m ago, skipping (setup)')
                          continue

                      # Get runner status from GitHub
                      protocol = get_tag(instance, PROTOCOL_TAG)
                      registration = None
                      runner_info = runners.get(runner_name, {})
                      if protocol in REGISTRATION_PROTOCOLS:
                          # This instance's bootstrap claims registration in
                          # DynamoDB before it starts the runner service, so
                          # the row is the registration evidence and the row's
                          # runner id is what to ask GitHub about. A registered
                          # row reads that one runner by id and checks the name
                          # it comes back with, which no roster omission can
                          # affect. No row, or a `reaping` row, is handled
                          # below once the lease is parsed. Anything else about
                          # the row is unread, and unread holds.
                          registration = read_registration(instance_id)
                          if (isinstance(registration, dict)
                                  and registration['state'] == 'registered'):
                              runner_info = exact_runner(registration['runner_id'],
                                                         registration['runner_name'], pat) or {}
                              verdict = lease_verdict(
                                  {runner_name: runner_info} if runner_info else None,
                                  runner_name, True)
                          else:
                              runner_info = {}
                              verdict = HOLD
                      else:
                          # No protocol tag: launched before the handshake
                          # existed. What the roster's answer lets the lease
                          # phase do, and the one fact a later poll cannot
                          # recover for itself: that some poll saw this runner
                          # registered. Read from two places, because the stamp
                          # is a write that can fail and a renewed lease is one
                          # that already succeeded.
                          registered_before = (get_tag(instance, SEEN_TAG) is not None
                                               or lease_was_renewed(launch_time, lease_expires_str))
                          verdict = lease_verdict(roster, runner_name, registered_before)

                      # Parse the lease before the protocol branch below, which
                      # acts only once the lease has expired.
                      lease_expires = None
                      if lease_expires_str:
                          try:
                              lease_expires = datetime.fromisoformat(lease_expires_str.replace('Z', '+00:00'))
                          except Exception as e:
                              print(f'{instance_id}: failed to parse LeaseExpires={lease_expires_str}: {e}')
                              lease_expires = now + timedelta(minutes=LEASE_DURATION_MINUTES)

                      # A ddb-v1 instance with no row has not registered, and a
                      # box that booted and never joined cannot be holding a job
                      # GitHub handed out. The lease is what reaps it, as it
                      # always has: nothing else can see it, because it sits in
                      # `running` where the stalled-launch phase (which walks
                      # `pending`) does not look. What is new is the race with
                      # a bootstrap that is about to register: cleanup first
                      # creates the `reaping` row under the same condition
                      # bootstrap needs, and terminates only once that row is
                      # its. A `reaping` row from an earlier poll is a claim
                      # already won and a terminate to retry.
                      if protocol in REGISTRATION_PROTOCOLS and (
                              registration is None
                              or (isinstance(registration, dict)
                                  and registration['state'] == 'reaping')):
                          if lease_expires is None or lease_expires > now:
                              hold(instance, instance_id)
                              print(f'{instance_id}: no registration row yet; holding '
                                    f'until the lease at {lease_expires_str or "unset"}')
                              continue
                          # Absence of a row is proof of "never registered"
                          # only while nothing contradicts it. Nothing in this
                          # protocol deletes a row, so a row that is gone was
                          # LOST (the table replaced, an item deleted), not
                          # never written, and reaping on it terminates a
                          # runner that may hold a job without deregistering
                          # it. The evidence ejc3/aws#46 already collects says
                          # which of the two it is: a roster listing this runner,
                          # a RunnerSeenAt stamp, or a lease later than the
                          # launcher's initial one all mean some poll saw it
                          # registered. Hold on any of them and let the
                          # ceiling bound the instance, as it bounds every
                          # instance.
                          registered_before = (
                              get_tag(instance, SEEN_TAG) is not None
                              or lease_was_renewed(launch_time, lease_expires_str))
                          on_roster = roster is not None and runner_name in roster
                          if registered_before or on_roster:
                              hold(instance, instance_id)
                              print(f'{instance_id}: REGISTRATION ROW MISSING for a runner '
                                    f'that did register (roster lists it: {on_roster}, '
                                    f'seen stamp or renewed lease: {registered_before}). '
                                    f'Holding to the age ceiling rather than reaping it as '
                                    f'never registered.')
                              continue
                          if registration is None and not claim_reaping(instance_id, now):
                              hold(instance, instance_id)
                              print(f'{instance_id}: bootstrap won the registration row, or '
                                    f'the table could not be read; holding')
                              continue
                          minutes_until_expiry = (lease_expires - now).total_seconds() / 60
                          if terminate(instance, 'unregistered-lease-expired'):
                              print(f'Terminating never-registered: {instance_id} '
                                    f'(lease expired {-minutes_until_expiry:.1f}m ago, '
                                    f'reaping row claimed)')
                              terminated.append(instance_id)
                              expired.append(instance_id)
                          else:
                              terminate_failed.append(instance_id)
                          continue

                      # Age policy: drain at MAX_INSTANCE_AGE_HOURS, hard ceiling
                      # DRAIN_GRACE_MINUTES later. Both are documented at those
                      # constants; age_policy() is the whole decision.
                      age_hours = (now - launch_time).total_seconds() / 3600
                      action = age_policy(now, launch_time, runner_info)

                      # Stamp the roster's answer. Every write to EC2 sits after
                      # the ceiling pass: a CreateTags can stall for the rest of
                      # the budget (boto3 retries a 60s read timeout) and a
                      # Lambda timeout is not catchable. A renewal below carries
                      # the same stamp; this call covers every listed runner
                      # that is not renewed.
                      if roster is not None and runner_name in roster:
                          mark_seen(instance_id, now)

                      if action == TERMINATE_IDLE:
                          # Past the soft cap and holding nothing: go now. The
                          # registration is still waiting for its one job, and a job
                          # handed to a host this old could be cut short at the
                          # ceiling, so this fires on the first poll that observes
                          # idleness rather than waiting for lease expiry.
                          #
                          # Confirmed against a FRESH read first, because the snapshot
                          # this decision came from is tens of seconds old by now and
                          # this path reports nothing as a possible loss.
                          if (runner_info.get('id')
                                  and not still_idle(runner_info['id'], runner_name, pat)):
                              print(f'Draining: {instance_id} (age={age_hours:.2f}h > '
                                    f'{MAX_INSTANCE_AGE_HOURS}h, idle in the poll snapshot but '
                                    f'not on re-read; leaving it alone)')
                              draining.append(instance_id)
                              continue
                          if not terminate(instance, 'drained-soft-cap'):
                              # Left registered on purpose: it is alive and idle, so it
                              # should keep taking work rather than be forced out of
                              # GitHub and left running with nothing to do.
                              terminate_failed.append(instance_id)
                              continue
                          if runner_info.get('id'):
                              deregister_runner(runner_info['id'], pat)
                          print(f'Terminating drained: {instance_id} (age={age_hours:.2f}h > '
                                f'{MAX_INSTANCE_AGE_HOURS}h, GitHub reports it idle)')
                          terminated.append(instance_id)
                          over_age.append(instance_id)
                          continue

                      if action == DRAIN:
                          # Left running on purpose: GitHub says it holds a job, or could
                          # not be asked. Deliberately NOT deregistered. GitHub documents
                          # that DELETE as "forces the removal of a self-hosted runner"
                          # and does not define what becomes of a job the runner is
                          # part-way through; a forced removal that ends the job is the
                          # exact failure being fixed here, so the shared fleet is not
                          # where we find out. It dies at the ceiling whatever happens.
                          ceiling_at = launch_time + timedelta(hours=MAX_INSTANCE_AGE_HOURS,
                                                               minutes=DRAIN_GRACE_MINUTES)
                          print(f'Draining: {instance_id} (age={age_hours:.2f}h > '
                                f'{MAX_INSTANCE_AGE_HOURS}h, github '
                                f'busy={runner_info.get("busy")} '
                                f'status={runner_info.get("status")}; hard ceiling in '
                                f'{(ceiling_at - now).total_seconds() / 60:.0f}m)')
                          draining.append(instance_id)
                          continue

                      if verdict == HOLD:
                          # Hold the lease where it is. Not renewed: renewing on
                          # an answer we do not have is how a wedged host became
                          # immortal (ejc3/fcvm#871), and this instance still has
                          # to reach the age ceiling. Not expired either: that is
                          # ejc3/aws#45, a job destroyed because GitHub was down.
                          # An instance with no lease tag at all does not get one
                          # here for the same reason; the next answered poll sets it.
                          seen_at = parse_ts(get_tag(instance, SEEN_TAG))
                          unobserved = (f'{(now - seen_at).total_seconds() / 60:.0f}m'
                                        if seen_at else 'its whole life')
                          hold(instance, instance_id, github_silent=True)
                          print(f'{instance_id}: HOLDING the lease at '
                                f'{lease_expires_str or "unset"} - GitHub has said nothing '
                                f'usable about {runner_name} for {unobserved} '
                                f'(roster {"unread" if roster is None else "readable"}, '
                                f'busy={runner_info.get("busy")} '
                                f'status={runner_info.get("status")}). This instance ends '
                                f'at the age ceiling if the answer never comes back.')
                          continue

                      if lease_expires is None:
                          # No lease tag - set one (legacy instance). A runner
                          # GitHub reports busy gets a real renewal, with the
                          # seen stamp; anything else gets the initial lease
                          # alone, which records nothing about registration.
                          print(f'{instance_id}: no lease tag, setting initial lease')
                          if verdict == RENEW:
                              new_expiry = renew_lease(instance_id, now, seen=True)
                              if new_expiry is not None:
                                  print(f'{instance_id}: busy, renewed lease until {new_expiry}')
                                  renewed.append(instance_id)
                              else:
                                  hold(instance, instance_id)
                                  print(f'{instance_id}: renewal failed; lease remains unset')
                          elif renew_lease(instance_id, now) is None:
                              hold(instance, instance_id)
                          continue

                      minutes_until_expiry = (lease_expires - now).total_seconds() / 60

                      if verdict == RENEW:
                          # Runner is working - RENEW the lease, and carry the seen
                          # stamp in the same write. Reported as renewed only when
                          # EC2 accepted the write: a rejected CreateTags leaves
                          # the lease where it was, and the poll must say so.
                          new_expiry = renew_lease(instance_id, now, seen=True)
                          if new_expiry is not None:
                              print(f'{instance_id}: busy, renewed lease until {new_expiry}')
                              renewed.append(instance_id)
                          else:
                              hold(instance, instance_id)
                              print(f'{instance_id}: renewal failed; lease remains '
                                    f'{lease_expires_str}')
                          continue

                      # Runner is idle - check if lease expired
                      if lease_expires <= now:
                          # The record this verdict came from was read at the top
                          # of the poll, and GitHub hands out jobs the whole time.
                          # Before the lease ends the instance, re-read that one
                          # runner by id and require the same verdict of the
                          # fresh answer. An instance the roster never listed has
                          # no id to re-read; the two roster passes are its
                          # evidence.
                          if runner_info.get('id'):
                              fresh = exact_runner(runner_info['id'], runner_name, pat)
                              fresh_verdict = lease_verdict(
                                  {runner_name: fresh} if fresh else None, runner_name, True)
                              if fresh_verdict != EXPIRE:
                                  hold(instance, instance_id, github_silent=(fresh_verdict == HOLD))
                                  print(f'{instance_id}: lease expired, but the runner did '
                                        f'not read as idle on a fresh read; holding')
                                  continue
                              runner_info = fresh
                          if terminate(instance, 'lease-expired'):
                              if runner_info.get('id'):
                                  deregister_runner(runner_info['id'], pat)
                              print(f'Terminating expired: {instance_id} '
                                    f'(lease expired {-minutes_until_expiry:.1f}m ago)')
                              terminated.append(instance_id)
                              expired.append(instance_id)
                          else:
                              terminate_failed.append(instance_id)
                      else:
                          print(f'{instance_id}: idle, lease expires in {minutes_until_expiry:.1f}m (not renewing)')
                          if (runner_info.get('id') and runner_info.get('busy') is False
                                  and runner_info.get('status') == 'online'):
                              idle_candidates.append((instance_id, get_tag(instance, 'Name') or '',
                                                      runner_info['id'], runner_name, get_tag(instance, 'Market')))
                  except Exception as e:
                      broken = instance.get('InstanceId') if isinstance(instance, dict) else None
                      print(f'UNREADABLE INSTANCE RECORD ({broken or "no InstanceId"}): '
                            f'{type(e).__name__}: {e}. Its age cannot be computed, so there is '
                            f'no safe verdict and it is skipped - this instance is NOT covered '
                            f'by the lifetime bound until its record reads cleanly. Every other '
                            f'instance is still swept.')

          # The lease sweep is complete: emit its holds now, before the optional phases below, so a failure or a
          # timeout in any of them cannot suppress this record (runner-leases-held treats missing data as fine).
          print(json.dumps({
              '_aws': {
                  'Timestamp': int(now.timestamp() * 1000),
                  'CloudWatchMetrics': [{
                      'Namespace': 'GitHubRunners',
                      'Dimensions': [[]],
                      'Metrics': [{'Name': 'HeldLeases', 'Unit': 'Count'},
                                  {'Name': 'HeldLeaseMaxUnobservedMinutes', 'Unit': 'None'}]
                  }]
              },
              'event': 'runner_lease_holds',
              'HeldLeases': len(held),
              'HeldLeaseMaxUnobservedMinutes': round(held_unobserved_minutes[0], 1),
          }))

          # Phase 2: runners whose current job has run past MAX_JOB_RUNTIME_MINUTES.
          #
          # Wrapped because this is the only GitHub-derived phase that runs BEFORE
          # the reaping phases, and it parses arbitrary API payloads. An exception
          # escaping it takes the whole invocation down before a single instance is
          # examined, which would let the hard age ceiling be deferred indefinitely
          # by one malformed field. Reaping must not depend on this scan succeeding;
          # losing it costs only the stuck-job check, which the next poll retries.
          stuck_runners = {}
          if pat:
              try:
                  stuck_runners = get_stuck_runners(pat, now)
              except Exception as e:
                  print(f'Stuck-job scan failed, continuing without it: {type(e).__name__}: {e}')
          if stuck_runners:
              print(f'Stuck jobs detected on: {sorted(stuck_runners)}')

          # Reap them. The sweep above cannot see this case: GitHub reports the
          # runner online and busy
          # the whole time, so the lease is renewed on every poll forever. The job's
          # own age is per-job, so back-to-back healthy jobs never accumulate
          # toward it and a healthy busy runner is never reaped.
          stuck_terminated = []
          # .get, because the sweep above deliberately tolerates a record it cannot
          # read; rebuilding this set with [] would re-raise on the same record and
          # take every phase after it with it, on every poll.
          running_by_id = {i.get('InstanceId'): i for r in response['Reservations'] for i in r['Instances']}
          for runner_name, (job_name, minutes) in sorted(stuck_runners.items()):
              instance_id = runner_name.replace('runner-', '')
              if instance_id not in running_by_id or instance_id in terminated:
                  continue
              # Through terminate(), like every site in the sweep. A raw call here
              # raised straight out of the handler on a rejected TerminateInstances
              # and took every later phase with it, the queued-job launcher
              # included - and since the sweep moved ahead of the orphan cleanup,
              # that cleanup no longer runs before this point either.
              if not terminate(running_by_id[instance_id], 'job-runtime-limit'):
                  terminate_failed.append(instance_id)
                  continue
              runner_info = runners.get(runner_name, {})
              if runner_info.get('id'):
                  deregister_runner(runner_info['id'], pat)
              print(f'Terminating stuck: {instance_id} (job {job_name!r} in_progress '
                    f'{minutes:.0f}m > {MAX_JOB_RUNTIME_MINUTES}m)')
              terminated.append(instance_id)
              stuck_terminated.append(instance_id)

          # Phase 3: Clean up orphaned GitHub runners (instances gone)
          orphans_cleaned = []
          for runner_name, runner_info in runners.items():
              if not runner_name.startswith('runner-i-'):
                  print(f'Skipping {runner_name} (not runner-i- pattern)')
                  continue
              instance_id = runner_name.replace('runner-', '')
              if instance_id in running_by_id:
                  # The sweep listed this instance as running moments ago, so it is
                  # demonstrably alive whatever a per-id lookup says now.
                  # DescribeInstances is eventually consistent and AWS documents
                  # InvalidInstanceID.NotFound as transient after RunInstances, so
                  # that error alone is not proof of absence - and acting on it
                  # forces a live runner out of GitHub, killing whatever it is
                  # running.
                  continue
              state = get_instance_state(instance_id)
              print(f'Runner {runner_name}: instance state={state}')
              # None means EC2 could not be asked. Leave the registration alone:
              # a runner mid-job would be forced out on nothing but an API blip.
              if state in ('gone', 'terminated', 'shutting-down'):
                  print(f'Cleaning orphan: {runner_name} (state={state})')
                  if deregister_runner(runner_info['id'], pat):
                      orphans_cleaned.append(runner_name)

          # Phase 4: Clean up stale AMI builder instances (> 2 hours old)
          ami_builder_terminated = []
          ami_response = ec2.clients[BUILDER_REGION].describe_instances(
              Filters=[
                  {'Name': 'tag:Name', 'Values': ['ami-builder-temp']},
                  {'Name': 'instance-state-name', 'Values': ['running', 'pending']}
              ]
          )
          for reservation in ami_response['Reservations']:
              for instance in reservation['Instances']:
                  instance_id = instance['InstanceId']
                  ec2.owner[instance_id] = BUILDER_REGION      # so terminate() goes to the builder's region
                  launch_time = instance['LaunchTime']
                  age_hours = (now - launch_time).total_seconds() / 3600
                  if age_hours > 2:
                      # Through terminate() for the same reason as the sweep: a raw
                      # call here loses the stalled-launch reap and the launcher to
                      # one rejected TerminateInstances.
                      if terminate(instance, 'stale AMI builder'):
                          print(f'Terminating stale AMI builder: {instance_id} (age={age_hours:.1f}h)')
                          ami_builder_terminated.append(instance_id)

          # Phase 5: Reap launches that never came up
          # A spot metal launch AWS cannot place sits in `pending`, where the lease
          # phase above cannot see it - that phase only walks `running` instances.
          # Left alone the husk holds one of MAX_RUNNERS_<ARCH> slots and, worse, takes the
          # record of which instance type failed to the grave with it.
          stalled_launches = []
          pending_response = ec2.describe_instances(
              Filters=[
                  {'Name': 'tag:Role', 'Values': ['github-runner']},
                  {'Name': 'instance-state-name', 'Values': ['pending']}
              ]
          )
          for reservation in pending_response['Reservations']:
              for instance in reservation['Instances']:
                  instance_id = instance['InstanceId']
                  pending_minutes = (now - instance['LaunchTime']).total_seconds() / 60
                  if pending_minutes < STARTUP_TIMEOUT_MINUTES:
                      print(f'{instance_id}: pending {pending_minutes:.0f}m, inside the startup window')
                      continue
                  print(f'Reaping stalled launch: {instance_id} ({instance.get("InstanceType")}, pending {pending_minutes:.0f}m)')
                  if reap_stalled_launch(instance, now):
                      stalled_launches.append(instance_id)

          # Phase 6: Launch runners for queued jobs
          # GitHub does not redeliver workflow_job webhooks, so a delivery lost to a
          # bad secret, or a launch lost to spot capacity, is only ever recovered
          # here. That makes this poll the last line of defence, and it has to see
          # the whole queue rather than a sample of it.
          launched = []
          demand = None
          demand_scan = {}
          if pat:
              try:
                  caps = {arch: max_runners_for(arch) for arch in ('arm64', 'x86_64')}
                  demand = queued_demand(pat, caps, demand_scan)
                  print(f'Queued self-hosted jobs by architecture: {demand}')
                  webhook_fn = os.environ.get('WEBHOOK_FUNCTION', '')
                  # Architectures this poll asked runners for, or that had nothing queued.
                  covered = []
                  on_demand = demand_scan.get('on_demand', {})
                  for arch in sorted(demand):
                      arch_labels = ['self-hosted', 'Linux', 'X64'] if arch == 'x86_64' else ['self-hosted', 'Linux', 'ARM64']
                      queued_jobs = demand[arch]
                      count = min(queued_jobs, caps[arch])
                      if count <= 0:
                          covered.append(arch)
                          continue
                      # One invocation shares the architecture's cap across both
                      # markets. A second call could miss newly launched hosts in EC2.
                      request = {'action': 'queued', 'workflow_job': {'labels': arch_labels},
                                 'queued_jobs': queued_jobs, 'launch_count': count}
                      if on_demand.get(arch):
                          request['queued_on_demand'] = on_demand[arch]
                      payload = {'body': json.dumps(request), 'headers': {}}
                      print(f'Requesting up to {count} {arch} runner(s) in one invocation ({queued_jobs} queued jobs)')
                      try:
                          lambda_client.invoke(FunctionName=webhook_fn, InvocationType='Event', Payload=json.dumps(payload))
                          launched.extend([arch] * count)
                          covered.append(arch)
                      except Exception as e:
                          print(f'Failed to invoke webhook for {arch}: {e}')
                  if demand_scan.get('complete'):
                      for arch in covered:
                          record_queue_scan(arch, demand_scan['started_at'], demand[arch])
              except Exception as e:
                  print(f'Failed to check queued jobs: {e}')

          # Phase 7: a registered runner that is idle while its architecture has
          # nothing queued is deregistered, then terminated, instead of waiting out
          # its lease. Registrations are ephemeral and a warm host is handed the
          # next job within a few minutes of its last, so an idle registration with
          # no queue behind it is capacity nobody is going to use.
          #
          # Deregistration goes FIRST here, the reverse of the lease path. GitHub
          # refuses to remove a runner that is running a job, so a job handed out
          # after the fresh read below survives, and a refused deregistration
          # leaves the instance alone. If the terminate then fails, the host is left
          # with no registration: its runner exits and fcvm-runner-job powers it off.
          #
          # Only on a complete queue scan. A truncated scan under-counts, and zero
          # from a partial read is not evidence that nothing is queued.
          idle_terminated = []
          if pat and demand is not None and demand_scan.get('complete'):
              for instance_id, name_tag, runner_id, runner_name, market in idle_candidates:
                  if context is not None and context.get_remaining_time_in_millis() < 30000:
                      print('Idle sweep stopped with under 30s of the invocation left')
                      break
                  arch = name_tag.removeprefix('github-runner-')
                  compatible = demand.get(arch, 1)
                  if market != 'on-demand':
                      compatible -= demand_scan.get('on_demand', {}).get(arch, 0)
                  if compatible > 0 or instance_id in terminated:
                      continue
                  if not still_idle(runner_id, runner_name, pat):
                      print(f'{instance_id}: idle with nothing queued, but not idle on a fresh read; leaving it')
                      continue
                  if not deregister_runner(runner_id, pat):
                      print(f'{instance_id}: GitHub did not deregister {runner_name}; leaving it running')
                      continue
                  if terminate(running_by_id[instance_id], 'idle-no-demand'):
                      print(f'Terminating idle: {instance_id} ({runner_name} idle, nothing queued for {arch})')
                      terminated.append(instance_id)
                      idle_terminated.append(instance_id)
                  else:
                      terminate_failed.append(instance_id)

          # Last: prune the runner images the builder never published. Optional work in us-west-1, after the
          # stalled-launch reap, the launcher and the idle sweep, so a slow builder region can never cost a poll
          # those; with under a minute of the invocation left it waits for the next poll.
          image_prune = {'deregistered': [], 'snapshots_deleted': [], 'orphan_snapshots_deleted': [], 'errors': 0}
          if context is not None and context.get_remaining_time_in_millis() < 60000:
              print('Image prune skipped with under 60s of the invocation left')
          else:
              try:
                  image_prune = prune_unpublished_runner_images(now)
              except Exception as error:
                  print(f'IMAGE PRUNE FAILED: {type(error).__name__}')
                  image_prune['errors'] = 1
          print(json.dumps({'event': 'runner_image_prune', **image_prune}))

          return {'terminated': terminated, 'renewed': renewed, 'expired': expired, 'over_age': over_age, 'draining': draining, 'hard_killed': hard_killed, 'held': held, 'terminate_failed': terminate_failed, 'stuck_terminated': stuck_terminated, 'stalled_launches': stalled_launches, 'orphans_cleaned': orphans_cleaned, 'ami_builder_terminated': ami_builder_terminated, 'unpublished_images_pruned': image_prune['deregistered'], 'retry_launched': launched, 'idle_terminated': idle_terminated, 'bootstrap_cleanup': bootstrap_cleanup}
    EOF
    filename = "lambda_function.py"
  }
}

resource "aws_lambda_function" "runner_cleanup" {
  count            = var.enable_github_runner ? 1 : 0
  filename         = data.archive_file.runner_cleanup.output_path
  source_code_hash = data.archive_file.runner_cleanup.output_base64sha256
  function_name    = "github-runner-cleanup"
  role             = aws_iam_role.runner_lambda[0].arn
  handler          = "lambda_function.handler"
  runtime          = "python3.12"
  # Worst-case budget: stuck-job scan <= 10 lookups x 5s, queue scan hard-capped
  # at QUEUE_SCAN_TIME_BUDGET_SECONDS (120s) plus run-listing pages, and the
  # lease/reap phases' EC2 calls. 240s covers that with headroom under the
  # 5-minute schedule so invocations cannot overlap; the queue scan's own budget
  # is what guarantees the Lambda timeout (uncatchable) is never the thing that
  # ends a poll.
  timeout = 240

  environment {
    variables = {
      # The webhook function's name as a literal: the webhook now depends on
      # this function (see its depends_on), so this one cannot reference it.
      WEBHOOK_FUNCTION = "github-runner-webhook"
      # Bound the queue scan and the per-poll launches, per architecture.
      MAX_RUNNERS_ARM64  = tostring(local.runner_max_by_arch.arm64)
      MAX_RUNNERS_X86_64 = tostring(local.runner_max_by_arch.x86_64)
      REGISTRATION_TABLE = aws_dynamodb_table.runner_registration[0].name
      RUNNER_ACCOUNT_ID  = data.aws_caller_identity.current.account_id
      RUNNER_REGIONS     = jsonencode(local.runner_regions)
    }
  }

  tags = {
    Name = "github-runner-cleanup"
  }

  depends_on = [aws_iam_role_policy.runner_bootstrap_controller, aws_cloudwatch_log_subscription_filter.runner_loss_controller]
}

# Async invocations of the unqualified function (the cleanup poll's requests and
# github-runner-reuse's claim requests) must never be retried by Lambda itself: a retry
# after a partial launch re-reads eventually-consistent DescribeInstances, can miss the
# instances the failed attempt already launched, and overshoots the cap. The 5-minute
# poll IS the retry path, and it re-derives the deficit from fresh state.
#
# Throttles are not function errors, and Lambda keeps retrying a throttled event until it
# is maximum_event_age_in_seconds old. A poll request that has waited a whole poll interval
# is overtaken by the next poll's, and a claim request is worthless 90 seconds after its
# job ended, so nothing here is worth running after 300 seconds. Forwarded GitHub
# deliveries arrive through the delivery alias, whose config in runner-webhook-front.tf has
# the same two settings.
resource "aws_lambda_function_event_invoke_config" "runner_webhook" {
  count                        = var.enable_github_runner ? 1 : 0
  function_name                = aws_lambda_function.runner_webhook[0].function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 300
}

# Completed jobs are checked for warm-host reuse here, not in the webhook. The check reads
# EC2, the runner roster, the registration row and up to 8 seconds of GitHub's queue. The
# webhook runs one execution at a time behind API Gateway, so there that work would hold the
# execution while queued deliveries arrive, are throttled, and are never redelivered: on
# 2026-09-13, before this, 69 of 80 retained queued deliveries had already failed that way.
# Same source and role as the webhook, and it launches and claims nothing: when a warm host
# should take queued work it sends the webhook a claim_only request, so the webhook stays the
# one function that decides capacity. One execution at a time here too, which keeps it to one
# GitHub queue look at once. A check is worthless once the reuse window has passed, so the
# async queue keeps an event at most 120 seconds and never retries a failed one.
resource "aws_lambda_function" "runner_reuse" {
  count            = var.enable_github_runner ? 1 : 0
  filename         = data.archive_file.runner_webhook.output_path
  source_code_hash = data.archive_file.runner_webhook.output_base64sha256
  function_name    = "github-runner-reuse"
  role             = aws_iam_role.runner_lambda[0].arn
  handler          = "lambda_function.reuse_handler"
  runtime          = "python3.12"
  timeout          = 30

  reserved_concurrent_executions = 1

  environment {
    variables = {
      # A literal, as in the cleanup function: the webhook references this function.
      WEBHOOK_FUNCTION   = "github-runner-webhook"
      REGISTRATION_TABLE = aws_dynamodb_table.runner_registration[0].name
      RUNNER_ACCOUNT_ID  = data.aws_caller_identity.current.account_id
      MAX_RUNNERS_ARM64  = tostring(local.runner_max_by_arch.arm64)
      MAX_RUNNERS_X86_64 = tostring(local.runner_max_by_arch.x86_64)
      RUNNER_REGIONS     = jsonencode(local.runner_regions)
    }
  }

  tags = {
    Name = "github-runner-reuse"
  }

  depends_on = [aws_iam_role_policy.runner_lambda, aws_cloudwatch_log_subscription_filter.runner_loss_controller]
}

resource "aws_lambda_function_event_invoke_config" "runner_reuse" {
  count                        = var.enable_github_runner ? 1 : 0
  function_name                = aws_lambda_function.runner_reuse[0].function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 120
}

resource "aws_cloudwatch_event_rule" "runner_cleanup" {
  count               = var.enable_github_runner ? 1 : 0
  name                = "github-runner-cleanup"
  schedule_expression = "rate(5 minutes)"
}

resource "aws_cloudwatch_event_target" "runner_cleanup" {
  count     = var.enable_github_runner ? 1 : 0
  rule      = aws_cloudwatch_event_rule.runner_cleanup[0].name
  target_id = "runner-cleanup"
  arn       = aws_lambda_function.runner_cleanup[0].arn
}

resource "aws_lambda_permission" "runner_cleanup" {
  count         = var.enable_github_runner ? 1 : 0
  statement_id  = "AllowCloudWatch"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.runner_cleanup[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.runner_cleanup[0].arn
}

# SSM Parameter for GitHub PAT (set manually)
resource "aws_ssm_parameter" "github_runner_pat" {
  count = var.enable_github_runner ? 1 : 0
  name  = "/github-runner/pat"
  type  = "SecureString"
  value = "placeholder" # Set via: aws ssm put-parameter --name /github-runner/pat --value "ghp_xxx" --type SecureString --overwrite

  lifecycle {
    ignore_changes = [value]
  }

  tags = {
    Name = "github-runner-pat"
  }
}
