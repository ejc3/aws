# GITHUB-RUNNERS.md — how CI reaches this AWS account

How `ejc3` repos get CI into AWS account `928413605543` (us-west-1), and what crosses
the GitHub↔AWS boundary to make it work. Defined in `github-actions.tf`,
`github-ami-builder.tf`, `runner-autoscale.tf`, and `runner-vpc.tf`.

Shared main/staging CI identities are retired and GitHub performs credential-free
Terraform validation. This source additionally retires job-host PAT reads and narrows
the runner controller's launch permissions. Deployment still requires the separate
before/after canaries, fresh old-boot drain check, and real post-cutoff trusted job below.

**The model:** two integrations, opposite directions of trust. GitHub-hosted runners
reach *into* AWS with **no stored credential** — short-lived OIDC federation. Self-hosted
runners run *inside* AWS on spot metal and reach *back* to GitHub using a short-lived
instance-bound registration credential. The controller alone reads the long-lived PAT
in SSM after the gated cutoff. Every resource below belongs to one of those two patterns.

|  | Pattern A — hosted → AWS | Pattern B — self-hosted in AWS |
|--|--|--|
| Repos | `ejc3/fcvm` owner-approved AMI build only | `ejc3/fcvm` |
| Runs on | GitHub's `ubuntu-latest` | spot `*.metal` in this account |
| Secret across the boundary | none (federated token) | GitHub PAT + webhook HMAC |
| What it does | isolated, non-admin AMI builds | KVM/Firecracker CI that needs bare metal |
| Credential lifetime | ~1h STS session | controller PAT until rotated; host credential deleted before its single job |

## Pattern A — hosted runners reach into AWS with OIDC (keyless)

A GitHub-hosted job authenticates to AWS by presenting an OIDC token GitHub signs for it,
which AWS STS exchanges for a ~1-hour role session. Nothing long-lived is stored on either
side — there is no AWS access key in repo secrets to leak or rotate. OIDC by itself
does not make permissions safe: the old role could pass the administrator role to
an EC2 instance. The dedicated role explicitly denies passing any other role.

The trust chain:
- **OIDC provider** (`aws_iam_openid_connect_provider.github`) — `token.actions.githubusercontent.com`,
  audience `sts.amazonaws.com`, thumbprint `6938fd4d98bab03faadb97b34396831e3780aea1` pinned.
- **Role** `github-actions-ami-builder` — requires audience `sts.amazonaws.com` and
  subject `repo:ejc3/fcvm:environment:runner-ami-publish`. This GitHub environment
  permits only the `main` deployment branch and requires approval by `ejc3` with
  administrator bypass disabled. Collaborators can request a main build; only
  the owner may approve publishing the image used by future shared runners.
- **Permissions:** Canonical Ubuntu images; the isolated runner subnet/security
  group; tagged builder instances, volumes and ENIs; image creation from those
  builders; c7gd.8xlarge (the arm64 image) or c5d.9xlarge (the x86_64 image) with IMDSv2 and encrypted 40 GiB gp3 root;
  an image may be created as `Purpose=github-runner-candidate`, which no launcher selects; a boot test of its own
  candidate on c7gd.metal or c5d.metal under the same launch conditions; a tag change on its own candidate, to
  `github-runner` (published) or `github-runner-failed`, and on nothing else. IAM does not count the boot tests, and
  still allows `github-runner` at creation (the image's snapshot carries it, and fcvm's build script before its
  two-step publish): the script, not IAM, makes the boot test come first until that is removed (#1038);
  reading the serial console of its own builders (`Name=ami-builder-temp`), which the build script prints,
  with host names and addresses masked, when a leg fails; `PassRole` only on `ami-builder-role` and
  only to EC2. It cannot mutate IAM, assume another role, read state/SSM parameters/
  Secrets Manager payloads, or launch the administrator profile.
- **Builder host** `ami-builder-profile`: SSM agent connectivity and progress tags,
  no reusable secrets or administrator delegation. CI reads progress tags, not arbitrary
  SSM command output. Detailed builder diagnostics remain administration-only.

The consumer is fcvm's `.github/workflows/build-runner-ami.yml`, after the producer
role/profile exists. Its `workflow_run` must require successful, same-repository
main builds; manual dispatch of main remains available to collaborators. Checkout
uses `github.event.workflow_run.head_sha` for automatic runs and `github.sha` for
manual runs. Normal CI does not require this publishing approval.

The separate GPU Fleet image factory (`fcvm-fleet-ami-pipeline.tf`) does not reuse
this runner-image identity or its approval environment. Its `fleet-ami-publish`
environment permits main only and grants GitHub only request/status invocation of
a fixed dispatcher alias. A fixed AWS executor owns the finite builder slots and
job-bound credentials; only a separate fixed publisher can advance the four Fleet
template image defaults after paired hardware/boot/security validation. No ordinary
CI identity gains Terraform state, administrator delegation or a production instance
profile. See the Fleet section of `README.md` for batching, critical preemption,
the bootstrap gates and the distinction between a request and a published image.

`ejc3/aws/.github/workflows/drift.yml` now runs **Terraform Validation**, not live
drift: formatting, locked provider installation with `-backend=false`, `validate`,
and offline security tests. It receives no AWS identity, state, or secret values.
Full plans stay on an administration jumpbox. A plan reads credential-bearing state
and refreshes managed secrets; `sensitive = true` masks display, not access. Do not
broaden a secret policy or restore CI state access just to make a plan green.
Both old `github-actions-terraform` identities (main and staging) are retained with
explicit `Deny *`; they provide no authority, including for old role sessions.

## Pattern B — self-hosted autoscaling runners on spot metal

`ejc3/fcvm` needs bare metal (nested KVM, Firecracker), which GitHub's hosted runners can't
provide. So a job queued on `ejc3/fcvm` triggers AWS to launch a spot `*.metal` instance
that registers itself back as a self-hosted runner, serves the job, and is reaped when idle.

**Launch path.** GitHub fires a `workflow_job` webhook — the hook itself is Terraform-managed
(`github_repository_webhook.runner`, adopted from hook id 589197362) → API Gateway HTTP API
(`POST /webhook`, output `runner_webhook_url`) → Lambda `github-runner-webhook-front` →
asynchronous invoke of the `delivery` alias of Lambda `github-runner-webhook`
(`reserved_concurrent_executions = 1`, so concurrent webhooks can't all read the same count
and over-launch). The front HMAC-verifies `x-hub-signature-256` against `WEBHOOK_SECRET`,
**failing closed** if the secret is unset, forwards only the action and the `workflow_job`
fields the webhook reads, and answers 202. The webhook treats everything that arrives through
the alias, which IAM lets only the front invoke, as a public delivery; the cleanup Lambda's
and `github-runner-reuse`'s direct `lambda:Invoke` requests use the unqualified function and
are the only ones whose `launch_count` or `claim_only` it honours. It acts on
`action == "queued"` (and hands `completed` on, below), reads the job labels to pick
an architecture
(`x64`/`x86_64`/`amd64` → x86, else arm64), and launches a one-time spot instance from a
self-built AMI (`tag:Purpose = github-runner`, newest matching the arch) up to **8 arm64 and
4 x86 runners** (`local.runner_max_by_arch`, shared with the reuse and cleanup Lambdas as
`MAX_RUNNERS_ARM64` and `MAX_RUNNERS_X86_64`). ARM tries
`c7gd`/`m7gd`/`r7gd.metal`; x86 tries `r5d`/`c5d`/`m5d`/`m6id.metal`. That order is walked
in the us-west-1c runner subnet first and then in us-west-1a (see
[Network posture](#network-posture)), with any type that recently failed for capacity in an
AZ moved to the back for that AZ only. A spot launch starts in the runner subnet whose AZ holds
the fewest live spot runners of its architecture (ties keep the listed order), so a pool is split
across the AZs and one spot reclaim takes one AZ's runners: on 2026-11-24 every launch started in
the first subnet, and five x86 runners there were reclaimed in the same minute. `r5d.metal` leads x86 because it has the same CPU
generation, 96 vCPUs and 4×900 GB NVMe as `c5d.metal` with four times the RAM, and its spot
price was 17–20% lower in both AZs on 2026-09-13. Each instance is tagged with a
`LeaseExpires` 60 minutes out.

**Regions: Ohio first, then us-west-1.** `local.runner_regions` (`runner-vpc.tf`) is
`["us-east-2", "us-west-1"]`, in launch order, and reaches the webhook as `LAUNCH_NETWORKS`:
each region's security group and subnets (Ohio's three AZs, then us-west-1c and us-west-1a,
the subnets named above). A launch tries every type in every Ohio subnet before any pool in
us-west-1 (owner, 2026-11-24: "Make sure CI spreads out across regions"). It leaves a pool, and
so a region, on the refusals it always moved on from: any refusal for spot, and only
`InsufficientInstanceCapacity`, `VcpuLimitExceeded` and `InstanceLimitExceeded` for on-demand
(anything else may have been accepted, and must not buy a second host elsewhere). Each region
launches its own AMI, the newest `Purpose=github-runner` image there: fcvm publishes in
us-west-1 and `ami-replicator` copies the newest two of each architecture to Ohio every hour. A
region's AMI is looked up only when the walk reaches the region, so a launch Ohio takes makes no
AMI lookup or `RunInstances` call in us-west-1, and a region with no image, or whose lookup
fails, is skipped. The fleet reads are different: counting the pool, reuse and the capacity
history read `DescribeInstances` in both regions on every launch decision, and a read that
fails in either region fails the launch (fail closed: a host it cannot see may be over the cap).
Hosts in both regions are counted toward the caps, reused and reaped, and the launch grants
allow exactly the listed regions' subnets, security groups and runner AMIs. Ohio is first for
price: on 2026-10-03 its `c7gd.metal` spot was $0.38/h against $1.16 in us-west-1, so a
fallback runner costs about three times as much. The fallback's ceiling is us-west-1's
Standard spot quota (`app_runner_spot_quota` in `runner-app.tf` asks for 3,072 vCPU; AWS granted 1,600 on
2026-12-04, up from 1,148), which the app runners share: the fcvm pools at their caps plus headroom would take
1,216 to 1,408 vCPU there, and the app pools at their peaks 2,560. A region taken off the list is no longer
reaped, so drop one only once no runner is left in it.

**Refusals are remembered for 10 minutes.** A pool that refused in this invocation
(`failed_here`) or failed for capacity recently (instance records) goes to the back, behind the
other region's pools as well. A `RunInstances` refusal for capacity or quota
(`REMEMBERED_REFUSALS`: the three on-demand codes plus `MaxSpotInstanceCountExceeded`,
`Unsupported`, `SpotMaxPriceTooLow`, `InsufficientCapacityOnHost` and `UnfulfillableCapacity`)
is also written to the registration table, one row per architecture and market (key
`refused-pools#ARCH#MARKET`, one attribute per `AZ|type` holding when it expires), and read by
the next launches for `REFUSED_POOL_SECONDS` (600, the app runners' figure). Without it every
delivery and poll asked every Ohio pool again: on 2026-11-12 an Ohio x86 refusal took about a
second, so the 12 Ohio x86 pools ended 13 to 15 seconds into the invocation and left time for
one or two us-west-1 pools, and us-west-1a x86 was never reached. With it the walk that meets
the refusals pays once, and the next launches start in us-west-1 until Ohio's refusals expire.
Any other error (throttling, an unknown outcome) is not remembered. The webhook writes and reads
the row with the `GetItem`/`UpdateItem` grant it already has on that table (no new IAM); a
runner's own grant reaches only its instance's row. A row that cannot be read or written is
logged and ignored: the launch goes on in the usual order, and the memory is not called again
for the rest of that invocation. A pool with no known AZ (the old `SUBNET_ID` environment) is
never remembered: its refusal would match every AZ.

The fallback must not cost the invocation: the webhook runs one execution at a time with a
30-second timeout it cannot catch. Each launch call goes through its own region's client (one
attempt, 2 s to connect, 6 s to answer; `LAUNCH_CALL_SECONDS` 8) and starts only while that and
`LAUNCH_FINISH_SECONDS` (3, for the credential, one refusal-memory write and the decision line)
are left, so calls start until about 19 seconds in. On 2026-11-12 a refusal took about 1.0 s
and a launch with its credential about 2.7 s. The refusal memory has its own client (one
attempt, 1 s to connect, 1 s to answer), so a call to it takes at most about 2 s, and an
unreachable table costs one such call per invocation, not one per refusal. A walk that runs out of time ends that launch with the
last refusal, and the cleanup poll, which only invokes the webhook and whose queue scan keeps
its own 120-second budget, is the retry. An answer that has not come in 6 seconds is an unknown
outcome: spot moves on, on-demand stops.

**One execution at a time, and what it costs.** The webhook Lambda has run with
`reserved_concurrent_executions = 1` since `60f3782` (2026-02-27), because concurrent
invocations all read the same runner count before any launch and put up more instances than
the cap. A delivery that arrives while that one execution is busy is throttled, and
GitHub never redelivers it. Of the 236 deliveries GitHub retained on 2026-09-13 (back to
2026-09-11 04:15Z), 62 of 80 `queued`, 36 of 71 `in_progress` and 30 of 85 `completed` got a
503 after about 0.2 seconds, and 7 more `queued` hit GitHub's 10-second limit; the function's
`Throttles` metric reached 69 in one hour. Two things held the execution. A burst of `queued`
deliveries for one run arrives within seconds while each launch takes about 3 seconds. And
botocore retried `InsufficientInstanceCapacity` four times per exhausted pool, 7 to 15 seconds
each, so invocations on the cleanup poll's five-minute cadence ran into the 30-second timeout
(12 of 113 invocations after 13:00Z that day). RunInstances now makes one attempt per pool,
and a `completed` delivery is answered 202 at once and checked for reuse in
`github-runner-reuse`, so reuse never holds the webhook's execution.

**The front.** `github-runner-webhook-front` (`runner-webhook-front.tf`) takes the deliveries,
with 100 reserved executions: one merge queue run creates about 50 jobs in the same second. It had 20 until
2026-12-22, when it throttled 13 deliveries of one such run; GitHub does not send a delivery again, so those jobs had no
host launched for them. `github-runner-webhook-front-throttles` alarms on any throttle. It verifies, strips and invokes the webhook's
`delivery` alias with `InvocationType=Event`, so a burst waits in Lambda's asynchronous queue
instead of being dropped, and the webhook still decides every launch one execution at a time.
The alias and the unqualified function both have 0 retries and a 300-second maximum event
age: a function error after a partial launch must not be retried, and a throttled event is
retried with backoff until it is 300 seconds old, by which time the cleanup poll has run. A
late forwarded `queued` does not rely on that age. Every complete queue scan records, per
architecture, when it began (item `queue-scan#<arch>` in the registration table), and the
webhook skips a forwarded job created before a scan that counted it, because that poll
already asked for its runner. A late `completed` is dropped sooner: the webhook does not hand
on a job whose 90-second reuse window has closed, and `github-runner-reuse` checks the same
window and keeps events at most 120 seconds.

The front goes in over three applies, one per commit, so the move loses no delivery: the
front and the alias, unwired; then the API Gateway integration switched to the front, after
its invoke permission exists; then API Gateway's invoke permission on the webhook removed.
Removing that permission in the same apply as the switch could race it and fail deliveries
for a few seconds. The webhook's own signature check on API Gateway events stays in its code.

ARM types must additionally be **Graviton3 or newer** (family digit >= 7): fcvm's nested
virtualisation tests need FEAT_NV2, which Graviton2 lacks, so a job landing on `c6gd.metal`
or `m6gd.metal` fails every `test_kvm` case. Storage is necessary, not sufficient.

Every type in those lists has instance storage (the `d` families). That is a constraint of
**this bootstrap**, not of fcvm: user_data builds `/mnt/fcvm-btrfs` only from instance-store
NVMe, and the asset directories, the `containers` symlink and `CARGO_TARGET_DIR` all sit
inside that branch, so on a storeless box the mount never happens and every job fails.

fcvm itself does not need instance store. `fcvm setup` falls back to a sparse loopback image
formatted as btrfs when the mount point is not already btrfs (`src/setup/storage.rs`, root
required). What fcvm genuinely requires is **btrfs**, because clone disks are reflink CoW
copies; it refuses to run on a non-btrfs mount at that path. Instance store is what makes it
big and fast — 3.8 TB of local NVMe against a 100 GB gp3 root on ARM, for a workload that
writes multi-GB memory snapshots and a container image cache.

So a storeless type is unusable *until user_data grows that fallback*, which is a real option
if spot capacity for the `d` families ever gets tight. Until then it must not be launched: the
lists previously carried `c7g.metal`, `c5.metal` and `c6i.metal`, all
`InstanceStorageSupported=false`, and on 2026-08-15 a `c7g.metal` spot instance came up, died
in user_data with no disk to find, never registered, and billed while jobs queued. Verify any
addition before adding it:

```bash
aws ec2 describe-instance-types --instance-types <type> \
  --query 'InstanceTypes[].InstanceStorageSupported'
```

`case_every_launchable_type_has_instance_storage` in `scripts/test-runner-lambdas.py` fails
if a storeless type is added back.

**Measured.** fcvm PR #924 (run `34768256944`) ran `iostat -dxmty 10` over every disk in
each self-hosted job:

| Job | Duration | Read + written | btrfs set MB/s p95 / p99 / max | IOPS p95 / max | Extra wait on a maxed gp3 |
|---|---|---|---|---|---|
| Host-Root-x64-SnapshotEnabled (`c5d.metal`) | 36 min | 466 GB | 992 / 2675 / 3575 | 15.5k / 47.8k | 4.8 min (13%) |
| Host-Root-arm64-SnapshotEnabled (`c7gd.metal`) | 46 min | 505 GB | 758 / 3098 / 3421 | 10.2k / 48.6k | 5.7 min (12%) |
| Host-Root-arm64-SnapshotDisabled (`r7gd.metal`) | 30 min | 214 GB | 463 / 1565 / 2635 | 5.2k / 36.4k | 1.7 min (6%) |
| Container-arm64 (`m7gd.metal`) | 26 min | 155 GB | 312 / 2304 / 3445 | 4.5k / 39.9k | 1.5 min (6%) |
| Host-arm64 (`r7gd.metal`) | 19 min | 102 GB | 367 / 2278 / 3108 | 4.4k / 41.3k | 1.3 min (7%) |

The last column replays each job's samples against one gp3 volume at its maximum (1000 MB/s,
16000 IOPS). At 500 MB/s and 8000 IOPS the same replay adds 16–37%, and at gp3's baseline it
adds more than the job itself. At us-west-1 gp3 prices ($0.096/GB-month, $0.006/IOPS-month
above 3000, $0.048/MiBps-month above 125) a maxed ~500 GB volume costs about $0.23/h, so
`c5.metal` (about $0.70/h spot) with that volume, running 13% longer, lands within about 7% of
`r5d.metal` per job. Storeless types stay excluded, now on measurement. The gp3 root volume
also ran up to its 125 MB/s baseline in these jobs: `nvme2n1` peaked at 125 MB/s on arm64
and `nvme4n1` at 114 MB/s on x86.

**What holds a slot.** The cap counts runners that can *take work*, not EC2 instances that
exist. The Lambda reads the same PAT from SSM, lists `GET /repos/ejc3/fcvm/actions/runners`,
and counts an instance only if GitHub has `runner-<instance-id>` **online**, or the instance
is younger than **`BOOT_GRACE_MINUTES` (15)** and no registration is due yet — a `*.metal`
box spends minutes in POST before user_data starts, and without that window every poll would
launch another instance on top of a booting one. Because booting instances still count, the
cap still binds during a cold start and the herd can never exceed the architecture's cap in
flight. A second ceiling, the cap `+ LAUNCH_HEADROOM (2)` **instances** per architecture
regardless of health, caps the blast radius if the health signal is ever wrong in the
"nothing is healthy" direction. If GitHub cannot be reached the Lambda **degrades to the
plain instance count**: over-counting only delays CI and self-heals next poll, while
under-counting launches metal spot instances on data it could not verify. A roster it
cannot fully read is the same case: a page short of `total_count`, a `total_count` that is
missing or not an integer, or a record without a usable `name` or `status`. Skipping such a record
kept the launcher up and quietly took one online runner out of the count, so a full pool
read as one short and metal was launched into it.

**Scale-up is observable.** Every decision prints one CloudWatch Embedded Metric Format
line (`event: runner_scale_decision`) carrying `QueuedJobs`, `HealthyRunners`,
`OnlineRunners`, `InstancesCounted`, `ScaleUpStarved`, `ZeroOnlineRunners`, the
`Architecture` dimension, and the reason — a structured log and a real metric in
`GitHubRunners` with no `PutMetricData` call and no extra IAM.

`ScaleUpStarved` is 1 whenever work was queued and the decision refused to add capacity.
It deliberately includes ordinary saturation: it was previously gated on the instance
ceiling blocking a launch that healthy-runner accounting would have allowed, and during
the 2026-08-07 collapse the two wedged ARM runners were GitHub-online the whole time, so
that gate held the metric at 0 for the entire incident it was written for. Nothing in a
single poll separates wedged from busy — a host that wedges mid-job keeps reporting
`busy=true` — so the discrimination is left to time: `runner-scale-up-starved` needs 24
consecutive polls (2 hours), which several waves of the longest measured job (43.5 min)
can also reach, and which is worth investigating either way.

`ZeroOnlineRunners` is 1 when jobs are queued and nothing is online *or booting* to take
them — the pool is empty rather than merely busy. That is the signal for a runner that
refused to register (no global IPv6, no instance-store NVMe), which is otherwise
indistinguishable from one that never launched. `runner-zero-online` fires after 2 polls;
it is suppressed while GitHub is unreachable, where `online` is 0 by construction and
`runner-pat-unusable` covers the gap.

The cleanup poll (every 5 minutes) publishes the fleet itself: `GitHubRunners/LiveRunners`
(running `Role=github-runner` hosts) and `OldestRunnerAgeMinutes`. `too-many-runners` fires
above 12 (both architecture pools' caps, `sum(values(local.runner_max_by_arch))`) for 30 minutes, `runner-long-running` when a host outlives the age ceiling (12 hours plus the
90-minute drain, and four polls: 830 minutes), which means the cleanup is not ending it, and `runner-cleanup-silent` when no count arrives for
15 minutes, because then nothing is enforcing leases or age ceilings. These replace alarms
that counted instances by tag through EC2 Metrics Insights, which cannot work (a tag is not a
dimension) and so never fired.

**Registration.** The instance's user_data lives in SSM (`/github-runner/user-data`,
Advanced tier, base64+gzip — too big for Lambda's 4 KB env limit). On boot it sets up the box
(btrfs RAID0 over instance NVMe, `/dev/kvm` permissions, IPv6), reads only its controller-
brokered **registration token** from `/github-runner/bootstrap/<instance-id>`, and runs
`config.sh --url https://github.com/ejc3/fcvm --name runner-<instance-id>
--labels self-hosted,Linux,<ARM64|X64> --unattended --replace --ephemeral --disableupdate` as
`ubuntu`. The controller uses the PAT to call GitHub's registration-token endpoint; bootstrap
has no PAT fallback. Older boots may still be running the prior PAT-reading script until the
separately verified drain.

The token is on no command line. sudo writes the command it runs to `auth.log` and the
journal as `COMMAND=`, and the job user `ubuntu` reads both through `adm`; `ps` shows every
process's arguments to every user. So `sudo -u ubuntu bash -c` takes the token on stdin, and
that unprivileged shell hands it to `config.sh` as `ACTIONS_RUNNER_INPUT_TOKEN`, which the
runner (2.338.2, `CommandSettings`) reads when `--token` is absent and removes from its own
environment. sudo logs the literal `$(cat)` in its place, and it still resets the
environment, so the runner's `.env` and `.path` are what they were. Xtrace is off wherever a
token is held: the IMDSv2 session tokens in user data, which echoes the MAC, ENI, region and
instance id they fetch instead, and the session token and registration token in
`fcvm-runner-job`, even when it runs under `bash -x` or `SHELLOPTS=xtrace`.

After `config.sh`, bootstrap reads the identity GitHub assigned from
`/opt/actions-runner/.runner` (camelCase keys: `agentName` must equal `runner-<instance-id>`
and `agentId` must be a positive integer) and conditionally creates an item in the DynamoDB
table `github-runner-registration`, keyed by the instance ARN, with `State=registered`,
`InstanceId`, `RunnerName`, `RunnerId` and `RegisteredAt`, under the condition
`attribute_not_exists(InstanceArn)`. The runner service starts only after that write is
accepted, or after a consistent read following a lost answer returns that exact registered
item. If the cleanup Lambda got there first and the row says `State=reaping`, bootstrap
does not start the service and requests termination; controller cleanup owns GitHub
deregistration. Even after a successful claim, the token parameter must be deleted before
service startup. Registration and reaping
compete for one conditional create, so exactly one of them wins.

The launcher tags every new instance `RunnerRegistrationProtocol` with the handshake its user
data runs, and nothing about whether it succeeded: `ddb-v2` when the document registers again
after each job (it carries the `fcvm-runner-job next` unit below), `ddb-v1` for the
single-job document before it. The tag is never backfilled: an instance without it predates
the handshake and stays on the rules below that need no row. Cleanup judges `ddb-v1` and
`ddb-v2` instances the same way, by their row.

**A stream of jobs on a warm host.** A registration is still `--ephemeral`, one job each, but
a host no longer is. User data installs the registration tail as
`/usr/local/sbin/fcvm-runner-job` and runs it as `first` at boot. The runner service's drop-in
runs it as `after` from `ExecStopPost`: a service that ended with `SERVICE_RESULT=success`
starts the oneshot `fcvm-runner-next.service`, and anything else powers the host off. `next`
deletes the finished registration's local `.runner` and `.credentials*` files, reads its own
row and requires it to be `registered` for this instance, then waits the same three minutes
and 36 polls as a first boot for a new `/github-runner/bootstrap/<instance-id>` credential.
With one, it runs the same `config.sh --ephemeral` and `.runner` identity check, replaces its
row with the new runner id only while the row still names the previous one
(`#s = :registered AND RunnerId = :previous`, resolved through a consistent read when the
answer is lost), deletes the credential, and only then starts the service. No credential, or
any failure, powers the host off; the unit also has `FailureAction=poweroff` and a ten-minute
start timeout. Nothing reusable reaches the host: every job's credential is minted by the
controller, bound to the instance ARN, and deleted before that job's service starts.

The host's row decides who gets that credential. The webhook Lambda answers a `workflow_job`
`completed` delivery, which the existing `workflow_job` subscription already delivers, with 202
and hands the job to `github-runner-reuse`, the same code in a function with its own single
execution (see "One execution at a time" above), for `runner-i-*` runners whose job concluded
`success`. A failed job is the likeliest to leave
leaked VMs, D-state processes or a full disk behind (before `--ephemeral`, one bad host,
`runner-i-0ea78b39da373fcca` on 2026-08-06, failed every job it picked up), so a host whose
job failed, or was cancelled or timed out, gets no credential and powers off when its wait
ends. The host's `after` step cannot see the job's conclusion, only its runner's exit, so this
filter lives in the controller. So does a host whose job did not run `ejc3/fcvm`'s own `main` (#1102): the reuse function reads
the job's workflow run from GitHub and offers the host again only when its event is `push`, `schedule` or
`workflow_dispatch`, its head branch is `main` and its head repository is `ejc3/fcvm`. A pull request's job ran unreviewed
code with passwordless sudo on a host whose `/mnt/fcvm-btrfs`, `~/.cargo` and `~/.rustup` outlive it, and the next job
may hold `contents: write` (`kernels.yml`) or an environment's secrets, so that host powers off and every job after it
starts on a fresh one. A run that cannot be read, or a job that names none, counts as not `main`. It acts only on a
running `ddb-v2` instance of the job's architecture younger than `MAX_REUSE_AGE_HOURS` (12,
the soft cap), and only while `completed_at` plus `REUSE_WINDOW_SECONDS` (120) still leaves
`CLAIM_MARGIN_SECONDS` (30). There one conditional `UpdateItem` sets `AvailableUntil` on the
row, only while it is `registered`, still names the runner that finished, and has no window
yet. When GitHub also shows more queued jobs for that architecture than idle online runners
and starting ones can take (a look at in-progress and queued runs of at most eight seconds,
where an unfinished look counts as no), the reuse function asks the webhook, asynchronously,
for a `claim_only` request, which claims a warm host or does nothing and is honoured only on a
direct invoke. The webhook stays the only function that claims a host or launches one, one
execution at a time. A `queued` event, the cleanup poll's retry and that request all run the
same handler, which first claims such a host with `SET ClaimedAt` under
`#s = :registered AND AvailableUntil >= :now_plus_30 AND attribute_not_exists(ClaimedAt)`,
brokers to it, and launches only when no claim wins. The latest credential is therefore
written 90 seconds after the job completed, against a host that waits at least 180. A claimed
host counts toward the cap as starting for `CLAIM_GRACE_MINUTES` (5), and the host's next
registration replaces the row, which clears both attributes for the job after it.

Two of those setup steps are **gates, and they run before `config.sh`**: a runner that
cannot host a job must not join the pool, because from CI's side a broken runner is
indistinguishable from a code defect.

- **Instance store.** No instance-store NVMe means `/mnt/fcvm-btrfs` cannot be built, so the
  script refuses to register.
- **Global IPv6.** Assigning the address to the ENI is only half the job; the guest still has
  to acquire it over DHCPv6, on its own schedule. user_data assigns it (idempotently, with
  retries), runs `netplan apply` / `networkctl renew` to ask for it now rather than at the
  next renew, then polls until a usable address appears, using the same rule fcvm's
  `detect_host_ipv6` uses: a non-deprecated scope-global inet6 that is not a ULA, either /64
  or /128 with an on-link /64 route. No address within ~90s, no registration.

  Not hypothetical: on 2026-08-15 a job ran on a runner whose ENI held
  `2600:1f1c:208:c01::baca` while the OS had nothing, and every routed and IPv6 test in the
  fcvm suite failed with `No global IPv6 address found on host` — on a PR that had touched
  only `bench/chromium/*.py`.
- **Package installs.** A job's `apt-get` fails at once on a held dpkg lock, so user_data
  waits until no process has an apt or dpkg lock file open for 20 consecutive seconds
  (read from `/proc/*/fd`), and refuses to register after 600 s. On 2026-09-13 three fcvm
  jobs failed "Install dependencies" because Amazon Inspector's SSM agent was running
  `apt install ./inspector-vm-scanner.deb` about 90 s after boot. The webhook Lambda also
  tags every runner `InspectorEc2Exclusion=true` and launches it with
  `InstanceMetadataTags=enabled`. The tag alone only suppresses findings; Inspector stops
  invoking its SSM plugin only when it can read the tag through instance metadata. The key
  is in `TagOnlyDuringRunnerLaunch`, whose `aws:TagKeys` list denies a launch that sends
  any unlisted key. Enabling metadata tags also restricts tag keys to letters, digits and
  `+ - = . , _ : @`.

`scripts/test-runner-userdata.sh` extracts the real heredoc from the `.tf` and checks that
all three gates refuse the shapes they exist for and that each precedes registration; that the
`.runner` identity is read after `config.sh` and claimed before `svc.sh`; and, by executing
the registration tail against fake `aws`, `curl`, `config.sh` and `svc.sh`, that bootstrap
starts the service when it wins or when a lost answer reads back as its own item, and stops
without starting it when cleanup won or the row cannot be read. It runs the extracted
`fcvm-runner-job` in all three modes: `next` starts the service only with a fresh credential,
a row that still names the previous runner, a matching identity and a successful delete, and
`after` starts the next-job unit only for `SERVICE_RESULT=success`. The fake `config.sh`
writes `.runner` in the runner's real camelCase shape and refuses to configure over a previous
registration's files.

The fakes hand out canary tokens, and the `sudo` stub records its arguments, resets the
environment and refuses `VAR=value`, `-E` and `--preserve-env`. Registration runs untraced,
under `bash -x` and under `SHELLOPTS=xtrace`; each IMDS block of user data runs traced and
untraced. In every run no canary reaches stdout, stderr, sudo's arguments or `config.sh`'s
arguments, `config.sh` still receives the registration token, and tracing ends as it began.
The same IMDS block with its pause removed does trace its token, so that check can fail.

**Reaping.** A second Lambda, `github-runner-cleanup`, runs every 5 minutes
(`rate(5 minutes)`). Its first pass over the fleet is EC2-only and terminates every instance
past the 13h30m hard ceiling before the PAT is read or GitHub is asked anything. It then
does twelve things, seven of them using the PAT: deregisters GitHub runners whose instance is
gone; renews the lease on busy runners (+60m), lets the lease of runners GitHub reports idle
expire, then terminates anything past its lease, re-reading that one runner by id and
deregistering it whenever the roster or its registration row supplied an id (instances
younger than 10 minutes are skipped so setup isn't interrupted); **holds** the lease of
runners GitHub said nothing usable about; reaps a `ddb-v1` instance that never claimed
registration by claiming `State=reaping` in its row once its lease has expired, unless the
roster lists that runner or it carries a `RunnerSeenAt` stamp or a renewed lease, which
mean the row was lost rather than never written; drains runners past the 12h soft cap;
**terminates any runner whose current job has been `in_progress` longer than
`MAX_JOB_RUNTIME_MINUTES` (180)**; terminates stray `ami-builder-temp` instances older than
2 hours (pure EC2, no PAT); deregisters runner images the builder never published
(`Purpose=github-runner-candidate` or `github-runner-failed`) a day after their creation,
with their snapshots, at most three per poll, and never an image tagged `github-runner`; deletes
runner image snapshots older than a day that no image names any more (a delete refused after its image was
deregistered, or the snapshot of any runner image deregistered by hand), also at most three tried per poll, each on its
own, so one refused on every poll holds back nothing. Unpublishing an image by hand (deregistering it, or retagging it
`github-runner-failed`) therefore also removes its snapshot within a poll or two: keep a copy first if it may be
wanted back. The prune runs last in the poll and waits when under a minute is left; reaps launches still `pending` after 15 minutes; and counts
GitHub's queued jobs to launch what the queue actually needs. GitHub doesn't redeliver
webhooks, so this poll is the retry, and it passes the per-architecture queued count along
so the decision record has the demand side too.

Last, a registered runner GitHub reports online and idle inside its lease is **deregistered,
then terminated**, when its architecture has nothing queued and the queue scan was complete.
Deregistration goes first here, the reverse of the lease path: GitHub refuses to remove a
runner that is running a job, so a job handed out after the fresh by-id read that precedes it
survives, and a refused deregistration leaves the instance running. A terminate that fails
afterwards leaves a host with no registration, whose runner exits and whose `fcvm-runner-job`
powers it off. A truncated scan terminates nothing.

**Why job duration is the health signal.** A wedged host keeps its assigned job, so
`busy` stays true and the lease renews forever; the host is still online, so a liveness check
sees nothing either. GitHub enforces no server-side job-execution limit for self-hosted
runners, and the runner-side `timeout-minutes` default (360) runs *on the box* — exactly what
a wedged box cannot do. The job's own age is the one server-side signal that separates
"holds a job" from "makes progress", and it is per-job, so back-to-back healthy jobs never
accumulate toward it. 180 minutes is over 4x the longest legitimate self-hosted job observed
(43.5m, `Host-Root-arm64-SnapshotEnabled`). The scan is cheap because a job cannot start
before its run: only `in_progress` runs already older than the ceiling get a jobs lookup
(capped at 10 per poll), so steady state is one list call. Every GitHub error yields no
candidates, so an outage or rate limit reaps nothing. This is a control-plane check on
purpose — the runner AMI publishes no CloudWatch metrics, and an on-box guard (the pattern
`ejc3/fcvm` uses for disk in `runner-disk-guard.timer`) cannot be trusted to run on a host
whose scheduler is the thing that failed.

**A lease moves only on an answer.** The lease phase reads GitHub's runner roster and takes
one of three verdicts per instance. `RENEW` when GitHub reports the runner online and busy.
`EXPIRE` when GitHub answered with something that cannot mean "working" — `busy=false`, or
`busy=true` with the runner explicitly `offline` (that is the wedged host below), or no
record at all for an instance no poll has ever seen registered. `HOLD` for everything else:
the roster could not be read, or it could be read and omits a runner that some earlier poll
did see, or the record is `busy=true` with no `status` at all, which is a field GitHub did
not send rather than the wedged host. A held lease is not renewed and not allowed to expire
into a termination, so the instance keeps whatever expiry it already had and the age
ceiling remains the bound on it.

The distinction is the whole point (`ejc3/aws#45`). A missing runner record used to read as
`busy=false`, which is survivable for one blip — the lease gives 60 minutes of grace — and
fatal for an outage: once GitHub had been unreachable, or answering without the runner, for
longer than the remaining lease, every runner took the idle path and was terminated up to 60
minutes in, mid-job, while still under the soft cap. On GitHub that renders as "The
self-hosted runner lost communication with the server", indistinguishable from a spot
reclaim, which is the same misattributed failure `ejc3/fcvm#884` cost a night of reruns to.

A read counts as unread unless it is **complete**: the call has to succeed, the payload has
to carry a `runners` array, the pages collected have to reach the `total_count` GitHub
reports beside them, that `total_count` has to be present and an integer the check can
compare (without it a page-size heuristic accepts any short array as the whole roster), and
every record has to carry a usable `name` and `id`. A short page reads exactly like "that
runner is not registered", so truncation is the same fail-open arriving through pagination.
Reaching `total_count` is what ends a read: a roster of exactly ten full pages is complete,
not a list that ran past the page limit. `total_count` also has to be the same on every page
and at least what the pages hold, a name has to contain text, an id has to be a positive
integer (`True` is an `int` to Python, and neither it nor `0` is an id a DELETE URL can
carry), and no name or id may repeat: offset pagination hands the same record out twice when
a registration moves across a page boundary mid-read, and the runner it displaced is then
missing from a read that still adds up. The cleanup Lambda reads the roster twice and lets
no lease lapse on the roster if the two passes differ, because a roster that changed while it
was read is not evidence about which runners are absent. A `ddb-v1` instance with a
registered row is judged by its own by-id read instead, which an unread roster does not
affect.
A record that cannot be represented is not dropped, for the same reason: dropped, it still
counted toward `total_count`, so the read passed as complete and simply did not list that
runner, which is the never-registered `EXPIRE` for any instance without `RunnerSeenAt` (every
instance, on the first poll after that tag ships). One such record makes the whole roster
unread.

`RunnerSeenAt` is stamped on an instance on every poll whose roster listed its runner. It
separates "GitHub answered and does not list this runner" (ambiguous: a real deregistration
and an answer that dropped records look identical) from "this runner has never registered at
all" — a box that booted and never joined, because the IPv6 gate refused or the PAT did not
read back from SSM. The second is still reaped by the lease at ~60 minutes, and nothing else
would reap it: it sits in `running`, where the stalled-launch phase (which walks `pending`)
cannot see it. The tag also dates an outage: a held lease logs how long the runner has gone
unobserved, so a blip and a three-hour outage are different lines rather than the same one
repeated.

The stamp is a write, and a failed write must not make a later absence look like "never
joined". Two things keep one rejected `CreateTags` from deciding that. The lease renewal
carries `RunnerSeenAt` in the same call as `LeaseExpires`, so a runner whose lease was ever
renewed is marked seen by construction. And a `LeaseExpires` later than the instance's launch
time plus the 60-minute lease is itself proof: the launcher stamps the initial expiry before
`RunInstances`, so only `renew_lease()` writes a later one, and it runs only when GitHub
listed the runner online and busy. That second proof needs no separate write and covers
every runner that was busy before the tag shipped. What remains is an instance whose every
`CreateTags` failed since it registered; it has no renewed lease either, reads as never
registered, and dies at its lease. The stamp is also written only after the ceiling decision
for that instance, because a stalled `CreateTags` ahead of it would defer the one bound that
must run.

**A `ddb-v1` or `ddb-v2` instance is judged by its row, not by the roster.** The cleanup Lambda reads
the instance's DynamoDB item with a consistent read. `State=registered` carries the runner
id bootstrap read from `.runner`; cleanup asks `GET /repos/ejc3/fcvm/actions/runners/<id>`
for that one runner and uses its `busy`/`status` only if the answer's id and name match.
A 404, a GitHub error, a malformed answer or a mismatched identity holds. No item is the one
thing the roster could never say for sure, that bootstrap has not registered: once the
launch lease has expired, cleanup conditionally creates `State=reaping` under the same key
and terminates only after that write is accepted, or after a lost answer reads back as its
own `reaping` item. A `registered` item created in the meantime wins, and the instance is
held. Absence is read as "never registered" only while nothing contradicts it: nothing in
the protocol deletes a row, so a missing row beside a roster that lists this runner, a
`RunnerSeenAt` stamp, or a lease later than the launcher's initial one is a row that was
LOST, and the instance is held to the ceiling instead of reaped. An unreadable table, a missing account id, or an item that does not describe this
instance is unread, and unread holds, up to the ceiling. The ceiling pass never consults
the table.

Instances without the tag are judged by the roster and the two registration signals above.
The never-registered `EXPIRE` for a readable roster that has never listed a legacy runner
is unchanged.

**A lease moves only on an accepted write.** `renewed` in the poll result names the leases
EC2 accepted a `CreateTags` for; a rejected write leaves the lease where it was and the
instance is reported as held.

**Two bounds keep a broken runner from becoming immortal.** Renewal treats a runner as busy
only while GitHub explicitly reports it `online` (a missing `status` renews nothing; the
lease is held), and no instance outlives the hard ceiling below. Both exist because `busy` means
"holds a job", not "makes progress": on 2026-08-07 two ARM runners wedged with ~490 leaked
`firecracker` processes and load averages of 389 and 523 (disk was fine at 46%/67%). They
kept their assigned jobs, so GitHub kept reporting `busy=true`, so the lease was renewed
every 5 minutes for 21 hours. They occupied 2 of the 4 ARM slots while doing no work, and
`get_running_runners` — which counts EC2 instances, not healthy runners — reported the pool
at max, so no replacement ever launched and CI sat queued.

**Runner lifetime: drain at 12h, hard ceiling at 13h30m.** `MAX_INSTANCE_AGE_HOURS` (12h) is
a soft cap. Past it the instance drains: it is terminated on the first poll that sees GitHub
report it idle, and a job already in flight is left to finish. `DRAIN_GRACE_MINUTES` (90) on
top of that is the hard ceiling, **13h30m, the absolute maximum lifetime of a runner
instance** — enforced regardless of busy state, regardless of whether GitHub answered,
regardless of a held lease, regardless of anything else, because it is computed from the
instance's launch time alone.
The poll runs every 5 minutes, so the observed maximum is 13h30m plus at most one poll
interval. A ceiling termination that never observed the runner idle logs `HARD-CEILING KILL`
with the GitHub state it saw, and reports it in the poll result as `hard_killed`.

### Look up a lost metal runner

The failed GitHub job's runner name is `runner-i-…`. Take its EC2 instance ID
and run this from a metal dev box. Both architectures use the same log group in
the control region, including runners that ran in Ohio.

```sh
iid=i-0123456789abcdef0
aws logs filter-log-events --region us-west-1 \
  --log-group-name /aws/lambda/github-runner-loss \
  --filter-pattern "{ $.instance_id = \"$iid\" }" \
  --query 'events[].message' --output text
```

`runner_instance_end_observed` means EC2 reported `terminated` during a five-minute
scan. `runner_instance_shutdown_observed` means shutdown was still in progress.
`Server.SpotInstanceTermination` is evidence of a Spot reclaim.
Several observations can describe the same instance. `runner_termination_accepted`
records when EC2 accepted a controller request to start termination and gives the
controller's reason. A generic user-initiated shutdown without a matching controller
record leaves the caller unconfirmed. The dedicated group retains evidence for
30 days. Collection starts at deployment. For older Spot losses an administrator
can look up Ohio CloudTrail events by **event name** `BidEvictedEvent` and match
the instance IDs in `serviceEventDetails.instanceIdSet`.

The soft cap is a deliberate **local policy**, not a platform limit: GitHub allows a
self-hosted job to run for up to 5 days (the 6h cap applies to GitHub-hosted runners
only). These runners register with `--ephemeral`, one registration per job. A host whose
runner exits cleanly waits a few minutes for the controller to hand it the next queued job
and otherwise powers off, which terminates it, so an instance chains jobs only while work
keeps arriving for it, and the controller hands no job to a host past the soft cap. Every
fcvm CI job finishes in well under 2 hours, so past 12h an instance is finishing the last job
it was given, or it is wedged. Raise
`MAX_INSTANCE_AGE_HOURS`, not the grace, if a legitimately long job is ever added — the
grace is sized to one job, not to a working day.

The grace exists because the cap used to terminate whatever the runner was doing. On
2026-08-28/29 it killed `i-09fff3a7d97fd4066` at 12.07h and `i-02fefa9deeb59e9c8` at 12.02h
with jobs in flight; EC2 recorded `User initiated` and the spot request said
`instance-terminated-by-user`, but on GitHub both read as "The self-hosted runner lost
communication with the server", indistinguishable from a spot reclaim, and it cost six
reruns in one night (`ejc3/fcvm#884`, symptom first recorded in `ejc3/fcvm#834`). 90 minutes
covers the longest job that can be in flight when a runner crosses the soft cap plus the poll
that notices it finished: the longest legitimate self-hosted job measured here is 43.5
minutes and a full matrix is about 35.

**A bound is only real if the sweep runs and reaches every instance.** The ceiling lives in
a pass of its own, the first thing the handler does after listing the fleet. It reads nothing
but each instance's id and launch time and terminates every instance over the ceiling before
the PAT is read from SSM, before GitHub is asked anything, and before any tag is written. A
per-instance ordering was not enough: a `CreateTags` for a younger instance earlier in the
response can stall for the rest of the Lambda's 240-second budget (boto3 retries a 60-second
read timeout), and so can the SSM read or a slow roster page, and an older instance later in
the response then never reaches its check. Nothing in this account alarms on Lambda errors,
so a deferred ceiling would be invisible. Five more things hold it open.

*Order.* The sweep is **Phase 1**, ahead of the orphan cleanup and the stuck-job scan. Both of
those are unbounded GitHub work (one EC2 describe per registered runner plus deregistrations
at a 10-second timeout; up to eleven calls at five seconds), and a Lambda timeout cannot be
caught, so anything slow ahead of the sweep means the age check simply never happens.

*Every termination goes through one `terminate()` helper*, including the stuck-job and
AMI-builder reaps, which used to call `ec2.terminate_instances` raw. One rejected call there
raised out of the handler and took every later phase with it, the queued-job launcher
included. A rejected call is now reported in `terminate_failed` with a `TERMINATE FAILED`
line naming the instance, and is never counted in `terminated`, because the instance is still
running and a poll that reads as a clean sweep would be lying.

*Terminate first, deregister second.* Deregistering and then failing to terminate is the
worst available outcome: GitHub's DELETE forces the runner out, which is how a job in flight
dies, and the instance is still up afterwards. The next poll would then find no GitHub record
for it, read it as unknown, drain it to the ceiling, and finally report it as work we may have
destroyed. The `HARD-CEILING KILL` line is likewise printed only once EC2 has accepted the
call, so it never claims a job is dead on a poll where the instance survived.

*`parse_ts` returns UTC-aware datetimes.* A GitHub timestamp with no offset used to produce a
naive one, and comparing it raised `TypeError` out of the whole invocation.

*The stuck-job scan is wrapped*, so losing it costs the stuck-job check and nothing else, and
*`get_runners` makes the whole roster unread on a record without a usable `name` or `id`*:
the orphan phase calls `.startswith()` on every key and formats the id straight into a DELETE
URL, and the idle path keys its fresh re-read on the id. An unread roster holds every lease
and leaves the ceiling as the bound.

*Each instance's turn through both loops is wrapped individually.* An instance whose age
cannot be computed has no safe verdict, so it is named with an `UNREADABLE INSTANCE RECORD`
line, which says outright that this instance is not covered by the bound until its record
reads cleanly, and every other instance is still swept.

**Three places that read absence as evidence, all fixed.** Terminating or deregistering a
runner is destructive, so it may only happen on evidence that is both fresh and positive.

`get_instance_state` distinguishes "EC2 says there is no such instance" from "EC2 could not be
asked": the orphan phase deregisters on the first and leaves the second alone, because one
transient `DescribeInstances` failure used to force a healthy runner out mid-job.

The never-registered path for a `ddb-v1` instance follows the same rule: a consistent
no-item read followed by an accepted conditional `State=reaping` create is positive
ownership of that instance's registration boundary, and only then is it terminated.

Even `InvalidInstanceID.NotFound` is not taken as proof on its own — AWS documents it as
transient after `RunInstances` — so the orphan phase first checks the instance against the set
of running runners the sweep listed moments earlier. An id in that set is demonstrably alive
whatever a per-id lookup says.

And an idle verdict past the soft cap is confirmed against a fresh single-runner read before
the instance is terminated, because the flags the poll is acting on were captured before the
rest of the invocation ran and GitHub hands out jobs the whole time. An unanswerable re-read
drains instead, and the ceiling bounds how long that lasts.

A draining runner is **not** deregistered while GitHub reports it busy. GitHub documents that
DELETE as forcing the runner's removal and does not say what happens to a job it is part-way
through, and a forced removal that ends the job is the same failure. A draining host cannot
pick up new work: its registration is ephemeral and ends with the job it holds, and the
controller hands no host past the soft cap another one. A registration past the soft cap that
is still waiting for its job is terminated by the first poll that observes it idle. A job
still running when the grace runs out is still killed; that residual case is what the
`HARD-CEILING KILL` line is for. Closing it entirely would need an on-box graceful shutdown
(`Runner.Listener` finishing its job and exiting), which the Lambda has no channel to request.

**A spot capacity failure has to move the launcher to the next instance type.** It cannot
discover one by itself: `run_instances` returns an instance ID for a spot request AWS cannot
fulfil and terminates the instance afterwards, so no exception is ever raised and the
`except` branch that was supposed to advance the fallback list never fires. On 2026-08-07 the
poll launched `c5d.metal` at 18:41, 18:46 and 18:51; all three were still `pending` when AWS
marked them `instance-terminated-no-capacity` at 20:31, nearly two hours later, and
`c5.metal`, `c6i.metal` and `m5d.metal` were never tried at all. Three things close that
loop. A launch still `pending` after `STARTUP_TIMEOUT_MINUTES` (15) is a failed launch, not a
runner, so it stops counting toward the cap. The cleanup Lambda stamps `CapacityFailedAt` on
it and terminates it — the tag has to be written first, because terminating rewrites the
state reason to `Client.UserInitiatedShutdown` and the evidence would be lost. And the
launcher reads that record — AWS's own capacity state reasons, the tag, and anything
stalling right now — to move failed types to the back of the list. The verdict is kept per
(type, AZ), read from the record's `Placement` because a terminated record no longer carries
a `SubnetId`, so `c7gd.metal` running dry in us-west-1a does not hold back `c7gd.metal` in
us-west-1c. Back, not out: if every pair has failed the list is only reordered, so a launch
is still attempted. Each pool gets one `RunInstances` attempt: the default botocore client
retried `InsufficientInstanceCapacity` four times per pool, 7 to 15 seconds each, and ran the
webhook into its 30-second timeout.

**The queue poll counts jobs, not a sample of runs.** It asks for runs with `status=queued`
*and* `status=in_progress`, pages both, pages each run's jobs, and counts the queued
self-hosted jobs themselves. Three bounds, each logged when it fires: a saturation exit
(both architectures already want at least as many runners as the pool holds, so more
scanning cannot change the launch), `QUEUE_SCAN_MAX_RUNS` (200) applied per status — per
status so phantom queued runs can never evict the in-progress runs from the scan — and a
120-second wall-clock budget, because a Lambda timeout is uncatchable and would kill the
whole poll; a truncated scan merely under-counts, and the next poll corrects it. Sampling the newest five `queued` runs hid real work two
ways. A run that is `in_progress` still holds queued jobs and the `queued` query does not
return it: run 31202629167 went `in_progress` at 17:40 on 2026-08-07 and kept two arm64 jobs
queued until 18:25, invisible for 45 minutes. And `ejc3/fcvm` carries six runs from
2026-08-06 that are permanently `status=queued` with **zero jobs** and cannot be cancelled,
force-cancelled or deleted through the API. Runs come back newest first, so those six sit
ahead of any older real work — more than the five-run sample held. The scan sends the whole
per-architecture deficit to the webhook Lambda as `launch_count` in a single invocation —
one runner per poll used to fill the pool at one runner every five minutes however deep
the queue was, and a burst of single-launch invocations could overshoot the cap, because
DescribeInstances is eventually consistent and each invocation can miss the instance the
previous one just launched. Inside one invocation the handler's own loop bounds the total,
and the webhook Lambda stays the single authority on the cap. The count the scan sends as
`queued_jobs` includes jobs a runner is already on its way to take, so the webhook takes
those runners off it before launching: instances launched in the last 15 minutes that have
not registered, warm hosts claimed in the last 5 minutes, and registered idle runners. A
warm host still waiting is claimed for a queued job rather than taken off. Without that, a
poll that ran while a job's runner was booting put up a second host for the same job
whenever the pool had room. A single delivery is one job and is never cut this way.


**Controller tokens from a GitHub App (2026-10-11).** For the dolphin-labs-hq repos, `ejc3/imagine` and `ejc3/constellation` (`local.runner_app_github_app_repos` in
`runner-app.tf`) the controller mints an installation token from the runners GitHub App (`github-app/runners`: the
controller and the jumpbox role only) on each run, narrowed to that one repository and to administration:write +
actions:read, expiring within the hour. The JWT is signed in pure Python (`app_runner.py`, `rs256`), because the Lambda
runtime has no openssl. Until the secret has a value, or when minting fails (logged), the repo's own PAT
(`github-runner/repo-pat/<owner>/<repo>`) is used, so the PATs stay until the app is proven. The dolphin-labs-hq repos'
webhooks are managed as the administration agent's GitHub App (`app_auth` from `github-app/aws-admin`), not with those PATs,
so once the controller has run on app tokens the PATs have no remaining user and can be retired. CoderColton's colton-games keeps
its PAT: the app would have to be installed from Colton's account. `ejc3/imagine` and `ejc3/constellation` take the app's
token only once the app is installed on the `ejc3` account with **only `imagine` and `constellation` selected** and that
installation id is in `github-app/runners` (`installations.ejc3`); until then `app_token()` finds no `ejc3` installation
and their PATs are used. The runners app is `dolphin-labs-runners`, owned by the `dolphin-labs-hq` organization, and it is
private (on 2026-11-01 `GET /apps/dolphin-labs-runners` answers 404 without authentication), and a private app can be
installed only on the account that owns it. So no `ejc3` installation exists, and both ejc3 repos run on their PATs, until
the app is made public (below, under `ejc3/constellation`). An installation on all
of `ejc3`'s repositories would let the controller's role mint administration tokens for `ejc3/fcvm` and `ejc3/aws` too, so
the controller checks every installation before minting from it (`check_installation_scope`): the installation must
belong to that owner, GitHub must report `repository_selection: selected`, and the repositories it covers (listed with a
metadata-only token, revoked afterwards) must all be in `APP_INSTALLATION_REPOS`, every repo the app is meant to cover
(`runner_app_github_app_repos`, token gates or not, so a repo whose gate is off does not make a correct installation look
too broad). Anything else is refused, logged (`runners app token failed (... refusing it ...)`), and the repo's own PAT
is used. A pass is remembered for an hour, a refusal for ten minutes. It guards the controller's own minting; whoever
holds the controller's role can still read the app's key, so the installation itself must stay narrow.

## Pattern C — ephemeral x86 spot runners for other repos

`CoderColton/colton-games`, `dolphin-labs-hq/dolphin-labs`, `dolphin-labs-hq/dolphin-films`, `dolphin-labs-hq/dolphin-maps`,
`ejc3/imagine` and `ejc3/constellation` run on ordinary x86 spot VMs, not metal. Their jobs need no KVM, and a VM boots in about a minute where metal takes 5–10, so
nothing is kept warm: **one VM per queued job, one job per VM, then it terminates.** fcvm's metal
controller (Pattern B) is untouched; these repos have their own (`runner-app.tf`,
`runner-app/`).

- **Routing.** The same front (`github-runner-webhook-front`) routes by `repository.full_name`
  after the signature check. `ejc3/fcvm`, and deliveries naming no repository, take Pattern B's
  path unchanged. The served repos go to Lambda `github-app-runner`: `queued` jobs, and `completed` ones only when
  they failed or were cancelled on one of its hosts (`runner_name` `i-...`), for spot reruns (below), and the start of a
  job (`in_progress`) on one of its hosts, for the list of open jobs (below).
  Anything else is answered and dropped.
- **Labels.** A job is served only if every label it asks for is one these runners carry:
  `self-hosted`, `linux`, `x64`, the repo label (`cc-games`, `dolphin`, `imagine` or `constellation`) and one size
  (`s` 2xlarge, `l` 8xlarge, `xl` 16xlarge). So `runs-on: [self-hosted, dolphin, l]`.
  One more size, `lq`, is `l` for what lands and releases: dolphin-labs' merge queue batches and main's own CI runs
  (its pushes and the queue's control), through its `MERGE_QUEUE_RUNNER_SIZE` variable (dolphin-labs #3755): its runners
  carry `lq`, not `l`, so no job on `l` can take them (the controller matches labels only: it does not check which
  branch, event or workflow asks for `lq`, so the exclusivity is dolphin-labs' convention), and the controller launches for `lq` jobs first, ahead
  of older jobs of every other size (`PRIORITY_SIZES`), so landing does not wait behind PR runs at the repo's cap.
  **A launch is not a reservation.** The controller launches a host for one queued job, but GitHub gives the new
  runner to whichever queued job its labels match, often a newer one. So the controller's oldest-first order holds
  only between labels, never within one. On 2026-12-02 (dolphin-labs #3749), with dolphin-labs at its 512-vCPU
  cap, the controller launched twelve `l` hosts for main's three waiting Family jobs, oldest first. Newer
  pull-request jobs took every one (for example `i-0ce7f74378912c32b`, launched for job 143550486988, ran job
  143561688668), and main's jobs waited 34 minutes until they were cancelled. A job class that must go first needs
  its own label.
  And `lp`, `l` again, for the jobs that go ahead of even a batch: dolphin-labs' data refresh validations
  (`refresh-publish.yml`) and its production releases (`cloudflare-stage.yml`), through its
  `PRIORITY_RUNNER_SIZE` variable. The controller launches for `lp` first, then `lq`, then the rest, each oldest
  first (`PRIORITY_ORDER`). The production job's own lane (`prod-l`) also takes a release started after main's CI
  (`workflow_run`), the way dolphin-labs now releases main's newest green commit (dolphin-labs #3077), and one its CI
  kicks once main's Linux gates pass (`repository_dispatch`, `main-ci-gates`).
  And `sq`, `s` in `lq`'s lane: the same 8-vCPU `c7a/c7i/c8i/c6a/c6i.2xlarge` pools as `s`, launched for in `lq`'s
  turn (after `lp`, oldest first together with `lq`). It is for the landing lane's jobs that use a core or two
  (dolphin-labs #5569: on 2026-12-11 about 900 of that day's ~1,450 jobs on 32-vCPU hosts, among them every merge
  queue tick, used at most 4 vCPUs on average, about 32 of the day's 84 8xlarge instance-hours). A runner of this
  size carries `sq` alone, like `lq`. The controller derives it from `s` (`SMALL_PRIORITY_SIZE` in `app_runner.py`),
  as it derives `prod-l` from `l`, so it is not in `runner_app_sizes` and adds nothing to the Lambda environment.
  And `sp`, `s` with `lp`'s rank, derived the same way (`SMALL_FIRST_SIZE`): for a job that must not wait behind the
  batches and needs no 32 vCPUs, which is the merge queue's tick. In `sq` it would stand in line with the very batch
  jobs it lands, oldest first (dolphin-labs #8165: up to 707 s). dolphin-labs asks for it through its
  `MERGE_QUEUE_TICK_SIZE` variable.
  `dolphin-films` (a downstream of `dolphin-labs`), `dolphin-maps` and `dolphin-family` use the `dolphin` label too.
  With the Dolphin organization pool disabled, runners register per repo and hosts are counted by their `Repo` tag;
  in that mode the shared label shares no runner, cap or token. `ejc3/imagine` asks for
  `[self-hosted, imagine, s]` and `[self-hosted, imagine, l]`;
  `ejc3/constellation` for `[self-hosted, constellation, xl]` (its Rust suite) and `l` or `s`.
- **Regions: Ohio first, then us-west-1** (owner, 2026-12-12). `local.runner_app_regions` in `runner-app.tf` is
  `["us-east-2", "us-west-1"]`, in launch order, since AWS granted Ohio's raised spot quota (`ohio_spot_standard`, 5,632,
  2026-12-12; before it, Ohio's 3,072 already peaked at 2,000-2,544 vCPUs a day with the fcvm runners and the parallel
  boxes). The list and reaches the controller as `LAUNCH_NETWORKS`: each region's
  `github-app-runner-sg` (no inbound) and subnets, as `[subnet id, AZ]` pairs (Ohio's three, `ohio.tf`, shared with the fcvm
  runners; then us-west-1c and us-west-1a). On 2026-12-12 Ohio spot for these pools was about 45% under us-west-1's
  (`c7i.8xlarge` $0.40/h against $0.77, `c7i.2xlarge` $0.13 against $0.21; placement score 9 in both), and the pool costs
  $40-140 a day. A launch tries every pool of the first region before any of the next. A refusal that holds for a whole region (its
  spot quota, an authorization, a bad image) is not raised there: the walk leaves the region after that one call and goes
  on to the next, and it is counted in `LaunchRefusals` as `fallback-spot-quota` (the dashboard's) or `fallback-refused`
  (alarm `github-app-runner-region-refused`, two five-minute periods). Only in the last region is such a refusal raised as
  before (`spot-quota`, `github-app-runner-errors`). Every region is read whenever hosts are counted, reconciled, reaped
  or matched to a spot rerun, and a read that fails in any region fails that read (closed): a host the controller cannot
  see would be neither counted against a cap nor reaped. A write about a host (terminate) goes to the region that owns
  it. The control plane does not move: the bootstrap credential is written in us-west-1, tagged with the host's own ARN
  (which names its region), and `bootstrap.sh` reads it there by name; the tables, the tokens and the metrics stay in
  us-west-1. IAM allows exactly the listed regions' subnets, security groups, images and instances; a plan refuses a
  region with no network, one whose expired credentials fcvm's cleanup would not sweep (its runner regions and
  us-west-1), and an environment over Lambda's 4 KB. Rollback after the flip is one line: put `"us-west-1"` first again (Ohio's hosts are
  still counted and reaped), or drop `"us-east-2"` once no app runner is left there.
- **Images per region.** A repo with `image` launches the newest build of it **in the region it launches in**: the image
  pipeline builds in us-west-1 and copies every build to the other listed regions (see "Prebuilt images"). A region with
  no copy yet is skipped while another region has one, so a new build is used in us-west-1 first and in Ohio once its copy
  is available (about 15-30 minutes). Only when no region has a build does a host boot Canonical's image, from that
  region's own public parameter. A repo without `image` boots Canonical's image of the region.
- **Pools.** Each size tries c7a, c7i, c8i, c6a and c6i spot across each region's runner subnets (us-west-1c and us-west-1a;
  then Ohio's us-east-2c, a and b, which are tried first). A type is tried in every zone of a region before the next type.
  Ohio starts in us-east-2c (`runner_app_first_zone` in `runner-app.tf`): from 2026-12-19 to 12-24 its c7a.8xlarge was the
  cheapest of the three zones in every hour, $0.572/h on average against $0.640 in us-east-2a, where Ohio launches used to
  begin. It falls to the next pool only on capacity refusals (`InsufficientInstanceCapacity`, `Unsupported`, ...).
  A pool (type and zone) that refused goes to the back of the order for ten minutes, for every repo and round
  (`pools/refused` in the budget table), so the next launch starts with one that has not just said no; refused pools are
  still tried, last. On 2026-11-22 (issue #991) c7a in us-west-1c refused about 108 launches in four hours, and each of
  them tried it first before the c7i that then launched.
  A response-less error, throttling or a 5xx may have created an instance, so it stops the round and
  keeps the claim. No pool is tried after the repo's reconcile deadline. Any other error (`UnauthorizedOperation`, a bad image, a quota) is definite: in a
  region with another after it the walk moves on (above); in the last region the claim is released and the error raised,
  so `github-app-runner-errors` fires.
  Every attempt carries its own `ClientToken` (the claim's nonce plus an attempt number), so the
  SDK's own retries cannot duplicate one.
- **Reconcile time.** Each repository gets a turn in rotating order. A Spot launch may start during its turn
  if the Lambda still has 13 seconds for the EC2 call before its 45-second cleanup and metrics reserve.
  If that call finishes after the repo's turn, later pools and jobs wait. This lets a short turn start a
  host after reading GitHub's queue while preserving the invocation reserve.
- **Stale deliveries.** A delivery can wait in Lambda's async queue until after the reconcile ran
  its job; before launching for one, the controller asks GitHub whether the job is still queued.
  A delivery is also bounded by the invocation's deadline, so a slow round of pool refusals stops
  and releases its claim instead of timing out while holding it.
- **Inspector.** Hosts carry `InspectorEc2Exclusion=true` with instance metadata tags enabled,
  so Inspector's SSM plugin skips them instead of apt-installing its scanner mid-boot.
- **Dedupe and caps.** Before launching, the controller takes a claim for the job in DynamoDB
  (`github-app-runner-claims`), a conditional write only one invocation can win. That holds even
  while `DescribeInstances` has not yet caught up with a host launched seconds earlier. A definite
  failure releases the claim; an ambiguous one keeps it for 15 minutes. Each VM is also tagged
  with its `JobId`. Each repo has its own cap, counted as the hosts `DescribeInstances` lists
  plus the unexpired claims for launches it does not list yet (a consistent read), so a burst of launches the
  listing has not caught up with still cannot pass it. `github-app-runner` takes up to 10 deliveries at once (#1401;
  at one at a time it throttled thousands an hour and dropped dozens at the 300-second event age). What keeps two of
  them, or a delivery and the reconcile or tick, from both finding the last place under a cap is the **decision
  lock** (`decision_lock` in `app_runner.py`): reading the claims, every cap, the budget bucket and the
  group's reservation, and taking the job's claim happen under one lock per cap scope (a budget group, or a repo in
  none), a conditional write in the claims table (`repo` = `__decide__`). The launch runs outside it: the claim
  already counts the host. So does the listing of the fleet, just before it (#1465): EC2 lists ended hosts for about an
  hour, and reading them under the lock held it 3 s a decision in busy hours. A listing counts for at most 20 s
  (`LISTING_SECONDS`), and a job's claim is replaced only once its host is listed and has ended or is 60 s old
  (`HOST_SETTLED_SECONDS`), so a host a listing is too old to show always has its claim, as long as EC2 lists a launch
  within 40 s. The production and KVM lanes still list under the lock. For an
  org-pool job the delivery's own GitHub record of the job, read just before, stands
  in for asking again, so on that path the lock is held for no GitHub call; a refusal at a cap, or for a job that has a host, with a listing over 5 s
  old is checked once more against a new one. A lock lasts 120 s, the functions' timeout, so it never lapses under a live
  holder. A decision waits for the lock while its invocation has time for a launch, then stops as at its deadline
  (`LaunchRefusals`, `Reason=decision-lock`; 10 in five minutes alarm); each delivery logs its wait and hold (`decision
  lock`). Claims and locks are released only by the nonce that took them.
  For `ejc3/imagine`, `ejc3/constellation` and the dolphin repos the cap is set by their [budget bucket](#budget-buckets):
  512 vCPUs and 64 hosts each while the bucket is healthy, their throttled host caps (Imagine 8, constellation 4,
  `dolphin-labs` 8, `dolphin-films`, `dolphin-maps` and `dolphin-family` 2) and one vCPU cap for the whole group while it is
  throttled. `colton-games` is in no bucket and keeps its cap of 8.
  A repo may also set `max_vcpus`, a vCPU cap in every mode (no repo sets it now; a bucket's caps work the same way). A launch then waits when the
  vCPUs of the repo's hosts in use, plus those of its launches not listed yet, plus the vCPUs of the size the job asks for,
  would pass it. The vCPUs per size come from one map, `runner_app_size_vcpus` (`s` 8, `m` 16, `l`/`lq`/`lp` 32, `xl` 64; `sq` and `sp` take `s`'s, `prod-l` `l`'s), next to
  `runner_app_sizes` in `runner-app.tf`; a plan refuses an instance type whose vCPUs differ from its size's.

  The prices below are us-west-1's, the fallback once Ohio goes first; Ohio's were about 45% lower on 2026-12-12 (`c7i.2xlarge` $0.13/h,
  `c7i.8xlarge` $0.40/h). The budget bucket charges a host at its own region's price (`runner_cost` in `runner-app.tf`,
  [Budget buckets](#budget-buckets)).

  | Size | Instance types (tried in order) | vCPUs | Lifecycle & typical boot | Measured `us-west-1` spot (2026-12-07) |
  | --- | --- | ---: | --- | --- |
  | `s` / `sq` / `sp` | `c7a/c7i/c8i/c6a/c6i.2xlarge` | 8 | 1 job/VM (`sq` the `lq` lane's light jobs, `sp` the queue's tick), ~35–55 s boot (prebuilt image), powers off on exit | $0.206–$0.215/h (~$0.0035/min) |
  | `m` | `c7a/c7i/c8i/c6a/c6i.4xlarge` | 16 | 1 job/VM, ~35–55 s boot (prebuilt image), powers off on exit | $0.362–$0.389/h (~$0.0063/min) |
  | `l` / `lq` / `lp` | `c7a/c7i/c8i/c6a/c6i.8xlarge` | 32 | 1 job/VM (`lq` merge queue/main, `lp` priority deploys), ~35–55 s boot, powers off on exit | $0.832–$0.895/h (~$0.0144/min) |
  | `xl` | `c7a/c7i/c8i/c6a/c6i.16xlarge` | 64 | 1 job/VM, ~35–55 s boot (prebuilt image), powers off on exit | $1.188–$1.276/h (~$0.0205/min) |

  Note on short (seconds-long) jobs (#1292): `s` launches one ephemeral 8-vCPU VM per job (1-minute EC2 billing minimum, ~$0.0035/job, ~40 s cold boot). For `dolphin-labs-hq/dolphin-labs`'s high-volume seconds-long jobs (`head review`, `review decision`, `changes`, tip checks), there is a dedicated **warm tiny pool** (`runner-warm-tiny.tf`, label `[self-hosted, Linux, X64, dolphin, tiny]`), **off since December 2026** (`warm_tiny_hosts = 0`): no job used it, and a job that names its label waits for good. Set `warm_tiny_hosts` to 2 to bring it back:

  | Label | Hosts & types | Slots | Lifecycle & pickup | Measured `us-west-1` spot (2026-12-08) |
  | --- | --- | ---: | --- | --- |
  | `[self-hosted, dolphin, tiny]` | 2 warm `c6a/c6i/c7i/c7a.xlarge` (4 vCPU, 8 GB) across `us-west-1a` + `us-west-1c` | 4 (2/host) | Persistent listeners (`dolphin-labs` repo only), ~1–2 s pickup, temp cleanup hook between jobs, zero-gap rolling replacement every 12 h (hard cap 13 h) | ~$0.067–$0.108/h each (**~$3.80–$4.80/day total**) |

  For `dolphin-labs-hq/dolphin-labs`'s bare-metal `fcvm` snapshot builds and cgroup v2 bin-packing (`ejc3/aws#1380`), `runner-app.tf` provides an opt-in **ARM64 bare-metal KVM lane** matched strictly on `[self-hosted, linux, arm64, kvm, fcvm]` (`dolphin-labs-hq/dolphin-labs` only; sibling Dolphin repos and other extra repos are never routed here, and existing x86 pools are untouched):

  | Selector labels | Instance types & regions | Cap & alarm | Lifecycle & bootstrap |
  | --- | --- | --- | --- |
  | `[self-hosted, linux, arm64, kvm, fcvm]` | `c7gd.metal`, `m7gd.metal`, `r7gd.metal` (64 vCPU, Graviton3 + NVMe) spot in `us-east-2` primary / `us-west-1` fallback | `var.dolphin_fcvm_kvm_max_runners` (default `2`, max `4`; `0` disables), cross-Lambda mutex `__kvm__`, `too-many-app-kvm-runners-dolphin` on `LiveKvmRunners` | Ephemeral repository runner registered via `github-app/runners` / `dolphin-labs` repo token (never `/github-runner/pat`, never `dolphin-linux` org group); 15 m boot grace; boots `dolphin-labs-fcvm-runner` arm64 `Purpose=github-app-runner-image` or Canonical Ubuntu 24.04 arm64; `bootstrap.sh` fails closed before registration unless `/dev/kvm` (`kvm` group), NVMe Btrfs `/mnt/btrfs/fcvm-scratch` (`>= 20 GiB`), sized tmpfs `/mnt/fcvm-tmpfs`, and delegated cgroup v2 `dolphin-ci.slice` (`cpu memory io`) are ready, exporting `FCVM_BIN=/usr/local/bin/fcvm` and `FCVM_KERNEL_PATH=/opt/fcvm/vmlinux` |

  Set `warm_tiny_hosts = 0` to drain and shut down the warm pool cleanly. A host is
  counted by its `Vcpus` tag, set at launch (a host launched before that tag existed, by its `Size` tag through the map).
  A claim records the vCPUs of the host it launches; a claim from before claims recorded them counts as the largest size,
  the safe side. The reconcile takes jobs oldest first and stops at the first that waits, so a smaller job behind it does
  not take the room it is next for. When a shared budget group is throttled, a job that cannot fit reserves
  its size across repositories, ordered by GitHub job creation time and then job ID. Both queued webhooks and
  reconciliation read the same DynamoDB reservation. Its owner repository looks up the reserved job directly
  before scanning workflow pages, validates its labels and puts it first for normal launch admission. Later
  jobs can still use any spare capacity beyond it.
  The controller checks whether the reserved job is still queued before holding another job back. A reservation
  expires after eight minutes without renewal. Running jobs finish normally and the group's vCPU cap still applies.
  A repo without `max_vcpus` is capped by hosts alone, as before.
  Each check counts a host by its state in its listing. A claim stops counting once ITS OWN launch
  is listed, in any state, found by the claim's
  nonce in the host's `ClientToken`: a finished host frees its slot at once, and an older dead host
  of the same job never releases the claim of its relaunch. A live host covers the job it is tagged
  for, registered or not, idle or busy, unless it is known to be running ANOTHER job: busy and named
  as the runner of an in-progress job in the same scan. GitHub's job listing can say "queued" for a
  job its own host is already running (2026-10-19, issue #531, for up to half an hour), and a merely
  busy host must not count as taken. A job that already had a host (one tagged for it is listed, in
  any state) and none covers it now is launched for again only if GitHub's record of the job
  (`GET /actions/jobs/{id}`) still says queued with no runner: its host may have run a sibling job
  and exited. A launch that created no instance is retried next round without that check. The cap
  counts hosts, not job tags: every pending or running instance, registered, idle or busy.
  Neither repo can starve fcvm's.
- **Alarms.** Each reconcile publishes `GitHubAppRunner/LiveRunners` per repo, and in total
  (`Repo=ALL`) only when every repo was counted: a total that counted a skipped or failed repo as
  zero would hide its hosts. It also publishes `GitHubAppRunner/LiveVcpus`, the vCPUs of those hosts, per repo, and per
  budget group `BucketLevelUsd`, `Throttled` (0 or 1) and `SpendUsd7d`. Per runner label (`cc-games`, `dolphin`,
  `imagine`, `constellation`; the dolphin repos share one) it publishes `OldestQueuedSeconds`: the age of the oldest
  queued job the round's scans found with no live host covering it, 0 when none (a job GitHub still lists as queued while
  its own host runs it, issue #531, is covered). `github-app-runner-queued-too-long-<label>` fires when that is over 30
  minutes in any 5-minute period of the last 30, and clears after 30 minutes without one; it is the controller's own
  view, so it needs nothing in GitHub Actions to run. It can clear and fire again for one job when a full turn of the
  scan takes longer than 30 minutes, since the job is seen only on the rounds that read its run.
  `too-many-app-runners` fires above the combined cap: the sum of the most hosts each served repo may hold in any mode
  (`peak_max`: a budgeted repo's burst ceiling of 64, else its `max`; 264 today, 328 once constellation or dolphin-family
  is served, 392 with both).
  `too-many-app-runners-<label>` (`-dolphin-films`, `-dolphin-maps` and `-dolphin-family` for those repos, which share a label) fires above one
  repo's own `peak_max`, so a single repo running away is visible even while the total is under the combined cap. A repo
  with a vCPU ceiling in some mode (every budgeted repo) also gets `too-many-app-runner-vcpus-<label>`, its `LiveVcpus`
  above that ceiling (512) for 15 minutes: a repo over-launching large hosts passes its vCPU ceiling long before its host
  backstop. The budget alarms are under [Budget buckets](#budget-buckets). `imagine-runner-hours-daily` is now a backstop
  to the bucket's arithmetic (below). `github-app-runner-reconcile-silent`
  fires when no total arrives for 15 minutes, because then some repo is not being reaped. One
  repo's failure (a
  revoked token, a GitHub timeout) does not stop the other repo's reconcile; the invocation
  still fails for `github-app-runner-errors`.
- **Bootstrap.** Stock Ubuntu 24.04 (Canonical AMI), or a repo's own prebuilt image where it sets `image`
  ([Prebuilt images](#prebuilt-images), below). `runner-app/bootstrap.sh` installs
  actions/runner (pinned, sha256-verified; each install step skips what a prebuilt image already has) and takes its registration token from
  `/github-runner/bootstrap/<instance-id>`, the same instance-bound handoff as Pattern B: the
  host's role can read only the parameter tagged with its own instance ARN. The token
  reaches `config.sh` as `ACTIONS_RUNNER_INPUT_TOKEN`, never on argv. It registers
  `--ephemeral` and powers off when the job ends (shutdown behaviour: terminate).
- **Reconcile.** Every 2 minutes it walks queued and in-progress runs oldest first, from the last
  page back, reading each run's jobs as it goes, so the oldest queued job is reached however many
  newer runs there are (at most 120 GitHub calls a round, and each repo gets an equal share of
  the invocation's time, first repo alternating; the scan takes at most half of a repo's share,
  so jobs it finds always have time to launch). A scan that stops at that budget resumes next round after the last run
  whose jobs it read completely and whose found jobs all got a host or were covered (one cursor per repo and status,
  `scan/<repo>` in the budget table, moved after the launches, also when they stop at the time share or an error; a job
  left waiting at a cap, deferred or not reached keeps it, so the next round reads that job again before newer runs,
  while one refused by every pool or whose launch raised does not, so it cannot stop the scan) and wraps to the
  oldest run past the newest, so a job in a run of a status with N runs, k of which a round reads (at least one), is
  reached within 2 x ceil(N / k) rounds: the status that goes first alternates by round. Before, every round read the
  same oldest runs again, and on 2026-11-22 a dolphin job past them waited 16:04 to 19:59 while later jobs ran (issue #991).
  The jobs found still launch oldest run first. It launches for queued jobs that have no host,
  oldest first, stopping at the repo's cap or the end of its share. The share is enforced at the
  call: once it is spent no AWS call (a botocore `before-call` hook) or GitHub request starts,
  except the credential handoff after an accepted launch and claim releases, and every call is
  bounded (connect 3 s, read 8 s, one attempt), so at most one call runs past it. It reaps hosts (also
  within the share; a host is judged "never registered" only from a complete runner listing and
  after rechecking its own name, since it may have registered since the listing; an
  idle host's runner is deregistered before the host is terminated, and kept if GitHub refuses
  because it took a job since the listing)
  that never registered after 10 minutes, sat idle 10 minutes, or are older than 3 hours.
  After its launches it stores the jobs it found and left waiting (not reached, deferred at its share, at a cap, or
  refused by every pool; the oldest 100) as `queue/<repo>` in the budget table, for the tick. A job whose launch raised
  is left out: it would raise again at the head of every tick.
- **Open jobs: how a waiting job gets its machine.** GitHub sends an event when a job is queued and another when it
  starts, which names the machine. The controller keeps a list from them: a queued job goes on, and comes off when it starts. Every
  minute the sweep (`{"sweep": true}`, in the deliveries' function `github-app-runner`) counts, for each pool and size, the
  open jobs, less the machines that have not started a job, less the launches under way. For what is missing it hands the
  first jobs in line (production, `lp`, `lq`, then the oldest) to deliveries of their own, as many as there is room for, and they launch side by
  side. While jobs are short of a machine it looks again every 10 seconds.
  - **Switching it off, without a deploy.** This brings back the tick and the reconcile's own launches, as described
    below, from the next minute:

    ```sh
    aws dynamodb put-item --region us-west-1 --table-name github-app-runner-budget \
      --item '{"group": {"S": "switch/open-jobs"}, "state": {"S": "off"}}'
    ```

    The same with `"on"` turns the list on again; it is on when there is no such item. Only a person writes it. While it
    is off nothing reads or writes the list, and what is on it is checked with GitHub once it is on again.
  - **Why.** The tick looks for waiting jobs by reading GitHub's runs one at a time, and on 2026-12-22, with 60 to 80 runs
    listed, it did not get through them. From 13:57 three `lq` jobs waited 17 minutes while 4 to 11 of the pool's 31 places
    stood empty: other jobs had taken 11 of their machines, and the tick saw that late or not at all and launched one job after another.
  - **A machine that another job took.** GitHub gives a machine to any job of its size. The started event says so, within
    seconds. Often the taker's own machine is still coming and serves the other job, so only a shortage in the count above
    launches: at most one machine there and then for each one taken, and none for an event that comes twice.
  - **It launches no more than before.** Each launch goes through `deliver()`: GitHub's record of the job must still say
    queued, and the job's claim, the caps, the budget and the decision lock hold as for any other. A job for which
    machines come up in vain is tried after 1, 1, 1, 2, 4, 10 and then every 30 minutes, and leaves the list after a day,
    when GitHub fails it. A launch that fails (GitHub or EC2 is down, every pool refuses) is tried again every minute, so an
    outage holds nothing up once it is over.
  - **Under a throttled budget** the oldest job too large for the room there is keeps its reservation (`waiting/<group>`):
    the sweep sends it to renew it and gives younger, smaller jobs only what is left beside it.
  - **Lost events.** A queued or started event that never comes puts the count off on both sides at once, or is made up for: the sweep
    asks GitHub about each job it has not heard of for 4 minutes (8 a minute at most), and the reconcile reads the runs for jobs and
    starts that no event told of. It reads eight runs at once, the one unread the longest first, at most 45 calls a repo and round, and a queued run over
    an hour old with nothing of ours in it only every 5 minutes, behind the others; `runs/<repo>` in the budget table holds when each was read. It launches nothing:
    the next sweep does. Its log says how many runs it read and how many are left for the next round.
    A machine that has been up for 3 minutes and is not known to have started a job does not count as free.
  - **Replays.** `scripts/test-app-runner-open-jobs.py` runs the controller through four stretches of 2026-12-22 at three
    speeds of GitHub, and through three of them with one event in twenty lost, as many doubled and one in ten late.
  - **Where it is kept.** In the claims table, partition `__open__`: `<repo>#<job id>` for a job, `ran#<instance id>` for a
    machine that has started a job, `full#<scope>` or `full#<repo>/<size>` for when there was last no room in a pool, or for
    that repo's jobs of that size. A job that has started leaves a mark for 15 minutes, so that an answer GitHub gave before
    its start cannot list it again. One that left the list for its age leaves one for a week.
    A job's wait counts from when the front got its event, not from GitHub's `created_at`: a job that first waits for an
    approval or for its turn in a concurrency group is made long before it is queued.
  - **Alarm.** `github-app-runner-waiting-with-room-dolphin` fires when a job has waited over 5 minutes, counted from when it
    was queued or, if later, the pool was last full (`WaitingWithRoomSeconds`, per label, every minute); a job that waits for
    the production or KVM lane does not count. The log names the job.
    `OpenJobs` (per label) is the list's length, and `HostsWithoutJob` (per repo) the machines the reconcile ended for being
    idle or not registered after 10 minutes: 41 of about 6,000 launches in the day before this.
- **Tick (#1250), when the list is switched off.** The owner, 2026-12-04: "Add a lambda poller that can tick the lambda without a GitHub web hook".
  Every minute EventBridge rule `github-app-runner-tick` invokes the same function with `{"tick": true}`. For each
  served repo it lists the queued runs oldest first (`GET /actions/runs?status=queued`, walked back from the last page as
  the reconcile does) and the jobs of each (`jobs?filter=latest`), at most 20 GitHub calls a repo, and adds what the last reconcile left waiting (`queue/<repo>`,
  used only while under 5 minutes old). That list is how it reaches a queued job of a run already in progress (a later
  stage of a workflow), which it does not list itself. It then takes every job found, across all repos, production first, then `lp`,
  `lq` and the rest, each oldest first, through `deliver()`, the webhook's own path: GitHub's record of the job must
  still say queued, and `ensure_runner()` launches only for a job with no host tagged for it and no live claim, within
  every cap and the budget bucket. So a job the webhook already launched for comes back `exists` or `claimed`, and a
  late delivery after the tick does too. A repo stops at its first cap, as in the reconcile, and at an EC2 refusal of
  the launch itself (`LaunchRefused`: the quota, an authorization); a job whose own record or claim fails is skipped and
  the rest go. The tick finds jobs for up to 8 seconds, each repo in its share of them, then starts launches for 8
  seconds more (the last may take its full 13-second attempt), so its time goes to the oldest waiting jobs wherever they
  are rather than to an equal share of each repo, and a slow find never leaves too little time to launch. About 20
  seconds a minute, 29 at worst, leaves the reconcile its up to 75 seconds every two minutes and the deliveries the rest
  of the one-at-a-time function. Afterwards it drops the jobs it launched for, or found running or gone, from
  `queue/<repo>`, so the next tick does not deliver them again ahead of newer work.
  - **Quiet runs (#1435).** Since #1445 the tick also reads the in-progress runs, up to 30 calls a repo, which is how it
    sees that a job's host was taken by a sibling. It reads the queued runs first, oldest first, and on 2026-12-22 at least
    71 old ones stood there (Mac jobs waiting for a Mac, and runs weeks old with no job in them), so replaying that
    morning's outage #1445 still never got past them. The tick now remembers each queued run over an hour old that it
    read to the end with no unfinished job of ours in it (`quiet/<repo>` in the budget table), and reads those last: up to
    6 a tick, the longest untried first. They are read again because such a run can get a job of ours later and GitHub does
    not always move its `updated_at` then; one whose `updated_at` did move is read at once. In a long backlog one overdue
    run (30 minutes) a tick goes ahead. A run listed as in progress never rests: a job of ours in it may have taken
    another job's host, and only reading the run shows that. The replay is `scripts/test-app-runner-replay.py`.
  - **Why it exists.** On 2026-12-04 from 03:10Z dolphin-labs jobs waited up to 2022 s with no limit we saw refusing.
    The front received GitHub's deliveries and was never throttled. This function runs one
    execution at a time, though, and the 25 to 70 second reconciles held it: Lambda throttled the queued deliveries
    (up to 716 throttles in ten minutes), they waited in its asynchronous queue up to 299 s, and up to 46 in ten minutes
    were dropped at the 300-second event age (`AsyncEventsDropped`), in almost every ten minutes from 00:40Z. The reconcile, the
    only launcher without a webhook, saw those jobs (`OldestQueuedSeconds` is its own count) but launched 0 to 4
    dolphin-labs hosts a round: its turn ended at its share on most rounds ("deferring queued launches for the next turn",
    "reconcile stopped at its time share") while the invocations ended after 25 to 50 of their 75 seconds of work.
    From 03:14Z to 03:30Z EC2 also refused 27 dolphin launches with `MaxSpotInstanceCountExceeded`: the account's Spot
    vCPU quota (then 1,148 in us-west-1; #1251 raised it to 3,072) was at 1,120.
  - **Why here and not a new function or a faster reconcile.** Launch decisions stay in one serialized function, which
    is what keeps a job from getting two hosts; a second function would need its own locking. A reconcile every minute
    would double its scan (up to 120 calls a repo a round) and hold the function twice as long. A GitHub Actions
    schedule needs the runners that are missing, and a cron on a workstation or jumpbox is not infrastructure.
  - **Cost.** 1,440 invocations a day (about 43,200 a month, inside Lambda's free tier at 256 MB for a few seconds
    each when nothing waits). GitHub: one call per served repo per tick when no run is queued (60 an hour per repo's
    token; 300 an hour for the five repos served on 2026-12-04), at most 20 per repo to find jobs, then two or three per job it tries (the job's
    record in `deliver()`, again in `ensure_runner()` for the Dolphin pool, and a registration token for a repository
    runner). One DynamoDB read per repo per tick and one write per repo per reconcile; and, in a tick that found jobs,
    one EC2 listing (each runner region) of their repos' live hosts.
  - **Metrics.** Per label, every tick: `PollerLaunched` and `PollerQueuedUnlaunched` (jobs it found queued and did not
    launch for: refused by every pool, a launch that raised, or not reached in its time; 0 when none). Jobs waiting at a
    cap or the budget's group wait are not counted: that is the cap working (`LaunchRefusals` and `Throttled` show when
    they bind). Nor are jobs a live host is tagged for, which GitHub lists as queued while the host boots: the tick
    settles those from one listing of every repo's live hosts before it launches (`tick_covered`), so they take none of
    its launch window. Until 2026-12-19 each went through `deliver()` at a GitHub call or more apiece; in a burst the
    window ran out on them, at most 2 jobs a tick launched, and every job behind counted, host or not (dolphin-labs
    #6992: 9 alarms that day). A label whose queues the tick did not read to the end gets no `PollerQueuedUnlaunched`
    that tick unless it already counts a job, so an unchecked queue never reads as empty. Per repo: `PollerGitHubCalls`. Every tick:
    `PollerTicks`, its heartbeat. The log line is `<repo>: tick {outcome: count}; N GitHub calls`.
  - **Alarms.** `github-app-runner-poller-unlaunched-<label>`: `PollerQueuedUnlaunched` above 0 in every 5 minutes of
    15. A missing point is unknown, not failing: a busy dolphin-labs queue (18 queued runs on 2026-12-04) is more than
    its share of the tick's find reads, and with missing as breaching the alarm fired on every busy hour. Jobs that really
    wait fire `github-app-runner-queued-too-long-<label>` (the reconcile's own count). `github-app-runner-tick-silent`:
    no `PollerTicks` for 15 minutes, a tick that stopped running.
- **Spot reruns (#488).** A host is one-time spot, so when AWS reclaims it mid-job the runner dies, GitHub fails the job
  about ten minutes later ("The self-hosted runner lost communication with the server", no log), and nothing queues it
  again. On 2026-10-18 two `ejc3/imagine` jobs went that way during a burst of about 18 pull requests: one host
  was reclaimed at 16:56:36 (CloudTrail `BidEvictedEvent`; StateReason `Server.SpotInstanceTermination`) and its job failed
  at 17:05:47, another at 17:02:52 and 17:12:44, both c7a.2xlarge in us-west-1c. Now a failed or cancelled
  job whose runner was one of the repo's hosts gets a record in `github-app-runner-reruns` (one per job id, a week's
  TTL). The job is rerun (`POST /repos/{repo}/actions/jobs/{id}/rerun`) only if EC2 reports that host ended with
  `Server.SpotInstanceTermination` at a time before the job ended. Any other end (its own power-off after the job, the
  reaper) is a real result and is never rerun. The completion can arrive before EC2 has the host's state reason, and GitHub
  refuses a rerun while the run's other jobs still run, so each reconcile carries open records on: undecided after 30
  minutes counts as not reclaimed, and a run still running after 6 hours is given up. **At most one automatic rerun per
  job**: records are created and moved only by conditional writes, and a job whose run already holds a record with the
  same name, an earlier attempt and a rerun call made is the rerun's own job and earns none. Whether a job was rerun is
  read from the run's latest executions (`jobs?filter=latest`), not from the run's attempt number: two jobs lost in one
  run are each rerun, the second once the attempt the first started has finished, and a call whose answer was lost is
  not repeated. A job someone else reran, or a run someone cancelled, is left alone. Metrics, per repo in `GitHubAppRunner`: `SpotLost`, `SpotRerun` and
  `SpotRerunFailed`. The rerun needs **Actions: write**, which neither the runners app (`dolphin-labs-runners`: Actions
  read) nor the repo PATs (Actions read) hold yet. Until the owner grants it, each loss is detected, logged and counted as
  `SpotRerunFailed` after 6 hours of refusals. The rerun token is minted on its own (`actions: write` only), so the
  missing grant never touches the launch token.
- **Spreading the risk.** Each size already tries five instance families (c7a, c7i, c8i, c6a, c6i) across the runner
  subnets, but in a fixed order, so a burst lands mostly on the first pool with capacity (both losses above were
  c7a.2xlarge in one AZ). From 2026-12-13 to 12-24 the launcher recorded 146 hosts reclaimed mid-job, 135 of them in
  us-east-2a, at most 8 in one minute. 18 of 30,962 c7a.8xlarge there went that way, 35 of 12,648 c7a.2xlarge, and 41 of
  963 c7i.2xlarge, which launches fell to when us-east-2a had no c7a.2xlarge left. So the walk now tries c7a in all three
  zones first. Splitting c7a.8xlarge evenly over the zones would cost about $13 a day more than starting in us-east-2c.
  A capacity-optimized fleet request (`CreateFleet`) would pick the deepest pool, but it needs a launch template and new
  IAM, and it changes the launch path the claims and handoff are built around. On-demand fallback costs about three times the spot price the budget buckets assume. Neither is done; the rerun covers a loss.
- **Isolation.** Security group `github-app-runner-sg` has **no inbound** at all, and fcvm's
  `github-runner-sg` does not admit it (its SSH rule is self-referencing, not the VPC CIDR).
  Jobs run as their own role, `github-app-runner-instance-role` (profile
  `github-app-runner-profile`), not fcvm's: its only Allow is `ssm:GetParameter` and
  `ssm:DeleteParameter` on the `/github-runner/bootstrap/*` parameter tagged with the calling
  instance's ARN, with explicit denies for any other parameter. No SSM agent policy, no EC2
  reads, no S3 but dolphin-labs' hosts reading its CI store, by a role of their own (`dolphin-labs-ci-store.tf`; fcvm's role
  may write session records to the security-records bucket and
  describe ENIs; an app job can do neither), no PATs, no Secrets Manager. Every writer on
  these (private) repos can run code here, so they must not be made public while these
  runners are attached.
- **Tokens.** Each repo's controller token is `github-runner/repo-pat/<owner>/<repo>`
  (`runner-repos.tf`), a Secrets Manager container Terraform never reads. The webhooks are
  created with the same tokens through an `ephemeral` read, so the tokens never enter state.

### Budget buckets

The owner, 2026-10-17: "Let's change ci to be a leaky bucket. Whereas long as we are roughly trending to be within our
budget we allow mass parallel. When we think we will clip, we restrict to 8. Do that for dolphin too." Then: smooth it over
a week, so a quiet stretch banks room for a busy day.

- **Groups.** Three buckets, `runner_budget_groups` in `runner-app.tf`: `imagine` (ejc3/imagine), `dolphin`
  (dolphin-labs, dolphin-films, dolphin-maps, and dolphin-family once its token gate is on; they share the `dolphin`
  label and one owner) and `constellation` (ejc3/constellation, once its token gate is on: until then the group has no
  bucket, metric or alarm). Imagine and Constellation each refill at **$50 a day**. Dolphin normally refills at
  **$240 a day ($10/hour)**. From **November 28, 2026 at 17:04:30 UTC** until **December 5, 2026 at 17:04:30 UTC**,
  the Dolphin launch-week rate is **$384 a day ($16/hour)** (both doubled on 2026-12-02). Every admission and reconcile reads the effective rate.
  The first update preserves the previously earned balance and begins accruing the higher rate going forward.
  At expiry the standing rate and $240 bank ceiling return automatically. The existing balance is kept up to that ceiling;
  running jobs finish. Colton Games has its own cap of eight hosts.
- **The bucket.** One DynamoDB item per group in `github-app-runner-budget`: `level_usd`, `updated_at`, the burn rate at
  that update, the mode, hourly sums of the drain over the last 7 days, and a version. On every reconcile (every 2
  minutes) and before every launch decision, the controller refills it by $50 / 86,400 s for each second since the last
  update, at most to **$100 (two days' budget)**, and drains what the group's hosts cost over the same interval. The
  level never goes below zero.
- **The cost.** vCPU-seconds of the group's hosts in Ohio at **$0.022 per vCPU-hour**, plus **$0.014 per host-hour** for
  each host's 80 GB gp3 volume and public IPv4 address; in us-west-1 at **$0.027** and **$0.016**. An `l` hour is $0.72 in
  Ohio and $0.88 in us-west-1, an `s` hour $0.19 and $0.23. All are constants in `runner_cost`, never the pricing APIs at
  run time, and all are set a little high on purpose. us-west-1's, the dearest, also stand for a host in a region without
  prices of its own, for a launch EC2 does not list yet, and for `throttled_vcpus`; the dollars an
  hour below are at them unless they name Ohio.
  - Spot in Ohio from 2026-12-19 to 12-24, averaged over time in us-east-2a, where 99.8% of the hosts ran: c7a.8xlarge
    $0.640/h ($0.0200 per vCPU-hour), c7a.2xlarge $0.169 ($0.0211), c7a.16xlarge $1.156 ($0.0181). $0.022 is also above
    every two-day average of the three since 2026-11-20 (at most $0.687, $0.175 and $1.244). gp3 there is
    $0.08/GB-month: with the address $0.0138/h, rounded up to $0.014.
  - Spot in us-west-1 on 2026-10-17, every type in the pools, both AZs: `s` $0.175-0.205/h ($0.0218-0.0257 per
    vCPU-hour), `l` $0.605-0.664/h ($0.0189-0.0208), `xl` $0.986-1.351/h ($0.0154-0.0211). $0.027 is above the dearest,
    c7a.2xlarge at $0.0257. From 2026-12-19 to 12-24 the c7a types, launched first, averaged at most $0.0258 there.
  - $0.005/h per public IPv4 address (AWS's charge since 2024-02-01), plus 80 GB at $0.096/GB-month for gp3 in
    us-west-1, which is $0.0105/h. Together $0.0155, rounded up to $0.016.
  - A host still live is charged from the later of the last update and its launch. A host launched since the last update
    and gone already (EC2 lists terminated hosts for about an hour) is charged from its launch to now. A host live at the
    last update and gone now is charged the whole interval. Each errs high.
- **Modes.** In **burst** each repo may hold 512 vCPUs and 64 hosts (`burst_max_vcpus`, `burst_max`; 64 `s` hosts are
  512 vCPUs); the Dolphin group's repos 1,024 vCPUs and 128 hosts (doubled on 2026-12-02; dolphin-labs' `max` is 128). In **throttled** each repo falls back to its old host cap (`throttled_max`: Imagine 8, constellation 4, dolphin-labs 8,
  dolphin-films, dolphin-maps and dolphin-family 2), and the group's repos **together** may hold at most the group's
  `throttled_vcpus`: the refill rate's worth of vCPUs, less the overhead of every host the throttled caps allow, rounded
  down. Terraform computes it from the same constants, `floor((daily_usd / 24 - hosts x host_hour_usd) / vcpu_hour_usd)`:
  **72** for imagine (8 hosts, $50 a day), **362** for Dolphin (14 hosts, $240 a day; **584** during launch week) and **74** for constellation (4 hosts, $50 a day). Held there, a throttled group spends no
  more than it refills, so the bucket cannot drain further while throttled. The cap is the group's because the bucket
  is: dolphin-labs' hosts count against dolphin-films' room. So that no job waits forever, a group holding nothing (no
  host and no launch in flight) may launch one host of any size; one `xl` alone ($1.74/h) is still under the $2.08/h
  refill. `max` stays a hard backstop in both modes (64 for these repos), so `max = 0` still stops a repo.
  - Burst turns throttled when the level is under **15%** of capacity ($15), or would reach zero within **2 hours** at
    the current burn, counting the host the job would add. So in burst a launch goes ahead only while the group's burn
    after it stays under level / 2 h + $2.08/h: $52/h with a full bucket, about 1,900 vCPUs across the dolphin repos.
    One repo at its full burst (512 vCPUs of `s`, $14.85/h, $12.77/h net of the refill) throttles at about $25.50.
    The lookahead is 2 hours rather than 1 because at 1 hour that repo would reach the $15 reserve first, and the
    lookahead would never decide anything.
  - Throttled turns burst only once the level is back to **30%** ($30) and the projection is clear, so the mode does not
    flap around one mark.
  - Throttling never terminates a host, and running jobs finish. It only stops launches past the throttled caps, and the
    queued jobs wait as at any cap. The wait is logged with the mode, the level and the cap, for example
    `ejc3/imagine: at its cap of 8 runners; job N waits (throttled, budget imagine at $25.00 of $100.00)`.
- **Edge cases.** The item is written conditionally on its version, so two writers cannot both count one interval: the
  loser re-reads and recomputes from the winner's state, and after 3 lost writes in a row the launch defers to the next
  round (the reconcile skips that group's update and logs it). A missing item (the first round, or one deleted by hand)
  starts at its full standing capacity. Time that moved backwards counts as no time. A gap longer than 3 hours (the controller was not running)
  counts as 3 hours: no host outlives 3 hours, so none can be owed for longer, and the refill lost for a longer outage
  errs on the safe side.
- **What it bounds.** Over the long run, burst spend averages at most the group's daily budget ($50; Dolphin $240, temporarily $384). In any
  one day a group can burst through at most its full bucket plus that day's refill, about $150 (Dolphin $360 normally, up to $576 during launch week), so a
  quiet weekend banks room for a busy Monday. Over any 7 days it is at most 7 days of refill plus whatever was banked at
  the start, so up to $450 (Dolphin $1,080 normally; a launch week starting with $240 banked allows $1,584). A dolphin burst day alone can exceed the account's `ec2-daily` budget alert
  ($150, `cost-alerts.tf`); that alert then reports a burst the bucket allowed. Two limits:
  - **Throttled, a group spends at most its refill, about $50 a day.** Imagine throttled holds at most 72 vCPUs on 8
    hosts ($2.07/h) against a refill of $2.08/h, and Dolphin holds up to 176 vCPUs on 14 hosts ($4.98/h), or 288 ($8.00/h) during launch week. The exception is the
    hosts launched in burst, which run on after a throttle until their jobs end (3 hours at most) while the level is
    already at or near zero; that spend is not carried as debt. The other exception is Dolphin Labs' production host: one `prod-l` (32 vCPUs) may
    launch while the group is throttled, beyond its throttled cap, for as long as its deploy runs. It counts toward the
    pool's 1024-vCPU shared ceiling and costs about $0.88/h over the refill while it runs. Measured over the 24 hours before this change, Imagine
    averaged about 42 vCPUs (about $28 a day at these constants, about $25 at the spot prices paid) and dolphin-labs
    about 23 (about $16), both under the refill, so the groups should spend most of their time in burst.
  - **It bounds dollars a day, not vCPUs at an instant.** At once, Imagine may hold 512 vCPUs, the dolphin repos about
    1,900 together (each under its own 512, Dolphin Labs 544 with its production host), and colton-games 512 (8 `xl`): about 2,900 vCPUs in all, against 1,472
    (1,600 with dolphin-family) under the old caps; constellation adds its own 512, about 3,400 in all. The account's spot vCPU quota (`L-34B43A08`, us-west-1,
    1,600 since 2026-12-04 of the 3,072 `app_runner_spot_quota` asks for) bounds it below that. Past the quota EC2 answers
    `MaxSpotInstanceCountExceeded`, which is not a capacity refusal: no other pool is tried, the repo's round ends
    there and the invocation fails (`github-app-runner-errors`), and `LaunchRefusals` counts it under `spot-quota`.
- **Alarms.**
  - `github-app-runner-budget-throttled-<group>`: throttled for at least half the hour in more than 8 of the last 24
    hours. Throttling is the bucket working; a third of a day means the work no longer fits the budget.
  - `github-app-runner-budget-weekly-<group>`: `SpendUsd7d` (the last 168 hours of the bucket's drain) above 7 days of
    its standing refill ($350; $840 for Dolphin). Dolphin keeps the $840 alert during the launch week. Spend from
    those days remains in the rolling 168-hour total until it ages out. This alarm never blocks admissions. It can fire on legitimate use (a week that started with a full bucket, or burst hosts
    running on after a throttle), and then it says a week cost more than its budget.
  - `imagine-runner-hours-daily` was `LiveVcpus` above 128 in 6 of 24 hours, which bursting now reaches on an ordinary
    busy day. It is now `LiveVcpus` above 349 in 20 of the last 24 hours: $150 a day is 285 vCPUs held all day in Ohio,
    and hosts still running when the bucket throttles can add 3 hours of 512 vCPUs, 64 averaged over the day. It reads
    the controller's own host count, not the bucket, so it catches the bucket draining too little. Throttled, Imagine
    holds at most 72 vCPUs, well under it.
  - On a day when both groups spend their full bucket (about $300), the account's $200 a day AWS Budgets alert
    (`cost-alerts.tf`) can fire. That is expected and informational.
- **Changing it.** Edit `daily_usd` in `runner_budget_groups`, or a value in `runner_budget_defaults` (capacity, burst
  ceilings, lookahead, reserve, resume, the throttled-hours alarm), and apply. The stored level is kept; the refill and
  the capacity change at once, and a level above a lowered capacity is cut to it on the next update. To reset a bucket to
  full, delete its item. To take a repo out of the buckets, remove it from its group; it is then capped by its `max`.

### Dolphin organization Linux pool

The default configuration registers the disposable Linux x64 runners for Labs, Films and Maps in
the `dolphin-labs-hq` organization runner group `dolphin-linux`. These repositories share Spot
capacity. Each VM takes one job and terminates. The Mac runner group and the Linux runners
belonging to other GitHub owners continue on their existing paths.

#### Investigate a queued Dolphin job

For a job labelled `[self-hosted, dolphin, l]`, read the app controller's decisions with
the dev box's AWS credentials. On Next.js, use the default profile in the Dolphin workspace.
The same commands work from the metal dev boxes. This path uses CloudWatch in the fleet
account and requires no GitHub organization token.

```sh
aws logs tail /aws/lambda/github-app-runner --region us-west-1 --since 1h \
  --filter-pattern '"dolphin-labs-hq/dolphin-labs"'
aws logs tail /aws/lambda/github-app-runner --region us-west-1 --since 1h \
  --filter-pattern '"budget dolphin"'
```

The first command shows that repository's queue scans and launch decisions. Substitute a
sibling repository's full name when investigating one of its jobs. The second shows the
shared Dolphin budget and whether the controller is throttling launches. This metric shows
how long the oldest queued job had waited without a covering host in each five-minute interval.

```sh
aws cloudwatch get-metric-statistics --region us-west-1 --namespace GitHubAppRunner \
  --metric-name OldestQueuedSeconds --dimensions Name=Label,Value=dolphin \
  --start-time "$(date -u -d '1 hour ago' +%FT%TZ)" --end-time "$(date -u +%FT%TZ)" \
  --period 300 --statistics Maximum --query 'sort_by(Datapoints,&Timestamp)[].[Timestamp,Maximum]' --output table
```

`GitHubAppRunner/LiveRunners` and `LiveVcpus` use the `Repo` dimension.
What the one-minute tick did, and which limits refused launches (`LaunchRefusals`, by `Reason`):

```sh
aws logs tail /aws/lambda/github-app-runner --region us-west-1 --since 30m --filter-pattern '"tick"'
for m in PollerLaunched PollerQueuedUnlaunched; do
  aws cloudwatch get-metric-statistics --region us-west-1 --namespace GitHubAppRunner \
    --metric-name "$m" --dimensions Name=Label,Value=dolphin \
    --start-time "$(date -u -d '30 minutes ago' +%FT%TZ)" --end-time "$(date -u +%FT%TZ)" \
    --period 300 --statistics Sum --query 'sort_by(Datapoints,&Timestamp)[].[Timestamp,Sum]' --output text
done
for r in pool-hosts pool-vcpus spot-quota; do
  aws cloudwatch get-metric-statistics --region us-west-1 --namespace GitHubAppRunner \
    --metric-name LaunchRefusals --dimensions Name=Reason,Value="$r" \
    --start-time "$(date -u -d '1 hour ago' +%FT%TZ)" --end-time "$(date -u +%FT%TZ)" \
    --period 300 --statistics Sum --query 'sort_by(Datapoints,&Timestamp)[].[Timestamp,Sum]' --output text
done
```

Deliveries that never ran show as `AsyncEventsDropped` on the function (`AWS/Lambda`, `FunctionName=github-app-runner`).
`GitHubRunners/ScaleUpStarved` measures the separate fcvm metal pool by architecture.

The `build and deploy dolphin-labs-prod` job uses the `dolphin-production` runner group and
`[self-hosted, dolphin, prod-l]` labels. The group allows only the private Dolphin Labs repository's
`cloudflare-stage.yml` on `refs/heads/main`. The controller verifies the live job and run before
launching one 32-vCPU Spot runner. Production can start while CI is throttled or a sibling
repository holds a reservation. A second production job waits for the first host to exit.
The usual Dolphin bucket pays for the host, and the 32-host / 1024-vCPU shared ceiling includes it.
At full burst the pool reserves room for that one host. Staging and ordinary CI share the usual queue.

**Sizing.** Across 4,032 matched five-minute CloudWatch samples from November 2 to November 16, 2026,
the existing Dolphin Linux runners used at most **18 hosts and 608 vCPUs**; p95 was **5 hosts and 168
vCPUs**, and 66% of samples had no hosts. These are live host counts in `GitHubAppRunner`, including
booting hosts and excluding jobs still queued or using GitHub-hosted runners. Start with a shared
burst ceiling of **24 hosts and 768 vCPUs** and keep the existing Dolphin budget and throttling. Raised to **32 hosts and
1024 vCPUs** on 2026-12-04 (#1248), the dolphin group's doubled burst ceiling: at 24 the pool stopped at 23 hosts with
CI and the merge queue waiting. Above that ceiling sits each region's Standard spot quota, which every app pool
shares: at 1,148 vCPUs us-west-1's refused the pool's launches (`MaxSpotInstanceCountExceeded`) the same day (#1250), and
`app_runner_spot_quota` in `runner-app.tf` asks for 3,072, every app pool at its peak plus the metal boxes; AWS granted
1,600 (#1259). `github-app-runner-spot-quota-usage` fires when us-west-1's spot vCPUs in use pass 80% of the quota as
granted. For the pools in Ohio (first since 2026-12-12), Ohio's quota (`ohio_spot_standard` in `ohio-pbox.tf`, shared
with the fcvm runners and the parallel boxes) asks for 2,560 more for them (`app_runner_pool_peak_vcpus`), 5,632 in all,
granted on 2026-12-12; a launch Ohio's quota refuses falls back to us-west-1.
Each refused launch is counted in `GitHubAppRunner/LaunchRefusals` by `Reason`: `spot-quota` (the last region's quota,
so the job waits; alarm `github-app-runner-spot-quota` after ten minutes of it), `fallback-spot-quota` and
`fallback-refused` (a region the launch moved on from), `pool-hosts` and `pool-vcpus` (this backstop).
`github-app-runner-backstop-waiting` fires when this backstop refuses launches while a dolphin job has waited more than
15 minutes, in two five-minute periods of three: a refusal alone is the cap working in a burst (#1257).
`github-app-runner-queue-unread-<label>` fires when no reconcile read a label's queue for 15 minutes: a repo whose scan
fails leaves its label's `OldestQueuedSeconds` unpublished rather than letting its siblings' ages stand for it.
Compare queue age and cap refusals with actual concurrency after migration before resizing. GitHub
can refuse even self-hosted jobs when its organization billing limit trips, as it did in
[the November outage](https://github.com/dolphin-labs-hq/dolphin-labs/issues/1511); the pool does not
change that billing control.

**Images.** Keep the labs, films, and maps AMIs as optional setup accelerators. They contain public
toolchains, browsers, and system packages; they contain no repository checkout, repository credentials
or private build artifacts. GitHub can give the next matching job to any pooled VM, including one
that booted a different repository's AMI. A workflow must install or select its declared tool
versions when they are absent or different. Check Rust and `wasm-bindgen` versions and Playwright
browser revisions before reusing them. Exercise the workflow once on the stock Ubuntu image before
switching any job that might rely on a prebuilt tool.

**Rollout.**

1. Terraform creates `dolphin-linux` for selected private repositories, with public repositories
   disabled. Start with labs, films and maps. Keep the launch gate off until the exact organization,
   group and permitted membership are verified and the owner approves organization
   [**Self-hosted runners: write**](https://docs.github.com/en/rest/actions/self-hosted-runners#create-configuration-for-a-just-in-time-runner-for-an-organization)
   on the dedicated runtime GitHub App (`dolphin-labs-runners`). That permission
   issues credentials for the selected group and lets the controller reconcile its registrations.
   Keep repository Actions reads on repository-scoped tokens, and keep reusable App credentials in
   the controller. A job VM receives only its one-job JIT configuration. On a fresh installation
   or during recovery, keep `enable_dolphin_runner_pool=false` until the runtime App can read
   the expected group and its exact membership using its organization runner grant.
2. Existing `runs-on: [self-hosted, dolphin, s]` selectors (also `l` and `xl`) remain compatible.
   A canary can explicitly select the `dolphin-linux` group with the same labels. Run smoke jobs
   concurrently from two of the selected repositories at a supported size. Check that
   both use ephemeral runners from the group. Match the job's runner name to its EC2 instance
   ID and compare the host's `Repo` tag with the repository that executed the job. A mismatch
   proves cross-repository pickup. Check that a repository outside the group cannot claim a runner
   and that the runners disappear when the queue empties. Only after those checks, add business and cloud as expansion canaries once
   the runtime App can read their Actions jobs. The separate
   `enable_dolphin_runner_pool_expansion` gate adds both webhooks and group memberships.
   Include a job without a repository AMI in that expansion smoke.
3. To roll back, remove explicit group selectors from canary workflows. At a quiet point verify
   that no pooled hosts are pending or running before disabling the pool (or removing an expansion
   repository). Keep the GitHub group and legacy credentials in place while verifying repository
   jobs resume. If the launch gate must be shut during a job, the legacy reaper leaves pooled hosts
   alone so active jobs can finish; check and remove any abandoned group registrations or instances
   after verifying they are idle.

### Virtual runners' keepers (dolphin-labs, off)

`runner-keeper.tf` and `modules/runner-keeper`, behind `runner_keeper_enabled` (off). Two small copies of one program take jobs
with the label `dolphin-virtual` from GitHub, write each down in a table, hand it to a machine and renew it; either may end at any
moment. The program and its image are dolphin-labs' (`dolphin-ci/runner`, dolphin-labs#14605). **Nothing uses them yet.**

- **Where:** the keepers (Fargate Spot, ARM), their table and image in us-east-2, beside the runners. The desk, the logs and the
  alarms in us-west-1, beside the controller, whose runners App registers these runners too.
- **The table has no backups,** and must get none: a table put back would bring ended jobs back as open ones, with their sealed
  messages. When it is lost, the jobs it held end at GitHub 10 minutes after their last renewal.
- **The desk** (`runner-app/keeper_desk.py`) alone holds the App. It gives a keeper one registration for one name, with fixed
  labels, and each minute looks at the table and at GitHub's list of runners.
- **The alarms** (`modules/runner-keeper/alarms.tf`) say in their text what is wrong. `runner-keeper-watch` is the one on the watch
  itself: it counts the watch's good rounds alone, and rings when there is none for 10 minutes or no figure at all.
- **The controller** launches nothing for the label. It counts how long such a job waits (`MacQueuedSeconds`, label set
  `dolphin-virtual`).
- **On:** push an image (dolphin-labs' `runner-keeper-image.yml`, to the repository that the output `runner_keeper_image` names),
  set `runner_keeper` to its digest, the runner's version and the machines, then `runner_keeper_enabled = true`.
  **Off:** the same line, `false`. The jobs on hand are lost after GitHub's 10 minutes; the next go elsewhere by their label.
- **A machine** is made elsewhere; none exists yet. The output `runner_keeper_machine` says what it needs: the security group
  `runner-keeper-machine` beside its own (ssh from the keepers and from nobody else), the tag `runner-keeper-machine` by which a
  keeper may end it, and the public key that its account `keeper` lets in for one command, `supervisor.cjs ask SOCKET`, with no shell
  (dolphin-labs, `dolphin-ci/runner/README.md`, "A machine"). Its id, address and own ssh host key go into `runner_keeper.machines`,
  and a new list is a new start of the two keepers, one after the other. Mark one `leaving = true` first, and take it out of the
  list when no job names it.
- **From machine to machine** (dolphin-labs#14888, off there): a VM goes on elsewhere when its machine is taken back. Each machine
  makes an ssh key for itself when it is set up; the private half stays on it. The public half goes into its entry in
  `runner_keeper.machines` as `move_key`, with `cpu` (moves stay within one kind of processor) and `on_demand`. The output
  `runner_keeper_moves` then says for each machine what it writes down: `authorized_keys` of an account `mover` that owns one folder
  (each neighbour's key, for `move.cjs receive` alone), its neighbours' host keys, and the firewall. Port 22 is open between
  machines in the group `runner-keeper-machine`. A security group cannot tell a machine from its VMs, so the firewall on the machine
  refuses ssh to every account but root, and a job in a VM has no ssh to anywhere. When a machine is gone, take it out of the list
  and write the new lines on the others: until then they still accept its key.
- **Ending a machine:** a keeper looks at it in EC2 first. It ends one that EC2 itself finds unwell, or the one that is silent while
  the others answer, and at most one in each round. Else its jobs wait, and the alarm on what is owed rings after 15 minutes. With a
  single machine in the list nothing else can answer, so only EC2's own finding ends it.
- **Cost:** about $14 a month on, and what the jobs write; the sum is in the head of `runner-keeper.tf`. Off: cents.

### Mac pool metrics (#1270)

The Macs are the organization's self-hosted runners; this controller does not launch them, but its reconcile measures
them in `GitHubAppRunner` (us-west-1):

- `MacQueuedSeconds` {`LabelSet`}: the oldest queued Mac job the dolphin repos' queue scan found, by the labels it asks
  for less `self-hosted`, `macOS`, `ARM64` and `X64` (`ios-pool`, `ios-pool+ios-simulator`, `bare-metal+ios-pool`, which
  read 0 when nothing waits; at most ten sets a round, the rest as `other`). The scan reads part of a long queue each round,
  as for `OldestQueuedSeconds`.
- `MacRunnerOnline` and `MacRunnerBusy` {`Runner`}: 1 or 0 for each Mac runner, from the organization's runner list,
  read once a round with the pool's own token. `MacRunners` {`State`: `online`, `busy`, `offline`} counts them.
- `MacRunnerOfflineDrop` and `MacRunnerBusyDrop` {`Runner`}: emitted (`1`) on each `online -> offline` transition
  against the previous round's state in `github-app-runner-budget` (`mac/runners`; #1768), with `MacRunnerBusyDrop`
  set only when the runner was busy running a job. `github-mac-runner-flapping-<runner>` alarms at 3+ distinct 15-minute
  windows with an offline drop in 24h and `github-mac-runner-busy-drop-<runner>` alarms at 2+ distinct 15-minute
  windows with a mid-job drop in 24h
  (routing to `cost-alerts` and `dolphin-alerts`). Use `scripts/macrun-setup.sh <unit> <ssh-dest> --hw-check` (also run
  during `--verify` / `--promote`) to inspect abrupt reboots, `AppleSPMIPMU` under-voltage faults, kernel panics, and
  thermal throttling on MacRun hosts.

The dev boxes may read metrics (`applied-status.tf`, `ReadMetrics`), so "all busy" and "one offline" can be told apart:

```sh
aws cloudwatch get-metric-statistics --region us-west-1 --namespace GitHubAppRunner --metric-name MacRunners \
  --dimensions Name=State,Value=offline --start-time "$(date -u -d '1 hour ago' +%FT%TZ)" --end-time "$(date -u +%FT%TZ)" \
  --period 300 --statistics Maximum --query 'sort_by(Datapoints,&Timestamp)[].[Timestamp,Maximum]' --output text
```

### Mac CI runner labels for WebKit

WebKit's GPU process hangs at start in the Mac CI VMs (VideoToolbox's paravirtualization set-up), so a job that needs a
live WebKit page asks for `[self-hosted, macOS, bare-metal]`. `bare-metal` is on the Mac runners that are not virtual
machines and on nothing else: today `macrun-unit-06` and `macrun-unit-17`. `scripts/bare-metal-runners.sh` keeps it there (an org-admin gh
login; `--dry-run` shows what it would change), and refuses a holder that carries `tart-vm`, the label
`scripts/mac-vm-setup.sh` gives every VM runner it registers. A new bare-metal Mac joins the script's `HOLDERS`.

To onboard a new rented MacRun unit safely without breaking simulator jobs (#1466, #1468), run
`scripts/macrun-setup.sh macrun-unit-NN runner@<tailscale-ip>`:

1. `--provision` installs the pool's Homebrew toolchain (`python@3.12`, `node@22`, `pnpm`, `scons`, `awscli`, `ffmpeg`,
   `xcodegen`, `cocoapods`, `fastlane`, `sdl2-compat`, `sdl3`), pinned `rustup` + Rust `1.99.1` and Apple/wasm targets,
   and the `iOS 26.5` simulator runtime, and writes `~/actions-runner/.env` and `.path`.
2. `--install-fseventsd-guard` installs `/usr/local/libexec/fseventsd-guard.sh` (`scripts/macrun-fseventsd-guard.sh`)
   and `/Library/LaunchDaemons/com.dolphinlabs.fseventsd-guard.plist` (every 30 min as root), which restarts
   `fseventsd` whenever its resident or compressed memory reaches 512 MiB (#1725: a 22-day `fseventsd` leak on
   `macrun-unit-06` consumed ~19 GiB and starved parallel iOS Simulators).
3. `--disable-spotlight` places `~/actions-runner/_work/.metadata_never_index` as `runner` and disables Spotlight
   indexing and activity on `/System/Volumes/Data` via `mdutil` as root (#1788: `mds` and `mds_stores` indexed runner
   checkouts and burned ~23 CPU-hours on `macrun-unit-06`).
4. `--verify` tests the toolchain under the runner service's exact `.path` (`env -i`), requires the Xcode that
   dolphin-labs' workflows pin (27.2, 27B52) to be the selected one, creates and boots a throwaway
   `iOS 26.5` simulator, plays a CoreAudio test, checks free disk (`>= 50 GiB`), confirms zero code-signing identities,
   confirms `fseventsd-guard` is installed, valid (`plutil -lint`), and loaded in `launchd`, confirms Spotlight indexing
   is disabled on `/System/Volumes/Data` with `~/actions-runner/_work/.metadata_never_index`, and runs `--hw-check`.
   (Running with no mode flag runs `--provision`, `--install-fseventsd-guard`, `--disable-spotlight`, and `--verify` in
   order.)
5. `--register` runs `--verify` first and registers the runner in **staged** mode with only its unit label
   (`macrun-unit-NN`), so it cannot pull queued CI jobs until targeted smoke jobs pass.
6. `--promote` re-runs `--verify`, checks the runner is `online`, and adds `ios-pool`, `ios-queue`, `ios-simulator`, `ios-fast`,
   `ios-audio`, and `bare-metal`; then add the unit to `runner-app.tf`, `scripts/simulator-listeners.sh`, and
   `scripts/bare-metal-runners.sh`.

### `ejc3/imagine`

Imagine (`ejc3/imagine`: Rust built to WebAssembly and to a NIF, an Elixir server, a Next.js app tested in Chromium,
a container image) was added on 2026-10-15, when its GitHub-hosted minutes, about 16,700 a week, had Actions refusing its
jobs for billing. It has the same owner as `ejc3/fcvm`, so its separation from fcvm's metal rests on the repository,
never the owner:

- **Registration.** Its controller asks `POST /repos/ejc3/imagine/actions/runners/registration-token` with Imagine's own
  token, and its hosts run `config.sh --url https://github.com/ejc3/imagine`. A repository-level runner is never given
  another repository's job, whatever labels either asks for.
- **Labels and routing.** The front sends `ejc3/fcvm` to the metal webhook unchanged and `ejc3/imagine` here, by the full
  repository name. A job is served only if every label is in Imagine's set, so fcvm's `ARM64`/`X64` jobs never match.
- **Webhook.** `github_repository_webhook.runner_app_imagine`, made as the administration GitHub App's `ejc3`
  installation (`github-app/aws-admin`), the same way as the dolphin-labs-hq hooks. Not the default `ejc3` provider:
  `github-webhook-admin-pat` is limited to `ejc3/fcvm`, and must stay so.
- **Gate.** `imagine_token_ready` (starts false) keeps the token read, the controller entry, the hook and the daily alarm
  out of every plan until `github-runner/repo-pat/ejc3/imagine` has a value. Set its default to true in a commit, never
  with `-var`.
- **Cap and cost.** Its [budget bucket](#budget-buckets), `imagine`, $50 a day: 512 vCPUs and 64 hosts while it is
  healthy, 8 hosts and 72 vCPUs while it is throttled. One CI run asks for four `s` and one `l` (64 vCPUs), so a full
  bucket runs eight at once and a throttled one about one. Before the bucket it was capped at 192 vCPUs and 24 hosts,
  and before that at 8 hosts,
  which held a second run's jobs for 5 to 11 minutes. Its own `too-many-app-runners-imagine`,
  `too-many-app-runner-vcpus-imagine`, `imagine-runner-hours-daily` and the budget alarms.
- **What the stock image lacks.** Bootstrap installs only the runner, build tools, git, curl, jq, zip and passwordless
  sudo. Imagine's workflow brings the rest per job: Erlang/OTP and Elixir through `erlef/setup-beam` (which, on a
  self-hosted runner, needs `ImageOS=ubuntu24` in the job's environment; hosted images set it), rustup itself (the
  stock image has none; the existing `rustup toolchain install` then reads `rust-toolchain.toml`), Node and pnpm through
  their setup actions, Chromium's libraries through `playwright install --with-deps` (apt through sudo), and a container
  engine for `make e2e-image` (`docker.io` and `docker-buildx`, or `podman`, from apt). `actions/cache` and
  `Swatinem/rust-cache` work unchanged. A prebuilt image with all of these, `imagine-runner`, is built weekly
  ([Prebuilt images](#prebuilt-images)), and Imagine boots it (`image = "imagine-runner"` in its entry).
- **arm64.** Imagine's `deploy` job builds the arm64 image its Fargate service runs, on GitHub's `ubuntu-24.04-arm`. These
  pools are x86 only, so that job stays there. It runs only on pushes to main, and skips the build when the backend did not change.

### `ejc3/constellation`

constellation (`ejc3/constellation`, private: Rust crates and services, TypeScript packages and a Next.js app, Terraform,
and Swift built on macOS) was added on 2026-11-01 so that its Rust suite (cargo-nextest) runs in parallel on many cores.
It is served exactly as Imagine is, and is separated from `ejc3/fcvm` and `ejc3/imagine` the same way: by repository.

- **Registration, labels and routing.** Its hosts register to `https://github.com/ejc3/constellation` only, with a token
  asked of `POST /repos/ejc3/constellation/actions/runners/registration-token`; the front routes `ejc3/constellation` here
  by its full name; a job is served only if every label is in `{self-hosted, linux, x64, constellation, <one size>}`.
  Its jobs ask for `runs-on: [self-hosted, constellation, xl]` (the Rust suite: c7a.16xlarge, 64 vCPUs) or `l` (32) or
  `s` (8).
- **Webhook.** `github_repository_webhook.runner_app_constellation`, made as the administration GitHub App's `ejc3`
  installation (all of ejc3's repositories, `repository_hooks` write) through `github.agents_md`, as Imagine's is. No
  owner step.
- **Gate.** `constellation_token_ready` (starts false) keeps the token read, the controller entry, the hook, the budget
  bucket and the alarms out of every plan until `github-runner/repo-pat/ejc3/constellation` has a value. Set its default
  to true in a commit, never with `-var`.
- **Cap and cost.** Its own [budget bucket](#budget-buckets), `constellation`, $50 a day: 512 vCPUs and 64 hosts while it
  is healthy (8 `xl` at once), 4 hosts and 74 vCPUs while it is throttled (one `xl`, or two `l`, at a time). A Rust job on
  `xl` costs $1.74 an hour at the bucket's constants, so a full bucket ($100) pays for about 57 `xl`-hours, and a day's
  refill for about 29. Alarms: `too-many-app-runners-constellation`, `too-many-app-runner-vcpus-constellation` and the
  bucket's `github-app-runner-budget-throttled-constellation` and `-weekly-constellation`. No daily backstop like
  `imagine-runner-hours-daily`: that alarm predates the buckets, and the weekly alarm watches the same spend.
- **Image: Canonical's, no prebuilt image.** Bootstrap gives build-essential (the `cc` linker Rust needs; the workspace's
  only native dependency is `ring`, which needs nothing more), git, curl, jq, zip and passwordless sudo. The jobs bring the
  rest with the setup actions they already use: `dtolnay/rust-toolchain` installs rustup when it is missing,
  `Swatinem/rust-cache` works unchanged, cargo-nextest comes as a prebuilt binary (`taiki-e/install-action`), and
  `actions/setup-node`, `pnpm/action-setup` and `hashicorp/setup-terraform` bring Node, pnpm and Terraform. `sudo apt-get`
  works. There is no Docker, so a job with `services:` (the Postgres e2e jobs) stays on GitHub's runners unless Docker
  is installed during runner bootstrap or included in a prebuilt image before the job starts. A prebuilt
  `constellation-runner` image ([Prebuilt images](#prebuilt-images)) is the next step only if the measured setup time on
  these hosts is worth it, as it was for Imagine.
- **Token.** The repo's own PAT (`github-runner/repo-pat/ejc3/constellation`): fine-grained, resource owner `ejc3`, only
  `ejc3/constellation`, Administration read and write, Actions read-only. It is in `runner_app_github_app_repos`, so it
  takes the runners app's token instead once the app has an `ejc3` installation selecting only `imagine` and
  `constellation`. That needs the app made public first (it is private to `dolphin-labs-hq`, above). Making it public lets
  any account install it; the controller mints only from the installation ids in `github-app/runners`, and refuses one
  that covers anything outside `APP_INSTALLATION_REPOS` (`check_installation_scope`).
- **Must stay private** while these runners serve it, like every Pattern C repo (Threat model, below).
- **macOS.** The `swift` job runs on GitHub's `macos-15`; these pools are x86 Linux only.

### Nested-virtualization lane (dolphin-labs)

`[self-hosted, dolphin, nested]` is a virtual machine with `/dev/kvm`, for jobs that start inside a warm fcvm VM
(dolphin-labs#13147). `var.dolphin_nested_kvm_max_runners` (default 4, at most 4) turns it on; at 0 no job with that label
is served.

- **Hosts:** `c8id`, `m8id` or `r8id.8xlarge` (32 vCPU, local NVMe for fcvm's btrfs store), spot, Ohio only, one
  processor generation because a snapshot restores only where it was made. The launch sets
  `CpuOptions.NestedVirtualization=enabled`; no other launch passes `CpuOptions`. AWS's user guide lists these types
  (also 7th-generation Intel without NVMe); its EC2 API reference still says 8th generation `c8i`, `m8i`, `r8i` and flex
  only. The first launch settles it: a refusal is raised and alarmed like any other.
- **Registration:** the organization pool's single-use JIT configuration, as other dolphin hosts.
- **Host setup:** the KVM lane's (`bootstrap.sh`): `/dev/kvm` for the `kvm` group, sysctls, btrfs on NVMe, tmpfs, cgroup
  slice. In addition an nftables rule refuses the `runner` user, and anything forwarded, the instance metadata service;
  a host that cannot set it does not register.
- **Warm VM snapshots:** the jobs' user therefore has no AWS credentials, and a pull request's job may not have
  `id-token: write`. So before the host registers, root reads each `vm/SUITE/latest.json` of the CI store
  (`dolphin-labs-ci-store.tf`), `{"manifest": KEY, "data": KEY}`, and leaves `SUITE.json`, `{"manifest": URL, "data":
  URL}`, in the directory that jobs find in `FCVM_SNAPSHOT_URLS_DIR`, for `fcvm snapshot run --from`. Only `runner` can
  read it. The addresses last three hours, as long as a host may live. No snapshot, or no answer from the store: no
  file, a line in the host's log, and the host registers as ever. `runner-app/vm_snapshot_urls.py` does this for any
  host that needs it.
- **Image:** `dolphin-labs-nested-runner` (x86_64 fcvm, agent and guest kernel). Without one the host boots Canonical's
  Ubuntu and the job builds fcvm itself. It has none of the `dolphin-labs-runner` toolchains, so a job that falls back
  to testing on the host installs them with its setup steps.
- **Turn off:** set the variable to 0.

### Unprivileged user namespaces

Every app runner host (`runner-app/bootstrap.sh`, on each boot) and every autoscaled runner (`runner-autoscale.tf`)
sets `kernel.apparmor_restrict_unprivileged_userns=0`, which Ubuntu 24.04 sets to 1. dolphin-labs' Buck2 checks run
each test in a work tree with web's `node_modules` bind-mounted read-only inside a user namespace; refused one, each
check copies the 1.3 GB tree instead. Measured on a check box without namespaces: 1,707 s for 100 Jest suites copied,
67 s with the tree linked (dolphin-labs#7230). It is a kernel setting, so the boot sets it; an image cannot carry it.

### Prebuilt images

Until 2026-10-17 Canonical's Ubuntu 24.04 was the only image this controller could launch. The owner widened that rule for
this alone ("Yes, custom runner") after measuring what a stock boot costs Imagine: 53-59 s from boot to job start (apt,
build tools, the 180 MB runner), then about 30 s of setup in every job and about 80 s in e2e (pkg-config 3.5 s; the Rust
toolchain and wasm32 target 8-12 s; Node 22 and the pnpm store about 7 s; OTP 29.1.1 and Elixir 1.20.4 4-9 s; in e2e,
Playwright's Chromium libraries 17-21 s and docker.io, buildx and the libSQL image about 20 s). `runner-app-image.tf`
builds images of everything a repo's jobs install, and a repo opts in by naming one.

- **The rule, widened only this far.** `github-app-runner-lambda` may launch an image only if Canonical owns it
  (`LaunchCanonicalImagesOnly`, as before) or this account owns it **and** it carries `Purpose=github-app-runner-image`
  (`LaunchPrebuiltRunnerImages`), the tag only the pipeline's own role may put on, at `CreateImage`. Not fcvm's
  `Purpose=github-runner` images, which fcvm's launcher and the Ohio replicator pick by that tag, and no image of any
  other account. The controller asks for the newest available image matching the lane's architecture, image name and
  `Repo`, and checks owner, architecture and tags itself as well; a plan refuses an `image` built for another repo.
- **Copied to every app runner region.** Images are built in us-west-1 only. On every 5-minute step the pipeline copies
  the newest available build of each name to each other region of `runner_app_regions` that has no copy of it, pending
  or available (`COPY_REGIONS`; `CopyImage` with the source's `Purpose`, `Image` and `Repo` tags on the image and its
  snapshots, plus `SourceImageId`), and keeps each region's newest three as it does here. A copy that ends failed fails
  the run (`github-app-runner-image-errors`) and is made again; meanwhile that region is skipped for the repo. Its
  grants: `CopyImage` and tag-on-create only into the copy regions and only with `Purpose=github-app-runner-image` in
  the request; the source side only for this account's own images and snapshots that carry that tag; deregister and delete only by that tag. fcvm's
  images stay `ami-replicator`'s (`ohio.tf`), which only copies.
- **Never wrong, only slower.** A repo without `image` launches Canonical's image, unchanged. An opted-in repo with no
  such image in any region, or whose images cannot be listed, launches Canonical's too, with a log line saying so. On a prebuilt image
  the bootstrap skips what is there (the packages, the runner of its exact pinned version) and installs anything else as
  on a stock host; the jobs' own setup steps still install any toolchain that is missing or of another version.
- **Dolphin's ARM64 KVM image.** The weekly build of `dolphin-labs-fcvm-runner` uses an on-demand ARM64 builder.
  Its kernel, fcvm source commit and Rust toolchain match Dolphin's `build/fcvm/layers.json`. The builder checks
  the kernel and rustup installer digests, installs fcvm and the static fc-agent, and stages the runner bundle.
  Each new KVM host copies these assets onto its local NVMe Btrfs volume and runs fcvm setup before registration.
  Check the first build's `BuildStatus=complete`, the available source AMI and its Ohio copy. The first real
  KVM job should name that AMI and complete Dolphin's `build/fcvm_setup_host.sh` without compiling or fetching
  the pinned binaries. Measure the job step and the time from instance launch to registration.
- **What is in `imagine-runner`.** Everything bootstrap installs, by bootstrap itself (`GITHUB_APP_RUNNER_PREPARE_ONLY=1`,
  which stops before registration), so the runner is bootstrap's pin, refreshed at every build; then
  `runner-app/images/imagine-runner.sh`: pkg-config, docker.io and docker-buildx (the runner in the docker group), rustup
  in the runner's home with the pinned toolchain, rustfmt, clippy and `wasm32-unknown-unknown`, Node at the version
  ejc3/imagine's setup action pins (checked against nodejs.org's SHASUMS256) and pnpm in `/opt/node`, OTP and Elixir from builds.hex.pm (checked against the listing's
  sha256) in the tool cache exactly where `erlef/setup-beam` caches them, Playwright's Chromium system libraries, and the
  libSQL server image. `~/.cargo/bin` and `/opt/node/bin` go first on every job's `PATH`: bootstrap puts them, from
  `/etc/github-app-runner/path`, before the `PATH` config.sh saw and writes that into the runner's `.env`, which the
  listener `run.sh` starts reads. (The runner's `.path` is read only by the service script `runsvc.sh`, which these
  hosts do not use, so a `PATH` in `.path` alone never reached a job.) The pins are one `versions` block in `runner-app-image.tf`; they must
  match ejc3/imagine's `rust-toolchain.toml`, its CI workflow and `web/package.json`, and are not read from that
  repository, which is private.
- **The Node web images.** `dolphin-labs-runner`, `dolphin-films-runner`, `dolphin-maps-runner` and
  `colton-games-runner`, one per repo (an image carries its repo's tag), all from `runner-app/images/node-web-runner.sh`
  with each repo's pins: the newest Node of its major (checked against nodejs.org's SHASUMS256) and the newest build of
  each Python minor from actions/python-versions (installed by that build's own `setup.sh`), both in the tool cache where
  `actions/setup-node` and `actions/setup-python` look before they download; Playwright's system libraries and its
  browsers in the runner's `~/.cache/ms-playwright` for the version in the repo's lockfile; any packages a job
  `apt-get install`s (colton-games: PostgreSQL 16); and, where an image pins `RUST_TOOLCHAIN` (dolphin-maps, dolphin-labs), rustup in
  the runner's home with that toolchain, its components and targets, and `wasm-bindgen-cli` where it pins `WASM_BINDGEN_VERSION`,
  with `~/.cargo/bin` first on every job's `PATH` (as in `imagine-runner`); and, where an image pins `SWIFT_VERSION`
  with `SWIFT_SHA256` (dolphin-maps), swift.org's x86_64 Ubuntu toolchain of that release, checked against the hash, in
  `/opt/swift-<version>` with its `usr/bin` on every job's `PATH`. Every Node web image also puts `/opt/git-retry` there, a `git`
  ahead of `/usr/bin/git`: for `fetch` and `checkout` it sets git's low-speed limit (under 1000 bytes/s for 30 s ends the
  transfer) and tries a stalled command up to three times, saying `git-retry:` in the job's log; every other command
  (`clone`, `pull`, `submodule`, `push` among them) runs as it is. Nothing else goes on `PATH`: the setup steps put the
  tool-cache copies there. Each repo boots its image (`image = "<name>"` in its entry); the first builds
  were on 2026-10-17.
- **The pipeline.** Lambda `github-app-runner-image` (`runner-app/image_builder.py`), the shape of fcvm's builder
  (Pattern A) without a GitHub identity: weekly (Monday 09:00 UTC, `{"build": true}`) and on demand it launches one
  on-demand `github-app-runner-image-builder` host from Canonical's image into the runner subnets with
  `github-app-runner-sg`; the host provisions itself, tags itself `BuildStatus=complete` (its role's only permission) and
  powers off. Every 5 minutes the function images a stopped, complete builder, terminates it once the image is
  available, keeps the newest 3 images of each name and deregisters the rest with their snapshots. A builder that stops
  without completing, runs past 60 minutes, or whose image fails is terminated after its console (the end of its build
  log) is printed to the function's log, and `github-app-runner-image-errors` fires. On demand:
  `aws lambda invoke --function-name github-app-runner-image --cli-binary-format raw-in-base64-out --payload '{"build": ["imagine-runner"]}' /dev/stdout`.
- **Cost.** About 15 GB of snapshot per image, three kept (about $2.25 a month), and a 20-30 minute weekly build on one
  on-demand c7a.2xlarge (under $1 a month): about $2-3 a month.
- **Lazy loading.** A volume restored from a snapshot fetches each block from S3 on its first read, so the first `cargo`,
  `beam` or Chromium start on a fresh host is slower than on Canonical's image, and some of the saving may go. Fast
  Snapshot Restore would remove that at about $540 a month per AZ, and is not enabled. The rollout measures it instead:
  apply 1 created the pipeline and built one image while Imagine stayed on Canonical's; apply 2 set Imagine's
  `image = "imagine-runner"` (a separate one-line change). Imagine's per-step times are then compared with the Canonical
  baseline above. Expected: about 20 s per small job and 65 s per e2e job, plus part of the 55 s boot, less what lazy
  loading takes back, and less the steps below that download anyway (Node, pnpm and OTP: roughly 5-10 s of it).
- **What Imagine's setup takes from the image.** Its setup action uses what is installed at the version it asks for:
  Node at its pin (`NODE_VERSION` here must be that pin), pnpm at `web/package.json`'s `packageManager`, OTP and Elixir
  from the tool cache in setup-beam's layout (set up by the action itself: setup-beam caches OTP under the version
  `ubuntu-24.04/OTP-<v>`, which `@actions/tool-cache`'s `find` cannot match, so setup-beam never finds it), and buildx
  0.25.0 or later. Node, pnpm and rustup are found through the job's `PATH`, above.

## Controller-first credential migration

The controller can classify both legacy PAT-reading user data and the instance-bound
bootstrap now published by this source. During the original migration, controller
deployment preceded bootstrap publication; the PAT grant and broad runner SSM attachment
remained until real CI acceptance and old-boot drain. This source contains the later
[gated IAM cutoff](#runner-iam-cutoff), so do not republish a legacy PAT-reading document.
The independent `iam:PassRole` escalation is closed: fcvm's controller may pass only
`github-runner-instance-role`, and Pattern C's only `github-app-runner-instance-role` (dolphin-labs' hosts `github-app-runner-dolphin-labs-role`), each
only to EC2. Explicit denies protect against another policy allowing any other role or
service.

The launcher classifies the exact document fetched from SSM before allocating an
instance. Old scripts mint no unused bootstrap credential. For a broker script, it
first obtains a short-lived GitHub registration token, then launches one instance,
then creates `/github-runner/bootstrap/<instance-id>` as a SecureString with the
matching `InstanceArn`, `Role=github-runner`, and GitHub's `CredentialExpiresAt`.
The reusable PAT never enters user data or the job-host credential. Invalid documents
or unusable tokens refuse before launch. If publication fails after EC2 accepted a
launch, the controller attempts to terminate that exact instance and delete any
partially published parameter; it does not fall through to another instance type.

Future launches also receive IMDSv2-only metadata, encrypted disposable roots, and
runner-tagged volumes/ENIs so the later least-privilege launch policy can identify all
created resources. Instance-initiated shutdown terminates these disposable instances;
the later ephemeral bootstrap will use that after its single job. This stage changes
no existing instance, disk, runner registration, or service.

An instance can lose Spot capacity or fail early in cloud-init without ever consuming
its credential. The existing five-minute cleanup Lambda therefore scans **metadata
only**, verifies an exact instance-shaped name and matching controller tags, and deletes
only credentials whose recorded GitHub expiry has passed. It reads no token value,
does not infer expiry from an EC2 lookup failure, and ignores non-credential IAM canaries.
Missing/malformed provenance is held; read/parse/delete failures are logged. Each poll admits
at most two pages of 50 records and ten seconds of new cleanup requests; the dedicated
client uses two-second connect/read timeouts without retries. In-flight requests may
finish after that admission budget. Every instance's hard-ceiling pass finishes before
this optional I/O; cleanup failures do not suppress lease handling or queue retries.
The `runner_bootstrap_cleanup` log and invocation result report deleted names, errors,
and scan truncation. This bounded scan is not a guaranteed AWS deletion deadline:
repeated truncation or unprovable records require investigation. It never deletes a
record merely to make progress past that bound.

Deployment order remains controller and additive grant first, broker user data second,
then a real trusted CI registration/job acceptance and old-boot drain, and only then
retirement of the old runner PAT/SSM grant and broad controller launch permissions.
Keep a fresh reviewed plan between those gates. A token broker cannot be proved by an
IAM-only fixture check or by an additive apply that still serves the old script.

### Instance-bound bootstrap, one registration per job

New user data fetches only `/github-runner/bootstrap/<its-instance-id>`, with no PAT
fallback. It admits credential polling for at most three minutes and 36 attempts;
each AWS command has a twelve-second timeout (plus at most two seconds to kill a stuck
process), so an in-flight request may finish after the polling admission deadline.
It preserves the existing NVMe/IPv6 gates, validates GitHub's exact `.runner` identity,
and conditionally claims the same instance-ARN DynamoDB row before starting any service.

Bootstrap downloads runner `2.338.2` and verifies its architecture-specific SHA-256
against the [official release asset digests](https://github.com/actions/runner/releases/tag/v2.338.2)
before extraction. A failed download or checksum never reaches registration.
Registration uses `--ephemeral --disableupdate`, so automatic updates cannot replace the
verified wrapper. The credential is unset from the shell and its SSM
parameter must be successfully deleted before service installation/start; an uncertain
delete never starts a job. The service drop-in disables systemd restarts, bounds unknown
GitHub service-wrapper failures, and runs `fcvm-runner-job after` on service exit, which
starts the next-job unit only after `SERVICE_RESULT=success` and otherwise requests poweroff.
The controller's instance-initiated shutdown setting turns poweroff into termination. Any
failure in the registration tail, at boot or for a next job, attempts bounded credential
deletion and requests poweroff; earlier
NVMe/IPv6/download failures retain the controller's existing startup/lease reaping.
Controller cleanup remains the fallback if a shutdown request fails.

Verified against released runner `v2.338.2`, source commit
[`d1eb12d`](https://github.com/actions/runner/tree/d1eb12d4b115c301201de27d667284e1a80f2ab5):
[`Runner.cs`](https://github.com/actions/runner/blob/d1eb12d4b115c301201de27d667284e1a80f2ab5/src/Runner.Listener/Runner.cs#L602)
returns success after an ephemeral job, and
[`RunnerService.js`](https://github.com/actions/runner/blob/d1eb12d4b115c301201de27d667284e1a80f2ab5/src/Misc/layoutbin/RunnerService.js#L83)
stops on that exit. The environment setting stops unknown/signal exits after one
failure; known retry/update exits remain capped at ten consecutive attempts. The
standard `runsvc.sh` waits for that wrapper, allowing systemd's post-stop hook to run.

This is a reviewed update cadence, not a permanent version freeze. GitHub's
[runner update policy](https://docs.github.com/en/actions/reference/runners/self-hosted-runners#runner-software-updates-on-self-hosted-runners)
requires an upgrade within 30 days of any new release (including patch releases),
and can stop assigning jobs immediately for a required critical security update.
Monitor `actions/runner` releases. Before that deadline, update `RUNNER_VERSION` and
both official Linux asset digests together, verify the downloaded packages, rerun the
released wrapper's success/known-retry/unknown/signal exit tests and the offline bootstrap
suite, then review and Terraform-publish the new user data. Verify one trusted job and
its termination before considering the bump accepted. Release rollout is progressive;
also confirm the selected version is supported for `ejc3/fcvm`. Never bypass a checksum
or re-enable automatic updates to work around an unreviewed wrapper change.

The `Runner Release Freshness` workflow checks this source pin daily at 09:17 UTC,
only on `ejc3/aws` main, using a GitHub-hosted runner and the anonymous public release
API. Its checkout token is read-only and not persisted; it has no repository secrets,
AWS credentials, OIDC, PR trigger, or auto-upgrade/deploy step. A newer stable release
immediately fails the run with the first missed release's 30-day deadline and the
update procedure; malformed/unavailable/truncated history also fails visibly.
Failures use normal GitHub Actions notifications, whose delivery depends on the
operator's notification settings. This is a reminder, not guaranteed paging or a
substitute for critical-release monitoring: [scheduled runs can be delayed or dropped,
and public-repository inactivity can disable schedules](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule).
Check that the scheduled run stays enabled and recent. The check only reads git/public
releases, not deployed SSM, so a committed but unapplied pin still needs the deployment
and trusted-job acceptance above.

The bootstrap-only stage does not remove the old PAT permission: a job host can still
read that PAT until the separate IAM cutoff. Require a real trusted registration/job that proves
own-credential deletion, single-job exit, and EC2 termination, then verify old boots are
drained before removing the legacy grants. Retest the non-secret IAM canaries afterward.

### Runner IAM cutoff

The September 8 trusted broker acceptance succeeded: run `34266873459`, job
`102198382569`, instance `i-006e107132a388a2e`; its own credential was deleted before
job startup, the job succeeded, and instance-initiated shutdown terminated the host.
This historical result is not a fresh drain check or post-cutoff acceptance. The
September 12 fixture stage must be deployed and pass its before check separately.
This cutoff source preserves those temporary fixtures, the retired CI identities,
and current account controls; merging it is not proof of live deployment.

Do not deploy this stage before the broker bootstrap has passed a real trusted job,
its own credential deletion, service exit/EC2 termination, and the old-boot drain.
The unchanged instance-bound producer still grants only its source-instance SSM
credential and DynamoDB claim. The replacement runner policy explicitly denies every
non-bootstrap parameter read, plus all batch, history, and recursive-path reads.
These denies remain effective under an accidentally restored broad SSM Allow. Denying
only the PAT ARN is insufficient: [an ancestor recursive path can expose a denied child](https://docs.aws.amazon.com/systems-manager/latest/userguide/parameter-store-setting-up.html).
Bootstrap needs only the current value of its own parameter, never those bulk APIs.
SSM agent/session actions remain through `dev-ssm-managed-instance`; Terraform establishes
the denies first, creates this attachment before destroying the broad Core attachment,
and does not change the role/profile or the bootstrap/DynamoDB producer.

The controller's EC2 grants now require the own-account `Purpose=github-runner` images
already selected by its code, exact runner subnets/security group/keypair/profile, IMDSv2,
encrypted volumes, and `Role=github-runner` tags on every new instance, volume and ENI.
Tag-on-create is constrained by [EC2's service-supplied creation context](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/supported-iam-actions-tagging.html).
Outside launch, only the existing runner lease/health keys can change. An explicit deny
rejects every other tag key, including case variants of ownership tags, even under an
additive broad tag Allow. This prevents adopting an arbitrary dev/admin host or AMI.
Termination is limited to `Role=github-runner` instances and the existing cleanup
exception `Name=ami-builder-temp`; the controller cannot assign that Name to an existing
host. The runner role's IPv6 assignment is limited to tagged runner ENIs in its subnets.

Offline guards and rendered-policy IAM simulations are review evidence, not a real EC2
launch/SSM-agent test. Require the after-cutoff canaries (own read succeeds; peer single
and batch reads fail; simulated PAT access is explicitly denied), then another trusted
broker job to exercise the narrowed launch, IPv6, registration and teardown permissions.
The same before/after checker also makes strongly consistent DynamoDB `GetItem` calls
for only the two verified canary instance-ARN keys. It first requires both keys to be
absent, then requires each own-key read to succeed without an item and each peer-key
read to return `AccessDenied`. No `PutItem`, `DeleteItem`, scan, or real runner-record
read is performed; successful reads do not replace the real broker's write/claim gate.
Keep controller EC2 narrowing separate from PAT retirement if live launch acceptance
cannot establish that every boot uses the atomic tag protocol; never widen permissions
to work around an unverified launch failure. Remove the temporary fixtures through their
reviewed Terraform removal plan after both acceptance stages pass.

## What crosses the boundary (secrets inventory)

| Secret | Where it lives | Direction | Who reads it | Set / rotated by |
|--|--|--|--|--|
| **GitHub PAT** | `/github-runner/pat`, SSM `SecureString` | GitHub-issued, stored in AWS | `github-runner-lambda-role` after the gated IAM cutoff; legacy job-host access is removed in that stage | populated out of band; refresh can persist it in protected TF state despite `ignore_changes = [value]` |
| **Webhook HMAC** | `random_password.github_webhook` → Lambda env `WEBHOOK_SECRET` *and* the GitHub hook's `configuration.secret` | shared, both sides | the webhook Lambda; GitHub signs with it | Terraform generates it; both sides written in one apply. Rotate with `terraform apply -replace='random_password.github_webhook[0]'` |
| **Registration token** | controller-created instance-bound SSM parameter, deleted before job startup | GitHub-issued, short-lived | the controller that created it and that booting instance (`github-runner-instance-role` for fcvm, `github-app-runner-instance-role` for Pattern C, `github-app-runner-dolphin-labs-role` for dolphin-labs' hosts there) | GitHub API, ~1h lifetime; controller removes expired leftovers |
| **OIDC federation** | no secret — thumbprint pinned on the provider | GitHub asserts, AWS verifies | n/a | exact owner-approved environment trust on `github-actions-ami-builder` |
| **`dev_to_runner` SSH key** | private in SSM `SecureString` `/dev-servers/runner-ssh-key`, public baked into runner `authorized_keys` | AWS-internal (dev box → runner) | dev-server role fetches the private key | TF-generated `tls_private_key` (ED25519) |
| **`fcvm-ec2` keypair** | EC2 keypair `fcvm-ec2` (launch `KeyName`); public key baked into runner `authorized_keys` | AWS-internal (operator → runner) | whoever holds `~/.ssh/fcvm-ec2` (the jumpbox operator) | manual EC2 keypair, never rotated |
| **Webhook admin PAT** | `github-webhook-admin-pat`, Secrets Manager `us-west-1` | GitHub-issued, stored in AWS | the `integrations/github` provider only — no instance role can read it | manual; fine-grained PAT, one permission: `Webhooks: Read and write` on `ejc3/fcvm` |
| **Per-repo controller PATs** | `github-runner/repo-pat/<owner>/<repo>`, Secrets Manager `us-west-1`, container only (`runner-repos.tf`) | GitHub-issued, stored in AWS | `github-app-runner-lambda` (Pattern C's controller) and administration only (resource policy; fcvm's metal controller, `github-runner-lambda-role`, never reads them); runner instances have no Secrets Manager access | manual, by each repo's owner; fine-grained, one repo, `Administration` + `Webhooks` read-write, `Actions` read-only (queued runs and jobs); `ejc3/imagine`'s and `ejc3/constellation`'s need no `Webhooks`, their hooks are the administration app's. Never in TF state: Terraform manages no version |

The one credential GitHub itself holds for Pattern B is the webhook HMAC. Everything else is
either federated (Pattern A) or stored AWS-side and read through IAM.

**Seven GitHub PATs, one job each, deliberately not interchangeable.** `github-pat-ejc3`
clones private repos from dev boxes, `/github-runner/pat` registers and reaps runners,
`github-webhook-admin-pat` owns the webhook, `games/colton-games-read` (owned by
CoderColton, Contents read-only on `colton-games`, readable only by administration and the
`games-mp-poller` Lambda) lets games multiplayer read branch heads and download each new commit
to build, and the three
`github-runner/repo-pat/*` tokens (one per repo, each owned by that repo's owner) register
runners and own the hook for `CoderColton/colton-games`, `dolphin-labs-hq/dolphin-labs` and
`dolphin-labs-hq/dolphin-films`. The dev PAT is read by machines that run
other people's code; before the cutoff, the runner PAT was too. Neither may hold
webhook-write: that would let a compromised dev host or a leaked legacy runner token
repoint the launch endpoint. Measured 2026-08-07, both return 403 "Resource not accessible by
personal access token" on `GET /repos/ejc3/fcvm/hooks`, which is the correct answer.

## IAM boundaries — who can read what

- **`github-runner-instance-role`** (after cutoff): `dev-ssm-managed-instance` for
  SSM connectivity without account-wide parameter reads. Only the exact source-instance
  bootstrap credential can be read/deleted; reusable, peer, batch, path and history
  reads are explicitly denied. IPv6 assignment requires a tagged runner ENI in a
  runner subnet; interface metadata reads remain account-wide. `dynamodb:GetItem` + `dynamodb:PutItem` on
  `github-runner-registration`, restricted by `dynamodb:LeadingKeys` to
  `${ec2:SourceInstanceARN}`, so a runner can claim and read its own row and no other
  (no `Scan`, `Query`, `UpdateItem` or `DeleteItem`). Missing source-instance context
  cannot authorize an own-key claim.
- **`github-runner-lambda-role`** (after cutoff): own Lambda logs; EC2 metadata reads;
  launches restricted to approved tagged images, exact network/profile and tagged,
  encrypted IMDSv2 hosts; lease/health tags only after launch; termination of runners
  and the existing named temporary AMI builders only; `DeregisterImage` only on us-west-1
  images tagged `Purpose=github-runner-candidate` or `github-runner-failed`, and
  `DeleteSnapshot` only on us-west-1 snapshots tagged `Purpose=github-runner` (EC2 refuses
  one a registered image uses). `iam:PassRole` only on
  `github-runner-instance-role` and only to EC2, with explicit denies for other
  roles and services;
  `ssm:GetParameter` only on `/github-runner/pat` and `/github-runner/user-data`;
  `lambda:InvokeFunction` on the webhook and `github-runner-reuse` functions (the cleanup
  retry, the completed hand-off and the claim request); and
  `dynamodb:GetItem` + `dynamodb:PutItem` + `dynamodb:UpdateItem` on the registration table,
  for the cleanup claim and the webhook's conditional warm-host window and claim.
- **`github-runner-webhook-front-role`**: its own Lambda logs and `lambda:InvokeFunction` on
  exactly two targets, the webhook's `delivery` alias and `github-app-runner` (Pattern C),
  with an explicit deny on invoking anything else. No EC2, SSM, DynamoDB or PAT access.
- **`github-app-runner-lambda`** (Pattern C's controller): read the two per-repo tokens;
  `RunInstances` only with Canonical images or this account's own images tagged `Purpose=github-app-runner-image`, into
  the runner subnets, with
  `github-app-runner-sg`, `github-app-runner-profile`, IMDSv2 and tag `Role=github-app-runner`;
  terminate only instances with that tag; `iam:PassRole` only on
  `github-app-runner-instance-role` and `github-app-runner-dolphin-labs-role`, only to EC2 (explicit deny on any other role); write and
  delete only the instance-bound `/github-runner/bootstrap/*` credential.
- **`github-app-runner-image-lambda`** (the prebuilt image pipeline): `RunInstances` only from Canonical's images, as
  `Name=github-app-runner-image-builder` hosts of three listed types with IMDSv2, the builder profile and an encrypted
  gp3 root of at most 30 GB, into the runner subnets with `github-app-runner-sg`; `CreateImage`, `TerminateInstances`
  and `GetConsoleOutput` only on those hosts; images and snapshots created only tagged `Purpose=github-app-runner-image`,
  and only those deregistered and deleted; tags only at creation; `iam:PassRole` only on the builder role.
- **`github-app-runner-image-builder-role`** (the builder host): tag a builder `BuildStatus=complete`, nothing else; an
  explicit deny on IAM, STS, Secrets Manager, SSM parameters and S3 reads.
- **`github-app-runner-instance-role`** (Pattern C's hosts): read and delete only its own
  instance-bound bootstrap credential; everything else is implicit or explicit deny. The
  per-repo token secrets' resource policies admit only the administrators and the two
  controllers, so this role cannot read them even if an Allow were attached.
- **`runner-keeper`** (the virtual runners' keepers, `modules/runner-keeper`): `GetItem`, `PutItem`, `DeleteItem`,
  `ConditionCheckItem` and `Scan` on the table `runner-keeper`, `lambda:InvokeFunction` on `runner-keeper-desk`, a look at the
  instances of us-east-2, and `ec2:TerminateInstances` on those with the tag `runner-keeper-machine = true`. Whoever may set that tag
  decides what a keeper may end. No secret, no App, no key.
- **`runner-keeper-start`** (ECS starting a keeper; the program cannot take it): its image, its log stream and two parameters: the
  key that seals the table's secrets, and the one that opens the one command on the machines.
- **`runner-keeper-desk`**: the runners App's secret (named in that secret's own policy), the table's attributes `job`, `epoch`,
  `beat`, `at`, `state` and `plain` and never `sealed`, figures in the namespace `RunnerKeeper`, its own log. It writes no item.
- **`runner-keeper-image-writer`**: taken by OIDC from one workflow file on dolphin-labs' `main`; pushes to the one repository.
- **`dolphin-labs-ci-store-write-vm`** and **`dolphin-labs-ci-store-write-build`** (`dolphin-labs-ci-store.tf`): each is
  taken by OIDC from one workflow file on dolphin-labs' `main` (`vm-snapshot.yml`, `build-results.yml`) and writes one
  prefix of the CI store in us-east-2. The bucket's policy refuses every other writer but administration.
- **`github-app-runner-dolphin-labs-role`** (`dolphin-labs-ci-store.tf`; dolphin-labs' own hosts in Pattern C): the policy of
  `github-app-runner-instance-role` below, by reference, plus listing the CI store and reading `build/`, and `vm/` from a
  host in Ohio. The controller may launch only hosts tagged `Repo=dolphin-labs-hq/dolphin-labs` with it. Films and Maps
  share those hosts, as any repository added to the Dolphin pool would, so their jobs can read the store too. Nothing secret may be put in it.
- **`github-actions-terraform`** (main and staging): explicit Deny `*`, no AWS
  authority, state, or secret payload access. Old CodeArtifact token/publisher
  resource-policy grants are removed; repositories and packages are retained.
- **`github-actions-ami-builder`** (Pattern A): the exact owner-approved environment
  and least-privilege build permissions above. No administrator delegation.

## Network posture

Runners live in an **isolated VPC** (`10.1.0.0/16`) with no peering to the dev VPC — two
public `/24`s sharing one route table and internet gateway, both dual-stack IPv6 with a
public IP on launch: `10.1.2.0/24` in **`us-west-1c`** (`aws_subnet.runner_us_west_1c`) and
`10.1.1.0/24` in **`us-west-1a`** (`aws_subnet.runner`). The fcvm runners' primary region,
Ohio, has a VPC of the same shape (`ohio.tf`, `10.11.0.0/16`, one subnet in each of
`us-east-2a`, `b` and `c`, its own `github-runner-sg`). `local.runner_networks` in
`runner-vpc.tf` holds each region's subnets, in the order the launcher uses, and security
group; `local.runner_fcvm_launch_networks` lists them in `local.runner_regions` order and
reaches the webhook as `LAUNCH_NETWORKS`, and the fcvm launch and IPv6 IAM grants are pinned
to exactly the listed regions' subnets and groups. `local.runner_launch_subnets`, the two
us-west-1 subnets, is the app runners' us-west-1 list and the image builder's; the app runners' regions and networks are
`local.runner_app_regions` and `local.runner_app_networks` in `runner-app.tf` (Ohio's subnets with Ohio's
`github-app-runner-sg`, `aws_security_group.ohio_runner_app`), reaching the controller as `LAUNCH_NETWORKS`.

Within a region the launcher tries every instance type in one subnet before any in the next,
and the regions in list order (see "Regions" under Pattern B). In us-west-1, us-west-1c comes
first for both architectures. Over the 7 days to 2026-09-13, 78% of ARM launch attempts in us-west-1a got
no instance, while us-west-1c ARM metal spot was 60–67% cheaper and had a better
single-instance placement score (4 against 2). x86 prices were about the same in both, so
there the second AZ adds resilience. Capacity backoff is kept per (type, AZ), so an
exhausted pool in one AZ never holds back the same type in the other. If `run_instances`
refuses every pair in every region, the launch fails and the cleanup poll is the retry.

The AMI builder stays in us-west-1a: fcvm's `scripts/build-ami.sh` looks up exactly one
subnet by `Name=github-runner-subnet`, and `github-actions-ami-builder` may launch only
there, so the us-west-1c subnet carries a different Name. `github-runner-sg` allows **inbound SSH (22)
only from other members of itself and from the operator's three static EIPs** (jumpbox + the
two dev servers, so the `dev_to_runner` debug path works) and all egress. It used to admit the
whole VPC (`10.1.0.0/16` + its IPv6 block); Pattern C's hosts share that VPC and run outside
code, so that rule is gone; shell access from anywhere else is via **SSM Session Manager**
(the runner role retains the parameter-free SSM connectivity policy). SSH is closed to the public internet
at large; everything else (webhook, registration, job dispatch) is runner-initiated outbound
to GitHub and the AWS APIs.

## Trade-offs and sharp edges

These are deliberate simplifications for a single-owner CI account, not recommendations to
copy blindly.

Closed (were sharp edges, now hardened):

- **Every public request is verified, and fails closed.** `github-runner-webhook-front`
  rejects a delivery when `WEBHOOK_SECRET` is unset or the signature does not match, before
  anything is forwarded. The shared secret is set on the GitHub `workflow_job` webhook and in
  the front's env, so an anonymous POST to `/webhook` launches nothing and no header skips
  verification (the old `x-internal-invoke: cleanup-retry` bypass is gone). Trust is decided by
  which ARN was invoked, not by anything in the event: forwarded deliveries arrive through the
  webhook's `delivery` alias, which only the front's role may invoke, and cleanup and reuse
  requests use the unqualified function. The webhook still HMAC-verifies any event that carries
  API Gateway's `requestContext`.
- **Both halves of that secret come from one Terraform value.** It used to be two hand-copied
  strings, a tfvar and a form field, with nothing checking they still matched — a real
  structural flaw, though NOT what killed the webhook. The measured root cause: the API
  Gateway route uses payload format 1.0, which preserves header casing, GitHub sends
  `X-Hub-Signature-256`, and the handler looked the header up in lowercase only — so it
  read the signature as absent and fail-closed 401'd every genuine delivery regardless of
  any secret (all 5,026 deliveries retained for hook 589197362 up to 2026-08-07 were 401
  or 503, zero 200). Whether the hand-copied secrets also drifted is unknowable from the
  outside — the case bug alone produces exactly this failure. Both are fixed: the handler
  normalizes header case, and the secret cannot drift again because there is only one.
  `random_password.github_webhook` feeds the Lambda env and the hook's
  `configuration.secret`, so there is no second copy to drift. This ownership begins at
  the one-time import + apply documented below — until that apply lands on a given state,
  the live hook still carries whatever secret it had before, and deliveries keep failing.
- **SSH is restricted to known hosts.** Port 22 is reachable from other fcvm runners
  (`github-runner-sg` members) and the operator's three static EIPs (jumpbox + the two dev
  servers) — not Pattern C's hosts in the same VPC, and not the public internet; shell access from anywhere else is via SSM Session Manager. The runners still run
  with `/dev/kvm` exposed and `iptables -P FORWARD ACCEPT`, so keeping them off the open
  internet matters.

Still open (accepted for now):

- **Controller PAT blast radius.** `/github-runner/pat` can register and remove runners
  on `ejc3/fcvm`; after cutoff only the controller reads it. The one-job host still
  executes privileged code and has an instance-bound AWS identity, so untrusted PRs
  must not be automatically approved for self-hosted CI.

## Threat model: runners for other repos

Runners for `CoderColton/colton-games`, `dolphin-labs-hq/dolphin-labs`, its downstream
`dolphin-labs-hq/dolphin-films`, `dolphin-labs-hq/dolphin-maps`, `ejc3/imagine` and `ejc3/constellation` (Pattern C,
`runner-app.tf`, `runner-app/`, `runner-repos.tf`; the controller is #172, applied 2026-09-27) are the
second place people outside the owner run code on AWS resources we manage. Every writer on
those repos, and every bot that opens pull requests there (for example
`app/dolphin-refresh-bot`), can run any command on a runner VM by editing a workflow. Treat
every job as hostile. Checked against the code and live state on 2026-09-27, after #172 was
applied: the controller, its schedule, both webhooks and the alarms exist, and its first
reconcile ran clean.

**What a malicious job can do**

- **Anything on its own VM, as root.** The runner has passwordless sudo, as GitHub-hosted
  runners do (the workflows install packages). The VM is ephemeral: one job, then it powers
  off and terminates. A job can keep it alive past its end, but the reconcile reaps any host
  that has sat idle for 10 minutes or is older than 3 hours.
- **Reach the internet.** Egress is unrestricted, and no inbound rule exists
  (`github-app-runner-sg`), so nothing can connect to a job from outside, or from another job.
- **Use the instance role through the metadata service.** App runners have their own
  `github-app-runner-instance-role`, whose only permission is to read and then delete the
  bootstrap credential tagged with its own instance ARN. It cannot read any other parameter,
  PAT or secret, list EC2 or network interfaces, write to S3, or touch fcvm's registration
  table (checked with `simulate-principal-policy`). dolphin-labs' hosts have `github-app-runner-dolphin-labs-role`, which can
  also list and read that repository's CI store, and write nothing there.

**What it cannot do**: register runners or touch webhooks (the per-repo tokens are readable
only by Pattern C's controller and administrators, verified by `simulate-principal-policy`
with the secrets' resource policies); read another job's registration token (instance-bound);
connect to another runner of the same kind (no inbound); reach the admin fleet over a private
route (the runner VPC is not peered with it); launch or stop instances. A job does have the
internet, so it can reach the admin fleet's public endpoints like anyone else: SSH and Eternal
Terminal on the jumpbox and dev boxes are open to `0.0.0.0/0` and `::/0`, key-only. That is an
internet attacker's access, not more. Nor can it reach fcvm's metal runners' SSH: their group
admits SSH only from itself and the operator addresses.

**Cost limits.** Each repo may run at most its cap of VMs at once, enforced by the controller before every launch: for
the budgeted repos the cap their [budget bucket](#budget-buckets) allows (64 hosts and 512 vCPUs in burst; throttled, the old host
caps and the group's refill-rate vCPU cap), for colton-games 8. Each bucket bounds its group's spend to its daily budget on
average ($50; Dolphin $240, temporarily $384), about three days' budget in any one day, and its daily budget while throttled. `too-many-app-runners` fires when the total stays above the sum of the burst ceilings (328; 392 with constellation) for 15 minutes: it
detects the controller launching past its caps, not the caps being reached. The reconcile terminates any VM older than
3 hours, but only while reconciles run and `TerminateInstances` succeeds; a root job can suppress the VM's own shutdown,
and if the reconcile stops, `github-app-runner-errors` or `github-app-runner-reconcile-silent` fires and the VM runs
until someone terminates it. A bucket that stops being updated stops launches too, since every launch decision updates
it first. With reaping working, the hourly worst case is about 2,900 vCPUs at once (Imagine 512, the dolphin repos about
1,900, colton-games 512), about $80 an hour; once constellation is served, about 3,400 vCPUs and $95 an hour. Each bucket's projection lets its share of that through only while its level
covers two hours of it, so the rate falls as the levels do.

**Shutting it off**

1. Set the repo's `max` to 0 in `runner-app.tf` and apply (it bounds every budget mode too): no new VMs, even from the reconcile,
   which launches for queued jobs without any webhook.
2. Terminate what is running (add `Name=tag:Repo,Values=<owner>/<repo>` for one repo):

   ```bash
   ids=$(aws ec2 describe-instances --region us-west-1 \
     --filters Name=tag:Role,Values=github-app-runner Name=instance-state-name,Values=pending,running,stopping,stopped \
     --query 'Reservations[].Instances[].InstanceId' --output text)
   [ -n "$ids" ] && aws ec2 terminate-instances --region us-west-1 --instance-ids $ids
   ```
3. Remove the hooks while Terraform can still read the tokens it deletes them with:
   `terraform destroy -target='github_repository_webhook.runner_app_colton_games[0]'
   -target='github_repository_webhook.runner_app_dolphin_labs[0]'
   -target='github_repository_webhook.runner_app_dolphin_films[0]'
   -target='github_repository_webhook.runner_app_dolphin_maps[0]'
   -target='github_repository_webhook.runner_app_imagine[0]'
   -target='github_repository_webhook.runner_app_constellation[0]'`, then commit
   `enable_runner_app_webhooks` defaulting to `false` and apply. Setting the variable first
   does not work: it also drops the token reads, so the providers have no credentials to
   delete with. The repo's owner can instead revoke its controller token in GitHub, which
   stops registration outright; plans then fail at that repo's provider until its hook is
   gone from GitHub and from state, and the gate is off. The gate covers every served repo, so:

   1. An administrator, on a jumpbox, reads the hook URL and gives it to the repo's owner:
      `terraform output -raw runner_webhook_url` (not a secret; GitHub shows it to the repo's
      admins).
   2. The owner deletes the hook with their own `gh` login on their own account (CoderColton
      for `colton-games`, where `ejc3` has write but not admin; `ejc3` as org admin for
      `dolphin-labs` and `dolphin-films`), and confirms it is gone. Their login never leaves their account:

      ```bash
      set -euo pipefail
      R=CoderColton/colton-games   # or dolphin-labs-hq/dolphin-labs, dolphin-labs-hq/dolphin-films
      URL='<from step 1>'
      ID=$(gh api "repos/$R/hooks" --jq ".[] | select(.config.url == \"$URL\") | .id")
      [ -n "$ID" ] || { echo "no hook with that URL" >&2; exit 1; }
      gh api -X DELETE "repos/$R/hooks/$ID"
      gh api "repos/$R/hooks" --jq "[.[] | select(.config.url == \"$URL\")] | length"   # must print 0
      ```

   3. Only after the owner reports `0`, the administrator drops it from state on the jumpbox:
      `terraform state rm 'github_repository_webhook.runner_app_colton_games[0]'` (or
      `_dolphin_labs`, `_dolphin_films`). Dropping it before then would leave a live hook unmanaged.
   4. Remove the other repos' hooks while their tokens still work:
      `terraform destroy -target='github_repository_webhook.runner_app_dolphin_labs[0]'
      -target='github_repository_webhook.runner_app_dolphin_films[0]'` (each repo but the revoked
      one). No other resource then uses the revoked repo's provider.
   5. Commit `enable_runner_app_webhooks` defaulting to `false` and apply. Leaving it `true`
      would read the revoked token again and try to recreate the deleted hook.

**A public repo needs more** (for example `ejc3/durablerun` before it is attached): anyone can
open a pull request from a fork. Require approval for workflows from all outside
collaborators, with the owner's `gh` login (`durablerun` is `first_time_contributors` today):

```bash
gh api -X PUT repos/<owner>/<repo>/actions/permissions/fork-pr-contributor-approval \
  -f approval_policy=all_external_contributors
gh api repos/<owner>/<repo>/actions/permissions/fork-pr-contributor-approval   # check
```

Also have the controller refuse jobs whose run comes from a fork (the run's
`head_repository`), never serve `pull_request_target`, and give the repo its own cap and alarm.

**Closed** (#175): app runners have their own instance role, which can only read and delete
their own bootstrap credential; fcvm's runner group admits SSH only from itself and the
operator addresses; `too-many-app-runners-<label>` alarms per repo at its cap.

**Open gaps, most severe first**

1. The controller tokens expire: `colton-games` 2027-09-27 (renewed 2026-09-27),
   `dolphin-labs` 2027-09-28, `dolphin-films`, `imagine` and `constellation` a year after each is minted (record the date here).
   That repo's runners stop registering when its token expires;
   renew each before then (Regenerate in GitHub keeps its permissions).

## Operating it

On Next.js and the ARM and x86 dev boxes, read the app runner controller's recent log entries with the dev role:

```sh
aws logs tail /aws/lambda/github-app-runner --region us-west-1 --since 1h
```

### Temporary runner credential-boundary acceptance

This source removes the September 12 temporary IAM fixtures and their fixture-only
source guards, retaining the live checker and result tests. Deploy this cleanup only
after the before/after IAM checks and a real post-cutoff trusted job pass, including
own-token deletion before job startup and automatic host termination. A merge is not
proof that acceptance passed or that these billed resources were removed.

Only after those gates, inspect a fresh full plan and require **only these four
managed-resource destroys**, with no creates, updates, or replacements:

```text
aws_instance.runner_iam_canary["first"]
aws_instance.runner_iam_canary["second"]
aws_ssm_parameter.runner_iam_canary["first"]
aws_ssm_parameter.runner_iam_canary["second"]
```

These are two small Amazon Linux IAM-test hosts (`Role=runner-iam-canary`, no jobs,
repositories, registrations, or personal logins) and two literal non-credential
SecureStrings. Their two 8 GiB roots delete with the instances; no EIP, snapshot, backup,
runner role/profile, Lambda, network, DynamoDB table/row, or real CI host is changed.
After applying, verify both exact instances terminated, their root volumes deleted, and
their two `/github-runner/bootstrap/security-canary-20260912-*` parameters absent. A source merge
alone does not stop billing. `RemoveAfter=2026-09-13` is a removal reminder,
not an automatic expiry policy. Removing the pair stops approximately $0.032/hour of
instance/public-IPv4/gp3 charges at the original prices, excluding small API usage.

For a later acceptance window, restore the
[reviewed September 12 fixture template](https://github.com/ejc3/aws/blob/3bee7e0e63/runner-bootstrap-canary.tf)
in a separate Terraform change. Revalidate the pinned AMI and removal date, keep fixture
names aligned with the checker, and bind every replacement parameter to its new instance
ARN. Require a fresh four-create-only plan and verify the pair before testing. The
checker deliberately fails when fixtures are absent; never read a real PAT or
registration token as a substitute or reopen retired PAT grants to recreate a historical
before-cutoff result. Future post-cutoff checks use `--phase after`.

For a future post-cutoff check, run from the jumpbox only after Terraform applies the
four temporary resources and SSH is ready:

```bash
python3 scripts/check-runner-iam-canary.py --phase after
```

Each actual EC2 role must read only its own fixture and receive `AccessDenied` for its peer
through both `GetParameter` and batch `GetParameters`.
The test prints parameter **names**, never values. Reusable PAT access is checked with IAM
simulation only: `before` records the still-open permission; `after` requires an explicit
deny. Neither phase attempts to fetch the real PAT. The fixtures contain no registration
credential, and passing this check does not prove controller brokering or CI registration.

The original migration required the backward-compatible controller first, then broker
user data, then a real runner registering, deleting its own one-host credential before
accepting a job, and completing trusted CI. The broad SSM attachment/PAT grant was retired
only after old boots drained. Historical `--phase before` records that old permission;
it is not a command to restore it. Post-cutoff acceptance also requires the SSM agent to
keep checking in. Do not collapse future credential-boundary migrations into an
unobserved single apply.

- All of Pattern B is gated on `var.enable_github_runner` — flip it to `false` to tear the
  self-hosted side down. Two applies now: `aws_dynamodb_table.runner_registration` sets
  `deletion_protection_enabled = true`, so clear that first. Replacing that table while
  runners are live removes the registration row of every running instance; none is reaped
  for it (a runner GitHub still lists, or one carrying `RunnerSeenAt`, is held to the
  ceiling) but every new boot fails closed until the table is back.
- Populate the PAT out of band; Terraform refresh can retain it in protected state
  even with `ignore_changes = [value]`. Never print it or grant CI backend access:
  `aws ssm put-parameter --name /github-runner/pat --value ghp_xxx --type SecureString --overwrite`.
- The webhook is Terraform's, both halves. It is `github_repository_webhook.runner`, pointed
  at `runner_webhook_url`, event `workflow_job`, secret generated by
  `random_password.github_webhook`. **Import the live hook once before the first apply on any
  state that doesn't already have it** — without this the apply adds a *second* hook to
  `ejc3/fcvm` delivering to the same URL, doubling every event:

  ```bash
  terraform import 'github_repository_webhook.runner[0]' fcvm/589197362
  ```

  Rotate the HMAC with `terraform apply -replace='random_password.github_webhook[0]'`; the
  same apply writes both sides.
- Pattern A requires the workflow's `permissions: id-token: write`, the dedicated
  `github-actions-ami-builder` role ARN, and `environment: runner-ami-publish`.
  Before enabling the publisher, restore and read back the environment using
  `.github/runner-ami-environment.json` and the recovery steps in `README.md`:
  only `ejc3` may approve, administrator bypass is disabled, and the sole deployment
  branch policy is `main` with no allowed tags. The role checks the exact environment
  OIDC subject; omitting the environment fails role assumption. No AWS repo secret
  is required.
