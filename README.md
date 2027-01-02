# AWS development infrastructure

This is the live Terraform control plane for the `ejc3` development fleet. It is not a
generic module or a tutorial environment: the defaults describe the deployed system.

It manages fleet infrastructure and account-wide controls across the main AWS account,
the isolated staging/recovery account, Cloudflare, and several regions. The platform provides:

- persistent ARM64 and x86 bare-metal Firecracker development servers;
- two independent Terraform administration jumpboxes;
- authenticated, permanent URLs for the kids' Next.js projects;
- ephemeral high-speed shared storage and on-demand 96/192-core compute;
- autoscaled ARM64 and x86 GitHub Actions runners;
- backups, cross-region/cross-account recovery, and cost alerts;
- credential-free Terraform validation in GitHub, with live plans confined to admin hosts;
- scoped IAM capabilities for agents, including temporary EBS volumes and Bedrock access
  (Claude models, plus two named DeepSeek models for opencode on the metal boxes, which the
  setup installs and points at the instance role: `opencode` there needs no key).

## Start here

The supported control plane is the original jumpbox, with `jumpbox-2` as the independent
fallback. Terraform runs directly there. There is no container wrapper and no Makefile.

The operating rules are:

1. Make permanent AWS and Cloudflare changes in Terraform. Do not mutate managed
   infrastructure with the AWS CLI.
2. Run `terraform plan` immediately before `terraform apply` and read the plan. A plan has
   previously caught a change that would have exposed every kids' URL publicly.
3. Commit and push every applied change. Git, Terraform state, and live infrastructure
   should describe the same system.
4. Do not run concurrent plans or applies. State uses an S3 backend with DynamoDB locking,
   but a fresh plan is still required after another operator changes anything.
5. Treat every instance-store NVMe disk as disposable. Persistent data belongs on EBS or
   in a backed-up repository.

Exposed Linux hosts carry interim protection for [CVE-2026-98432](https://almalinux.org/blog/2026-10-30-cve-2026-98432/):
dedicated nftables rules drop IPv4 TCP packets with IPv4 header options, including bridged
and locally generated traffic, and MPTCP/request migration are disabled where supported.
Ordinary TCP options such as timestamps and SACK remain usable. The guard owns only its
two nftables tables and its boot unit; it preserves other firewall, NAT and container rules.
Next.js containers need the settings and local rules in their own network namespaces too.
Check a host with `sudo /usr/local/sbin/cve-2026-98432-mitigation --check`. This is an interim
mitigation, not a patched kernel: install the vendor fix when available and coordinate a
reboot. Metal NV2 kernels require the fcvm patch/build workflow in `AGENTS.md`, rather than
replacing them with the distribution kernel.

Normal operation from an admin box:

```bash
cd ~/aws
git pull --ff-only
terraform init
terraform fmt -recursive
terraform validate
terraform providers
terraform plan
terraform apply
git add <changed-files>
git commit -m "<what changed>"
git push origin main
```

After an apply, run `bash scripts/publish-applied-status.sh` from the initialized, clean
`origin/main` worktree on a jumpbox to check all infrastructure and publish the result
to `/infra/applied-status`. A targeted follow-up cannot mark all of main applied. The
command returns Terraform's result (0 clean, 2 pending); 75 means no result was
published because the check was ineligible or a lock was busy. It prints the path to its
private diagnostic log.

The jumpboxes already have Terraform, Git, the AWS CLI, this repository, and an EC2
administrator instance role. There is no AWS login or credential-refresh step. The
committed `.terraform.lock.hcl` keeps provider resolution identical across admin hosts;
review and commit any intentional provider upgrade.

`main.tf` enforces Terraform `1.10.3`, which is the version on both jumpboxes and supports
the ephemeral Workers Builds control-token read. Any Terraform upgrade must update the
constraint, both jumpboxes, and the Terraform validation workflow together.

Cloudflare is intentionally pinned to the signed `ejc3/cloudflare` `5.25.0`
provider release. That fork adds typed Worker-native Access destinations, the Workers
Builds APIs used below, and eager Access cookies. Standard `terraform init` works on
both ARM64 jumpboxes and amd64 CI without a local provider override.
Return to `cloudflare/cloudflare` only after an upstream release includes the same fields
and regression coverage.

The FCVM staging page and its direct `/live` WebSocket share one owner/CI Access
application so signing in to the page also sets the socket cookie. For the first
rollout, apply only `cloudflare_dns_record.fcvm_dev_direct_stage` and check that
the new hostname resolves and returns the tunnel's default 404. Then apply the
Access destination and gated ingress before deploying the Worker binding. The
Worker's service token stays on `fleet-api-stage.fcvm.dev`.

The fork has a different provider source address. On the first live-jumpbox update to the
fork, stop after `terraform providers` if state still lists `cloudflare/cloudflare`.
Under the exclusive state lock, migrate all existing Cloudflare resources before
planning:

```bash
terraform state replace-provider \
  registry.terraform.io/cloudflare/cloudflare \
  registry.terraform.io/ejc3/cloudflare
```

Terraform writes a mandatory state backup. Do not repeat the command once state lists
`ejc3/cloudflare`, and never apply a plan made before the migration. The reverse command
is required when the stack eventually returns to the upstream provider namespace.

### Family API staging releases

Merging `dolphin-labs-hq/dolphin-labs` main runs its Family API deployment (`family-deploy-api.yml`). The GitHub
`family-stage` environment supplies `FAMILY_STAGE_DEPLOY_ROLE_ARN`. AWS verifies
the GitHub-issued environment subject, repository identity and main branch before
issuing short-lived credentials in the Family account. The ECR push permission
covers tags in `family/api`, including the rolling tag. The workflow publishes
an ARM64 image tagged with its full commit SHA to `family/api` and invokes
`family-stage-api-release` with the commit, image digest and GitHub workflow run number.

The release function checks the commit tag against that digest, moves the
`family-stage` tag, and requests a fresh deployment of the existing
`family/family` ECS service. A durable receipt records which deployment the run
started and rejects stale retries. Its response acknowledges the roll request.
The workflow verifies the commit and Family route on the public staging hostname.

For the initial cutover, seed the rolling tag from the running API task's image
digest. Apply the Family app stack from dolphin-labs (`apps/family/infra`) to make only that ECR tag
mutable and point the staging task at it. The release function refuses to roll
a task that still uses the old fixed tag. To roll back after a failed smoke
check, revert the change on main and deploy that commit through the same workflow.

**Where it deploys from.** `family-stage-api-ci` trusts one workflow, dolphin-labs' `family-deploy-api.yml`, on
`main` in its main-only `family-stage` environment, pinned by `job_workflow_ref`. That environment holds
`FAMILY_STAGE_DEPLOY_ROLE_ARN` (`family-stage-github.tf`). dolphin-labs sends `run_number + 1000` to the release
function, because run numbers count per workflow. Family moved out of ejc3/constellation (dolphin-labs
`docs/MONOREPO-MOVE.md`, phase 8): its deploy subject and its `family-stage` environment are gone.

### Family staging: looking, and testing a release

Two roles in the Family account do the everyday work on staging, so that `family-terraform` (administrator there) stays for
reviewed Terraform applies (`family-stage-operator-roles.tf`). Only the owner's nextjs-ct container, and the host it runs
on, can take them.

- **`family-stage-read`** sees the `family/family` service, its tasks and rollouts, the image digests, the logs of the task
  and of the release function, and CloudWatch's numbers and alarms in this account and Region (memory, CPU, the
  database's load). It changes nothing.
- **`family-stage-release`** also registers and deregisters task definitions of the family `family`, points that one service
  at one, and passes the task's own two roles. It reads no logs. **Whoever holds it decides what staging's task runs, so it
  reaches what that task can, indirectly: staging's secrets, its database and its mail.** IAM can't prevent that. Don't give
  it to anyone who may not see them. It can also change the service's count, deployment settings and network. Register a
  definition without tags, and name its full ARN with the revision when you update the service.

Neither can itself read secrets, Terraform's state or the database, move the release tag, open a shell in the task, or reach
production. Staging's outside alarms are in this repository's account, readable there without either role.

```bash
A=$(aws ssm get-parameter --name /infra/family --query Parameter.Value --output text | jq -r .account_id)
# The container's own credentials, as a profile to start from; it has no instance metadata.
aws configure set profile.box.credential_process "env -u AWS_PROFILE aws configure export-credentials --format process"
aws configure set profile.family-stage-read.role_arn "arn:aws:iam::${A}:role/family-stage-read"
aws configure set profile.family-stage-read.source_profile box
aws --profile family-stage-read --region us-west-1 ecs describe-services --cluster family --services family \
  --query 'services[0].deployments[].[status,rolloutState,failedTasks,taskDefinition]' --output table
```

### Family key broker (A7)

A7 is a step of the Family production plan (`docs/family/PRODUCTION.md` in dolphin-labs-hq/dolphin-labs; A1 there is
the production accounts, A6 the alert topic, K1 the identity service's first deployment). `family-key-broker.tf`
holds, per environment, in that environment's own account: the KMS key that encrypts ("wraps") the root keys of
Family's identity instance, a second one that people are found by (the instance stores a fingerprint of an address,
never the address), the federation provider and the one role allowed to use the keys, and two service control
policies (the account guards) that keep the key, the role and the alarm safe from the account's own administrators
(the administering role, which this repository applies with, is trusted fully).
Production adds a replica in the recovery Region and an alarm in both Regions, by email on a topic of its own.
Staging is on; production is wired and off until its issuer is set.

An environment is off until `local.family_key_broker_federation` first names its federation issuer. After that it
cannot be switched off by Terraform: the keys, the role and the guards refuse deletion. Before switching one on:

1. The owner confirms the identity instance's hostname.
2. K1 serves the issuer's OIDC discovery document and public signing keys where AWS can retrieve them: not behind a
   Cloudflare Access sign-in, and not challenged by Cloudflare's browser or bot checks.
3. For production, which is wired and off:
   - A1 is applied, and steps 1 and 3 of "Family production: switching it on, in order";
   - set `local.family_key_broker_federation.prod` to production's own issuer and subject;
   - `scripts/family-announce.sh` first, and again before the second apply if two hours have passed, or each change is
     reported as unannounced;
   - apply first `-target=module.family_prod_account.aws_organizations_policy_attachment.recovery` and
     `-target=module.family_prod_account.aws_organizations_policy_attachment.recovery_ledger`, and wait until they hold:
     as production's administering role (not the jumpbox's own), `aws dynamodb describe-table --region us-west-2
     --table-name family-prod-key-locks` must answer `ResourceNotFoundException` several times in a row. A table made
     too early is kept as tainted, which `prevent_destroy` refuses in every later plan; check it and `terraform
     untaint` it, as in "Family key locks";
   - apply the rest. **Do not click the link in the key alarm's confirmation email**: confirm with its token, as the
     administering role, `aws sns confirm-subscription --topic-arn <arn> --token <token>
     --authenticate-on-unsubscribe true`, or the link in any later message can end the subscription;
   - the question of the database's recovery-point key on dolphin-labs#3585 is answered.

Switch staging on first, and production in a later change. Run `terraform plan` from a fresh worktree and check that
each key policy's allow statements name only the administering role and the broker role, and that both guards are
attached to that environment's account only. No principal in the account can delete or disable these keys: the key
policies and the guards both refuse it, and only the management account can lift a guard. Never rename or recreate an
environment's administering role. AGENTS.md, "The Family key broker", has the checks after an apply and the
break-glass steps.

### Family key locks

`family-key-locks.tf` holds the locks on the keys that Family's identity service stores (`docs/family/KEY-COPIES.md` in
dolphin-labs-hq/dolphin-labs). Each key is encrypted once more under a random lock, and the locks are in two DynamoDB
tables and nowhere else, one in us-west-1 and one in us-west-2. The service destroys a key by wiping its lock, so
these tables must keep nothing of a wiped lock: no stream, point-in-time recovery, backup, replica or expiry. One role
may read or write a lock, one at a time. A service control policy holds all of this against the account's own
administrators, this repository's administering role included. A resource control policy refuses everyone outside the
account, whatever a table's own policy says. AWS exempts the roles it links to its own services from such policies; the
tables' own policies still refuse those every read and write. That kind of policy has to be on for the
organization first ("Organization policy types"), as a change of its own.

It is on wherever the environment's key broker is on, whose federation provider it trusts. Two things outside its own
file come with it: the staging account's guardrail admits DynamoDB in us-west-2 for this one table, and the
organization's trail records every read and write of a lock (the lock's id, never the lock).

1. Apply it with the key broker, or after, so its federation documents are already public. Apply the account's guardrail first
   (`-target=module.family_account.aws_organizations_policy.guardrails`), and wait until it holds: as the administering
   role, `aws dynamodb describe-table --region us-west-2 --table-name family-stage-key-locks` must answer
   `ResourceNotFoundException`, several times in a row, and not `AccessDeniedException`. Then apply the rest. A table
   made while the old guardrail still held in places can be saved as tainted, and `prevent_destroy` then stops every
   plan. If that happens, check the table as in step 3, then run `terraform untaint` on it.
   If a first try stopped after a table was made, `describe-table` answers `ACTIVE` for it instead: that also shows that the
   guardrail holds. Check it as in step 3, see that `terraform state list` has it (import it if not), and apply again.
2. Give the service the `family_key_locks` output: `AWS_LOCKS_ROLE_ARN`, `AWS_LOCKS_TABLE` and `AWS_LOCKS_REGIONS` in
   `services/identity/wrangler.jsonc`, by a pull request in dolphin-labs. Its deploy refuses KMS settings without them.
3. Check, in both Regions, that `aws dynamodb describe-table --table-name family-stage-key-locks` shows deletion
   protection and no stream, that `describe-continuous-backups` shows point-in-time recovery `DISABLED`, and that these
   are refused to the administering role: `scan`, `get-item`, `update-table`, `update-continuous-backups`, `create-backup`,
   a `transact-write-items` with a condition check, and `iam update-assume-role-policy` on the role. Check that the
   audit bucket has this account's events for the two tables, and, from the management account, that `aws organizations
   list-policies-for-target --target-id <account> --filter RESOURCE_CONTROL_POLICY` lists `family-stage-key-locks-outsiders`.

The tables cannot be changed or removed from here once they exist. Changing one means first lifting the guard in a
reviewed change. Losing both loses every key they lock.

### Family key copies

`family-key-copies.tf` holds the copies of the keys that Family's identity service stores, outside Cloudflare
(`docs/family/KEY-COPIES.md` in dolphin-labs-hq/dolphin-labs, step 4). The service writes each copy sealed, as a new
object in one bucket, and one line a minute to one log. Staging's copies are in Family's staging account; production's
will be in the backup account. So staging does not show that a restore works with the main account gone.

A copy is locked for 10 days, and nobody can remove it before. No copy may be kept longer than the design says either, so
there is no replica, no backup and no legal hold, and nobody lengthens a copy's lock. A service control policy refuses those to
everyone, the administering role included. That role can still change the bucket's own rules, the length of the lock on
new copies among them, by a reviewed apply.

It is off for staging: `family_key_copies_stage_enabled` is false. Once on, it is not switched off again. It comes in one apply with the recovery key and the place for a restore, below.

Two functions end the copies on time. The purge, four times a day, deletes each version older than 11 days. Two sets it keeps longer, up to 20 days: the last
whole one when no new one arrives, and the last one that was opened, until a newer one was ("Family recovery key", step 7). If it can't read which that is, it ends
nothing younger than 20 days and fails, which is an alarm. The watcher, every hour, looks with other code and another role
whether that happens, and compares its own listing with S3's inventory. Their alarms go to the staging account's
`family-alerts` topic (`family-staging-alerts.tf`), so `family_staging_alerts_enabled` has to be on first.

**Don't have the service write before the recovery key is on** ("Family recovery key", below): it seals each copy to that key.

1. Apply with the variable set. The guard comes first, then the rest.
2. Give the service the `family_key_copies` output, by a pull request in dolphin-labs.
3. Check that `aws s3api get-object-lock-configuration` says COMPLIANCE and 10 days, and that these are refused to the
   administering role: `put-object` under `copies/`, `get-object`, `delete-object` with and without a version,
   `put-object-retention`, `put-object-legal-hold` and `put-bucket-replication`. A refusal counts only beside the same
   call being allowed where it should be: the service's first copy arrives.
4. S3's first inventory takes up to 48 hours, and until it comes the watcher tells its numbers and then fails. When **all twelve alarms are
   OK**, set `family_key_copies_stage_armed`. Not before: an alarm that is already on when it is armed tells nobody, since CloudWatch acts
   only when one changes.
5. Set each alarm off once by a real fault, and see it arrive on the owner's phone.
   **Until they are armed, and right before anybody new is let in, look by hand:** `python3 scripts/family-copies-look.py family-prod --role <admin_role of the output family_recovery_key>`. It prints the age of the
   newest whole set and the number of the last change in the copies. Change something in a made-up household, and some minutes later run it again with `--after <that number>`. It has to end with `GOOD.`
6. On the 12th day, see that the first copies are gone. Until then nothing shows that S3 lets the purge delete a version: each one is
   still locked. If it doesn't, the alarm "Old copies of the encryption keys are not being deleted" comes within a day.

### Family recovery key

`family-recovery-key.tf` holds the key that opens the copies in "Family key copies" (dolphin-labs-hq/dolphin-labs
`docs/family/KEY-COPIES.md`, "The recovery key"). The identity service has its public half and seals each copy to it.
Whoever can use this key and read the bucket can read every family, so nobody has standing use. A person approves one named run
of a restore, and has 15 minutes to use that approval, once. The session goes to that run alone and ends after an hour. **A session for real
copies exists only while the two rules below are on:** the function has AWS refuse it a harmless change right before each one.

| Function | Called by | Does | Can't |
| --- | --- | --- | --- |
| `family-<env>-recovery-approver` | a person, as `family-<env>-recovery-operator` | accepts a restore's program by its image's digest and whole definition, takes that back, approves one run | take the restore's role |
| `family-<env>-recovery-handout` | the restore's task | checks which task asks, the approval, the code a person typed, what the task runs and that the rules hold, tells the owner, writes down the use, then answers with the session | write an approval |
| `family-<env>-recovery-check` | a schedule, each hour | asks for a harmless change that the rules refuse, and looks for entries that no function wrote | change anything |

| `family-<env>-recovery-phone` | the restores' topic | sends the owner's phone what the topic is told | anything else |

The first two send their message before they write anything. If it isn't taken, nothing is approved and nothing handed out. (A wrong code is the other
way round: it spends the approval first.)

**Practice** has a role, a key and a bucket of its own (`family-<env>-recovery-practice`), with made-up copies. It has no right to anything real, so it
is handed out while the rules are off as well.

It is off for staging: `enabled` and `rules_on` in `family-recovery-key.tf` are false. Once on, it stays: without this key the copies can't be opened.

**What an administrator can't do any more, once the rules are on.** "Administrator" is anybody in the account that holds the copies: its
root user, its apply role, and the role this repository applies with.

| Rule | Nobody in the account can | Who still can |
| --- | --- | --- |
| `family-<env>-recovery-key-guard` (service control policy, on the account) | open a copy with the key | the restore's role, with an approval |
| | change the key's policy, lend it by a grant, take a grant back, or switch the key off | nobody |
| | ask for the key's end | the role `family-<env>-recovery-key-end`, from an administration machine, 30 days ahead |
| | change, delete or pass on the eight roles: the restore's, the one for practice, the four functions', the operator's, the one for the key's end | nobody |
| | change, delete or replace the four functions, or put anything in front of them | nobody |
| | call the function that approves | the role `family-<env>-recovery-operator`, from an administration machine |
| | call the function that hands out | the restore's task role |
| | call the one that writes to the phone, or change its secret | nobody: AWS's topic calls it, and it alone reads the secret |
| | write an approval, or a use of one, also with the function's own role from anywhere else | the one function that writes each |
| | read either table, delete it or reconfigure it | three of the functions read them |
| | say how things stand (the parameters `/family/family-<env>-recovery/rules` and `/ready`) | the role this repository applies with |
| | delete, mask or shorten the functions' logs, or write into them | the functions write them |
| | change what starts the hourly look, or the alarms on it and on a refused try | nobody |
| | take the restore's role, or the one for practice, with the hand-out's role from any other function | this one function |
| `family-<env>-recovery-key-outsiders` (resource control policy, on the key) | the first three, for callers from every account, this repository's management account included | the same as above |

What still can be done: the role this repository applies with and the role `family-<env>-recovery-key-end` may call off the key's end
and switch the key on again. Only the first reads its policy and public half. Everything in the account that isn't named here is as before.

**To change something these rules protect,** or if one is ever in the way: reviewed pull requests and three applies from the
jumpbox. The first sets `rules_on = false`, with its own number in `lifted`, and nothing else: it takes both rules off the account
and leaves them written. The second makes the change. The third sets it to true again and `lifted` to null. In one apply the change would be
refused, since Terraform doesn't wait for the rules to be gone. The owner is told when they go and when they are back
(`family-watch.tf`), so announce it first (`scripts/family-announce.sh`). While they are off, the key's own policy still lets only the
restore's role open a copy, but the function and the roles are as open to the account's administrators as any other.

**So each time the rules go on, the first time too,** run, as the role this repository applies with:

```bash
python3 scripts/family-recovery-key-check.py family-stage "$(terraform output -json family_recovery_key | jq -c .stage)"
```

It compares each function with the reviewed one and looks for what somebody could have put beside it while the rules were off, on the roles and on the key too,
which Terraform doesn't show: another policy, trust or longer session, on the restores' own four roles as well, a grant, somebody else who may take the role of the restore's task, or somebody else who gets the messages with
the codes or may write them, or anything that would drop them on the way. There, any setting beyond the reviewed ones is a finding, whether this check knows it or not.
And a service, a task, a daemon or a batch job that runs or could run with a restore's role. In the restores' own cluster nothing may run at that moment, a good restore
neither: whether it was started as reviewed can't be told from here for sure. Stop it (`aws ecs stop-task`, for which the rules stay on), run this again, and start the
restore anew once it's clear. If it wasn't yours, its access to the restores' records ends only hours later: don't rely on an entry
there from that time. So don't take the rules off while a restore runs that you want to keep. It changes nothing. Until it says that there is nothing, don't rely on the rules.

**Then say how things stand,** on the primary jumpbox with its own role. The hand-out and the release checks go by it, and refuse without it:

```bash
terraform output -json family_recovery_key | python3 scripts/family-recovery-key-say.py family-stage rules on   # or off, after they were taken off
```

It says "on" only after its own look: both rules on the account as reviewed, and the one on who may start a restore too (`family-restore-rules.tf`, which is therefore on first),
the check above clear, three changes that change nothing refused by AWS before that check and after it, and no entry in
the two tables that no function wrote or that is later than now. It counts from that moment, so each program is accepted anew afterwards. Whenever the
rules go on or off, the apply itself makes both statements unreadable, so none is ever left over. If anything can't be seen, nothing is said, and
nothing real is handed out. An alarm tells every hour of a missing or wrong statement, and another one of rules that are off.

**While the key waits for its end, apply nothing here.** To Terraform such a key looks gone. The plan then fails on `terraform_data.one_key`,
on purpose: it would otherwise make a new key and leave the one that the copies are sealed to without its rules. Call the end off
(`aws kms cancel-key-deletion`, then `aws kms enable-key`), put the key back into the state (`terraform import`), and plan again.

**What holds a step too early.** The plan refuses `enabled` without a place where a restore runs (`modules/family-restore-tasks`), named in
`family_recovery_key_restores`. `scripts/test-family-recovery-key.py` holds the rest: with `enabled` it fails if one refusal isn't proved, in the functions'
tests and on the rules, or if the owner isn't told of each use. The switches are locals, so no value can be given by hand past either.

**Before switching it on, after that:** "Family key copies" is applied, with its purge and watcher, and `family-watch-accounts.tf` is,
which reads staging's records from the moment this is on and tells the owner of every use of this key and every change to it.

1. Set `enabled` in a reviewed change and apply, the rules still off, and say `rules off` (above). Then fill `family-stage-recovery/telegram` with the command in
   "Family staging's alarms", step 2, and that name after `--secret-id`. Once the rules are on nobody can, so a new token takes three applies. The owner confirms
   the topic's mail with `--authenticate-on-unsubscribe true`.
2. **Practice:** put made-up copies into the practice bucket, sealed to the practice key (both are in the output). Let a restore's task open one with purpose
   `practice`, and try each refusal: no approval, a used one, an ended one, one for another task, a wrong code, a program that wasn't accepted, another definition. Each
   sends a message, and so does each call that AWS refuses before a function runs (within minutes, from the account's records). Only "there is no
   approval yet" is quiet.
3. First the rule on who may start a restore (`family_restores`, "Family's restores: who may start one"). Then, in one reviewed change, record the practice in `practised` (the day, and the pull request with the results) and set `rules_on`. Apply, run the check above, say `rules on`.
4. Accept the program again, and **see that message on the owner's phone:** once the rules are on nobody can read whose chat is in the secret, so this is the proof. A day later, with purpose `trial`, open a made-up copy that was sealed by hand to the real key, and prove each refusal of the
   rules: the same request allowed where it should be and refused where it shouldn't, and the message that followed. KEY-COPIES.md, "Each refusal is
   proved", has the list. For the key's end, use a key made for the test, never this one.
5. Give the service the `family_recovery_key` output (the key's ARN and its public half), by a pull request in dolphin-labs. Only now does it seal copies to it.
6. Open one of those, a made-up household's, in the same way, and say it: `… family-recovery-key-say.py family-stage opened '#1234' <the restore's id>`, with the pull request that
   says that it was the service's copy. Stop the restore's task first: the check above runs again here. The script goes by what the run wrote down itself, once and locked,
   and by AWS's own record of that one approved session. **It counts only if the newest set was opened whole:** not if an older one was taken, a key was missing or nothing
   opened. Until that is said, the identity service's release lets nobody but listed accounts sign in.
7. **From then on, open a copy every two weeks,** in the same way, and say it each time. A copy that can't be opened shows only then, and the last good one is deleted after 11 days.
   - **Each opening needs a restore's id of its own.** What a run wrote down can't be written over, so one that broke off needs a new id as well.
   - **After 15 days without an opening that was said,** the hourly look tells the owner, through its alarm `family-<env>-recovery-check-found`, and then daily. The 15 days begin anew when the
     rules go on again, so after a lift open a copy soon.
   - **The set that was opened is kept** until a newer one was opened, for 20 days, and nothing of it past 22. **A copy could not be opened: at most 5 days are left to repair it,** and about 4 after the first reminder, since those 20 days count from the set's own date. When the rules
     go on again, the script looks at that record anew, since others could write it meanwhile: a set stays named only if the run and AWS say that it was opened, and if it's there.
   - If saying it fails, say it again soon: until it's said, the release's statement is gone too.

An approval's message goes two ways that share nothing but the topic, with its code unless the approving window shows that (`clean_device`, family-owner-sign-in.tf): by mail, which is the topic's own subscription, and to Telegram, through
`family-<env>-recovery-phone`. A code that comes after its 15 minutes isn't shown there. Try both ways, and how long each takes, in step 2. **The code counts, and
never the look of a message:** the bot is the one of Family's other alarms, so whoever has its token can write as it. The chat has to be the owner's alone.

The alarms go to the topic `family-alerts` and its functions, which the copies' own rule keeps as they are ("Family key copies"). So that one is on first.

**To approve a restore,** on an administration machine, as the operator's role. First, once for each new version of the restore's program,
accept it. Take the digest from the build's own signed record on GitHub, not from a file or from what a program prints:

```bash
call() { aws lambda invoke --function-name family-stage-recovery-approver --cli-binary-format raw-in-base64-out --payload "$1" /dev/fd/3 3>&1 >/dev/null; }
call '{"op": "accept", "program": "runner", "definition": "<the task definition's ARN with its revision>", "digest": "sha256:<digest>", "commit": "<the commit of dolphin-labs that the build names, whole>", "why": "<in a few words>"}'
```

Each acceptance stays as a record, with its time and reason, and the same program can be accepted again. For a `trial` one counts after a day, so that a
strange one can still be taken back (at once in the test phase, `family-test-phase.tf`). `practice` doesn't wait, and neither does a real restore, which can't lose a day: the message about its approval then
says first that the program was accepted today. **The commit is only what whoever accepts has said.** The message calls it that ("said to be from"), with the checksum beside it: both stand in the build's own summary.

Then start the restore. When it asks for an approval, it shows the task, the restore's id and the new pair. Approve exactly that:

```bash
call '{"op": "approve", "task": "<the task's ARN>", "purpose": "trial", "restore": "<the restore's id>", "environment": "stage", "pair": 2}'
```

The owner gets a message with the same lines. The code is in it, or in the window where they approved. If they match the restore's screen, type the code there within 15 minutes. A wrong
code spends the approval: make another, and only the newest one counts. For practice the purpose is `practice`. `"op": "withdraw"` takes an accepted program back for good.

**Who sees the code** is said for each environment in `family-owner-sign-in.tf`, before the rules go on:

| Setting | The code is shown | When |
| --- | --- | --- |
| neither (default) | in the owner's usual mail and in Telegram | staging, where everything is made up |
| `clean_device = true` | in the window in which it was approved | the owner has a device that no program of ours reaches |
| `code_mailbox = true` | in one mailbox alone, opened on the owner's own phone and nowhere else | without such a device. Its address is `family_restore_codes` in the people's secret. It gets all messages of the restores in place of the usual mail; Telegram gets them without the code |

A plan with both is refused, and so is a mailbox that is the owner's usual one. **A plan shows that address.** So no plan of these goes into an issue or a pull request, which are public.

**In the owner's own window** (`family-owner-sign-in.tf`) nobody sends them a program to paste. They fetch `scripts/family-approve.sh` from `main` with the line below, whose commit and
checksum stand on the jumpbox's page. The window compares the checksum and runs nothing if it doesn't fit. Then they type one line for each step, `accept ...` or `approve ...`. It shows in words what would be done, waits for `yes`, and sends that one request. What they compare is the same whoever sent the line, so what
counts against a wrong one is the message on the phone: the approving function writes it by itself, and it says first whether something real is opened.

```bash
curl -fsSo approve.sh https://raw.githubusercontent.com/ejc3/aws/<commit>/scripts/family-approve.sh && echo "<checksum>  approve.sh" | sha256sum -c - && . ./approve.sh
```

**To stop the key for good or for now,** its end is asked for: nobody can only switch it off. As the role `family-stage-recovery-key-end`, on an
administration machine, and with the 30 days written out, since a request without them is refused:

```bash
aws kms schedule-key-deletion --pending-window-in-days 30 --key-id "$(terraform output -json family_recovery_key | jq -r .stage.arn)"
```

From then on no copy can be opened. The same role can call it off for 30 days (`aws kms cancel-key-deletion`, then `aws kms enable-key`), and the
copies themselves end within 20. A restore that is running is stopped first (`aws ecs stop-task`): its session lives only in that task.

**To open one copy by hand,** without the hand-out: only while the rules are off, and either while everybody in the key service is made up, or in an emergency with the owner's word for it. The restore's
role can then be taken from an administration machine as well, until a time that stands in the code. Nothing else changes: the key's policy, the bucket's and the rules on the account stay the reviewed ones.

1. A reviewed change sets `by_hand = { until = "<UTC, to the minute>", in = "#<its own number>" }` for the environment in `family-recovery-key.tf`. Apply it at most two hours before that time: earlier or later it opens nothing.
   **A time that wasn't used is taken out, or set to one that has passed, before anything else is applied.** Set too far ahead it opens nothing at first, and then any other apply within its last two hours would.
   **The plan shows two changes in place,** both on `family-<env>-key-copies-restore`: who may take it, and what it may do. Anything else stops it. Announce it first (`scripts/family-announce.sh`).
2. On an administration machine, with the management account's role: `aws sts assume-role --role-arn <that role> --role-session-name by-hand --duration-seconds 3600`, **less than an hour before that time.** Only this name is let in. The session stays in that
   window's environment and goes to no other machine and into no file. Then the program that reads one copy (dolphin-labs `services/identity/restore/open-once.ts`).
3. **The owner is told twice,** within minutes: that the role was taken, and that the key was used. If a message doesn't come, that's a fault to mend before anybody real is let in.
4. **It ends by itself:** from that time on nobody can take the role so, and a session that is still open can do nothing any more. The next apply takes the way in out. **See it once:** right after that time run the program again in the same
   window. AWS has to refuse it at the listing. Then `unset` the credentials. **To end it sooner,** a reviewed change sets the time to one that has just passed. Never take the setting out before the time: the refusal goes with it, and an open session would go on.
5. An hour after that time or later, a second change sets `by_hand = null`. Then look, and write down with the date: `scripts/family-recovery-key-check.py` finds both texts to be the reviewed ones and no grant on the key; step 2
   once more is refused; and the trail of the key's uses since it was made shows the uses of step 2 and no other. **If anything differs:** a new key, before anybody real is let in.

**In an emergency** it's the same change with a new time, if the hand-out can't be used. Taking the rules off first is an apply of its own.

### Family identity mail

`family-identity-mail.tf` makes the role with which Family's identity service sends its sign-in codes on staging. It may make
one call, `ses:SendEmail`, from the one address that Family's API sends from today (`family-account.tf`, `email_sender`). The service
takes the role with the federation token it already has for its key and its locks, so there is no credential to place.

1. Apply it any time after the key broker. It adds a role and its policy, and changes nothing that exists.
2. Give the service the `family_identity_mail` output: `AWS_MAIL_ROLE_ARN`, `AWS_MAIL_REGION`, `MAIL_FROM` and `AWS_MAIL_SET` in
   `services/identity/wrangler.jsonc`, by a pull request in dolphin-labs. Until then it sends nothing.

**It mails Family's test inbox and nobody else** (`family-stage-test-inbox.tf`), and only with the configuration set `family-stage-identity`.
Each plan asks AWS's policy simulator: that inbox yes; a stranger, both together, nobody stated and another set no. An alarm tells of the
first complaint and of two bounces in an hour.

**The set's sending is made off, and no apply turns it on or off.** Only the role `family-stage-identity-mail-switch` does, for the owner's
session on the dev box. With `ACCOUNT` as the Family staging account's id:

```bash
switch() {  # on, off or nothing: how it stands
  creds=$(aws sts assume-role --role-arn "arn:aws:iam::${ACCOUNT}:role/family-stage-identity-mail-switch" --role-session-name mail-switch \
    --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text) || return 1
  ( read -r AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN <<<"$creds"
    export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_REGION=us-west-1
    case "$1" in
      on) aws sesv2 put-configuration-set-sending-options --configuration-set-name family-stage-identity --sending-enabled ;;
      off) aws sesv2 put-configuration-set-sending-options --configuration-set-name family-stage-identity --no-sending-enabled ;;
    esac
    aws sesv2 get-configuration-set --configuration-set-name family-stage-identity --query SendingOptions.SendingEnabled )
}
```

Off, SES refuses each of these mails within seconds, codes to sign in with included. What the service owes waits there, up to 14 days.

### Family web staging

The review account's address is `family_stage_smoke.review_email` in the protected
`people/addresses`, and nowhere in Git or a log. Its household is made up, and holds nobody's own
things: whoever knows the address can sign in. The staging identity service has made-up addresses
of its own ("The accounts that a release's checks sign in as", below).

Terraform sets the `FAMILY_STAGE_SYNC_URL` variable in the `dolphin-labs` repository's main-only
`cloudflare-deploy` environment. The public sync URL matches the one used by Family TestFlight.

Before releasing the web build, copy the public `stage.site_access_aud` from `/infra/family`
into the Family app stack's private staging settings and apply that stack. The API uses the
audience of `cloudflare_zero_trust_access_application.family_stage_check` to verify the
signed assertion from the exact `family-stage` Worker hostname. People sign in once through
Cloudflare Access.

The workflow stops before deploying if a required input is missing. The browser smoke opens
the Worker with its existing hostname-scoped Access service token. It then signs in to Family
with staging's checking account (below), verifies household membership and cleans up the changes it makes.

### Family staging's checking account

`family-stage-check-account.tf` makes one synthetic account that checks of Family's staging sign in with, the way a person
does (dolphin-labs `docs/family/PRODUCTION.md`, "Staging's checking account"). Its address and its code are made by
Terraform, here. **They are never typed, shown, or put in a file, a pull request, a log or a chat:** every step below moves
them through a pipe. No address is opened by any of this, and none of it concerns the remote MCP server.

Do these in order, from a jumpbox except where it says otherwise. Step 1 can be done at any time: the account has no use until staging runs a release with
dolphin-labs #7813. Steps 2 to 4 need that release, since the container's setting and the script are part of it.

1. Apply this repository. It makes the account: `family-stage/check` (administration only), and the secrets
   `FAMILY_STAGE_CHECK_ADDRESS` and `FAMILY_STAGE_CHECK_CODE` in dolphin-labs' main-only `cloudflare-deploy` environment, where both
   checks run.
2. **Not from a jumpbox:** Family's stack is applied from the owner's nextjs container or the Arm metal box, and no other machine
   may. In a dolphin-labs checkout there, add `check_account = true` to `apps/family/.private/family.tfvars` and run
   `apps/family/scripts/apply.sh family`. It makes the container `constellation/nonprod/family-check` in the Family account,
   lets the API's task read it, and restarts the API. Until step 3, `/healthz` says `"checkAccount":"misconfigured"`, and
   everything else works as before.
3. Give the API the account:

   ```bash
   set -o pipefail
   family() { # an aws command in the Family account
     local id ak sk st; id=$(terraform output -json family_terraform | jq -r .account_id)
     read -r ak sk st < <(aws sts assume-role --role-arn "arn:aws:iam::${id}:role/OrganizationAccountAccessRole" \
       --role-session-name family-check --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text)
     AWS_ACCESS_KEY_ID=$ak AWS_SECRET_ACCESS_KEY=$sk AWS_SESSION_TOKEN=$st aws "$@"
   }
   account() { aws secretsmanager get-secret-value --region us-west-1 --secret-id family-stage/check --query SecretString --output text; }
   account | jq -ce 'select(.FAMILY_CHECK)' | tr -d '\n' | family secretsmanager put-secret-value --region us-west-1 \
     --secret-id constellation/nonprod/family-check --secret-string file:///dev/stdin --query Name --output text
   ```

   Within 30 seconds, `curl -s https://family-sync-stage.dolphin-labs.dev/healthz | jq .checkAccount` says `"on"`.
4. Make its household, once. From the same shell, with the dolphin-labs checkout's path in `DOLPHIN`:

   ```bash
   account | jq -r .FAMILY_CHECK | python3 "$DOLPHIN/apps/family/scripts/family-check-household.py"
   ```

   It says `made`. Run again, it says `already there, left as it is`, and changes nothing.

**To change its code** (someone learned it, say), run `terraform apply -replace='random_password.family_stage_check_code'`, then
step 3. The old code stops within 30 seconds, and whoever is
signed in with it is out within three hours. **What they paired stays:** in the checks' household, remove any screen, home bridge or
publish token that no check made. The address is of no use
without the code, so leave it: the household is that address's.

### Family staging's visitor key

Family's staging website signs people in through its Worker, so the API sees one address for all its visitors and counts them as one. With a
key that only the two of them hold, the Worker tells the API who the visitor is, and each is counted alone (dolphin-labs
`docs/family/FAMILY.md`, "The website's visitors"; dolphin-labs-hq/dolphin-labs#8984 and #8991). It is off: there is no container, and sign-in works as before.

**Nobody makes, types or sees the key.** `scripts/family-visitor-key.sh` makes it on a jumpbox and gives it to both sides through pipes:

| Where | Name | Who writes it |
| --- | --- | --- |
| `workers-stage/family`, this account, administration only | `FAMILY_VISITOR_KEY` | the script: this is the record |
| `constellation/nonprod/family-visitor`, the Family account | `FAMILY_VISITOR_KEYS` | the script; Family's stack makes the container |
| the Worker `family-stage` | `FAMILY_VISITOR_KEY` | the script alone, once the API has it. `scripts/workers-stage-secrets.sh family` called by hand gives only the directory's token and leaves this one as it is |

In this order:

1. **In dolphin-labs:** #8984 and #8991 are on `main`, the website and the API are released with them, and Family's stack is applied once with
   `visitor_address` still off. That makes the API's empty container. That stack is applied from the owner's nextjs container or the Arm metal
   box, and no other machine may.
2. **Here:** `local.family_visitor_key_enabled = true` in `workers-stage-secrets.tf`, in a reviewed change, and apply. The plan adds two things, the
   container and its policy.
3. **On a jumpbox:** `scripts/family-visitor-key.sh load`. It refuses while the website is being deployed, since a deploy could lose the key: then try again. The API doesn't use the key before step 4. Until then the
   Worker tries the website's own path, is told that it isn't there, and signs people in the way it did. Its log says so once a minute at most.
4. **In dolphin-labs:** `visitor_address = true` in `apps/family/.private/family.tfvars`, and Family's stack again. Its task is replaced, which takes staging away
   for about two minutes, so announce it.
5. **Check,** all three:
   - `curl -s https://family-sync-stage.dolphin-labs.dev/healthz | jq .visitorAddress` says `"on"`;
   - `npx --yes wrangler@4.147.0 secret list --name family-stage` names `FAMILY_VISITOR_KEY`;
   - sign in on the website by an emailed code, with `wrangler tail family-stage` open. It shows the sign-in's calls, and none of them with "the API did not take a
     signed sign-in call" or "FAMILY_VISITOR_KEY is not set". The first means that the two keys differ: run `load`.

**To change the key,** `scripts/family-visitor-key.sh change`. It takes about two minutes, and sign-in goes on throughout: the API gets the new key
beside the old one, then the Worker gets the new one, then the API loses the old one. **If `load` or `change` stops on
the way, run it again:** it goes on from what is there. Only one runs at a time, on whichever jumpbox: the parameter `/family-staging/visitor-key-change` is there
meanwhile, and says where and since when. If a machine was lost in the middle, it stays, and the next run says how to take it away. The last line has to be "both sides were given the same key". **To go back,** `visitor_address = false`:
the website's visitors share one count again, and sign-in works.

It costs $0.40 a month here and $0.40 in the Family account. Production gets a key of its own, in a change of its own, before its website signs people in.

### Family's calendar connections (production)

`family-connect.tf` prepares `family-connect.dolphin-labs.dev`, the host of Family's connection Worker (dolphin-labs
`docs/family/CALENDARS.md`). Google sends a person back to it after they agree to connect a calendar, and notifies it when a
calendar changes, so `/google/callback`, `/google/notifications` and `/robots.txt` skip Access. The rest of the host stays
behind it. `family_connect_routed` is false: turn it on only after the Worker is deployed in production, with Family's
encryption in place. Then check from outside, signed out, that:

1. `/robots.txt` answers 200 and allows `/google/notifications`;
2. `/google/callback` with a made-up `state`, and `/google/notifications` with a made-up token, are refused by the Worker, not by a login page;
3. `/`, and any path under those three, never reach anything: a login page or the Worker's 404.

### Family's connections on staging

`family-connect-stage.tf` prepares `family-connect-stage.dolphin-labs.dev`, the staging host of the same Worker, for Dolphin Maps
(dolphin-labs `docs/family/MAPS.md`). `/maps/callback` and `/maps/ended` skip Access, and the rest of the host stays behind it.
`family_connect_stage_routed` is false: first deploy the Worker with `workers_dev` and `preview_urls` both `false` (Terraform also
holds `cloudflare_workers_script_subdomain` off once routed), then turn `family_connect_stage_routed` on in a change of its own.
Then check from outside, signed out, that:

1. `/maps/callback` with a made-up `state`, and `/maps/ended` with a made-up signature, are refused by the Worker, not by a login page;
2. `/`, and any path under those two, never reach anything: a login page or the Worker's 404.

### Family staging's test inbox

A mailbox for the check that deletes real accounts on staging (`family-stage-test-inbox.tf`, `family-test-inbox/inbox.mjs`).
One address, the local part `check` (and its `+` forms) on `family-test.dolphin-labs.dev`, goes through Cloudflare Email Routing to a Worker, which
keeps only Family's sign-in mail with DMARC passed, for a day, and hands it only to dolphin-labs'
`family-deletion-check.yml` on `main`. Family's staging account holds only the subdomain's verification as a recipient,
because its mail is still in Amazon's sandbox. `family_stage_test_inbox_enabled = false` makes the Worker keep nothing and
answer 404.

**By hand, once, before the first apply:** Cloudflare dashboard, account, `dolphin-labs.dev`, Compute, Email Service, Email
Routing, the apex domain's Settings, under Subdomains enter `family-test` and submit. Check that `dolphin-labs.dev`'s own MX
records are unchanged. Don't declare it with `cloudflare_email_routing_dns`: destroying that resource turns Email Routing off
for the whole zone, and the apex's own `cloudflare_email_routing_dns.dolphin` is that resource: the plan after
this step must show no change to it: stop if it shows one. To take the subdomain out again, remove it on the same Settings page.

**Also before the apply:** in Family's staging account, `aws sesv2 get-account --region us-west-1` says whether mail is still
sandboxed (`ProductionAccessEnabled`). The plan is written for sandboxed; say which it was.

**After the apply:** `https://family-test-inbox.dolphin-labs.dev/` answers 404 with nothing in it. Then ask staging for a
sign-in code for `check+trial` at `family-test.dolphin-labs.dev` and see the Worker's KV namespace hold one key. If Family's task
is refused the send (AccessDenied in its log), sandboxed SES wants the recipient's identity in its policy too: add that one
identity to the policy that sends the codes (dolphin-labs' task policy today, `family-stage-identity-mail` once staging signs
in through the key service), keeping the `ses:FromAddress` condition, and nothing wider. If no key appears,
the Email Routing activity log says whether the message reached the Worker.

**For a rehearsal our agents read it too,** at a host of its own, `family-test-inbox-read.dolphin-labs.dev`. All of it is behind Access with the token
`workers-stage-agents/access` alone, and the Worker checks Access's token itself. `POST /message` with `{"to": "<address>"}` gives what came for
one of the drawn addresses (`review`, `tests`: below) and deletes it, as for the check. Every other address, method and token gets an empty 404.
`family_stage_test_inbox_readable = false` takes that host away again.

### Family production's test inbox

For the trial in production before the first household (dolphin-labs-hq/dolphin-labs#10527): our own made-up people get real mailed
codes there, and our agents have to read them. `family-production-test-inbox.tf`, on for the trial (`family_production_test_inbox_enabled`).
It goes off again after it, and then nothing of it exists. A second Worker of the same file as staging's inbox, with a store, a hostname and a pass of its own. It keeps
only the code, for ten minutes, and gives it once.

**Before the first apply:** production's mail sender is applied (`family_production_email_enabled`). And by hand, as for staging's inbox
above and with the same care for the apex: enable Email Routing for the subdomain `family-smoke`. The plan after that step must show no change to
`cloudflare_email_routing_dns.dolphin`.

**After the apply:** `https://family-prod-test-inbox.dolphin-labs.dev/` leads to Access's login, and with the pass answers 404. An agent reads a
code with the two headers of `workers-stage-agents/family-prod-test-inbox` on curl's stdin, as for staging:
`GET /code?to=check%2Bname%40family-smoke.dolphin-labs.dev` answers `{"codes":[{"id":"<when, in ms>-…","code":"…"}]}`, newest first.

**When the trial is over:** set the switch to false and apply. The pass, its secret, the store and the hostname go with it. Then take the
subdomain out of Email Routing on the same Settings page. The pass ends by itself after ninety days.

### Family staging identity

`family-identity-stage.tf` gives Family's staging identity service (dolphin-labs `services/identity`) its one address,
`https://family-identity-stage.dolphin-labs.dev`. All of it is behind Access except the two documents AWS reads to verify
the key broker's tokens. dolphin-labs deploys the Worker's code from `main`, closed: it has no account, sign-in or key
route, so it holds nobody's data.

Do these on the primary jumpbox, once dolphin-labs' first `deploy-family-identity` run has made the Worker:

1. Apply as usual. The plan imports the Worker's URL switches (off), and adds the hostname, two Access applications, two
   policies, a service token, the secret container `workers-stage/family-identity`, and two secrets and a variable in
   dolphin-labs' `cloudflare-deploy` environment. It changes nothing that serves. If the Worker does not exist yet, the
   import fails: wait for the deploy and plan again.
2. Make the signing key and load it into the Worker. The key is never shown:

   ```bash
   node scripts/family-identity-stage-key.mjs
   scripts/workers-stage-secrets.sh family-identity
   ```

3. Check it from outside, with no credential. The two documents answer 200, and everything else goes to the sign-in:

   ```bash
   H=https://family-identity-stage.dolphin-labs.dev
   for p in /aws-federation/.well-known/openid-configuration /aws-federation/.well-known/jwks.json / /health /v1/me; do
     curl -sS -o /dev/null -w "%{http_code} $p\n" "$H$p"
   done
   # Paths that climb out of a public one. None may answer 200 or 503:
   for up in '\..' '/..' '/%2e%2e'; do
     curl -sS --path-as-is -o /dev/null -w "%{http_code} $up\n" "$H/aws-federation/.well-known/jwks.json$up$up$up/health"
   done
   ```

4. Run dolphin-labs' `deploy-family-identity` workflow again. Its check now runs against the hostname and fails closed.

**Later, before dolphin-labs opens the first route there:** the key that people's app tokens are signed with, beside the federation
key, which stays as it is.

```bash
node scripts/family-identity-stage-key.mjs app-token &&
  scripts/workers-stage-secrets.sh family-identity &&
  npx --yes wrangler@4.147.0 secret list --name family-identity-stage   # names only: both keys
```

The first command makes nothing while the service that is deployed doesn't know the key yet, since its check would then refuse every later
deploy, nor while a deploy is running, which could lose it. Then try again later. If a deploy started in between, list the names again after it,
and load again if one is missing.

It opens nothing by itself: which routes exist is a setting in dolphin-labs.

**The same for the key that signs the copies of Family's encryption keys,** once the copies are to be switched on: `copies` in place of
`app-token`. It prints the key's public half, which isn't secret. Keep it with what a restore uses, since that is how a restore knows that a
copy is the service's own. Asked again, it prints it again and makes nothing.

**The accounts that a release's checks sign in as, and the two that our agents sign in with,** once dolphin-labs has deployed the service that knows them
(dolphin-labs `docs/IDENTITY-SERVICE.md`, "Codes on staging"). Both work on staging alone.

```bash
node scripts/family-identity-stage-key.mjs checks &&
  node scripts/family-identity-stage-key.mjs review &&
  node scripts/family-identity-stage-key.mjs load
```

- **`checks`** makes two accounts, a parent and somebody who isn't one: addresses where no mail can come, each with a code that doesn't change. Nobody types or
  sees either.
- **`review`** draws two addresses of Family's test inbox (above), for a made-up household of two. Whoever knows one of them can sign in with it, since its code is shown in
  the app, so the accounts behind both are a made-up household's and nobody's. Nobody types or picks them. What
  the service mails them stays in that inbox for a day and reaches nobody. Asked again, `review` makes nothing, and it fails where the container has an address that it didn't draw.
- **`tests`** draws ten more addresses there, for a rehearsal of what the service mails. Their codes are really mailed and never shown, so whoever wants one reads the inbox.
- **`load`** runs `scripts/workers-stage-secrets.sh family-identity`, and refuses while a deploy of the service is running. If one moved in between, it says that the new
  values may be lost: run it again then. The Worker's list of names wouldn't show that, since an old value has the same name.
  Once the Worker has them, it puts the two shown addresses into `workers-stage-agents/family-identity-review` (`first`, `second`), and the ten of `tests`, if there are any,
  into `workers-stage-agents/family-identity-tests` (`addresses`), where our agents read them. The readers of both are those of `workers-stage-agents/access`.
- **If somebody has learned a check's code:** `checks anew`, then `load`, until it says `loaded`. The addresses stay, and whoever signed in with an old code is out within an hour. What to
  clean up in its household is in dolphin-labs' document. For two new shown addresses:
  `review anew`, then `load`. While staging lets in listed accounts alone, whoever signed in with an old one is out within half an hour, and new addresses are new
  accounts: a household made with the old ones has to be made again.
- **Nothing outside the Worker has the checks' codes yet.** The check that signs in with them comes with dolphin-labs' first open routes, and gets them then.

Then staging's key broker can be switched on ("Family key broker (A7)", above): IAM reads the two documents when it creates
the federation provider. Replacing the signing key is not built: the key script leaves a container that has a value
alone. Do not edit the value by hand, which would show the key. dolphin-labs#7664 tracks a command for it.

### Costume Party's accounts on staging

`costume-accounts-stage.tf` gives Costume Party's own accounts (dolphin-labs `services/identity`, `env.costume`; the plan is its
`docs/ACCOUNTS.md` 11.2) what Family's staging identity has above, all of it Costume's own: the address
`https://costume-accounts-stage.dolphin-labs.dev`, KMS keys and lock tables (`costume-accounts-stage-keys.tf`) and a mail role
(`costume-accounts-stage-mail.tf`). The keys, tables and mail are in the Dolphin account, where Costume's server runs. Everything but the
empty secret container `workers-stage/costume-accounts` waits for one of four switches. Each switch is a change of its default in
`costume-accounts-stage.tf`, in a pull request of its own. In order, on the primary jumpbox:

1. Apply. It makes the container. Then make the two signing keys. They are never shown:

   ```bash
   node scripts/costume-accounts-stage-key.mjs
   ```

2. Once dolphin-labs' first deploy has made the Worker `costume-accounts-stage`, load them:

   ```bash
   scripts/workers-stage-secrets.sh costume-accounts
   ```

   At any time after that, and before dolphin-labs opens the first route, one address whose code is shown. Staging lets in listed addresses alone, and without
   this one nobody is on the list. It is a made-up mailbox at Amazon's simulator; the service answers with its code and mails none. Whoever knows it can sign
   in with it, so it stays out of files, issues and chats. This draws it once and also puts it into `workers-stage-agents/costume-accounts-review` (`address`), an empty container
   that waits for no switch either, whose readers are those of `workers-stage-agents/access`. dolphin-labs' deploy check admits the name already (`deploy-check.mjs`, `costume`, `mayHold`). Load it while no deploy of
   the service runs:

   ```bash
   node scripts/costume-accounts-stage-key.mjs review &&
     scripts/workers-stage-secrets.sh costume-accounts
   ```

3. Turn on `costume_accounts_stage_address_enabled` and apply. If the Worker does not exist yet, the import of its URL switches fails: wait for
   the deploy and plan again. Then check it from outside with step 3 of "Family staging identity", with
   `H=https://costume-accounts-stage.dolphin-labs.dev`: the two documents answer 200, and everything else goes to the sign-in.
4. First confirm in the Dolphin account that `OrganizationAccountAccessRole`'s trust policy still names only this management account's root (once the guards are attached, only that role administers Costume's keys, locks and mail). Then turn on `costume_accounts_stage_keys_enabled` and apply. IAM reads the two documents then. **It can't be turned off again:** the keys, tables,
   roles and account rules refuse deletion. A failed first try, and the checks after the apply, are as in "Family key broker (A7)" and
   "Family key locks", with the names `costume-stage-key-broker` and `costume-stage-key-locks`, in the Dolphin account. Give dolphin-labs' `env.costume` the output
   `costume_accounts_stage_keys`.
5. Turn on `costume_accounts_stage_mail_enabled` and apply (attaches `costume-stage-identity-mail-guard` to the Dolphin account before making the role and sending domain). Give `env.costume` the output `costume_accounts_stage_mail`. The set's sending is off. To
   turn it on, in a session as the Dolphin account's administering role:
   `aws sesv2 put-configuration-set-sending-options --region us-west-1 --configuration-set-name costume-stage-accounts --sending-enabled`
   (`--no-sending-enabled` stops it again). It can mail Amazon's mailbox simulator and the owner (`people/addresses`), and nobody else.
6. Only once dolphin-labs' deploy check lets the Worker hold `GOOGLE_CLIENT_SECRET` (its `env.costume` entry in `services/identity/scripts/deploy-check.mjs`;
   before that, a loaded secret stops every deploy of it): Costume's staging web client is in Google's console ("Costume accounts, staging (web)", in
   testing, so its listed test users alone get in). Google shows a client's secret once, when it is made. Add a new secret to the client, copy
   it, and give it to the container without showing it. Then load it, and disable the client's older secret in the console:

   ```bash
   read -rs S && printf %s "$S" | node scripts/costume-accounts-stage-key.mjs google; unset S
   scripts/workers-stage-secrets.sh costume-accounts
   ```
7. Only once dolphin-labs' deploy check lets the Worker hold `OIDC_SIGNING_KEYS` and `OIDC_SECRET` (the same `env.costume` entry, for the same reason): the two
   secrets of signing in inside the Costume app. The first signs the app's access tokens, and its refresh tokens and nonces are made with the second. Neither is shown. Asked
   again, it makes nothing, since new ones would sign everybody out:

   ```bash
   node scripts/costume-accounts-stage-key.mjs sign-in
   scripts/workers-stage-secrets.sh costume-accounts
   ```
8. Only once dolphin-labs has opened these routes in `env.costume` and the check after that deploy has passed, with the routes still behind Access: turn on
   `costume_accounts_stage_routes_enabled` and apply. What the app, Costume's server and a mail's link call then answers without the Access sign-in, each
   address by itself, and what is beneath one stays behind it. Check from outside, with no credential. The first seven may not be 302, and the rest must be:

   ```bash
   H=https://costume-accounts-stage.dolphin-labs.dev
   for p in /auth/challenge /v1/me /v1/waits /v1/waits/leave/no /v1/stop /auth/keep /v1/server/ended \
     /health /v1/me/x /v1/waits/x /v1/waits/act /v1/waits/leave/no/x /auth/x /v1/keys /v1/identities/link /v1/recovery/complete /v1/emails/remove; do
     curl -sS -o /dev/null -w "%{http_code} $p\n" -X POST -H 'content-type: application/json' -d '{}' "$H$p"
   done
   ```

   To shut them again, set it to `false` and apply.
9. **A test person who signs in by Apple.** Only once dolphin-labs' deploy check lets the Worker hold `TEST_ADDRESSES` (the same `env.costume` entry, for the same
   reason as step 6), and that version is deployed. Of Apple's addresses the service trusts only the relay ones (Hide My Email), and lets in only those on its list. The
   tester's is under Sign in with Apple in their iPhone's settings once they have tried to sign in to Costume Party. It is private: in no file, issue or chat. The list is always
   given whole, up to twelve with a space between:

   ```bash
   read -rs A && printf %s "$A" | node scripts/costume-accounts-stage-key.mjs testers; unset A
   scripts/workers-stage-secrets.sh costume-accounts
   ```

10. **The owner, the one real person who may sign in there,** by a code mailed to them. Only once dolphin-labs' deploy check lets the Worker hold `PERSON_ADDRESS`
   (the same `env.costume` entry, for the same reason as step 6), that version is deployed, and the mail role's change is applied. Nobody types the address: the
   script reads it from `people/addresses`, as the role does. Then turn on the set's sending (step 5's command):

   ```bash
   node scripts/costume-accounts-stage-key.mjs owner &&
     scripts/workers-stage-secrets.sh costume-accounts
   ```

   To take it back: `--no-sending-enabled` stops the mail at once, and taking `PERSON_ADDRESS` out of the container and the Worker signs them out at the next renewal.

### Family's note key (staging)

Family's staging API signs its notes to the identity service with a key of its own: what it has done itself about a household. The API
alone holds the key, in `constellation/nonprod/family-note` in the Family account. The identity service holds only the public half, as a
setting that is no secret.

1. dolphin-labs' release and its apply of Family's stack make the container. **The container isn't made from a jumpbox,** as for the checking account above; only its value is.
2. On the primary jumpbox, in the applied checkout: `node scripts/family-note-key.mjs`. It makes the key once and prints the public half.
   Asked again, it makes nothing, and prints it again only if this role may read the container, which dolphin-labs' private settings
   say. So take the half from the first run. Before step 1 it says that the container isn't there.
3. The public half goes into `FAMILY_NOTE_KEYS` of dolphin-labs' `services/identity/wrangler.jsonc`, by a pull request there.

Replacing it isn't built. The order is in the script's head: the new public half in beside the old one, then the new key here, then the
old public half out.

### Family's server at the directory (staging)

Family's staging API reaches the identity service, the directory, through Access with a service token of its own (`family-directory-access.tf`).

1. Apply this repository. It makes the token, one Access application with its policy, and `family-stage/directory-access` (administration only).
2. dolphin-labs' release and its apply of Family's stack make the container `constellation/nonprod/family-directory-access` and let the API read it. **The container
   isn't made from a jumpbox,** as for the checking account above; only its value is.
3. On the primary jumpbox, in the applied checkout: `scripts/family-directory-access.sh`. It puts both halves into that container and shows neither. It answers with the
   container's name. Before step 1 or 2 it stores nothing and says so. It can be run again at any time.
4. Only then dolphin-labs switches the directory on for the API, which reads the token when it starts. Its log then says whether it asks through Access or without.

**The token lasts a year.** From 60 days before its end every plan here warns. Then raise its `duration` in `family-directory-access.tf` and apply: it lasts anew from that
moment, and nothing has to be loaded again.

**To give it a new secret,** after a leak say, in this order:

1. On the token in `family-directory-access.tf`, set `client_secret_version` one higher (it begins at 1) and `previous_client_secret_expires_at`, both in one change: the provider
   takes neither alone. After a leak the time is the present moment, so that the old secret ends with the apply. Without a leak it is a day ahead. Both lines stay in the
   file afterwards. If the apply fails half way, apply again before going on.
2. After a leak, "Revoke existing tokens" on this application in Cloudflare's dashboard. A session that began before lasts 15 minutes at most.
3. Step 3 above.
4. The API reads the token when it starts, so it is started again (dolphin-labs' release or apply). Until then it is without the directory, if the old secret has ended.
   **A known limit:** before this is ever done to a production with people in it, the API has to read the token while it runs.

### Family's website at the directory (staging)

Family's staging website signs people in at the identity service, through its Worker (dolphin-labs-hq/dolphin-labs#9134). It gets through Access with a token
of its own (`family-directory-site.tf`).

1. Apply. It makes the token, one Access application with its policy, and `workers-stage/family/terraform` (administration only).
2. On the primary jumpbox, while no `family-deploy-web` runs in dolphin-labs: `scripts/workers-stage-secrets.sh family`. It gives the Worker both halves and
   nothing else. `npx --yes wrangler@4.147.0 secret list --name family-stage` then names both. Nothing uses them before dolphin-labs switches that sign-in on.

It lasts a year and is renewed as the server's is (above), with nothing to load. It gets a new secret in the same way too, with the token in `family-directory-site.tf`, and step 2 here
in place of the script there. The Worker has it at once.

### Family staging MCP

`family-mcp-stage.tf` prepares Family's remote MCP Worker, `family-mcp-stage` (dolphin-labs `apps/family/mcp`), behind
two switches. Both are false, so merging and applying creates nothing. Flip them in this order:

1. **`family_mcp_stage_enabled = true`**, apply. It creates the Access for SaaS (OIDC) application, which admits the
   family allowlist (`cc_games_allowed`) only, the `family-mcp-stage-oauth` KV namespace with its id as
   `FAMILY_MCP_STAGE_KV_ID` in dolphin-labs' main-only `cloudflare-deploy` environment, the service secret, and
   `workers-stage/family-mcp` (administration only, every value Terraform's). Nothing is routable.
2. dolphin-labs deploys the Worker from `main` through that environment, with `workers_dev` and `preview_urls` false.
   Then run `scripts/workers-stage-secrets.sh family-mcp`. It refuses the load unless all eight names are present.
3. Give the API the same service secret. In dolphin-labs, add `FAMILY_SERVICE_SECRET` to the staging task's `secrets`
   (`apps/family/infra/apps/family`). From a jumpbox, put the value into the Family account's
   `constellation/nonprod/family-service` on stdin:

   ```bash
   FAMILY=$(terraform output -json family_terraform | jq -r .account_id)
   read -r AK SK ST < <(aws sts assume-role --role-arn "arn:aws:iam::${FAMILY}:role/OrganizationAccountAccessRole" \
     --role-session-name family-service --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text)
   aws secretsmanager get-secret-value --region us-west-1 --secret-id workers-stage/family-mcp \
     --query SecretString --output text | jq -c '{FAMILY_SERVICE_SECRET}' |
     AWS_ACCESS_KEY_ID=$AK AWS_SECRET_ACCESS_KEY=$SK AWS_SESSION_TOKEN=$ST aws secretsmanager put-secret-value \
       --region us-west-1 --secret-id constellation/nonprod/family-service --secret-string file:///dev/stdin
   unset AK SK ST
   ```

   Then apply the Family app stack, which starts a task that reads it.
4. The stage operator checks the OAuth gate before routing. The application's only policy is `cc_games_allowed`.
   A browser signed in outside the allowlist is refused at the application's authorization URL.
   `npx wrangler secret list --name family-mcp-stage` shows the eight names.
5. **`family_mcp_stage_routed = true`**, apply. The hostname `family-mcp-stage.dolphin-labs.dev` goes to the Worker,
   and then an exact-host Access bypass, so MCP clients reach `/mcp` without the `*.dolphin-labs.dev` GitHub login. The
   plan refuses this switch without the first one.

Acceptance uses a synthetic household. Check that a signed-out call to `/mcp` gets 401. Start one change from an
authorized staging MCP client and open the returned `/requests/` link as its parent. The change must start only after
that approval. Remove the scratch fixture afterwards.

To withdraw it, set `family_mcp_stage_routed = false` and apply. The bypass goes first, then the hostname. The first
switch stays on once the Worker is bound to the KV namespace (`prevent_destroy`). To rotate the service secret, run
`terraform apply -replace='random_password.family_mcp_stage_service[0]'`, then repeat steps 2 and 3.

### Lights' accounts on staging

`lights-accounts-stage.tf` gives Lights' own accounts (dolphin-labs `services/identity`, `env.lights`; the plan is its
`docs/lights/LIGHTS-ACCOUNTS.md`, step 4) the address `https://lights-accounts-stage.dolphin-labs.dev`, behind Access, and
`lights-accounts-stage-mail.tf` the DNS of their sending domain. They are for made-up test people alone. The KMS keys, lock tables, roles, sending
domain and the secret container `workers-stage/lights-accounts` are in the Dolphin account, and dolphin-aws makes them (its
`lights-accounts-stage.tf`). Here everything waits for four switches, but for two keys and one made-up address (after the list). Each is a change of its default in `lights-accounts-stage.tf`, in a pull
request of its own. In order, with what the other two repositories do between; what is here runs on the primary jumpbox:

1. dolphin-aws' apply has made the container, empty (dolphin-aws#363). Make the two signing keys and two made-up people into it, and load them. None
   of it is ever shown. The load comes **before** dolphin-labs' first deploy: it makes the Worker `lights-accounts-stage`, with nothing in it but its
   secrets.

   ```bash
   node scripts/lights-accounts-stage-key.mjs &&
     scripts/workers-stage-secrets.sh lights-accounts
   ```

   The load also gives the Worker the private key of `lights/apple-key`, if that has a value. It does nothing there before step 8.
2. Turn on `lights_accounts_stage_address_enabled` and apply. The plan imports the Worker's URL switches (off), and fails if step 1 hasn't made the
   Worker. It adds the hostname, two Access applications, two policies, a service token, and two secrets and a variable in dolphin-labs'
   `cloudflare-deploy` environment. Check it from outside, with no credential. The two documents don't go to the sign-in, but answer with an error
   (500) until step 3; everything else goes to the sign-in (302):

   ```bash
   H=https://lights-accounts-stage.dolphin-labs.dev
   for p in /aws-federation/.well-known/openid-configuration /aws-federation/.well-known/jwks.json / /health /v1/keys /v1/app/me; do
     curl -sS -o /dev/null -w "%{http_code} $p\n" "$H$p"
   done
   ```

3. dolphin-labs deploys the service for the first time, with every route shut (`gh workflow run deploy-lights-accounts.yml --ref main`). Before step 2
   that workflow says what is missing and deploys nothing. The two documents then answer 200.
4. dolphin-aws turns on its keys, when IAM reads the two documents, and then its mail.
5. Turn on `lights_accounts_stage_mail_dns_enabled` and apply: five records for `lights-mail.dolphin-labs.dev`. The plan reads the three DKIM tokens
   from the domain at Amazon, and fails if dolphin-aws hasn't made it. Nobody can be mailed: the role may mail Amazon's mailbox simulator alone, and
   sending is made off.
6. dolphin-labs names the keys and the mail in `env.lights`, opens the routes and deploys again. The check after that deploy passes with the routes still
   behind Access.
7. Turn on `lights_accounts_stage_routes_enabled` and apply. The app's thirteen addresses then answer without the Access sign-in, each by itself, and
   what is beneath one stays behind it. Lights' staging site gets a token for `GET /v1/keys`, `POST /v1/identity/held` and `POST /v1/identity/stands`,
   which stay behind Access. After a deploy of the site has finished, give it the token:

   ```bash
   scripts/workers-stage-secrets.sh lights
   ```

   Check from outside. The first two may not be 302, and the rest must be:

   ```bash
   H=https://lights-accounts-stage.dolphin-labs.dev
   for p in /v1/app/me /v1/app/signin-nonce /v1/app/me/x /v1/app/mail-stop /v1/identity/held /v1/identity/stands /v1/keys/request; do
     curl -sS -o /dev/null -w "%{http_code} $p\n" -X POST -H 'content-type: application/json' -d '{}' "$H$p"
   done
   ```

   And with the site's service token (headers on stdin, never on the command line), the first three may not be 302, and the three beneath them must be:

   ```bash
   { set +x; } 2>/dev/null
   H=https://lights-accounts-stage.dolphin-labs.dev
   SITE_HEADERS=$(aws secretsmanager get-secret-value --region us-west-1 --secret-id workers-stage/lights/terraform \
     --query SecretString --output text | jq -r '"CF-Access-Client-Id: \(.LIGHTS_ACCOUNTS_ACCESS_ID)\nCF-Access-Client-Secret: \(.LIGHTS_ACCOUNTS_ACCESS_SECRET)"')
   for p in /v1/keys /v1/identity/held /v1/identity/stands /v1/keys/request /v1/identity/held/x /v1/identity/stands/x; do
     printf '%s\n' "$SITE_HEADERS" | curl -sS -o /dev/null -w "%{http_code} $p\n" -H @- "$H$p"
   done
   unset SITE_HEADERS
   ```

8. For Sign in with Apple. **The key** that revokes it when somebody deletes their account: if step 1's load said that `lights/apple-key` has no value,
   load again once it has one, while no deploy of the service runs. Then give dolphin-labs its two ids, for the settings `APPLE_KEY_ID` and
   `APPLE_TEAM_ID`. They are no secrets, and this shows them alone. A deploy that names them before the key is loaded is refused:

   ```bash
   aws secretsmanager get-secret-value --region us-west-1 --secret-id lights/apple-key --query SecretString --output text |
     jq '{APPLE_KEY_ID, APPLE_TEAM_ID}'
   ```

   **A real sign-in:** of Apple's addresses the service trusts only the relay ones (Hide My Email), and lets in only those on its list. The tester's is
   under Sign in with Apple in their iPhone's settings once they have tried to sign in. It is private: in no file, issue or chat. The list is always given
   whole, up to twelve with a space between:

   ```bash
   read -rs A && printf %s "$A" | node scripts/lights-accounts-stage-key.mjs testers; unset A
   scripts/workers-stage-secrets.sh lights-accounts
   ```

9. **The sign-in page,** so that somebody who connects an agent signs in with the same account as in the app. First, an apply with every switch as it is makes the agent
   server's key. Give dolphin-labs its public half and its name, which are no secrets:

   ```bash
   terraform output -json lights_accounts_stage_agents_public_key
   ```

   Only once dolphin-labs' deploy check (`services/identity/scripts/deploy-check.mjs`, `lights`) lets the Worker hold `OIDC_SIGNING_KEYS` and `OIDC_SECRET` (before that,
   a loaded secret stops every deploy of it), make the page's own key and secret and load them while no deploy of the service runs:

   ```bash
   node scripts/lights-accounts-stage-key.mjs sign-in &&
     scripts/workers-stage-secrets.sh lights-accounts
   ```

10. dolphin-labs puts that half into `services/identity/src/clients.ts`, opens the page's six addresses and deploys the service. Then turn on
    `lights_accounts_stage_page_enabled` and apply, with step 11's switch in the same change: that one does nothing before its load. Check from outside, over IPv4
    and again over IPv6 (`curl -4`, `curl -6`). The first two may not be 302, and the rest must be:

    ```bash
    H=https://lights-accounts-stage.dolphin-labs.dev
    for p in /auth/authorize /.well-known/jwks.json /auth/authorize/x /auth/signin /auth/callback /auth/logout /auth/revoke /.well-known/openid-configuration; do
      curl -sS -o /dev/null -w "%{http_code} $p\n" "$H$p"
    done
    ```

11. **The last switch:** `lights_mcp_stage_accounts = true` (`lights-mcp-stage.tf`), apply, and, once step 10's check is right, `scripts/workers-stage-secrets.sh lights-mcp`
    after a deploy of the agent server has finished. Its `/healthz` then says `accountSignIn: on`, and "Continue with email" on its page is the Dolphin account.
    Agents that are connected already notice nothing. **In the next minute** `/healthz` has to say `accountKey: on` too: the service takes the server's key and refuses a
    spoiled signature beside it. Where it says `off`, take it back at once. To take it back, delete the two names from the Worker, since the loader never does, then set it `false` and apply. "Email" is then
    Access's again, and agents that an account connected go on:

    ```bash
    for name in LIGHTS_ACCOUNTS_ISSUER LIGHTS_ACCOUNTS_KEY; do wrangler secret delete "$name" --name lights-mcp-stage; done
    ```

**The agent server's own key,** behind no switch either (`tls_private_key.lights_accounts_stage_agents`). It is never made anew by accident, as the site's: with another one nobody
can connect an agent by email until dolphin-labs has deployed the new public half.

**The site's own key,** behind no switch, so that the service can know it before the routes open. Lights' staging site signs what it asks
`/v1/identity/stands` with it. Terraform makes it once (`random_bytes.lights_accounts_stage_site_key`) into the site's container as `DOLPHIN_ACCOUNTS_KEY`. After the
apply that makes it, give it to the site while no deploy of the site runs, and print its public half, which is no secret. dolphin-labs sets that as
`APP_SERVER_KEYS` in `env.lights`:

```bash
scripts/workers-stage-secrets.sh lights
node scripts/lights-accounts-stage-key.mjs site-public
```

It is never made anew by accident: `prevent_destroy` refuses that, and its block stays in the file, since the protection goes with it. With another key the
service refuses everything that the site signs, until dolphin-labs has deployed the new public half. To change it on purpose is a pull request of its own: a
second `random_bytes` beside this one, whose public half the service knows beside the old one (it takes two) before the site gets the new key.

**One address whose code is shown,** to try signing in by a code. It is a made-up mailbox at Amazon's simulator. The service answers with its code and
mails none, once step 6 has opened the routes. Whoever knows the address can sign in with it, so it belongs to a made-up person and stays out of files, issues and
chats. This draws it once and also puts it into `workers-stage-agents/lights-accounts-review` (`address`), whose readers are those of
`workers-stage-agents/access`. Load it while no deploy of the service runs:

```bash
node scripts/lights-accounts-stage-key.mjs review &&
  scripts/workers-stage-secrets.sh lights-accounts
```

The first switch stays on (`prevent_destroy`). To shut the open addresses again, reverse the switches in order: first complete step 11's MCP rollback
if `lights_mcp_stage_accounts` is on (its precondition requires the page), then set `lights_accounts_stage_page_enabled = false` (its validation requires
the routes), and then set `lights_accounts_stage_routes_enabled = false` and apply. The site keeps the two names of its token, which then opens nothing,
until `wrangler secret delete` takes them from `lights-stage`.

### Lights' made-up test people

`lights-test-people.tf` gives Lights' staging site and its agent server eight made-up people, so that our agents can walk every road there as somebody
new, through the real sign-ins. Each is one drawn address on `dolphin-labs.dev`, admitted by the code that Cloudflare Access mails it. A Worker
of their own (the file of Family's test inboxes) takes that mail and gives it once, to `workers-stage-agents/access` alone. The addresses are in
`workers-stage-agents/lights-test-people` (`addresses`), with the same readers. Production's applications never have the policy.

There is no step by hand and no order: one apply. Its plan adds eighteen resources and changes two Access applications (`lights_stage_smoke`,
`lights_mcp_stage_oidc`), each by one more policy. It shows no change to `cloudflare_email_routing_dns.dolphin` and none to Family's inboxes: stop
if it does. **Before it,** see that the account has eight Zero Trust seats to spare: each of them who signs in takes one.

**At Lights' accounts service** (so that an agent can be connected by their Lights account): apply, then
`scripts/workers-stage-secrets.sh lights-accounts`, which puts the eight on that Worker's list (alongside any Apple relay addresses, up to twelve total).
Update `MAIL_ONLY_TO` in dolphin-labs-hq/dolphin-labs to admit `lights-test+*` at this domain and deploy the service, allow its role at Amazon to mail
`lights-test+*` at this domain in dolphin-labs-hq/dolphin-aws, and turn its configuration set's sending on; before that mail is refused and nothing else
changes. Load it again after one of them is replaced.

**After the apply,** from a machine whose role may read the two containers:

1. Signed out, the inbox leads to Access's sign-in (302), and with the agents' token a `GET` answers an empty 404:

   ```bash
   { set +x; } 2>/dev/null
   H=https://lights-test-inbox.dolphin-labs.dev
   curl -sS -o /dev/null -w "%{http_code}\n" "$H/message"
   aws secretsmanager get-secret-value --region us-west-1 --secret-id workers-stage-agents/access --query SecretString --output text |
     jq -r '"CF-Access-Client-Id: \(.client_id)\nCF-Access-Client-Secret: \(.client_secret)"' |
     curl -sS -o /dev/null -w "%{http_code}\n" -H @- "$H/message"
   ```

2. Ask for a code at the staging site's sign-in as the first of them. dolphin-labs' `apps/lights/scripts/test-person.mjs code 1` then prints it. This is the
   one thing not known before the apply: that Access's own mail reaches the Worker and passes its checks. If no code comes, the Worker's log says
   why in a word (`from`, `no-verdict`, `dmarc`, `dmarc-domain`), and the Email Routing activity log whether the mail came at all.
3. With that code the site opens with no house in it. An agent that connects to `https://lights-mcp-stage.dolphin-labs.dev/mcp` and chooses Continue with
   email as the same person sees that person's houses and no other.
4. The same address at production's page is mailed nothing.

**A new person in place of a used one:** `terraform apply -replace='random_password.lights_test_person["3"]'`.
**To take it all back:** `terraform apply -var lights_test_people_enabled=false`, and the default in a pull request. Then run
`scripts/workers-stage-secrets.sh lights-accounts` to drop the eight from the accounts Worker while preserving any Apple relay addresses in
`workers-stage/lights-accounts`; if no relay addresses remain, also run `wrangler secret delete TEST_ADDRESSES --name lights-accounts-stage`, since
the loader never deletes omitted names.

### Lights staging MCP

`lights-mcp-stage.tf` prepares Lights' remote MCP Worker, `lights-mcp-stage` (dolphin-labs `apps/lights/mcp`), so that AI
agents can use the staging site as the person who connects them.

1. **Apply** (`lights_mcp_stage_enabled` is on). It creates the Access for SaaS (OIDC) application, which admits the family
   allowlist (`cc_games_allowed`) and the made-up test people (above) only, the `lights-mcp-stage-oauth` KV namespace with its id as `LIGHTS_MCP_STAGE_KV_ID`
   in dolphin-labs' main-only `cloudflare-deploy` environment, and `workers-stage/lights-mcp` (administration only, every
   value Terraform's). Nothing is routable.
2. dolphin-labs deploys the Worker from `main` through that environment, with `workers_dev` and `preview_urls` false. Then
   run `scripts/workers-stage-secrets.sh lights-mcp`. It refuses the load unless all nine names are present.
3. Check the OAuth gate before routing: the application's only policies are `cc_games_allowed` and the test people's, and a browser signed in
   outside the allowlist is refused at the application's authorization URL.
4. **`lights_mcp_stage_routed = true`**, apply. The hostname `lights-mcp-stage.dolphin-labs.dev` goes to the Worker, then an
   exact-host Access bypass. The site's container gains `LIGHTS_MCP_URL`: run `scripts/workers-stage-secrets.sh lights`
   after a site deploy has finished, and `/api/health` says `agentServer: on`. The deploy environment gains
   `LIGHTS_MCP_STAGE_URL`, so start dolphin-labs' workflow again (`gh workflow run deploy-lights-mcp.yml --ref main`): its last
   step asks the server from outside and must pass.

Acceptance: a signed-out call to `/mcp` gets 401, and an agent connected from the site's "Connect an Agent" lists the
houses of the person who signed in and no other.

**Sign in with Apple** (`APPLE_SERVICES_ID`, public): the Worker offers it beside the email sign-in once the name is loaded and
`/healthz` says `appleSignIn: on`. The allowlist does not cover it: any Apple Account may sign in, to an account of its own, as in
the app. The Services ID is kept by hand in the Apple developer portal: Sign in with Apple on, the Lights App ID as its primary, and
`https://<agent server>/callback/apple` as a return URL for each server. To withdraw it, `wrangler secret delete APPLE_SERVICES_ID
--name lights-mcp-stage`, then take the name out here.

To withdraw it, take the address off the site first, once no site deploy is running: `wrangler secret delete
LIGHTS_MCP_URL --name lights-stage`, with the wrangler version, account id and token that `scripts/workers-stage-secrets.sh` uses
(the loader never deletes a name). `/api/health` then says `agentServer: off`. Set `lights_mcp_stage_routed = false` and apply straight
after: until then the container still holds the name, and loading `lights` would put it back.
The first switch stays on once the Worker is bound to the KV namespace (`prevent_destroy`). To rotate the service secret, run
`terraform apply -replace=random_password.constellation_lights_service`, then load `lights`, `lights-mcp` and
`constellation-mcp` with `scripts/workers-stage-secrets.sh`, one after the other.

### Lights production MCP

`lights-mcp-prod.tf` prepares the same server for the production site: the Worker `lights-mcp-prod` (dolphin-labs `apps/lights/mcp`,
`env.production`), at `lights-mcp.dolphin-labs.dev` once it is routed. Its sign-in, OAuth storage and shared secret are its own, never
staging's.

**Who can sign in** is whoever the production site's page admits: the family allowlist (`cc_games_allowed`) until the public launch, and
anyone who signs in once the owner sets `lights_prod_public` (`lights-prod.tf`), which opens both. The hostname itself is public from
step 4, since an MCP client has no Access session.

1. **Apply** (`lights_mcp_prod_enabled` is on). It creates the Access for SaaS (OIDC) application, the `lights-mcp-prod-oauth` KV
   namespace with its id as `LIGHTS_MCP_PROD_KV_ID` in dolphin-labs' main-only `cloudflare-deploy` environment, and
   `workers-prod/lights-mcp/terraform` (administration only, every value Terraform's). The site's container gains
   `LIGHTS_SERVICE_SECRET`. Nothing is routable.
2. dolphin-labs deploys the Worker from `main` (`gh workflow run deploy-lights-mcp.yml --ref main`: staging first, then production),
   with `workers_dev` and `preview_urls` false. Then run `scripts/workers-prod-secrets.sh lights-mcp`, and, while no site deploy runs,
   `scripts/workers-prod-secrets.sh lights`. The site's `/api/health` then says `mcpTokens: on`.
3. Check the OAuth gate before routing: a browser signed in outside the allowlist is refused at the application's authorization URL.
4. **`lights_mcp_prod_routed = true`**, apply. The hostname goes to the Worker, then an exact-host Access bypass. The site's container
   gains `LIGHTS_MCP_URL`: run `scripts/workers-prod-secrets.sh lights` again after a site deploy has finished, and `/api/health` says
   `agentServer: on`. The deploy environment gains `LIGHTS_MCP_PROD_URL`, so start dolphin-labs' workflow again: its last step asks the
   server from outside and must pass.

Acceptance: a signed-out call to `/mcp` gets 401, and an agent connected from the production site's "Connect an Agent" lists the houses
of the person who signed in and no other.

To withdraw it, take the address off the site first, once no site deploy is running: `wrangler secret delete LIGHTS_MCP_URL --name
lights-prod`, with the wrangler version, account id and token that `scripts/workers-prod-secrets.sh` uses. Set
`lights_mcp_prod_routed = false` and apply straight after: until then the container still holds the name, and loading `lights` would put
it back. The first switch stays on once the Worker is bound to the KV namespace (`prevent_destroy`). To rotate the shared secret, run
`terraform apply -replace='random_password.lights_mcp_prod_service[0]'`, then load `lights-mcp` and `lights` with
`scripts/workers-prod-secrets.sh`; agents get errors between the two.

### Lights package tracking: one site at a time

The 17TRACK key (`lights/tracking-api-key`) goes to one of Lights' two sites, never both: the service has one webhook, and one
site's deletion would delete the other's parcels. `scripts/lights-tracking-site.txt` says which, `staging` or `production`.
`scripts/workers-stage-secrets.sh lights` and `scripts/workers-prod-secrets.sh lights` read it, refuse to load if it says
anything else, and give the key only to that site.

Move tracking to production at the public launch, not before, in this order:

1. Change `scripts/lights-tracking-site.txt` to `production` by pull request.
2. Delete the name from staging, which no load does: `wrangler secret delete LIGHTS_TRACKING_API_KEY --name lights-stage`, with
   the wrangler version, account id and token that `scripts/workers-stage-secrets.sh` uses.
3. After the site's deploy has finished, run `scripts/workers-prod-secrets.sh lights`.
4. In 17TRACK's dashboard, point the webhook at `https://lights.dolphin-labs.dev/api/v1/track/hook`.
5. Check `/api/health` on both sites: tracking is on in production and off in staging.
6. Send one test update from the dashboard and see that production receives it.

### Lights: whose an old sign-in is

Lights is moving to Dolphin Accounts. A table on its site says which account has which old sign-in, and writes each change to a bucket in the
Dolphin account first (dolphin-aws `lights-claims.tf`). `lights-owners.tf` is what this repository adds, for each site by itself: the site's and
its erasure job's rights on that bucket, the job's build that knows of it, and the table's key with its second copy. **Nothing uses any of
it while dolphin-labs keeps `DOLPHIN_ACCOUNTS` off.** Staging is on. Production waits for `lights_owners_prod`.

**`LIGHTS_OWNERS_KEY` is made once and never replaced:** with another one the site answers nobody, and without this one the records can't be read.
Never revert the change that made it, and never take its blocks out of `lights-owners.tf`: a plan would then destroy it, for `prevent_destroy`
goes with its block.

For staging, in this order. What is here runs on the primary jumpbox:

1. dolphin-aws names the site's user and the job's role for staging in `lights_claims_writers` and `lights_claims_erasers`, and is applied from
   nextjs-dev. It may also come after step 2: until both are applied, the bucket lets nobody in.
2. Merge and apply. Expect 7 to add, 1 to change, 1 to destroy. Six are new, in `lights-owners.tf`. The site's container
   (`aws_secretsmanager_secret_version.lights_vision_worker`) is replaced, as at every change of it, and the function `lights-erasure-stage` changes.
   **Nothing of production's may be in the plan.**
3. After a deploy of the site has finished, load the Worker. The load refuses a key that isn't the one in the second copy:

   ```bash
   scripts/workers-stage-secrets.sh lights
   ```

4. Check the key and the site's rights. It compares the key in the container, in `lights/stage/owners` and in the replica in us-east-1, which is also the
   try of a restore. Then, with the site's own user, it adds a record under `owners/check/`, reads and lists it, and is refused when it writes it again,
   writes over it or deletes it. Administration removes it at the end. It shows no value. Every line must say `ok`:

   ```bash
   python3 scripts/lights-owners.py check stage
   ```

   If the only `NO` is "a record that isn't there is NoSuchKey", nothing is wrong here: tell dolphin-labs, which has to mend its `owner-rebuild`
   before accounts are turned on.
5. Run the job once, with its new build. It must answer `{"refused":0,"late":0,"siteUnread":false,"braked":false,"owedLate":false}`:

   ```bash
   id=$(terraform output -json constellation_terraform | jq -r .account_id)
   read -r AK SK ST < <(aws sts assume-role --role-arn "arn:aws:iam::${id}:role/OrganizationAccountAccessRole" \
     --role-session-name lights-erasure --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text)
   out=$(mktemp)
   AWS_ACCESS_KEY_ID=$AK AWS_SECRET_ACCESS_KEY=$SK AWS_SESSION_TOKEN=$ST aws lambda invoke --region us-west-1 \
     --function-name lights-erasure-stage --cli-read-timeout 900 "$out" >/dev/null
   jq -c '{refused: (.refused | length), late: (.late | length), siteUnread, braked, owedLate}' "$out"
   rm -f "$out"; unset AK SK ST
   ```

6. The site's `/api/health` still says `dolphinAccounts: off`. Turning it on is a later change in dolphin-labs.

**Production** is the same with `prod` for `stage`, after all of that: dolphin-aws names production's two, then a pull request sets
`lights_owners_prod = true`, takes the old build out (`lights-erasure/before-claims/` and its line in `lights-erasure.tf`), and adds the two names to what
`scripts/workers-prod-secrets.sh` requires of `lights`. Step 5 is with `lights-erasure-prod`. Before its accounts are turned on, look at the job's stop at 25
records again: with accounts a deletion is two.

**To undo it for a site,** while accounts are off: a pull request that takes out the two policies in `lights-owners.tf`, `ERASURE_CLAIMS_BUCKET`, the new build, that site's `lights_owners_secrets` merge (`lights-vision.tf` / `lights-prod.tf`), and its required names in the loader (`scripts/workers-stage-secrets.sh` / `scripts/workers-prod-secrets.sh`), followed by `wrangler secret delete` of `LIGHTS_CLAIMS_BUCKET` and `LIGHTS_OWNERS_KEY` from its Worker (no load deletes a name) so later loads neither restore them nor fail. The key, its secret and the secret's version stay. If the container is ever lost, an apply writes it again from the state. If the state is lost too, the key is in `lights/<site>/owners`: put that one back, and make no new one.

### Family production sign-in email

A1 owns the `family-prod` account. A4 provisions its SES sending identity in
`us-west-1` and associates `family-prod-sign-in` as its default configuration
set. The production `/infra/family-prod` pointer includes the identity, exact
configuration-set ARN, and From address. The app's task role needs
`ses:SendEmail` for those two ARNs with the existing From address restriction.
The task leaves the configuration-set override unset. A6 owns
`family-alerts` and its owner notifications. A4's account-level alerts use that
topic above 2% bounces or 0.05% complaints. The separate SES feedback topic
accepts bounce and complaint events from the production configuration set
and denies subscriptions. SES suppresses addresses after qualifying hard
bounces or complaints. The owner receives aggregate alarms.

The staging account keeps the existing MX and SPF TXT at
`bounce.family-mail.dolphin-labs.dev`. Both SES identities use that MAIL FROM
domain in the same region. Keep that DNS in place while either sender uses it.
Production owns its three DKIM CNAMEs and one DMARC TXT for the visible From
domain. DMARC starts at `p=none` and sends aggregate reports to the existing
Dolphin Labs DMARC mailbox.

Keep `family_production_email_enabled` off until A1's production account
and bootstrap role are in place and A6's topic exists. After the owner approves
provisioning, enable it in a reviewed Terraform change. The jumpbox reviews
the plan for unchanged staging identity and DNS. Disabling this switch after
activation plans a teardown of production email resources.

After apply, verify DKIM, MAIL FROM, the three production CNAMEs and the DMARC
TXT. In SES, check the domain default set, disabled feedback forwarding,
bounce and complaint publishing, and both suppression reasons. Confirm the
From address has no separate SES identity that would override the domain
default. Check both reputation alarms point to A6's topic and its owner
notification path is confirmed. Keep public email sign-in gated until the
delivery checks pass.

After those infrastructure checks, the owner approves the W5 request and monitored contact, confirms
that people ask for the codes they get, that notices go only to people who have an account or had one until then, and that SES
handles bounces and complaints, and handles any SES review questions. The jumpbox submits the
production-access request for `family-prod` in `us-west-1`. Use the approved
contact, `TRANSACTIONAL` mail type and a page of the Family website that opens without a sign-in and says what Family is.
On 2026-12-25 the first page and `/about/` asked for one; [the support page](https://family.dolphin-labs.dev/support/) and the
privacy page didn't.

Use this description in the request or its follow-up. **Before it goes out, compare it with what Family sends that day** and with the privacy page's
list of mails: all three say the same. Whoever asks the jumpbox to send it does that, and says so in the issue that asks,
with a look at whether any mail invites somebody by then: the description says that none does. The website and the privacy page stand under the domain that the owner chose, and both open without a sign-in.

> Family is an app for households: a shared calendar, chores and lists. It
> sends an eight-digit code when a person asks to sign in, and when they
> confirm a change to their own account. If many codes are asked for one
> address, it may send a longer code instead and hold the others back. It may
> also email people about their own account or household where it matters, for
> example when somebody asks to delete it. All of these are plain text and
> transactional. We send no newsletters or marketing, we email no
> invitations, and we import no mailing lists. We expect a few thousand
> messages per month at first. Requests are rate-limited per email and network
> address. Amazon SES suppresses addresses with qualifying hard bounces or
> complaints. We monitor account-level bounce and complaint rates and pause
> sending to investigate when they exceed our limits. Our privacy policy is
> https://family.dolphin-labs.dev/privacy/.

After O3 deploys the task role with both ARN grants and the From restriction,
the owner or jumpbox runs the approved simulator sends through the deployed
Family mailer. Keep public sign-in gated and leave the configuration-set
override unset. Check SES accepts the sends. Run the bounce and complaint
scenarios separately and check that each increments the private topic's SNS
publish count. The topic stays unsubscribed. Simulator messages leave SES
reputation and suppression unchanged. Test the CloudWatch alarms through A6
separately. [SES mailbox simulator](https://docs.aws.amazon.com/ses/latest/dg/send-an-email-from-console.html)

After SES approves production access, the owner and jumpbox test the normal
sign-in path to approved Gmail, iCloud and Outlook inboxes. Include an
address SES has never verified. Check `dkim=pass` with a production Easy DKIM
selector and `dmarc=pass` for the Family From domain at each provider. Check
that successful and failed sends keep recipient addresses and raw feedback
out of application logs, and that the owner alert contains only aggregate
alarm information. Record verdicts and aggregate counts and discard the
test message headers from the evidence.

Confirm that reports arrive in the owner-controlled mailbox. After two
weeks of representative reports from both staging and production, propose
a Terraform change to quarantine, then reject once the reports show only
the expected senders. The owner approves each change. The DMARC policy is
shared by both senders, so verify both after each change.

### Family production API releases

`modules/family-api-release` (A2 of the Family production plan) lets CI/CD release Family's production API with no
approval per release. Four things gate a release: the review gate and merge queue onto dolphin-labs' `main`; AWS trust
limited to `main`, the `family-prod` environment and the exact file `family-deploy-api-prod.yml`; a receipt that the
image passed staging's outside smoke; and the production smoke, with rollback to the exact last healthy revision.
The workflow never updates ECS itself. It calls the `family-prod-api-release` function (the broker), which records each
step in the `family-prod-api-release` table (the journal).

**Turning it on.** `family_prod_api_release_enabled` defaults to off. After W2 is approved, set its default to `true` in
a reviewed change, so every jumpbox plans the same thing, and apply. Both tables have deletion protection: leave the
switch on afterwards.

Before enabling it, run `aws lambda get-account-settings` in the production account and region. The function reserves
one slot, and AWS refuses that when the account's `UnreservedConcurrentExecutions` would fall below its minimum. New
accounts can start with a quota that low: if so, raise "Concurrent executions" in Service Quotas first.

**Database snapshots.** A release that changes the database script takes a snapshot first. `family-prod-snapshot-expiry`
runs twice a day and ends every manual snapshot:

- **A release's own** (`family-prod-predeploy-<run>-<attempt>`) is gone when it is 7 days old.
- **A direct manual snapshot** gets notice as its fifth day begins and again in the next scheduled run. If the function was down, it still gives two days. Take
  one only for a change in progress: point-in-time recovery covers the last 7 days.
- **Same-region manual copies** expire with their original snapshot, including copies of copies. A late copy gets only the
  notice time left. A copy already due gets notice and is deleted in the same run unless held. RDS preserves
  `OriginalSnapshotCreateTime` across copies. If that time is missing and RDS identifies a copy, cleanup reports an error
  for immediate source verification. If neither the original time nor a source is available, the unknown-age alarm calls
  for the same verification and the ordinary manual cleanup remains a backstop based on the local timestamp.
- **To hold one for a real incident,** tag it `family-snapshot-hold` with the reason as the value. A tag with no reason holds nothing.
  RDS has no deletion protection for snapshots, so this is the only hold. `family-prod-snapshot-held` then fires twice a day.
  **The hold ends by itself when the snapshot is 28 days old,** and it is deleted: past that, it would keep what people deleted beyond
  the 37 days Family promises. While one is held it already keeps a connected calendar's events past their 14.
- **Only the owner may keep one longer,** decided during the incident: add the tag `family-snapshot-owner-until` with the last day, as
  `YYYY-MM-DD`, and write the decision down in the incident's issue. The function cannot tell who set a tag. A value that is no
  date keeps the snapshot and fails every run until it is put right.
- **A snapshot of another database with a known original date** can contain older restored rows. It expires on the original
  seven-day schedule unless the owner supplies both the incident reason and an explicit end date based on the restore point.
  `family-prod-snapshot-unknown` reports it twice a day. If a restored database takes over the `family-prod` name, reconcile pending
  deletions against the restore point before resuming releases.

A day without a clean run raises `family-prod-snapshot-expiry`. The alarms go to `family-alerts`, and the function cannot be
switched on without it.

Before the first release, check:

- GitHub shows `family-prod` and `family-stage-proof` with `main` as their only deployment branch and no reviewer.
- The production workflow on `main` can assume `family-prod-api-ci`. A branch, and another workflow that names the
  environment, are refused.
- `family-prod-snapshot-expiry` runs clean when invoked by hand, and its alarm names the `family-alerts` topic.
- **A hold is seen.** On synthetic data, take a snapshot named `family-prod-predeploy-<run>-<attempt>`, tag it
  `family-snapshot-hold` with a reason, invoke the function, and see `family-prod-snapshot-held` arrive. If it does not,
  verify tag access and alarm delivery before enabling releases. A failed tag lookup leaves the snapshot in place and fails the run.
- The function has one reserved slot, and a synchronous `{"action":"barrier"}` returns `{"phase":"drained"}`.
- In the rollback drill, asking ECS for the revision it already runs returns the existing deployment's ID and restarts
  nothing. The broker relies on that when it recovers an unanswered release.

**When a release is interrupted.** The journal keeps the unfinished run, and later runs are refused until it ends. The
way out is always the same: request `rollback` with that run's number, by re-running the workflow run or, when it can't
be re-run, from the jumpbox with other dispatch paused:

```bash
aws lambda invoke --function-name family-prod-api-release --invocation-type RequestResponse \
  --cli-binary-format raw-in-base64-out --payload '{"action":"rollback","run_number":N}' reply.json
```

Use the production account's operator role, and the journal's `run_number` for `N`. Require status 200 and no
`FunctionError`.

| Reply | Meaning | Next |
| --- | --- | --- |
| `rolling_back` | ECS accepted the last healthy revision, which is not steady yet | wait, then send the same request again; it also redeploys a restore that ECS marked failed. If that revision is itself broken now, a new run may replace it once ECS stops deploying it |
| `rolled_back` | ECS acknowledged the last healthy revision and it is running and healthy | smoke it from outside; then a new run may release |
| "active with one desired task" | the service is stopped | PRODUCTION.md section 6, "Attaching a reviewed revision while stopped" |
| "Another deployment changed" | ECS runs a revision this run did not submit | restore the recorded revision, below, then send the same request again |

This covers a release ECS never answered (`submitting` in the journal). If the candidate shows up in ECS, repeating the
promotion of an image carries on. (`promote_previous`, `promote_settings` and a repeat of the live commit go straight to
rollback: their revision can have run before, so seeing it proves nothing.) If it never does, the broker refuses to send it twice and never reports it as released: the
rollback asks ECS for the last healthy revision, waits for that acknowledged deployment, and ends at `rolled_back`. If
the lost request takes effect even after that, the same rollback request works again. A new run can then promote the same
commit.

**When ECS runs a revision the journal doesn't expect** (someone changed the service by hand, or a lost request landed
after a later run had finished), every run is refused, with "The current task differs from the last confirmed Family
release" or the message in the table. The broker never overrides a deployment it can't account for. From the jumpbox,
with other dispatch paused, read `last_good.task_definition` from the journal with a consistent read, put it back, and
smoke it from outside. Releases then work again.

```bash
aws ecs update-service --cluster family-prod --service family-prod --task-definition LAST_GOOD_ARN --force-new-deployment
```

**When a confirmed release breaks later**, its run is over and `rollback` is refused. Start a new run with
`promote_previous`, which restores the release confirmed before it, or promote a fix. Both work while the live release is
unhealthy, as long as the service still wants one task. `promote_previous` never brings back a release it replaced.
[Family production plan, section 6](https://github.com/dolphin-labs-hq/dolphin-labs/blob/main/docs/family/PRODUCTION.md#6-the-deploy-path-for-users)

### Family public pages

The Family URLs for App Store Connect are [privacy](https://family.dolphin-labs.dev/privacy/)
and [support](https://family.dolphin-labs.dev/support/). The [about page](https://family.dolphin-labs.dev/about/)
says what Family is and who sends its mail. The dedicated `family-public-pages` Worker serves these documents with
their styles inline.
Family's staging Worker and its API keep their existing Access policy.

To update the published text, run `pnpm run export:public` in the Family web
package in `dolphin-labs-hq/dolphin-labs` and review its three
`apps/family/web/legal-release/*.html` files there. Update the source commit and
the three SHA-256 digests in `family-stage-public.tf`. Terraform verifies each private
file before publishing. The Worker serves the documents from its own deployment.
For the first release, target `cloudflare_workers_custom_domain.family_stage_public`
first and verify the documents with the staging Access service token. Apply the
public path application after the authenticated responses match the digests.

### Family's practice trial

Two trials of how AWS behaves, before the tasks that restore a Family environment are built on it. AWS's documentation promises neither:

1. Is a task's session named after the task?
2. Can a program be opened in a container that has no shell, and does a shell stay shut there?

`family-practice-trial.tf` makes one small task for it in Family's staging account, in a cluster of its own. There is nothing of Family's in it: no data, no
secret, no key, and no right to any. The task itself ends after a quarter of an hour at most.

1. Apply. The plan adds nine things and changes nothing.
2. On the primary jumpbox, in the applied checkout: `scripts/family-practice-trial.sh`. It takes a few minutes, needs AWS's `session-manager-plugin`, says YES or NO
   to each with AWS's own words below, leaves every id out, in errors too, and stops the task, whatever happened.
3. Copy all that it said to #1535, word for word.
4. When that is on #1535, since the task's own log goes as well: merge the pull request that adds the file `family-practice-trial.over`, and apply. That destroys the nine things and nothing else. It is ready beforehand.

**Who can open that terminal:** whoever may start tasks or open terminals in Family's staging account anyway. It gives them nothing. AWS's log keeps who did and when, not what was typed.

**Cost:** a few cents for a run, and nothing that stays.

### Family production connector

The jumpbox can enable `family_production_tunnel_enabled` in a reviewed change
after production account setup (A1) and the owner's provisioning approval (W2).
The switch defaults off. Enabling it creates two remote-managed tunnels, one for the
API and one for the sync server, so that a release of one doesn't interrupt the
other. Their `TUNNEL_TOKEN`s go to `family-prod/prod/tunnel` and
`family-prod/prod/sync-tunnel` in the production account.
Once the secret versions exist, the `ingress` object in `/infra/family-prod`
contains the two declared hostnames and secret names only. The app stack (O3) takes
both secret names and runs a connector for each: `ingress.tunnel_secret_name` is its
reviewed `production.tunnel_secret_name` input, and `ingress.sync_tunnel_secret_name`
is the sync service's. It grants its task execution roles access to those secrets.
**The switch waits until the app stack has the second connector** (dolphin-labs-hq/dolphin-labs#8006): with
only the first, no client could sync, since the API's tunnel carries no sync connection. [Family production checklist](https://github.com/dolphin-labs-hq/dolphin-labs/blob/main/docs/family/PRODUCTION.md#10-the-checklist-in-order)

On `family-api.dolphin-labs.dev`, the first matching rule sends `/family/v1/`
and `/healthz` to the API. Every other path is a 404, and so is one that isn't in its plain form
(with `.` or `..` for a segment, or a backslash). On
`family-live.dolphin-labs.dev`, only the sync connection (`/sync/v<number>/connect`)
and `/` reach zero-cache, and every other path is a 404. Staging and the pinned legal Worker keep their
existing configuration.

Until they are opened, both production hostnames follow the preview wildcard, behind its sign-in.

**Opening them is the public launch, the owner's alone** (W7, with every line of dolphin-labs-hq/dolphin-labs#8192).
`family-production-public.tf` is on (`local.family_production_public_enabled`). Switched on, the plan adds six
things and changes nothing: a limit on how often one address may call `/family/v1/native/`, a DNS record for each of the two
hosts, an exact-host Bypass application for each ([Family ingress decision](https://github.com/dolphin-labs-hq/dolphin-labs/issues/3630)), and
their policy. The limit is the zone's one such rule, so it holds for the same paths of staging too. Before it:

- the provider token gets Zone WAF write on this zone;
- the zone has no rate-limiting rule yet (`GET /zones/<id>/rulesets/phases/http_ratelimit/entrypoint` is a 404). If it has one, it is imported first;
- no preview on the dev box is published as `family-api` or `family-live`, and none is while the records spread, since both names led there.

After it, from networks outside the cloud, over IPv4 and over a real IPv6 address:

- `https://family-api.dolphin-labs.dev/healthz` says 200 and `family: on`, and `/family/native/login` is a 404,
  and so is `curl --path-as-is` with a path that isn't in its plain form;
- `https://family-live.dolphin-labs.dev/` says 200, and `/statz` is a 404;
- another name under `dolphin-labs.dev` still asks for the previews' sign-in;
- more than 60 calls of `/family/v1/native/methods` in 10 seconds from one address are answered 429, and 10 seconds later it answers 401 again.

The website's Worker calls the same paths for all its visitors, and they can share one count. The limit doesn't read the signed header
by which the API knows the visitor. So before the website's sign-in opens in production, those calls move to `/family/v1/site/email/`, outside the limit, which the API
serves only with that signature and limits for each visitor (planned in dolphin-labs, not there yet). Staging's website shares one count from the day of the switch.

To close it again: the switch off, **and then the app's tasks stopped** (`task_count = 0`). The switch takes the records away, so nobody new gets in, but
whoever is connected may stay so until the sync server stops. In an emergency stop the tasks first. The data stays.

Disabling the tunnels' switch is an owner-approved teardown. The jumpbox stops the
production task before removing the tunnel and its `ingress` pointer. Secrets
Manager keeps the secret pending deletion for seven days. To reprovision
during that window, the jumpbox follows a reviewed recovery plan to restore
the secret and import it into state before Terraform writes the replacement
connector token.

### PatchDoctor: autonomous critical security patches

The owner authorizes PatchDoctor to investigate verified **CRITICAL CVEs**, apply
necessary host repairs, and perform necessary restarts with recovery checks.
Native Inspector and Security Hub events enter a dedicated durable inbox immediately;
the existing security notifications continue independently. The controller re-reads AWS
findings and checks the affected instance before granting a command. Lower-severity
findings cannot authorize a repair. Critical findings without a supported CVE are
recorded and reported for administration review.

The deployment includes a separate concurrent inbox-admission Lambda, a serial
controller, a worker-only command broker, incident ledger, private versioned
KMS-encrypted artifact bucket, and a single CodeBuild worker.
The worker runs the actual Claude Code CLI with its normal tools, Opus 5.5, very high
reasoning effort, and streaming JSON output. It uses its own Bedrock IAM identity;
there is no copied personal Claude login or long-lived Anthropic key. Native CLI
2.1.316 is pinned to its published Linux checksum.

Haiku 5.5 provides the fast advisory triage before an Opus repair starts. A deferral
requires current, exact primary-vendor evidence for every affected package and host,
plus a high-confidence Haiku agreement. Missing evidence, known exploitation,
an available fix, a model error, or uncertainty sends the case to Opus. Deferred
findings stay open, are notified, and are rechecked within one hour; model text never
authorizes a host command or declares a vulnerability resolved.
Lack of a vendor fix alone never defers a critical case: Opus investigates possible
host mitigations before reporting a blocked outcome.

The first release covers the named main-account Linux fleet in us-west-1, us-west-2
and us-east-1: both jumpboxes, ARM and x86 metal, Next.js and the Claude master server.
The broker holds root-command authority on these targets. **On a jumpbox that is
administration authority**, because its instance role and files control the account;
this is the owner's dedicated emergency administration service, not a dev-box grant.
Dev roles receive no path to the broker, administration hosts, state or its credentials.
The worker has no direct SSM, IAM or Terraform-state permissions. Infrastructure
changes still require committed Terraform and the administration review/apply workflow.

The agent must verify applicability, retain recovery evidence, preserve acknowledged
user state, respect custom NV2 kernels, and check the resulting service health.
No vendor fix means a documented mitigation or blocked outcome. A successful script
or an agent's assertion does not close a finding: the controller waits for native
Inspector closure before calling it resolved.

Each host operation has a stable ID, a durable intent and a command receipt. An
operation waiting for the single host-command slot retains its versioned request;
polling it sends that same operation when the slot becomes free, after revalidating
the active repair and target. An uncertain delivery is reconciled instead of
replayed. Workspaces and potentially
sensitive full agent streams stay in the private encrypted bucket; CloudWatch shows
only typed progress metadata. Checkpoints are acknowledged only after a versioned
object and its ledger reference have both been persisted. Tests kill the controller
without a shutdown signal and restart it to verify acknowledged state and commands.

Limits are one worker, 60 minutes per attempt, at most two attempts per case, and four
starts per UTC day. Each attempt reserves a $25 model allowance; a case reserves at
most $50. Claude's dollar limit is an estimate and can overshoot, so these are model
allowances, not a guaranteed AWS billing ceiling. Unknown crash spend consumes the
whole reservation. When work is waiting after the daily cap, PatchDoctor sends at
most one notice per UTC day and leaves the repair queue in place until midnight UTC. The notice
reports reserved build slots, not spend. A case that uses both attempts without a
result still receives its own alert.

After a clean Terraform apply, PatchDoctor starts **unarmed**. Invoke its
administration-only self_test action, inspect the durable result and CodeBuild
success, then invoke arm. The test uses real Opus to read, repair and test a broken
local fixture and exercises private streaming/checkpoints; it cannot execute host
commands. Commissioning is tied to the worker bundle, bootstrap recipe and pinned CLI.
A changed runtime requires a new successful test before repairs can be armed;
historical attempts and the shared daily budget remain intact.
The broker's target and severity gates remain active after arming. Review
incidents in the patchdoctor DynamoDB table and protected artifacts in the bucket
reported by terraform output patchdoctor. Never make that bucket public or copy
raw transcripts into issue comments.

The owner-private Control Room at `control.cc-games.dev` keeps MDM credential
connection separate from the existing repair controls. Terraform deploys its
direct Cloudflare Worker from `control-portal/`, its owner-only Access application
and server-only AWS identity. The Worker validates Cloudflare's authenticated
invocation context, application audience and owner identity; it requires no
ChatGPT login. Alternate workers.dev and preview URLs are disabled. The earlier
Sites publication and its CNAME remain as a private, owner-gated fallback if the
Worker route is explicitly removed. While the route is installed, the Worker
answers every path itself and never proxies to Sites.
The portal can invoke the serial controller and read typed status; it cannot
invoke the command broker, send SSM commands, or read administration secrets or
Terraform state. Runtime keys are secret Worker bindings, never browser assets.
The MDM page checks its own connection independently of the repair service. The
single-tenant Entra application's credential is kept in `intune/connection` in
Secrets Manager, with exactly `TENANT_ID`, `CLIENT_ID` and `CLIENT_SECRET` fields.
Administrators provision the payload after creating the Intune account and app;
Terraform owns the protected container and grants the portal read access to only
that secret. Browser sessions and the organization's administrator login remain
separate. No credential payload goes into Terraform state, source or browser code.
The application needs the Microsoft Graph application permission
`DeviceManagementConfiguration.Read.All` with administrator consent. Provision
the payload with `secretsmanager:PutSecretValue` on `intune/connection`, passing
the JSON directly to the SDK in memory with a stable request token; keep it out
of shell arguments and temporary files. Verify the stored version before
acknowledging the handoff.
A newly created organization's bootstrap login has a separate administrator-only
`intune/administrator` vault. Neither the portal identity nor development roles
may read it. Existing personal browser credentials are never copied into it.

`GET /api/mdm/status` shows Connected only after app-only Microsoft authentication
and a successful native Intune configuration read. Missing credentials, licensing
or permissions remain visibly unconnected. The page provides one manual recheck,
without enrolling devices, purchasing licenses or claiming that the VPN is ready.
Creating a new Intune organization uses Microsoft's Plan 1 signup with the owner's
contact email; it does not require an existing school account. The owner completes
any phone verification or MFA that Microsoft requires.

True iPhone per-app access requires Intune device enrollment and the Cloudflare One
Agent: assign only Prompt and a dedicated authentication browser to the VPN profile.
Existing Prompt installation and SSH keys stay in place. Intune Plan 1 is $96 per
user annually unless already included in an eligible Microsoft license; Cloudflare
Free covers this small deployment. Apple push-certificate setup and iPhone enrollment
consent are one-time owner actions; renew the Apple certificate yearly. Never mark a
phone or Mac verified until its real SSH and Prompt transport checks succeed.

The administration transport uses a dedicated outbound Cloudflare connector on
the primary jumpbox. Gateway admits only the owner on TCP 22 and 2022 to the five
fleet EIPs; all other users and ports to those destinations are blocked. Private
routes are advertised only after the connector starts and those policies exist.
This does not change the account's device-wide VPN profile or existing SSH routes.

For Mac SSH, the same connector exposes owner-gated hostnames
`jumpbox-admin-ssh.cc-games.dev`, `jumpbox2-admin-ssh.cc-games.dev`,
`arm-admin-ssh.cc-games.dev`, `x86-admin-ssh.cc-games.dev` and
`nextjs-admin-ssh.cc-games.dev`. Use `cloudflared access ssh --hostname %h` as
the SSH ProxyCommand in additional aliases, retaining the existing user and key.
These Access aliases carry SSH; Prompt's Eternal Terminal uses its separately
managed per-app route on TCP 2022. Keep the original Mac aliases until both paths
are proven. An active dedicated connector refuses changed configuration rather
than silently restarting; a necessary restart requires the owner's approval.

## Prerequisites

### Existing deployment

To operate the existing system, a new person or agent needs:

- SSH access to either jumpbox as `ubuntu`;
- the private `fcvm-ec2` SSH key;
- access to the `ejc3/aws` GitHub repository;
- a clean, current `main` checkout at `~/aws`;
- exclusive use of the Terraform state lock for the duration of plan/apply.

Run `terraform output` for the current addresses and ready-to-use SSH commands. The
`fcvm-ec2` private key is backed up in Secrets Manager for jumpbox disaster recovery; AWS
itself stores only the public half of an EC2 key pair.

### Replacement admin host and empty-state recovery

This repository is the control plane for one existing account, not a portable new-account
installer. A replacement admin host should use the existing S3 state. It additionally
needs:

- Terraform 1.10.3 to match both jumpboxes, plus Git and AWS CLI v2;
- AWS administrator credentials in the Organizations management account;
- access to the existing S3 backend bucket `ejc3-terraform-state` and DynamoDB lock table
  `ejc3-terraform-locks`;
- the existing `fcvm-ec2` EC2 key pair and its private key;
- the existing `AWSBackupDefaultServiceRole`;
- the Cloudflare `cc-games.dev` zone and Secrets Manager values
  `cloudflare-tunnel-token` (including Workers Scripts Read/Write),
  `cloudflare-tunnel-credentials`, and
  `cloudflare-google-idp`;
- the raw user-owned Cloudflare token in
  `cloudflare-workers-builds-control-token` when the checked-in Workers Builds rollout
  gate is enabled. From
  [Create Additional Tokens](https://dash.cloudflare.com/profile/api-tokens), choose
  **Use template**, retain User → API Tokens → Edit, and add Workers Builds Configuration
  Edit plus Workers Scripts Read for account `12ea67fb7ced068de03f35c22688e436`;
  an account-owned token is rejected;
- the Cloudflare Workers and Pages GitHub App authorized for only
  `CoderColton/colton-games` by that repository's owner, starting from the target Worker's
  Settings → Builds → Connect → GitHub flow. `ejc3` has write, not admin, and cannot grant
  the App;
- the `github-pat-ejc3` Secrets Manager value, the runner-only GitHub PAT, and
  `github-webhook-admin-pat` in Secrets Manager -- a fine-grained PAT whose only
  repository permission is `Webhooks: Read and write` on `ejc3/fcvm`, used by the
  `integrations/github` provider to own the runner webhook;
- for games multiplayer, the `games/colton-games-read` Secrets Manager value: a
  fine-grained token that Colton creates as `CoderColton`, limited to
  `colton-games` with Contents read-only. The plan-time preflight reads it, so create the
  empty secret with a targeted apply first; the exact steps are under *First time only* in
  [`docs/games-multiplayer.md`](docs/games-multiplayer.md);
- current ARM64 and x86 runner AMIs tagged `Purpose=github-runner`;
- the Google OAuth callback
  `https://ejc3.cloudflareaccess.com/cdn-cgi/access/callback` when Google login is enabled.

Clone and initialize the configuration:

```bash
git clone https://github.com/ejc3/aws.git ~/aws
cd ~/aws
terraform init
```

Follow the normal provider-migration gate above before planning from a replacement host.

`terraform plan` should then refresh the recovered remote state and propose no unexplained
re-creation. Stop if the backend appears empty. The configuration contains imported
resources, fixed account identities, and protected volumes; applying it against an empty
state or a different account is not a supported bootstrap and can collide with or replace
live infrastructure. Recover the backend state first, or inventory and import every
pre-existing resource before any full apply.

The alert address, runner PAT, SSH-key backup and the app-runner controller tokens use
Terraform-managed containers whose payloads are intentionally kept out of Terraform state.
For a true cold start, create those containers only after state/import reconciliation is
complete. `enable_runner_app_webhooks=false` keeps this apply from reading the controller
tokens, which do not exist yet:

```bash
terraform apply -var enable_runner_app_webhooks=false \
  -target=aws_ssm_parameter.alert_email \
  -target='aws_ssm_parameter.github_runner_pat[0]' \
  -target=aws_secretsmanager_secret.fcvm_ec2_ssh_key \
  -target='aws_secretsmanager_secret.github_runner_repo_pat["CoderColton/colton-games"]' \
  -target='aws_secretsmanager_secret.github_runner_repo_pat["dolphin-labs-hq/dolphin-labs"]' \
  -target='aws_secretsmanager_secret.github_runner_repo_pat["dolphin-labs-hq/dolphin-films"]' \
  -target='aws_secretsmanager_secret.github_runner_repo_pat["dolphin-labs-hq/dolphin-maps"]' \
  -target='aws_secretsmanager_secret.github_runner_repo_pat["dolphin-labs-hq/dolphin-family"]' \
  -target='aws_secretsmanager_secret.github_runner_repo_pat["ejc3/imagine"]' \
  -target='aws_secretsmanager_secret.github_runner_repo_pat["ejc3/constellation"]' \
  -target=aws_secretsmanager_secret.elevenlabs_api_key
```

Then populate `/alerts/email`, `/github-runner/pat`, and `fcvm-ec2-ssh-key` through the AWS
console or AWS CLI without printing their values.

In a new installation, enable the Dolphin runner webhooks with
`enable_dolphin_runner_pool=false` to create the group and keep per-repository registration.
Enable the pool after the dedicated runners App can read the `dolphin-linux` group and its
three selected repositories and issue a single-job registration. The pool also provisions
`dolphin-production`, restricted to the Web deploy workflow on Dolphin Labs' `main`.
Its production job can launch one 32-vCPU runner while ordinary CI is throttled.
See the [Dolphin Linux pool rollout](GITHUB-RUNNERS.md#dolphin-organization-linux-pool).
If a `dolphin` job is stuck, [read the controller's decisions and queue age from a dev box](GITHUB-RUNNERS.md#investigate-a-queued-dolphin-job).

The runners for `CoderColton/colton-games`, `dolphin-labs-hq/dolphin-labs`, `dolphin-labs-hq/dolphin-films`,
`dolphin-labs-hq/dolphin-maps`, `ejc3/imagine` and `ejc3/constellation` also need one controller token each, in Secrets Manager `github-runner/repo-pat/<owner>/<repo>` (the
containers created above, from `runner-repos.tf`; Terraform never holds the value). The full
apply reads them all to create the repos' webhooks, so populate them before it. That holds
for a repo added later too: apply only its container (the same command with that one `-target`;
nothing untargeted changes, so the existing hooks stay), put its token, then run the full apply. Each is a
fine-grained token limited to that one repo with Administration and Webhooks read-write and Actions read-only, minted
by the repo's owner: CoderColton for `colton-games` (ejc3 has write, not admin, there), ejc3 as
org admin for `dolphin-labs`, `dolphin-films`, `dolphin-maps` and `dolphin-family`, ejc3 for `imagine` and `constellation` (Administration
read-write and Actions read-only only: their hooks are made by the administration GitHub App). `dolphin-films`, `dolphin-maps`,
`dolphin-family`, `imagine` and `constellation` are each behind their own gate in `runner-app.tf`, `dolphin_films_token_ready`,
`dolphin_maps_token_ready`, `dolphin_family_token_ready`, `imagine_token_ready` and `constellation_token_ready` (each starts false): until
the token has a value, that repo's hook, token read and controller entry are not planned, so every plan passes and the
controller does not report it as missing a token. Put the token, then set that default to true in a commit and apply. Put each value
without echoing it:

```bash
read -rs T; printf %s "$T" | aws secretsmanager put-secret-value --region us-west-1 \
  --secret-id github-runner/repo-pat/<owner>/<repo> --secret-string file:///dev/stdin; unset T
```

People's email addresses are not in this repository. `people/addresses` (us-west-1, from `people.tf`) holds them as JSON:
`owner` (the browser manager's owner), `family` (the Cloudflare Access allowlist for every `*.cc-games.dev` host) and
`staging_account` (the dev-staging account's root email), `dolphin_account` (the Dolphin account's root email), `astryx_account` (the astryx account's root email) and, optionally,
`dolphin_steve` (Steve's Identity Center sign-in to the Dolphin account). To add someone to the allowlist, put the whole JSON again with the
new address in `family` (a plan on a jumpbox then shows the Access policies changing; apply it). Terraform fails a plan,
naming the key, if the secret is missing a key or `family` is empty. The optional `claude_master_dashboard` list names who,
besides the owner, may open the claw-master dashboard: the same apply changes its Access policy and the allowlist the
Worker itself checks (a Workers KV value Terraform writes), so nothing is set on the Worker by hand. Put it without echoing:

```bash
read -rs T; printf %s "$T" | aws secretsmanager put-secret-value --region us-west-1 \
  --secret-id people/addresses --secret-string file:///dev/stdin; unset T
```

The ElevenLabs key for the games, `games/elevenlabs-api-key` (us-west-1, from
`dev-ai-services.tf`), is populated the same way. Until it has a value the dev boxes get
`ResourceNotFoundException` for it, and the colton-games Vercel env `ELEVENLABS_API_KEY`, which
Terraform reads from it, cannot be planned, so populate it before the full apply:

```bash
read -rs T; printf %s "$T" | aws secretsmanager put-secret-value --region us-west-1 \
  --secret-id games/elevenlabs-api-key --secret-string file:///dev/stdin; unset T
```

The Stability AI key for offline asset creation is `games/stability-api-key` in the same
region. Terraform creates its container and grants the same two dev roles as ElevenLabs;
populate it with `put-secret-value` on stdin after applying. Tools fetch it when needed as
`STABILITY_API_KEY`; it is not written into shell profiles or deployed-game environments.
The secret value is never read by Terraform or stored in state. Apps ship the generated assets.

The Meshy AI key (build-time 3D models and textures, from text or an image) is `games/meshy-api-key` in the same
region, on exactly Stability's terms: the same two dev roles, populated on stdin with `put-secret-value`, fetched when
needed as `MESHY_API_KEY`, never written into shell profiles, apps or state.

The run.cloud key (cloud iOS simulators, the fallback when the Macs are busy) is
`run-cloud/api-key` in the same region, JSON `{"RUN_CLOUD_API_KEY": ...}`, with the same two
dev-role readers. Terraform creates its empty container; populate it on stdin after applying:

```bash
read -rs T; printf '{"RUN_CLOUD_API_KEY":"%s"}' "$T" | aws secretsmanager put-secret-value \
  --region us-west-1 --secret-id run-cloud/api-key --secret-string file:///dev/stdin; unset T
```

The `run-cloud-reaper` Lambda (`run-cloud-reaper.tf`) also reads that key, every 5 minutes, and deletes the run.cloud
simulator sessions and running non-persistent sandboxes left running: no inactivity and no hard timeout or one over its
cap (after 5 minutes), idle for 10 minutes (sandboxes only report activity, so for simulators it goes by age), or older
than 60 minutes, whatever its timeouts. Anything tagged `keep=true`, persistent sandboxes and boxes are never deleted. The
three numbers are the `run_cloud_reaper_*` variables; `{"dry_run": true}` shows the decisions without deleting.

CI uses run.cloud through the `run-cloud-broker` Lambda (`run-cloud-broker.tf`), never with the key itself. Its URL is
output `run_cloud_broker` and dolphin-labs' repository variable `RUN_CLOUD_BROKER_URL`. A job with `id-token: write`
mints a GitHub OIDC token for audience `run-cloud-broker` and leases one simulator session for a few minutes; dolphin-labs'
`.github/actions/run-cloud-lease` does it. The repositories it admits and the limits are the `run_cloud_broker_*`
variables; AGENTS.md has the API. A rotated key reaches the broker within five minutes.

The optional offline Suno utility uses games/suno-cookie (us-west-1), fetched at use time
as SUNO_COOKIE through the same two dev roles. This is a full authenticated website
session, not an official API key. Terraform manages only its empty container and grants;
populate or renew the value out of band over stdin after the owner signs in. Never put it
in a file, command argument, log, state or deployed-game environment. Keep the adapter
optional until real authentication, generation and renewal checks pass; do not assume a
website subscription provides an official or unattended API.

The claw-master backup API key, `claude-master/backup-api-key` (us-west-1, from
`dev-ai-services.tf`), is the paid last resort after every subscription profile is out of quota. Terraform
creates only the container, so until it has a value `get-secret-value` returns `ResourceNotFoundException`
and claw-master has no fallback. The server checks every 5 minutes that the key can pay and uses it only
while it can (the server log says `API-key backup unavailable` when its organization is out of credit; adding
credit brings it back at the next check, no restart). Populate it from the key file (read from the file, never on the command line), then remove the file:

```bash
aws secretsmanager put-secret-value --region us-west-1 --secret-id claude-master/backup-api-key \
  --secret-string file://$HOME/claude_api.txt && shred -u ~/claude_api.txt
```

The claw-master account names, `claude-master/account-labels` (us-west-1, from `claw-master-server.tf`),
turn the `acct-<8 hex>` keys in the metrics into names: one `ACCOUNT_UUID=NAME` line per account (UUID =
`oauthAccount.accountUuid` in that user's `~/.claude.json`; `claw-master account-key UUID` shows which key
it replaces). Terraform creates only the container. Set it from a file and nothing else: a timer on the
server (`claude-master-account-labels.timer`) copies a changed secret into the server's labels file within 10
minutes, and claw-master reloads that file within a minute, with no restart:

```bash
aws secretsmanager put-secret-value --region us-west-1 --secret-id claude-master/account-labels \
  --secret-string file://labels.txt && shred -u labels.txt
```

The server log says `account labels reloaded` with the number of names. A value with a line that is not
`ACCOUNT_UUID=NAME` is not copied, and the names already in use stay. The next Terraform apply also derives the
claw-master dashboard's account aliases from it (`acct-<8 hex>=NAME`, the Workers KV key `account-aliases`,
`claw-master-dashboard-site.tf`), so the dashboard folds an account's older, unnamed points into the same name.

The dolphin-films credentials (`dolphin-films.tf`) are four JSON secrets in us-west-1, one per environment and
kind. Terraform never reads them: an administrator loads production's into the Cloudflare Worker
`dolphin-films-prod` with `wrangler secret bulk`. Production
and non-production get different values throughout: a Google OAuth client each, an `AUTH_SECRET` each, a
Turso database each with its own token.

| Secret | JSON keys | Readers besides administration |
|---|---|---|
| `dolphin-films/prod/auth` | `AUTH_SECRET`, `AUTH_GOOGLE_ID`, `AUTH_GOOGLE_SECRET` | none |
| `dolphin-films/prod/turso` | `TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN` | none |
| `dolphin-films/nonprod/auth` | as `prod/auth` | dev-server-role (the metal boxes) |
| `dolphin-films/nonprod/turso` | as `prod/turso` | dev-server-role |

The site's data is in Turso (libSQL), one database per environment. Two kinds of credential are involved, and
the site only ever gets the second:

- The **platform token** (`turso/api-token`, readable by administration and the metal dev boxes) belongs to the
  account. It creates and deletes databases and mints their tokens. It is never one of the site's variables.
- The **per-database values**, `TURSO_DATABASE_URL` and `TURSO_AUTH_TOKEN`: one database's address and a token
  for that database alone. These are what the two `turso` secrets hold.

The databases are made once, with the platform token, from a metal dev box, which writes each pair to a private
file. An administrator puts them: a dev box cannot write a container, and cannot read production's. The site
applies its own migrations when it deploys, so nothing here runs one.

Write each as a JSON file readable only by you, put it, and remove the file:

```bash
aws secretsmanager put-secret-value --region us-west-1 --secret-id dolphin-films/<env>/<kind> \
  --secret-string file://<a 0600 JSON file> && shred -u <that file>
```

The site is served by `dolphin-films-prod` on Cloudflare (`yourfantasymovie.tf`). Its Vercel project was in the
dolphin-labs team, which is retired (Steve ends the team: dolphin-labs-hq/dolphin-labs#689), and Terraform no longer writes to it
(ejc3/aws #503 forgot what it wrote and destroyed the `vercel-api-token-dolphin-labs` secret). `FILMS_SEED_EMAILS` and `FILMS_ADMIN_EMAILS`, the lists of addresses the site reads,
come from the `dolphin_films` key of the `people/addresses` secret (`{"prod": {"seeds": [...], "admins": [...]},
"nonprod": {...}}`) and are loaded into the Worker with its other secrets. No address belongs in this repository.

This is a one-time secret-payload bootstrap, not a parallel way to manage infrastructure. The alert sender address must also
be verified in SES in `us-west-1`.

Do not create the Workers Builds control-token container in this generic bootstrap. Its
first creation is deliberately deferred until after the 15-minute S3 versioning wait in
the staged rollout below; that Terraform write is the backend `VersionId` probe.

Terraform owns the `ejc3/fcvm` `workflow_job` webhook and generates its HMAC secret, so
there is nothing to mirror by hand. **Before the first full apply**, if the recovered
state does not already contain the hook, adopt it -- otherwise the apply adds a *second*
hook delivering to the same URL and every event arrives twice:

```bash
terraform import 'github_repository_webhook.runner[0]' fcvm/589197362
```

Only then, with state, prerequisites, secret payloads, and the hook import reconciled,
run and review the full plan:

```bash
terraform plan
terraform apply
```

Then confirm the SNS email subscription. Do not leave placeholder secret/parameter values
in a live account. Ordinary Terraform applies provision the Mac launch template. Temporary EC2
Mac builds use the owner-approved `pbox mac` lease below.

## Fleet

The staging fleet alerts at $600 and $750 of daily GPU host and tile charges. AWS Budgets
reports completed UTC days, so the billing figures can arrive after an overage. Every five
minutes the spend guard checks the last three complete days. The first time a day's bill
reaches $750 it blocks new coordinator launches and starts for the rest of the UTC day
when it was detected. Already running hosts can still stop or terminate. At midnight the
guard releases the restriction without querying billing. If AWS is unavailable, the next
successful check reconciles it. Duplicate and late notifications cannot extend a processed
bill's restriction. The guard's logs are in `/aws/lambda/fcvm-fleet-spend-cap` in us-east-2.

The GPU demonstration Fleet's x86 host and tile AMIs have a continuous image factory
in `fcvm-fleet-ami-pipeline.tf`. Successful `ejc3/fcvm` main CI requests immutable
source builds; routine changes batch for six hours from the first queued request,
at most once per UTC day, with a weekly refresh. Newer routine inputs replace the
queued source without pushing back its deadline. Critical-labelled merges and a
main `critical` dispatch start immediately after validation and can preempt a
routine build once its builders are terminated. Jobs on a compatible executor have
a 360-minute deadline; older revisions and requests queued before the change keep
240 minutes. At most one `g4dn.metal` host and one `g4dn.xlarge` tile are active,
with four total build/validation slots. An independent five-minute expiry sweep
bounds abandoned compute. The six-hour ceiling allows up to half again as much
instance time as the four-hour ceiling, plus the same sweep delay. EBS, snapshots,
CodeBuild and transfer are additional. Individual SSM commands remain capped at
150 minutes.

GitHub receives only a main-environment request/status role. Fixed AWS handlers
launch the bounded slots and issue job-bound worker credentials; CI cannot read
Terraform state, change IAM, pass a production instance profile, or change launch
templates. Builds use isolated test certificates and fresh/sanitized build inputs.
Real GPU and restored-phone frames, certificate rotation, exact security rules and
unit configurations, and three distinct boots must pass before the paired release.
The publisher copies version-pinned validated store assets into the existing Fleet
asset bucket before promotion; temporary build artifacts can expire safely.

The coordinator uses validated launch-template `$Default` versions. A fixed
publisher changes only the image field and default of the four permitted templates
under the Terraform backend lock. `/fcvm-fleet/ami-release` in `us-east-1` records
the pair and previous bundle. Terraform reads it and rechecks its version at apply
time, while continuing to own every functional template setting. Version descriptions
retain the publisher's recovery labels; Terraform ignores only `description`. Critical publication
replaces only old-image Fleet instances, so active streams may briefly reconnect.
Routine publication leaves active machines running and takes effect on later
starts or idle recycling. It never restarts the administration, Next.js or metal
development servers.

On factory-managed host templates, a newly published AMI can start Potato players
or Minecraft servers when it contains both the matching rootful Podman image and
an installed Fleet agent that accepts the matching option. Windows sandboxes still
require an explicitly reviewed boot AMI ID: older Windows bridges can carry the
same assets while exposing an unauthenticated `/still` endpoint.

Virginia's live Minecraft tiles expose the hostname for each launch. Use that
hostname from Minecraft Java Edition on an IPv6 connection; the game listens on
TCP/25565. The separate group attaches only to reviewed GPU hosts in Virginia.
On each agent start the host checks its actual boot AMI, delegated prefix and
guest layout before admitting Java traffic to the four game slots. Older or
unverified AMIs and unexpected boot metadata leave Java closed; existing browser
viewer ports continue to work independently.

The factory builds and verifies in us-west-2 (`fcvm_ami_build_region`), so its g4dn.metal
builders never take the staging fleet's us-east-1 G quota. The publisher copies each verified
pair to us-east-1, waits for the copies (a pending copy refuses, and the dispatcher redrives
publication every five minutes within its 24-hour lease), and releases the copies there. After
each publication it records the release's ids in every region in `/fcvm-fleet/ami-release-copies`
(us-east-1): the us-east-1 copies, and in us-west-2 the factory's originals, or for an older
pair built in us-east-1 a copy (`fcvm_ami_copy_regions`: us-west-2, plus every other region in
`local.fcvm_fleet_host_regions.stage`). Agents' GPU boxes (fcvm `fleet/tools/gpubox.sh`) launch
the us-west-2 entry. The release's image maps name us-east-1 only, so only us-east-1 gets tiles.
A region staging lists for its GPU hosts gets a host template booting its recorded host copy, and
the publisher moves that template onto each release's copy after recording it (and back on a
rollback); the coordinator is given the first listed region only (ejc3/fcvm#2114). Pending or failed copies never
replace the last available copy record. A confirmed failed copy gets up to two retry names;
the publisher leaves the failed AMIs in place so interrupted retries can resume safely.
After each publication and each
on-demand run the publisher also retires images nothing needs, at most 16 per region per run
(`retain()` in `publish.py`): its own copies, factory candidates outside the build region, and
images built by hand that were never validated and are 14 days old. It keeps the active and the
previous release in every region, every launch template's default image and every image an
instance still uses. Validated bootstrap images are never retired, and in the build region the
dispatcher retains factory candidates. The publisher deletes snapshots only when its CopyImage
call tagged them at creation; older unmarked snapshots remain for separate review. The publisher's
release configuration (templates and reviewed pairs) ships in its code bundle as
`publisher-config.json`, not in its environment.

Pages mode's arm64 host image (ejc3/fcvm `fleet/ami/README.md`, "The renders track") is built
on a factory track of its own: the CodeBuild project `fcvm-fleet-image-factory-renders` (the same
buildspec, with `FLEET_AMI_TRACK=renders` set on the project), its own queue under
`/fcvm-fleet/ami-pipeline/renders/`, two slots (`renders-build`, `renders-verify`) on one
m8gd.metal-24xl at a time with a 128 GiB root, a 360-minute lease, and the arm64 Canonical image
or the released renders image as its base. A request the pair admits while it is live (queued,
building or awaiting publication) is queued there too, with the same id, source, priority and daily
window, and its own CodeBuild idempotency token; the next five-minute tick starts it. Its failures
go to `/fcvm-fleet/ami-factory-failure-renders` in us-east-1, never to the pair's record. A
failure's record (each track's parameter, and `last-failure` in the factory's own state) names the
slot and step, the build script's line and exit status, and up to 12 recognized diagnostics.
Those diagnostics contain fixed labels and bounded numbers. Make targets, Cargo crate names and
other free-form log text stay in the control account. The latest failed pair request also returns
this record in its `status` answer, which ejc3/fcvm's release check prints and files as an issue. Neither
track's queue, slots, worker session, expiry sweep or image cleanup reads or changes the other's.
The renders builders run with their own instance profile (`fcvm-fleet-ami-renders-builder`), and a
renders build's worker session has no Secrets Manager action, so neither can touch the pair's TLS
canaries. A failing renders step is logged and fails the tick only after the pair's work is done; a
bad renders configuration turns the track off and the pair runs. The builder uses the Standard
on-demand quota in us-west-2 (96 vCPUs, `fcvm-fleet-account.tf`). `fcvm_ami_renders_track_enabled`
keeps the track off until ejc3/fcvm's executor has it on main: an older executor ignores the track
and the broker refuses its first launch. With it off these exist and do nothing: the renders
project, the renders builders' role and profile, `/fcvm-fleet/ami-release-renders` (empty), the
renders failure record, the broker, dispatcher and publisher grants for the track, the renders
success rule (the publisher refuses a renders build while the flag is off), and the quota request.
A successful renders build reaches the publisher through a rule of its own. The publisher checks
its journal, its two terminated m8gd.metal-24xl builders and its manifest (`"track": "renders"`,
one arm64 image, the build record and every boot proof), copies its store to
`factory/<input>/renders/store/` and its image to us-east-1, then moves
`/fcvm-fleet/ami-release-renders` (`renders_amis` names the us-west-2 original and the us-east-1
copy) and, once the renders host class exists, that class's launch template and the Starts host
class's (the same image in another role, `AGENTS.md` "Starts host"), under the same lock
and image-only template transaction as the pair. It never reads or writes the pair's pointer, copy
record or templates, and the pair's publication never touches the renders track's. A critical
renders release terminates renders and Starts hosts on an older image. Retention removes only the
track's own copies and keeps its active and previous release and its templates' image. A failed renders
publication rolls its templates back and leaves the previous renders image live.

The first production AMI seed runs under Terraform's backend lock. Before writing the pointer,
the enabling apply rechecks the planned staging release version and describes the current and
rollback AMIs, including their linked regional copies, using AWS CLI v2 on the jumpbox. If staging
advanced, plan again. If a regional copy is missing, finish staging replication before replanning.
Production's pointer is protected against replacement. The publisher and build-region collector
preserve its active and rollback images after staging moves on.

To copy the active release on demand, invoke the publisher below. If copies are pending,
invoke it again after they become available:
`aws lambda invoke --region us-west-1 --function-name fcvm-fleet-ami-publish --cli-binary-format raw-in-base64-out --payload '{"action":"replicate-active-release"}' out.json`.

The staging release-gate drills are fixed publisher actions in `publish.py` `DRILLS`, one per
hand-built drill host. The table is empty between drills: the 2026-11-18 renderer and no-agent
drills (#862, #886) have finished. Removing their activation entries leaves the images and backing
snapshots in place for separate cleanup. A retired drill keeps its source and
build identity in `RETIRED_DRILL_SOURCES` and `RETIRED_DRILL_IDENTITIES`, so the shared
image-copy record never takes a drill release. To add a drill, build its host from a `drill/`
branch merged with the verified live release's source, add its entry and catalog line, and run it
in the session that applies it: a newer factory release makes the source fence refuse it. Each
action spends an immutable per-image attempt under the publication lock before changing any launch
template. If that write or promotion is interrupted, inspect the reserved record and publication
transaction; do not delete the reservation and repeat the fault over a recovered release.

Before changing `fcvm_ami_build_region`, pause factory admission in the existing deployment
with a saved targeted Terraform plan using `fcvm_ami_pipeline_enabled=false` for the dispatcher
and its request/build aliases. The pause plan must leave fleet hosts and templates alone.
Wait for old dispatcher invocations to drain and confirm `/fcvm-fleet/ami-pipeline/control`
in us-west-1 has both `active` and `pending` null and no builder remains in the old region.
A build's journal records instance IDs without a region, so the new dispatcher cannot clean
up a build stranded there. Keep admission paused while applying the reviewed region change
under the normal Terraform lock; verify the dispatcher, SSM document and CodeBuild regions.
Before restoring admission, verify the publisher's managed SDK supports copy snapshot tags and
returns image lineage. Invoke the publisher with `{"action":"check-copy-sdk"}` and require
`{"status":"ready"}`. This check reads the SDK model without making any AWS API requests.

Bootstrap the factory with `fcvm_ami_pipeline_enabled = false`: review and apply
the producer, verify that the four defaults select the already validated guarded
images, then merge/deploy fcvm's `$Default` consumer and main-only request workflow.
Both the request and executor must fingerprint the entire tracked Git tree before
enabling; the narrower build-path fingerprint requires its follow-up first.
Only then enable the factory in Terraform and require a fresh empty full plan.
Request an urgent validated main build with
`gh workflow run fleet-ami-pipeline.yml -R ejc3/fcvm --ref main -f priority=critical`.
A request acknowledgement is not publication; inspect the factory status and
release manifest for the actual build, validation and promotion result.
Each manual critical dispatch gets a fresh request identity, allowing a controlled
same-source retry without resetting a failed request or replaying uncertain launches.
The five-minute reconciler retries successful-build publication outside the backend
lock for up to 24 hours; a committed release keeps retrying old-instance cleanup.
This publication interval never extends the build's recorded compute lease.
The executor saves validation before final cleanup; publication waits for the
dispatcher to confirm every actual termination, including delayed EC2 shutdowns.
Failed, unreferenced candidates remain private for 24 hours after the native build
end time for diagnosis, then normal cleanup removes them. Retention never permits
a failed build to publish.

The existing publisher also accepts the fixed administration action
`{"action":"activate-reviewed-seed"}` once, only from the exact unpublished
generation-zero seed to the reviewed 2414e101 pair pinned in Terraform. It uses
the same backend mutex, image-only template transaction, rollback and previous
bundle, requires the private images' existing guard/validation tags, and makes
no factory-sanitization claim or running-instance changes. Later factory sources
must descend from this reviewed source and the active release; unavailable ancestry
evidence refuses publication. Review this narrow contract with the five seed/source
regression groups and existing publisher suite; do not expand it into general
caller-selected image promotion.

The fixed administration action `{"action":"activate-reviewed-phone-release"}`
can advance only that exact generation-one bundle to the reviewed a70ad25c
phone-browser and Robot Park tap pair. It requires the catalog tags and source
ancestry under the same lock, keeps 2414e101 for rollback, and affects future
launches. It cannot select a caller-supplied image, start a build, retire a
running instance, or override a newer release.

The fixed action `{"action":"activate-reviewed-renderer-release"}` advances the
exact generation-two phone release to the reviewed a5bae67b host and tile pair
registered by #782. The publisher verifies source ancestry and both image tags,
changes only the image in the four template defaults, and retains generation
two for rollback. It does not wake Fleet or retire any running instance.

The fixed action `{"action":"activate-reviewed-potato-release"}` advances the
exact generation-three release to the reviewed 95217caa host (#790) and
3b597cf9 tile (#788). The renderer source and tile recipe are identical between
these builds. The publisher verifies both image tags and that the host source
descends from the tile and active release sources. It retains generation three
for rollback and changes only the default images for future launches.

The fixed action `{"action":"activate-reviewed-potato-host-fix"}` advances that
exact generation-four release to the signed a4a0bd3e host from #794. It requires
Terraform to have prepared the exact host bootstrap for both reviewed images.
It changes only the host template's default image for future launches, leaves
all three tile templates and the active tile untouched, and retains generation
four for rollback. It does not wake or retire Fleet instances.

The fixed action `{"action":"activate-reviewed-stride-release"}` advances only
the exact generation-five receipt to the signed 92a26793 host and tile pair from
#805. Apply the reviewed AMI catalog tags and host bootstrap first. The publisher
checks the prepared bootstrap and the existing tile defaults, changes only the
four template image IDs, and retains generation five for rollback. Both older
reviewed potato host images keep potato mode. The action does not wake or retire
running instances.

The fixed action `{"action":"activate-reviewed-retake-host-release"}` advances
only the exact generation-six receipt to the signed 343b2287 host from #812.
Apply the candidate tags and reviewed host bootstrap first. The publisher
changes only the host image for future launches, keeps all three tile versions,
and retains generation six for rollback. It reuses the existing West tile copy;
if the new West host copy is still pending, the East release stays committed
and `{"action":"replicate-active-release"}` completes the regional record.

The fixed action `{"action":"activate-reviewed-held-stamp-host-release"}`
advances only the exact generation-seven receipt to the signed fb2f5c36 host.
That host was built by hand in the build region (us-west-2), so it is released
the way a factory candidate is: the publisher copies it to us-east-1 and the
release names the copy. Potato mode is chosen by the boot image's id, so
Terraform's host bootstrap has to name the copy before the release:

1. Apply. Terraform tags the us-west-2 original `FleetImageKind` and
   `FleetImageValidated` (`fcvm_ami_build_region_reviewed`); the bootstrap is
   unchanged, since no copy exists yet.
2. Invoke the action. It starts the us-east-1 copy (`CopyImage` with the
   original's tags) and refuses with `release-region copies are still pending:
   host`; invoke again until it refuses with `Terraform's host bootstrap does
   not name the release-region copy yet`.
3. Apply again. `data.aws_ami_ids.fcvm_ami_build_region_copies` finds the copy
   by its name and `copy of <original> from us-west-2` description, the potato
   list names it, and Terraform prepares the host template's next version.
4. Invoke the action. It releases the copy as generation eight, changes only
   the host image, keeps every tile version and retains generation seven for
   rollback. `/fcvm-fleet/ami-release-copies` names the copy in us-east-1 and
   the original in us-west-2; nothing is copied back.

The fixed action `{"action":"activate-reviewed-windows-host-release"}` advances
only the exact generation-eight receipt to the signed 853eb034 host, which adds
Windows mode's image and bridge. It was built by hand in us-west-2 too, so it is
released by the same apply, invoke, apply, invoke sequence as generation eight,
and becomes generation nine. The second apply also lists the copy in
`windows_host_amis`: the host bootstrap adds `--windows 4` when the boot image is
that copy, as it adds potato mode, so a host booted from an older image (before
the release, or after a rollback) starts an agent that has no `--windows` without
it. Hosts booted from the copy run four Windows sandboxes each on the staging
wall (`?mode=windows`, behind Cloudflare Access).

The fixed action `{"action":"activate-reviewed-restore-host-release"}` advances
only the exact generation-nine receipt to the signed 0e910245 host (generation
ten), whose Minecraft servers keep their bots connected across a restore
(ejc3/fcvm#1824). Its predecessor is generation nine's receipt: `WINDOWS_HOST_COPY`
and `WINDOWS_HOST_VERSION` in `publish.py` are that receipt's `host_amis` and the
host's entry in `versions`, and any other live receipt is refused. It is released by the
same apply, invoke, apply, invoke sequence; the second apply lists the copy in
`windows_host_amis` and `minecraft_host_amis` beside generation nine's.

The fixed action `{"action":"activate-reviewed-ipv4-host-release"}` advances
only the exact generation-ten receipt (`RESTORE_HOST_COPY` and
`RESTORE_HOST_VERSION` in `publish.py`) to the signed cad0ddad host (generation
eleven). Its Minecraft servers publish their view sockets on the host's IPv4
address (ejc3/fcvm#1833), its Windows bridges run on an IPv6-enabled network
(ejc3/fcvm#1837), and the bridges' unauthenticated `/still` route is gone
(ejc3/fcvm#1839). It is released by the same apply, invoke, apply, invoke
sequence; the second apply lists the copy in `windows_host_amis` and
`minecraft_host_amis` beside the earlier ones.

The fixed action `{"action":"activate-reviewed-generation-eleven-rollback"}`
puts generation eleven's host and tile images back as generation thirteen. Its
predecessor is the exact generation-twelve receipt that the image factory
published from fcvm 5cb0257d (`FACTORY_TWELVE_*` in `publish.py`), and any other
live receipt is refused. That host image boots fcvm's host kernel without an
initramfs, so the network driver loads after cloud-init's first stage has looked
for a network interface; cloud-init never reaches the instance metadata service,
runs no user data, and the fleet agent never gets its arguments, so the host runs
no GPU slot, phone, Windows sandbox or Minecraft server. Both images of
generation eleven are already in us-east-1 and every boot-image list names its
host, so after the apply that deploys this publisher one invoke makes a new version of each
template with only its image changed and selects it.

The fixed action `{"action":"activate-reviewed-ena-host-release"}` advances
only the exact generation-thirteen receipt (the rollback, derived by
`generation_eleven_rollback_receipt()`) to the signed c12ad070 host, built by
hand in us-west-2, as generation fourteen. Its host kernel has the EC2 network
driver built in (ejc3/fcvm#1874), so a first boot finds its network interface
before cloud-init's first stage looks for one. It is released by the same
apply, invoke, apply, invoke sequence as generation eleven. Since #851 the host
takes its Minecraft and potato modes from what the image carries; Windows stays
an allowlist of images without the bridges' `/still` route, so the second apply
also lists the copy in `windows_host_amis`.

| Resource | Region / purchase | Persistent state | Purpose and lifecycle |
|---|---|---|---|
| `jumpbox` | `us-west-1`, on-demand `t4g.large` | 40 GB protected `/home/ubuntu` EBS; separate 40 GB root | Primary admin host. Runs Terraform with an administrator instance role and stays up. |
| `jumpbox-2` | `us-west-1`, on-demand `t4g.micro` | Protected 20 GB encrypted root | Fully Terraform-bootstrapable backup admin host with the same IAM reach. |
| `fcvm-metal-arm` | `us-west-1a`, persistent Spot `m8gd.metal-24xl` | 1,000 GiB backed-up EBS root, including `/home/ubuntu`; local NVMe is ephemeral | 96-vCPU ARM64 Firecracker/KVM and nested-virtualization work. Uses the 12-hour idle-stop policy. |
| `fcvm-metal-x86` | `us-west-1`, persistent Spot `c5d.metal` | 300 GB EBS root; 3.6 TB local NVMe is ephemeral | x86 Firecracker/KVM work. Uses the 12-hour idle-stop policy. |
| `nextjs-dev` | `us-west-1`, on-demand `m7g.4xlarge` (16 vCPU / 64 GiB) | 2,000 GiB encrypted EBS root (including Dolphin's `/home/ejc3`), protected by AWS Backup; 16 GiB host swap | Always-on shared development box. Deliberately not Spot and not idle-stopped. |
| `io-box` | `us-west-2d`, persistent Spot `i8ge.large` | 20 GB EBS root; 1.25 TB shared NVMe is ephemeral | Private NFS bulk scratch at `/mnt/io`. Uses a 12-hour multi-metric idle policy and returns with an empty scratch disk after every stop. |
| `parallel-box`, `parallel-box-2` .. `parallel-box-8` | `us-east-2c` (`/infra/parallel-box`), one-time Spot, 32 to 192 vCPU by the flavor `pbox up` must name (`pbox-flavors.tf`) | Protected EBS each (300 GB for `parallel-box`, 100 GB for `parallel-box-2` .. `parallel-box-8`) at `/mnt/work`; roots are disposable | Temporary fan-out compute, eight independent boxes so eight jobs can run at once; the us-east-2 spot quota (3,072 vCPU, `ohio-pbox.tf`) fits all eight at 192 vCPU beside the runners and members' boxes. Each terminates after 30 idle minutes; `pbox` recreates them. When the home AZ has no capacity, `pbox up N FLAVOR --fallback` (or `--regions r1,r2`) launches in another US AZ (`pbox-fallback.tf`: us-east-1, us-east-2, us-west-1, us-west-2) with a FRESH, empty `/mnt/work` deleted with the box and no `/srv/io`. |
| `gpu-box`, `gpu-box-2` .. `gpu-box-4` | `us-west-2` (any AZ), on-demand `g4dn.xlarge` or the next small NVIDIA size | None; disposable 100 GB root | Browser-game performance tests on a real GPU (dev boxes render WebGL in software). Four independent slots, launched from `nextjs-dev` with `gbox up [1-4]`; each terminates after 30 idle minutes or 4 hours, whichever comes first. |
| `wbox-<member>`, `pbox-<member>`, `gbox-<member>` | per member (`member-boxes.tf`: colton, connor, colin, skevh): one-time Spot `g4dn.xlarge` Windows in `us-west-1a`; one-time Spot Graviton in `us-east-2c`; on-demand small NVIDIA in `us-west-2a` | Protected 50 GB `D:` per wbox (Roblox and its caches) and 100 GB `/mnt/work` per pbox; the rest is disposable | Each member's own three boxes, each with a fixed private IP. The member runs the same `wbox` / `pbox` / `gbox` commands from their own account, with no slot number (`pbox up FLAVOR`: any flavor but kvm). Reaped when idle (wbox 1h below 15%, the others 30 minutes) and at 6h (wbox, pbox) or 4h (gbox) from launch. |
| GitHub runners | `us-west-1`, one-time Spot metal | Disposable | Webhook-launched ARM64/x86 runners. At most eight healthy ARM64 and four x86 runners; idle, expired, and wedged runners terminate. Maximum instance lifetime 13h30m (drains from 12h). |
| `pbox mac` | `us-west-2b`, owner-approved `mac-m4pro.metal` Dedicated Host | Disposable 200 GB encrypted gp3 root and local SSD scratch | Shared temporary macOS build host. Terraform owns its launch template and cleanup; only an explicitly approved admin launcher allocates a 24-hour lease. |

The primary VPC is `10.0.0.0/16` in `us-west-1`. A private inter-region VPC peer reaches
the `172.31.0.0/16` default VPC in `us-west-2`; NFS is never exposed publicly. Only the dev
fleet's subnets (`10.0.1.0/24`, `10.0.2.0/24`) route to the peer. The games router and match
engines have their own subnets in the same VPC (`10.0.64.0/22`) with no peer route
(`docs/games-multiplayer.md`). The Imagine backend's subnets (`10.0.70.0/24`,
`10.0.71.0/24`) use the same route table. The Windows playtest boxes' subnets (`10.0.68.0/24` for wbox,
`10.0.69.0/24` for the members' wboxes) route to the internet only.

```text
GitHub workflow jobs -> API Gateway -> front Lambda -> queued webhook Lambda -> disposable Spot runners

Cloudflare Access -> outbound tunnel -> nextjs-dev -> 127.0.0.1 project ports

us-west-1 dev VPC <-> private VPC peer <-> us-west-2 io-box + parallel-box
        |
        |   fallback parallel boxes: their own isolated VPCs in four US regions, no peer, SSH only
        |
        +-> AWS Backup -> us-east-1 DR vault + dev-staging account vault
```

### Apply project AWS changes from fcvm-arm

Use `~/bin/fcvm-fleet-ops` on `fcvm-arm`. It discovers the fleet account from
`/infra/fcvm-fleet` and assumes the instance-bound project role for each command.
Fleet agents own the Terraform in `ejc3/fcvm` under `fleet/ops/terraform`.
Changes to project log groups, retention and Parameter Store settings under
`/fcvm/ops/` in `us-east-2` can go from merged project code to AWS directly on ARM.
The project has its own versioned state and S3 lock.

Use a clean checkout of the merged fcvm revision. The installed helper defaults
to a dedicated checkout, leaving interactive worktrees available for development.
To use another checkout, set `FCVM_REPO` to its absolute path.

```bash
git -C "$HOME/.local/share/fcvm-fleet-ops/fcvm" pull --ff-only
ops="$HOME/bin/fcvm-fleet-ops"
"$ops" terraform init
plan_dir=$(mktemp -d)
"$ops" terraform plan -out="$plan_dir/fleet.tfplan"
"$ops" terraform apply "$plan_dir/fleet.tfplan"
"$ops" terraform plan -detailed-exitcode
```

`quota` reports the regional GPU Spot quota and request history.
`budget status` reads the production drill selection. During a planned budget
rehearsal, `budget trip` selects the $1 ceiling for the current UTC date.
`budget restore` clears that selection. A coordinator that has already tripped
stays asleep until the next UTC day. Use its live spend and power telemetry to
confirm it observed the selection. Release and rollback use the fcvm repository's
existing workflows. The jumpbox continues to own shared infrastructure, IAM and
the production spending backstop.

### Lambda tiles

Some of the wall's AWS tiles can run as GPU Lambda functions on Lambda Managed
Instances (`fcvm-fleet-lambda.tf`; ejc3/fcvm fleet/PROTOCOL.md, "Lambda tile").
Each stack has, in `us-east-1`, a capacity provider `fcvm-lam-<fleet>` (only
`g4dn.xlarge`, at most 48 vCPUs), the functions' execution role and security
group (both `fcvm-lam-<fleet>`, outbound 443 only), and log groups
`/aws/lambda/fcvm-lam-<fleet>-<n>` for tiles 1 to 8. The coordinator creates one
function per tile, `fcvm-lam-<fleet>-<n>`, publishes a new version for every
launch, and deletes the functions when the fleet sleeps; its grants cover only
its own stack's function names, execution role and capacity provider. An empty
provider runs no instance. The coordinator runs Lambda tiles only with
`--lambda aws` and `--lambda-tiles`, which this repository does not pass yet.
When the daily spending backstop trips, the affected coordinator cannot create
tile functions, change their configuration or publish new versions. It can still
inspect and delete its functions to release capacity.
The coordinator tags each function with `Purpose=fcvm-fleet-tile` and its
`Fleet` (ejc3/fcvm `src/fleet/coord/lambda.rs`). The daily budgets filter
charges by these tags.

Each stack has its own lane repository (owner, 2026-11-23): staging's
`fcvm-fleet/lambda-tile`, and prod's `fcvm-fleet/lambda-tile-prod` while prod is
enabled. Each admits only its own stack's roles and its own stack's Lambda
pull; no staging grant names prod's (staging's ECS execution role keeps AWS's
managed pull-anywhere-in-the-account policy, read-only). Staging CI and fcvm-arm
push to staging's. A promotion will copy the image staging tested into prod's by
digest, on prod's own credentials; until that grant lands (#1002) prod's has no
writer. Each lifecycle policy expires every image outside the
newest five unless the image carries one of its stack's `keep-` tags:
`keep-stage-current`, `-previous`, `-next` and `keep-built` in staging's,
`keep-prod-current`, `-previous` and `-next` in prod's, the image a stack runs
and the one it can roll back to. Those are the only mutable tags. ejc3/fcvm
`fleet/lambda/release.py` moves them, and a stack's coordinator takes the lane
image by digest from its own repository. Each stack's repository, role and
provider are in the pointer:

```bash
aws ssm get-parameter --region us-west-1 --name /infra/fcvm-fleet \
  --query Parameter.Value --output text | jq .gpu_lambda
```

While a tile is assigned, Lambda keeps its previous instance running beside the
current one, so a tile costs two `g4dn.xlarge` at the on-demand price plus
Lambda's management fee. The instances count against the us-east-1 on-demand G
and VT quota (`L-DB2E81BA`).
[AWS GPU Lambda guide](https://docs.aws.amazon.com/lambda/latest/dg/lambda-managed-instances-gpu.html),
[AWS Lambda pricing](https://aws.amazon.com/lambda/pricing/)

Terraform manages each capacity provider through a CloudFormation stack so it
can propagate `Purpose=fcvm-fleet-tile` and `Fleet=<fleet>` to the EC2 instances,
EBS volumes and network interfaces Lambda creates. The provider carries the
same tags. The existing daily budget uses these tags to attribute GPU usage to
the correct stack.

### Production Spot interruption drill

On `fcvm-arm`, use the fleet credentials for `fcvm-fleet-terraform`, the same role
`fleet/tools/gpubox.sh` looks up in `/infra/fcvm-fleet`. The drill function
runs in `us-east-1`. Check its status before a rehearsal.

```bash
drill_reply=$(mktemp)
spot_drill() {
  local result
  result=$(aws lambda invoke --region us-east-1 --output json --function-name fcvm-fleet-prod-spot-drill \
    --cli-binary-format raw-in-base64-out --payload "$1" "$drill_reply") || return 1
  jq . "$drill_reply" || return 1
  jq -e '.StatusCode == 200 and .FunctionError == null' >/dev/null <<<"$result"
}
spot_drill '{"action":"status"}'
```

Before starting, confirm the coordinator has two registered production hosts in
different Availability Zones and the viewer smoke passes. Keep the smoke running
through the rehearsal. The following call sends one production Spot host a real
two-minute interruption notice. Keep the request ID and reuse it if the call times out.

```bash
drill_request=$(python3 -c 'import uuid; print(uuid.uuid4())')
spot_drill "$(jq -nc --arg id "$drill_request" '{action:"start",request_id:$id}')"
```

Use `status` for the start time, result and selected host's Availability Zone. To stop an
active experiment, call `spot_drill` with `{"action":"stop","experiment_id":"EXP…"}`
using its returned ID. An interruption notice already delivered can still take effect.

## Family production: switching it on, in order

The AWS side of Family's production is written, and off. This is the order to switch it on in, one step at a time. Reading
or merging this changes nothing. **The owner says yes to each step before it is applied.** The plan behind it is
[PRODUCTION.md](https://github.com/dolphin-labs-hq/dolphin-labs/blob/main/docs/family/PRODUCTION.md) in dolphin-labs, and the
codes in brackets are its names for the same steps (A for this repository, O for dolphin-labs, W for the owner). The sections on
each part say more: "Family production sign-in email", "Family production API releases", "Family production connector", "Family
production backup and recovery" and "Family key broker (A7)".

| Step | What | Needs | Adds a month | Sum so far | The change |
| --- | --- | --- | --- | --- | --- |
| 1 | Alerts of the production account (A6) | the accounts (A1) | $3.60 | $3.60 | written |
| 2 | Alerts and a budget of the backup account (A6) | 1 | $3.60 | $7.20 | written |
| 3 | The mail identity (A4) | 1 | $0.20 | $7.40 | written |
| 4 | Amazon's approval to mail anybody (W5) | 3 | $0 | $7.40 | the request's text is written |
| 5 | The release role and function (A2) | 1 | $1.50 | $8.90 | written |
| 6 | The store for nightly dumps (A5) | 2 | $3.80 | $12.70 | written |
| 7 | The database's own storage key | the accounts (A1) | $2 | $14.70 | written |
| 8 | Two tunnels, with no public address yet (A3) | the accounts (A1) | $0.80 | $15.50 | written |
| 9 | The app's stack, its task stopped (O3) | 3, 7, 8 | $71.60 | $87.10 | written in dolphin-labs; its alarms are dolphin-labs-hq/dolphin-labs#8877 |
| 10 | The database's copy in the second Region (A5) | 6, 7, 9 | by size | $87.10 | written |
| 11 | The key broker's keys (A7) | 1's address, and an issuer for production | $4 | $91.10 | #1539 |
| 12 | The erasure ledger (A5) | 6 | $0.10 | $91.20 | #1585; its replay is dolphin-labs' and not built yet |
| 11a | The copies of the keys, and who may open one | 1, 2, and all of it seen on staging. Its last part: 11 | $12, not in the sums here | $91.20 | written |
| 13 | The first start, still without an address | 1 to 12 (of 4, the request) | $40.50 | $131.70 | the start is written; the dump job is dolphin-labs-hq/dolphin-labs#8880, its image #1580 |
| 13a | The weekly test restore | 13 with a first dump | $1.50 | $133.20 | #1581, its program is dolphin-labs-hq/dolphin-labs#10546 |
| 14 | The public address (A3, W7) | 13, and the launch list | $7.80 | $141 | #1545, its watcher is #1547 |
| 15, later | The sync server at twice the size | 14, and a reason (below) | $19.60 | about $161 | dolphin-labs-hq/dolphin-labs#9156 has the threshold |

**With steps 1 to 14 on, about $141 a month.** The owner agreed to about $140 on 2026-12-23; the weekly test restore and the dump's image, $2 together, came after that. Step 15 comes later and has its own yes. More comes on top with time, size and use:

- each GB in a nightly dump, $1.70 a month, and each GB of the second Region's copy, about $0.10 to keep and $0.02 to send;
- mails, $0.10 to $0.16 for a thousand;
- step 11a, about $12: the copies of the encryption keys $6.50, the recovery key $3.80, the place where a restore runs $1.50, the daily look $0.20;
- the yearly new material of three keys, each with its replica, up to $12 after two years (steps 6, 7 and 11);
- cents that grow: each release's images ($0.10 for each GB) and the audit trail's record of the lock tables ($0.10 for 100,000 entries, in the
  management account).

**Why this order.** The alerts come first, so that what follows is watched. Mail comes next because Amazon takes days to answer.
Steps 5 to 8 don't wait for each other. Step 11 can come as soon as production's identity service has an issuer. It and step 12
have to be there before anybody's household is.

Costs are computed, not measured. They are from AWS's price list for us-west-1 and us-west-2, read on 2026-12-23, and leave free
allowances out. Step 9 is the database in two zones ($62), its storage ($5.50), its backups ($1), five secrets ($2) and
its alarms (about $1, dolphin-labs-hq/dolphin-labs#8877). Step 13 is the running
task and its address ($23), the calls that use the keys ($3) and the logs ($1), from PRODUCTION.md, section 8, $0.50 for the dump's image (#1580), and about $13 for the
sync server as a service of its own (dolphin-labs-hq/dolphin-labs#8006). Step 14 is the watcher, $4.20 in its first Region and $3.60 in its second. Cloudflare's Workers plan,
$5 a month for the whole account, isn't in it.

### The same for every step

1. **Before:** `main` is applied and a plan is empty. #1514 and #1517, which tell the owner of changes in Family's accounts, are
   applied and armed.
2. **One switch in one pull request,** which changes the default in the repository. A value set on one jumpbox alone would be missing
   on the other, whose next plan would take the step back. A private value (an address, a secret's ARN) is never written in the
   repository. Put it into `terraform.tfvars` (git-ignored, mode 0600) on **both** jumpboxes before the pull request is merged. For
   steps 6, 8, 10 and 12 the same pull request changes `scripts/test-app-account.py`, which holds those switches off.
3. **Read the whole plan.** The numbers below are what each switch adds on `main` at a989206f, counted from plans without credentials.
   They move when the modules do, so read the list and not only the number. **Stop if anything is destroyed or replaced, or if
   staging changes in a way that the step doesn't name.**
4. **Announce it, right before the apply:** `scripts/family-announce.sh "<what will change, with the pull request>" 60` (with #1514). It
   holds for the minutes given, 120 at most. A change outside them reaches the owner as "Nobody announced this". Announce what is
   done by hand too, such as a secret or step 9's apply. Afterwards, `scripts/family-announce.sh --clear`.
5. **After:** do the step's check, and write the date and the result into the pull request. Then plan again: it must be empty.

**An `aws` command below runs in the account that the step names,** as the role this repository applies with there
(`FamilyAccountBootstrapRole`), from a jumpbox. Without taking on that role it reaches the management account. **`terraform` always runs as the
jumpbox itself,** step 12's two applies included: it takes on each account's role by itself, and the organization's rules are changed from the
management account.

### 1. Alerts of the production account

- **Switch:** `family_prod_alerts_enabled`. No plan needs a private value.
- **The plan:** 45 to add. 29 are the topics, the two delivery functions and their own alarms (`module.family_prod_alerts`). 2 are the empty
  Telegram secret and the rule on who uses it. 14 are the check that ends old test databases (`module.family_prod_scratch_expiry`), which comes
  on with the alerts.
- **Right after the apply:** `scripts/family-alerts-secret.sh production`. It gives the function the bot's token and the owner's chat from two secrets of
  this account, and shows neither. The first, `family/telegram-bot`, has to be filled before: it is the same one that staging's alarms use.
- **Only the owner:**
  - the yes;
  - the bot's token and chat, or the word that Family's existing bot and chat are to be used;
  - the link from Amazon's confirmation mail, **passed on and not clicked**. The operator confirms with the token in it:
    `aws sns confirm-subscription --authenticate-on-unsubscribe true --topic-arn ... --token ...`. A subscription confirmed by a click
    can be ended by anybody who has one of its mails. Nothing arrives by mail before this.
- **It works when** the owner has received both tests, and `aws sns get-subscription-attributes` says
  `ConfirmationWasAuthenticated: true`:
  ```bash
  aws cloudwatch set-alarm-state --region us-west-1 --alarm-name family-scratch-left-us-west-1 --state-value ALARM --state-reason "a test"
  aws cloudwatch set-alarm-state --region us-west-1 --alarm-name family-alerts-telegram-errors --state-value ALARM --state-reason "a test"
  ```
  The first arrives by mail and Telegram, the second by mail alone. Then set both back with `--state-value OK`: an alarm that is
  already on tells nobody a second time.
- **Then look at every alarm once,** 20 minutes after the first check for test databases: `aws cloudwatch describe-alarms --region us-west-1
  --alarm-name-prefix family- --query 'MetricAlarms[?StateValue!=`OK`].AlarmName' --output text` answers nothing. An alarm that went off before both ways
  worked told nobody, and says nothing again while it stays on. If one is on for a real cause, set it to `OK`: CloudWatch then finds it still on and tells.
- **Expect** up to three messages within the first hour that nobody is checking for test databases. They end with the first check.
- **Good to know:** the topic takes messages only from this account's CloudWatch alarms in us-west-1 whose names begin with `family-`. One whose
  name isn't in `CATEGORIES` (`modules/family-alerts/delivery.py`) arrives as "Service alarm": give a new alarm its words in the pull
  request that makes it.
- **Back:** until step 3 or 5 is on, the switch off, which also ends the check for old test databases. After that it stays on, because
  they need its topic.

### 2. Alerts of the backup account

The same in the backup account, with a Telegram secret and a confirmation mail of its own.

- **Switch:** `family_backup_alerts_enabled`. Right after the apply, `scripts/family-alerts-secret.sh backup`.
- **The plan:** 46 to add, all in the backup account: step 1's 45, and a budget of $10 a month that mails the owner at 80% spent.
- **Only the owner, how it works, what to expect:** as in step 1.
- **Back:** until step 6 is on, the switch off. After that it stays on.

### 3. The mail identity

- **Switch:** `family_production_email_enabled`. The plan fails if step 1's topic isn't there.
- **The plan:** 14 to add. 8 are in `module.family_production_email`. 6 are in `module.family_prod_account`: the identity, its two settings
  and three DKIM records. One change in place, the parameter `/infra/family-prod`, where the app's stack reads its settings.
- **For staging:** its identity, its DKIM and its return address don't change. The new DMARC record is for the sender domain that both share.
  It only asks for reports.
- **With a domain of its own for production's mail,** set `family_production_sender` (the domain and its zone) in the same pull request. That choice
  is the owner's and comes before this step: Amazon's approval, Apple's list of senders and what mail providers know of a sender hang on it.
  Then 16 are added: production also makes the MX and SPF records of its return address, and staging's domain gets nothing. The zone has to be one
  that this stack's Cloudflare token may write; a zone in another Cloudflare account needs a provider of its own first. Two more things by hand: the reports'
  mailbox has to accept reports about the new domain (`<domain>._report._dmarc.<the mailbox's domain>`, TXT `v=DMARC1`), and the new sender is
  registered with Apple, or people who hide their address there get no mail.
- **It works when** the checks in "Family production sign-in email" pass: DKIM verified, both suppression reasons set, the two alarms on step
  1's topic.
- **Only the owner:** the yes.
- **Cost:** $0.20 for two alarms, and $0.10 to $0.16 for a thousand mails.
- **Back:** before the app runs, the switch off, which removes all 14. Later, first switch off sign-in by mail in the app, or people wait for
  codes that never come.

### 4. Amazon's approval to mail anybody

Until Amazon says yes, the production account can mail only addresses it has verified. The answer takes days, so the request goes out as
soon as step 3 is checked.

- **First:** the public privacy and support pages are correct and up to date, since the request names them.
- **How:** the text is in "Family production sign-in email". The jumpbox sends it with `aws sesv2 put-account-details` as
  `FamilyAccountBootstrapRole`. With #1517, only that role and `family-prod-terraform` may change mail settings there. Announce it.
- **Only the owner:** the yes to the text and the contact address, and any answer Amazon asks for.
- **It works when** `aws sesv2 get-account --region us-west-1` says `ProductionAccessEnabled: true`. That a code reaches an address nobody
  has verified shows in step 14.
- **Cost:** $0.
- **Back:** nothing to undo, because approval sends no mail. After a refusal, answer in the same case.

### 5. The release role and function

- **Switch:** `family_prod_api_release_enabled`. It needs step 1's topic.
- **First, and early:** `aws lambda get-account-settings` in the production account, and there `UnreservedConcurrentExecutions`. The function
  reserves one slot, and the one for the dump's image in step 13 another. A new account's quota can be too low for that. Raising it can take days.
- **The plan:** 34 to add: 10 in GitHub (two environments limited to `main`, and their settings), two in the staging account (a
  role that only pulls the proven image), the rest in production. Nothing that exists changes.
- **What comes with it:** `family-prod-snapshot-expiry`, which deletes old hand-made database snapshots twice a day. **Expect** one
  message, "Old database snapshots are not being ended", until its first run, 12 hours at most.
- **It works when,** of the list "Before the first release, check" in "Family production API releases", these are done: the GitHub
  environments, the role taken from `main` and refused elsewhere, a clean run of the snapshot check, the reserved slot, and
  `{"action":"barrier"}`. Try each refusal beside the same call from `main` succeeding, or it proves nothing. The snapshot hold needs a
  database and waits for step 13, and the rollback needs a release and waits for step 14.
- **What it starts:** each staging release then tries a production run, which ends "skipped" for as long as production is stopped
  (dolphin-labs-hq/dolphin-labs#7639, which also needs the `family-prod-smoke` environment, #7638).
- **Only the owner:** the yes. After that, releases go out without one.
- **Back:** leave the switch on, because its two tables refuse to be deleted. To stop releases, take the
  `family-prod-smoke` environment out of dolphin-labs' GitHub settings: each run then ends "skipped". That takes nobody offline. (Disabling the
  workflow stops them too, but should make each staging release end red, since that is what starts it.)

### 6. The store for nightly dumps

- **Switch:** `family_backup_storage_enabled`, with `family_backup_ledger_enabled` and `family_regional_rds_backup_enabled` still
  off. It needs step 2.
- **The plan:** 43 to add: two buckets with a 21-day lock, a key with its replica, the copying between them, the purge, the watcher and
  six alarms in the backup account, and in production one role for the job that writes.
- **It works when** the applying role sees both buckets with their lock, the key and the copying as declared, and the first messages have ended.
  Whether the job's role can write, and is refused the rest, shows only from its task: that is in step 13. Don't widen the role's trust
  to try it sooner.
- **What it starts:** nothing writes there yet. The job is dolphin-labs-hq/dolphin-labs#10546, on in step 13. The alarm for a night without a dump
  (#1538) comes on with the job's schedule: `family_backup_dumps_expected`, in that same step.
- **Expect** up to three messages that nothing has looked yet. They end with the first runs, within 6 hours.
- **Only the owner:** the yes.
- **Back:** none for what is in it: **nobody can shorten a dump's 21 days, the owner included,** so begin with made-up content. The buckets
  and the key refuse to be destroyed. To stop, stop the job. The dumps then end by themselves.

### 7. The database's own storage key

The database and its copy in the second Region get a key of their own, apart from the key broker's
([decided on 2026-12-02](https://github.com/dolphin-labs-hq/dolphin-labs/issues/3585#issuecomment-7348132612)). **It has to be there before the
database is:** a database's key can't be changed afterwards.

- **Switch:** `family_prod_database_key_enabled`.
- **The plan:** 6 to add: the key, its replica in us-west-2, an alias for each, a rule on the production account and its attachment. The function
  `family-watch` changes in place, because it learns the rule's name.
- **It works when** the checks in "Family production database key" pass: both keys are enabled, and switching one off is refused. That the database
  service works with them shows in step 9, and in step 10 for the second Region, both before anybody's data is there.
- **Only the owner:** the yes.
- **Cost:** $2, and up to $4 more after two years, since each year's new key material is counted.
- **Back:** before step 9, a reviewed change can take the rule off and have the keys deleted, after a wait of 7 to 30 days. After it, never:
  without them the database and its copies can't be read.

### 8. Two tunnels, with no public address yet

One for the API and one for the sync server, so that a release of the API doesn't interrupt anybody's live connection
(dolphin-labs-hq/dolphin-labs#8006).

- **Switch:** `family_production_tunnel_enabled` in `family-production-ingress.tf`, for both. It is better to have both
  before the app's first start than to change the routes under it.
- **First:** dolphin-labs-hq/dolphin-labs#8994 is on `main` there: with it the app's stack runs a connector for each tunnel. With only the first, nobody could sync.
  Then this switch, and only then step 9's plan, which looks both secrets up by name.
- **The plan:** 8 to add (two tunnels, their lists of paths, two secrets and their values) and `/infra/family-prod` changed in place. No
  DNS record.
- **It works when** `/infra/family-prod` names both hosts and both secrets, and Cloudflare lists both tunnels as inactive. They connect at the first
  start, step 13.
- **Only the owner:** the yes.
- **Cost:** $0.40 for each tunnel's secret.
- **Back:** before step 9, the switch off. After it, the app's tasks are stopped first. AWS keeps a deleted secret for 7 days. To switch on
  again in that time, restore the secrets and import them into Terraform's state before the apply.

### 9. The app's stack, its task stopped

This one is dolphin-labs' (`apps/family/infra/apps/family-prod`), applied from a jumpbox with `apps/family/scripts/apply.sh family-prod`, in
two runs: without the `production` block, which makes only the secrets' containers, and then with it and `task_count = 0`.

- **It takes** the settings of steps 3 and 8 from `/infra/family-prod` (of step 8 the names of both secrets, `tunnel_secret_name` and `sync_tunnel_secret_name`), step 7's key (`terraform output family_prod_database_key`), and the digests of the images that staging proved.
  `family-prod.tfvars.example` lists them all.
- **Between the two runs,** announced, on the primary jumpbox: `node scripts/family-prod-keys.mjs note` and `node scripts/family-prod-keys.mjs token`.
  Each makes one of the two keys that the API signs with, once, in the container that the first run made, and shows neither. The first
  prints a public half, which goes to production's key service as `FAMILY_NOTE_KEYS`.
- **Only the owner:** the yes, and the most that the database's storage may grow to. No key of his is needed for the first start: people sign in at
  the key service, so Sign in with Apple's key (W3) isn't, and the script makes the token key (W4). A copy of it for him can come later; if
  it's lost, nobody's data is.
- **It works when** the follow-up plan is empty, the service wants no task, and the database is in two zones with step 7's key.
- **Its alarms** come with dolphin-labs-hq/dolphin-labs#8877 and send to step 1's topic.
- **Cost:** about $71.60, though nothing runs: nearly all of it is the database.
- **Back:** the task stays stopped, and the database goes on costing. It refuses to be deleted, so ending it is a reviewed change of its own.

### 10. The database's copy in the second Region

- **Switch:** `family_regional_rds_backup_enabled`. It takes step 7's keys by itself. Without step 6 it does nothing.
- **The plan:** 1 to add. It fails unless the database is there, encrypted with step 7's key, in two zones and kept for 7 days.
- **It works when** `aws rds describe-db-instance-automated-backups --region us-west-2` shows it as `replicating`, with a latest restorable
  time in the last hour, and a restore from it has worked. **Name the restored database `family-scratch-<date>`,** with no deletion protection
  and 0 days of backups ("Family production backup and recovery"), and delete it afterwards. Under another name nothing ends it.
- **Only the owner:** the yes.
- **Cost:** $0.095 for each GB kept there and $0.02 for each GB sent. How much that is isn't known before the database has run for a
  week. Measure it then.
- **Back:** Terraform refuses to destroy it. Ending the copying is a reviewed change of its own, and the copies made end after 7 days.

### 11. The key broker's keys

The key that wraps the root keys of production's households, and the key by which the service looks people up, each with a replica in
us-west-2. With them come the role that uses them and the two tables with the locks on the keys.

- **The change** is #1539, after #1500 and #1514. It is off until `local.family_key_broker_federation.prod` names the issuer.
- **First:** production's identity service (dolphin-labs `services/identity`, which has only staging today) serves its federation issuer's
  two public documents at its own address. AWS reads them when the role is made.
- **With it comes** the role that the service mails with (`family-identity-prod.tf`), once step 3 is on.
- **Two applies,** as "Family key broker (A7)" has it in #1539. First only the account's rules for us-west-2. Then, once
  `aws dynamodb describe-table` there answers `ResourceNotFoundException` several times in a row and not `AccessDeniedException`, the rest.
  In one apply, a table could be made too early and be saved as broken, and every later plan would fail. ("Family key locks" says how
  to get out of that.) Announce again before the second apply.
- **The plan should show** only additions in the production account, the rules for it, and two changes in place: what the account may do in
  us-west-2, and the audit trail, which records each use of the lock tables.
- **Its alarm** has an email topic of its own, with step 1's address. Confirm it in the same way, and see one message arrive.
- **It works when** the checks in "The Family key broker" and "The locks on Family's keys" (AGENTS.md) pass, in both Regions. Then the
  outputs go into the service's settings, by a pull request in dolphin-labs, and it says `wrapping: ok` and `locks: ok`.
- **Only the owner:** the yes, the service's address (W1), and the confirmation mail.
- **Cost:** $4 for the four keys, up to $4 more after two years since one of them gets new material each year, and cents for the tables. The copies of these keys (#1525, #1526, #1528, #1532) come after staging's
  have been proved, for about $6.50 more.
- **Back:** none. **It is never switched off again:** the keys, the role and the tables refuse it, because without them no household can be
  read.

### 11a. The copies of the keys, and who may open one

The key service writes a copy of its directory of keys every hour into the backup account. Only a restore can open one, and only after the owner approved that one run. **It has to be
there, and one copy opened, before anybody's household is.** The parts are staging's ("Family recovery key", "Family restores: where one runs", "Family: the owner's own sign-in for
restores"). `family-production-restores.tf` has the settings and the order.

| Part | Switch | Who does what |
| --- | --- | --- |
| **A. What everything stands on** | in one change: `copies` and `place` in `family_production_restores`, `prod.enabled` in `family_owner_sign_in` and in `family_recovery_key` | the owner passes on the mail's link within two days, and the jumpbox confirms with it |
| **B. The owner's sign-in** | `keys` (step 4 there) | the owner sets the password and registers two keys, and tries the three roles |
| **C. The key service writes** | `family_production_copier`, once production's issuer answers | nothing for the owner. **Only our made-up people are in it until a whole restore was tried here** |
| **D. The practice** | `image`, and `endpoints_until` before each run | the owner accepts the program and practises on made-up copies |
| **E. The rules** | three changes: `family_restores` with `family_restore_records`, then `practised` with `rules_on`, then `rule_on` | the owner tries with each role what has to be refused (below) |
| **F. The first real opening** | `image`, the one that knows the real key. Afterwards `armed` | the owner accepts that image after the rules, and a day later opens a copy that the service locked after them |

**The test phase** (the owner, 2026-12-25). While the owner's own household is the only one in production, `family-test-phase.tf` is looser than what follows here, and the order is shorter:

| | What | Before it |
| --- | --- | --- |
| 1 | **The store, the key and the place:** `copies`, `place` and `prod.enabled` in `family_recovery_key`, in one change. Not the owner's sign-in. An administration machine approves and starts | step 1's alarms have arrived |
| 2 | **The key service signs in and writes:** `family_production_copier`, with the keys that lock the data (step 11) | its issuer answers |
| 3 | **One copy that the service wrote, opened by hand** ("Family recovery key"), and closed again. That's the one trial | everybody in the key service is made up |
| 4 | **The owner's household** | one copy was opened and read, the message about the key's use has arrived, and `scripts/family-copies-look.py` says `GOOD.` |
| 5 | **Within ten days of 4: the way with the code.** A practice of the hand-out, then the rules, then one copy that the service wrote, with a code from the owner's phone. That comes before the first copies end | the image; the mailbox for the codes, in the people's secret (`family_restore_codes`) with `code_mailbox` |

**The plan of 1:** 153 to add. Four changes: the backup account's budget goes up by $20, the security trail records the uses, and the two functions that tell of changes in Family's accounts learn of the new parts. **Of 2:** 3 to add, beside step 11's.

**Before anybody else's household:** everything below, with `family-test-phase.tf` back to the design. `scripts/family-recovery-key-say.py` writes what is still loose into the statement that production's release reads.

- **Each part has the owner's own yes.** A and B don't need the key service, so they can come before step 11.
- **C comes before the rules** because the daily look reads the line that the service writes only together with its copies (`family-outside-waiting.tf`): without it nobody hears that its mails don't go out. That's allowed on these terms:
  1. **Until F is done and the whole restore was tried in production (dolphin-labs PRODUCTION.md, section 3), only our made-up people are in it,** and the whole address stays behind the Cloudflare login. That's a setting, which the release's own look checks.
  2. **Before the rules nobody approves `trial` or `restore`.** Practice only.
  3. **When the rules go on, one look back:** the key's policy is the reviewed one, the key has no grants, and the trail since its creation shows no other change of its policy, no grant, and no use by the restore's role. If anything
     is there, or a try in E is accepted: a new key.
  4. **What counts in F** is a whole daily set that was begun after the rules, with a household in it that was made after them.
  5. **The alarms on each use of the key** come with A, so they're on from the first copy.

  The copies from before the rules end by themselves on day 11.
- **The plan of A,** all of it at once: some 170 to add. Five changes: the account's rules admit the owner's sign-in, its budget goes up by $20, the security trail records the uses, and the two functions that tell of changes in
  Family's accounts learn of the new parts. **Of C:** 3 to add, the service's sign-in and its one role with its policy.
- **After A's apply look once who may take `family-prod-recovery-operator`:** the owner's user and nobody else. The plan can't show it, since that user isn't there yet. The check before the rules compares it again.
- **Until C no role that is there can write a copy,** the one that applies included. That one could make the role that writes, as it can make any here, and the owner is told of it.
- **Only the owner approves here,** once the test phase is over. Staging may be practised with a machine's role, production not: the plan refuses it then. The code goes by mail and to Telegram, and neither may be open on a machine
  that a program drives. Whether the owner has a device of their own for it, and the window shows the code instead (`clean_device`), is decided in B.
- **The organization's rules on the backup account:** 8 of the 10 that AWS allows once E is through, the ones that stand before A included. So there's room for two more, and one of them is planned.
- **E, once the rules are on, needs no image.** These four are tried with the role this repository applies with, and with each of the owner's three. **Each has to be refused, and each told to the owner.** The result
  stands beside `rules on`, with its date:

  | Try | If it's accepted all the same |
  | --- | --- |
  | Take the restore's role | leave it at once |
  | `aws kms decrypt --dry-run` on a made-up piece, sealed to the real key's public half | nothing was opened |
  | `aws kms put-key-policy` with exactly the text that `get-key-policy` has just given. It has no dry run | nothing has changed |
  | `aws kms schedule-key-deletion` with 29 days. It has no dry run | `cancel-key-deletion` and `enable-key` at once |

  **One that is accepted stops E.** Write down for each which policy AWS's message names. Only a service control policy or a resource control policy shows that the organization's rule refused. The key's own policy refuses
  some of these as well, and its roles' policies too. Where the message names one of those, or none, that try shows only that; then the organization's rule goes by staging's proof with the same text, and by the check
  that compares what is attached. Staging opens a copy locked by hand here; production doesn't, since that needs an image for one opening. If a module changes after staging proved it, staging comes first again.
- **Production's release reads for itself whether a copy was opened** (`family-recovery-key-ready.tf`): one workflow, in the environment `family-identity-prod-look`, which has no deploy token. It opens the address to nobody without it.
- **Nobody real signs in before that,** the owner's own household neither. In F the newest set has to be opened whole.
- **If that first opening fails:** nobody is affected. The service stops writing, its copies end by themselves after 11 days, and it's mended, or gets a new key, in a reviewed change. Nobody is let in before one was opened, however small it looks.
- **Cost:** $12 from A on.
- **Back:** the place and the owner's sign-in can go. The store and the recovery key stay: a locked copy can't be deleted before its day, and without the key nobody could open one.

### 12. The erasure ledger

It keeps the list of what people deleted, so that a restore doesn't bring it back. **It has to be on from production's first day.**

- **Switch:** `family_backup_ledger_enabled`, with step 6 on.
- **First:** the change that lets production's API write from its own account (#1585), and the replay, which dolphin-labs still has to build. The writer is there
  (dolphin-labs-hq/dolphin-labs#8808).
- **Two applies,** for step 11's reason, and announced each time. First the rules:
  ```bash
  terraform apply -target=module.family_backup_account.aws_organizations_policy_attachment.recovery \
    -target=module.family_backup_account.aws_organizations_policy_attachment.recovery_ledger \
    -target=aws_organizations_policy_attachment.family_backup_ledger
  ```
  Then, in the backup account, `aws dynamodb describe-table --region us-west-2 --table-name family-backup-erasure`, until it answers
  `ResourceNotFoundException` several times in a row and not `AccessDeniedException`. Then the rest.
- **The plan:** the table with its copy in us-west-2, a policy for each of the two, and the organization's rules for that one table. The
  account's rules change in place.
- **Only the owner:** the yes. There is no key to make or to keep: an entry has only random ids.
- **It works when** a made-up deletion is written, can't be rewritten, and is in both Regions. That a restore from before the deletion
  leaves it out is part of the drill (W6).
- **Then in dolphin-labs:** the app's production stack gets the table's ARN, from `terraform output family_backup`, before step 13 starts it. Family stays closed at that
  first start until the ledger has answered, so somebody watches `/healthz` until it says `ledger: on`. After it, one more good release
  before a restore is relied on, and never back past that one (PRODUCTION.md, "The erasure ledger").
- **Cost:** about $0.10: a table of a few megabytes, twice, and its recovery. The backup account then comes to about $8 before any dumps, so its budget
  of $10 would mail at 80% in ordinary months. The same pull request raises it to $15.
- **Back:** the table refuses to be deleted, and should never be.

### 13. The first start, still without an address

Nobody can reach production yet. This is where the checks happen that need a running app and no visitor.

- **How:** PRODUCTION.md, section 5, "The owner's steps, in order", its third step. It asks for the pinned images in production's own
  repository, staging's receipt for that very commit, and `{"phase":"drained"}` from step 5's function. Then `task_count = 1`, with step 9's script.
- **Then the nightly dump,** once the service runs: the six steps in "Family production's nightly copy: its image" (#1580), which begin with
  `family_prod_dump_image_enabled`. Two things are easy to miss. The schedule and `family_backup_dumps_expected` go on together, or a missing
  night has no alarm. And the last one, `FAMILY_PROD_DUMP` in dolphin-labs, or the first new table stops the dumps.
- **Only the owner:** the yes.
- **It works when:**
  - the tasks are healthy and Cloudflare lists both tunnels as connected;
  - the dump job, started once by hand, has written one dump of made-up content, was refused reading, deleting and changing its lock, and the dump is in us-west-2;
  - the snapshot hold from step 5's list has been seen;
  - each alarm of the app and the database has gone off once on purpose, and cleared.
- **Cost:** about $40.50 on top of step 9, $13 of it for the sync server as a service of its own.
  The production account then comes to about $124. Its budget of $150 mails at 80%, which is $120, so it would mail in ordinary months. The same pull request raises it to $200
  (proposed; the owner says yes with this step), which mails at $160. That leaves room for step 15, about $20 more a month,
  so about $144. If the size goes up again, so does the budget.
- **Back:** `task_count = 0`. The data stays. The dumps' schedule goes off with it, and the alarm for a missing night then fires: set
  `family_backup_dumps_expected` back in the same step.

### 13a. The weekly test restore

Every Sunday the newest dump is restored in the backup account, checked and thrown away. It has to have passed before anybody's household is there.

- **Switch:** `family_weekly_restore_enabled` (#1581). The four steps are in "Family production's weekly test restore".
- **Needs:** a dump younger than 30 hours with a household in it, and the image that made it, by its digest (dolphin-labs-hq/dolphin-labs#10546).
- **Only the owner:** the yes.
- **It works when** a run started by hand ends with exit code 0, and `family-backup-weekly-restore-overdue` is off within 6 hours after that. **Expect** that alarm
  from the apply until then.
- **Cost:** $1.50 in the backup account, which stays within its budget of $15.
- **It doesn't replace the drill (W6):** it replays no erasure ledger, and doesn't touch the copy in the second Region.
- **Back:** the switch off.

### 14. The public address

From here people can reach production. So this is the owner's go (W7), and only with every line of
dolphin-labs-hq/dolphin-labs#8192 ticked, but for those that need the address itself.

- **Switch:** `local.family_production_public_enabled` in `family-production-public.tf` (#1545). The outside watcher for production hangs on it
  too (#1547). It asks the API's host and sync's, from two Regions, and tells the owner the way staging's does (#1522).
- **First:** the three things that #1545 names: the token that Terraform uses for Cloudflare gets the right to set rate limits on this zone, the zone
  has no such rule yet, and no preview is published under one of the two names.
- **The plan:** 6 to add from #1545: the limit on sign-in calls, two DNS records, for exactly these two hosts an Access application of the kind "Bypass",
  which asks for no Cloudflare sign-in, and their policy. #1547 adds eleven alarms and changes
  the watcher's two functions in place; with the second Region on, five more alarms and its two functions. The previews' rule doesn't change.
- **For staging:** the limit goes by path and holds for the whole zone, so staging's sign-in calls get it too.
- **It works when,** before anybody is told of the address:
  - the checks in "Family production connector" pass from networks outside the cloud, over IPv4 and over a real IPv6 address;
  - the mail tests in "Family production sign-in email" pass, the last of them with an address nobody has verified;
  - a phone signs in and syncs;
  - the release workflow's `confirm_bootstrap` has recorded the running version (dolphin-labs-hq/dolphin-labs#7639, after #7638), and the
    rollback from step 5's list has been seen;
  - the watcher has been made to go off once, and has cleared.
- **Only the owner:** the go, the token's new right, and the watcher's confirmation mail if its second Region isn't on yet.
- **Expect** one message from the watcher that production isn't answering, and its end, while the new records spread.
- **Cost:** $0 for the addresses, about $4.20 for the watcher, and $3.60 more with its second Region.
- **Back:** the switch off, then `task_count = 0`: without the addresses nobody new gets in, but an open connection may last until the sync server stops.
  In an emergency stop the tasks first. Nothing is lost.

### 15. Later: the sync server at twice the size

Production starts with the sync server at 0.5 vCPU and 2 GB, as the owner approved it. That was measured to hold about 50 households connected at the same moment. This step takes it to
1 vCPU and 4 GB.

- **When,** whichever comes first:
  - before Family is opened to everybody;
  - 30 households are connected at the same moment: the alarm `family-prod-sync-connections`, 150 connections for 5 minutes. It comes with a change on top of
    dolphin-labs-hq/dolphin-labs#8877 and counts only once the sync server's image of dolphin-labs-hq/dolphin-labs#9095 runs. **Until then only the memory alarm watches;**
  - the alarm on its memory goes off: over 60 percent for 5 minutes (dolphin-labs-hq/dolphin-labs#8877, and its words in #1566).

  The measurements and the threshold are in dolphin-labs' `docs/family/LOAD-TEST.md` and `PRODUCTION.md`, "Sizing" (dolphin-labs-hq/dolphin-labs#9156).
- **How:** the size in dolphin-labs' production stack, in a reviewed change, applied from a jumpbox as in step 9. Nothing in this repository changes.
- **Only the owner:** the yes, of its own.
- **It works when** the server has the new size, everybody is connected again, and its memory is well under the alarm.
- **Expect** live updates to stop while the server is replaced, as in a release.
- **Cost:** $19.60 a month more. Step 13's budget has room for it. The size after that, 2 vCPU and 8 GB, is measured first, and the budget goes up with it.
- **Back:** the smaller size, in the same way.

### What only the owner can do

**First, what it costs: about $141 a month with steps 1 to 14 on.** Staging's own cost goes on beside it and isn't in this.

| Part | A month | What it is |
| --- | --- | --- |
| Database | $68.60 | two zones, so that a second one takes over when the first fails; its storage and backups |
| Tasks | $28.70 | the API with its sync server ($19.60), and what the sync server adds as a service of its own (about $9) |
| Alarms and watching | $20 | alarms in three accounts, their measurements, and the watcher outside ($7.80 of it) |
| Keys | $11 | eight keys, two of them for the database ($8), and an assumed million calls ($3). With few households the calls cost less. The keys' yearly new material adds up to $12 after two years |
| Internet addresses | $7.30 | one for each of the two services |
| Secrets | $2.90 | sign-in, sending, the tunnels |
| Logs | $1 | |
| Weekly test restore | $1.50 | the newest nightly dump, restored and thrown away once a week, with its alarm (step 13a; added on 2026-12-24) |

**Decided by the owner on 2026-12-23:** nothing is made smaller, and steps 9 to 14 wait until about three weeks before the launch. Each step still gets its own yes
before it is applied.

**What could wait or be smaller in the first weeks,** as it was put to the owner:

| Choice | Saves a month | What it costs |
| --- | --- | --- |
| Steps 9 to 14 only when the launch list is nearly done | $124, for each month they wait | nothing but time: the restore drill needs 8 days and Amazon's answer days, so begin about three weeks before |
| The database in the next smaller size, still in two zones | $31 | half the memory (1 GB), as staging has. Under load it may get slow or cost extra, which eats into the saving. Going back up interrupts Family for about a minute. Against the decision of 2026-12-01 |
| The database in one zone | $33 | if it fails, Family is offline until it is restored, perhaps for hours, and the last 5 minutes may be lost. Routine updates of the database stop Family for minutes too. It can go to two zones later without a stop. Against the decision of 2026-12-01 |
| Both of these | $49 | both |
| The sync server together with the API, in one service | $13 | each release takes Family offline for about two minutes. Against the decision of 2026-12-22. Separating them later takes it offline once more. To be chosen before step 8 |
| The outside watcher from one Region | $3.60 | the one left is in Family's own Region: if that fails, Family and the watcher go together and nobody is told |

All of the smaller ones together leave about $73. The database's three need a reviewed change first, because the code holds production to its size and
its two zones. **Not on the list, because they protect people's data:** the keys, the nightly dumps, the copy in the second Region, the
list of deletions, and the alarms. **Later,** once the size has proved right: a commitment to the database for a year saves $18 a month.

**Then, the actions.** One line for each. The minutes are estimates of the owner's own time, without the waiting. No key or token is ever
sent to an agent or written in a message.

| When | What | How long |
| --- | --- | --- |
| each step | say yes to it, after the plan has been summed up | 2 minutes |
| before 1 | copy the bot's token from the chat with @BotFather into `family/telegram-bot` on a jumpbox, and press Start in the chat with the bot (once, for staging and production; the owner agreed to this bot on 2026-12-23) | 5 minutes |
| 1, 2, 11, 14 | pass on the link from Amazon's confirmation mail, **without clicking it** (step 14 only if a new address is subscribed) | 2 minutes each |
| 1, 2 | say that the test message arrived, by mail and on Telegram | 1 minute each |
| 4 | read and approve the request to Amazon, and name the contact address | 10 minutes |
| 4 | answer Amazon, if it asks | 10 minutes, within days |
| later | make the Sign in with Apple key in Apple's developer account, for the key service, before anybody may sign in with Apple there | 15 minutes |
| later | keep a copy of the token key in the password manager, if he still wants one. The script of step 9 makes the key | 5 minutes |
| 9 | say how large the database's storage may grow at most | 2 minutes |
| 11 | confirm the address of production's identity service | 1 minute |
| before 14 | start the restore drill and sign its result (W6) | 30 minutes, with 8 days between its two halves |
| 14, or before staging's limit on new connections if that comes first | let Terraform's Cloudflare token set rate limits on this zone | 5 minutes |
| 14 | go through the launch list and say go | 30 minutes |
| 15, later | say yes to the bigger sync server, about $20 a month more | 2 minutes |

## Family production's key service

`family-prod-identity.tf` prepares the first production step of Family's identity service, the Worker `family-identity`
(dolphin-labs-hq/dolphin-labs#8192). The paths that answer without a sign-in are named in the file. dolphin-labs
releases the Worker's code. **The owner says yes to each step before it is applied.** "The same for every step", under "Family
production: switching it on, in order", holds here too.

**Values,** in `terraform.tfvars` on both jumpboxes. None has a default, and a plan with a switch on and one missing stops
and names it.

| Variable | What | Needed from |
| --- | --- | --- |
| `family_prod_identity_account_id` | the Worker's Cloudflare account. **Only this repository's own** (`cloudflare_account_id`): see below | step 1 |
| `family_prod_identity_zone_id`, `family_prod_identity_domain` | the zone of the address, and its domain | step 1 |
| `family_prod_identity_editor_permission_group_id` | the id of the permission group to edit one Worker, from `GET /accounts/<id>/tokens/permission_groups`. Its name has to begin `Individual Workers` and end in `Write`, `Editor` or `Edit` | step 1 |
| `family_prod_identity_access_policy_ids` | the Access policies that say who passes the sign-in at the address: the one that admits the family's own people, as on staging (`cc_games_allowed`). Never one that lets everybody by | step 4 |
| `family_prod_identity_workers_subdomain` | the account's workers.dev subdomain | step 1 |

**Which account.** This is written for the shared account. If production gets a Cloudflare account of its own, the deploy
token and the list of permission groups move into that account's small stack (#1687), this file takes the finished token from
Secrets Manager, and that change is made before step 1. Until then another account id stops the plan.

**The order.**

1. **Apply with `family_prod_identity_enabled`.** It makes the Worker, empty, with workers.dev and previews off, and its deploy
   token. dolphin-labs' `family-identity-prod` environment gets `FAMILY_IDENTITY_PROD_DEPLOY_TOKEN`, and it and
   `family-identity-prod-look` get `FAMILY_IDENTITY_PROD_ACCOUNT_ID`, the look environment also
   `FAMILY_IDENTITY_PROD_WORKERS_SUBDOMAIN`. **Then try what the token may not do,** with any other Worker of the account:
   `scripts/family-identity-prod-key.sh refused <name>`, where `<name>` is another site's stage Worker that nobody is using
   (not Family's: if the token did reach further, that Worker is what it would touch). Listing that Worker's secrets and changing its settings
   both have to be refused. If either isn't, turn the switch off again and ask.
2. **The releaser releases the service's `issuer` stage** from dolphin-labs. The Worker now has code.
3. **Make the signing key,** on a jumpbox, in the applied checkout: `scripts/family-identity-prod-key.sh`. It uses the
   deploy token from Terraform's state, so no token is made, seen or typed for it. It puts the key into the Worker's secret
   `AWS_FEDERATION_SIGNING_KEYS` and nowhere else, and Cloudflare's API doesn't show it again. It refuses if the secret is
   there, or if it can't tell. If it says the Worker may or may not have the key, run it again.
4. **Apply with `family_prod_identity_address_enabled`.** It adds `https://family-identity.<domain>`: all of the host behind
   the Access sign-in, but `/aws-federation/.well-known/jwks.json` and `/aws-federation/.well-known/openid-configuration`.
   Each of the two environments gets a service token of its own (`FAMILY_IDENTITY_PROD_ACCESS_CLIENT_ID` and `_SECRET`) and
   `FAMILY_IDENTITY_PROD_ROUTED=yes`.
5. **The releaser releases again.**
6. **Give it the app-token key and the key that signs copies,** on a jumpbox, in the applied checkout, before the releases of
   the stages `keys` and `copies`: `scripts/family-identity-prod-secrets.sh`. It puts `APP_TOKEN_KEY` and
   `COPIES_SIGNING_KEY` (`family-prod-copies-1`) into the Worker, and a spare copies-signing key (`family-prod-copies-2`),
   for use only after a restore, into the AWS secret `family-production/identity-spare-keys`, which step 1 makes empty.
   **Keep the three public halves that it prints:** the restore program needs them. It refuses if the Worker has either
   secret, if the spare's secret has a value, if a release is queued or running, or if it can't tell. The AWS CLI that stores
   the spare reads no configuration or credentials file, and the script stops if its credentials don't work that way. If it
   stops half way, or says that a release ran meanwhile, start over: `scripts/family-identity-prod-secrets.sh start-over`.
   It takes the two secrets out of the Worker after you type `start-over family-identity`, **only while nothing has been
   signed with these keys,** and refuses once the stage `keys` is released (the live Worker has `AWS_KMS_` settings) or if it
   can't tell. It doesn't delete the spare: where there is one, it says the command that does. Then apply again and run the
   script again. The spare lies in the same account as the jumpbox; if that account is lost, a new key is made after a
   restore and the restore program built anew.

Each service token lasts a year, and the deploy token ends on the date in the file (every plan warns in its last 60 days). Replace one, or the deploy token, with `terraform apply -replace=...` (the file names the
addresses).

**Who may sign in** is a list of addresses that the owner types: `scripts/family-identity-prod-names.sh`, on a jumpbox, in the
applied checkout, once the first release has deployed code.

- **Type it in a terminal of your own,** and give the list to no program or chat.
- **Tell the people first.** Each gets a mail from Amazon with a link to click, unless production's account has that address
  confirmed already.
- It asks for the whole list on one line, separated by spaces, twice, and shows neither. It takes up to 20 addresses, and
  stores them in lower case in the Worker's secret `SIGN_IN_NAMES`. The service reads `Ann@` and `ann@` as one.
- The list goes in first, then Amazon is asked. If it says `Amazon: N failed, run this again`, the list is in place; run it
  again for the confirmations.
- **Afterwards compare:** within minutes the service's `/health` says `named: N`. N is the number you typed.
- **The first time, type your own address alone,** and make your household; whoever on the list makes one first takes the only
  place, for good. Only then run it again with everybody's. This machine records how many were put and a salted hash of yours:
  a list without your address is not put, and before one replaces another both counts are shown and `yes` is asked for. With no
  record it asks for your own address. After a trial, or if your address changed: `scripts/family-identity-prod-names.sh forget`.
- **To change the list,** run it again and type the whole new one: it replaces the old one, and those not yet confirmed are
  asked again.
- A running or queued release of the key service is waited for, up to 15 minutes. If GitHub doesn't answer, the script goes on
  only when you type `put-anyway`; the list may then get lost, so look at `/health` and run it again if it does not show it.

The addresses also stand in Amazon's own record of the account's calls (CloudTrail), which this way of doing it cannot avoid.
The message about a change in the account does not name them.

**What can't be undone.**

- The Worker's name. Another name is another Worker, and the key does not move to it.
- The address, once AWS trusts it: AWS knows the issuer by `https://family-identity.<domain>/aws-federation`.

**Taking it back.** The Worker, the host's Access application and the custom domain have `prevent_destroy`, so turning a
switch off by itself makes the plan fail.

- **The address** (before AWS trusts it), in one reviewed change: remove `prevent_destroy` from the host's application and the
  custom domain and turn the second switch off.
- **The Worker, only before the service's stage `keys`** and after the address, in one reviewed change: remove its
  `prevent_destroy` and that of the spare key's secret, and turn the first switch off. The apply deletes the Worker with
  everything it holds, and the spare key.
- **From stage `keys` on the Worker is never deleted.** Its storage is the directory of every account, household and wrapped
  key. To stop the service, a release shuts it.

**Who calls it from production.** `family_prod_identity_callers_enabled`, after step 4, makes a service token for Family's
production API server (`family-prod-server-directory`) and one for its website (`family-prod-website-directory`), both admitted to
the whole host, and keeps the halves of each as `FAMILY_DIRECTORY_ACCESS_ID` and `FAMILY_DIRECTORY_ACCESS_SECRET` in a secret here
that only administration reads: `family-prod/directory-access` and `workers-prod/family-web/terraform`. Then, on the primary
jumpbox, in the applied checkout: `scripts/family-prod-directory-access.sh server` puts the server's into
`constellation/prod/family-directory-access` in Family's production account, which Family's stack makes (if it isn't there, the
script says so and stores nothing), and `scripts/family-prod-directory-access.sh website` gives the website's to the Worker
`family-web`, which has to be up. The change watch reports that second load, since it isn't a release. Both tokens last a year,
and every plan warns in the last 60 days.

**The phone app's addresses.** `family_prod_identity_app_paths` names the twelve that a person needs to sign in and to have a
household. Each path named there, as `v1/app/example-name`, gets
an Access application of its own with no sign-in. Access also matches whatever is under a path, so name only an address with
nothing beneath it. A path that isn't one part under `v1/app/`, or that isn't on `family_prod_identity_agreed_paths` (what the owner has
said yes to for production; its later groups open in changes of their own), stops the plan. A caller's token passes Cloudflare's sign-in and nothing more.

## Family production backup and recovery

Family has two independent recovery paths. Both are disabled by default.
Before enabling `family_backup_storage_enabled`, A1 must have created the
two accounts and imported and restricted their bootstrap roles. The ledger
and RDS replication have separate switches and also require the storage switch.
The jumpbox applies the approved W2 configuration. Keep staging, CI and
ordinary API tasks outside the dump and recovery administration roles.
[A1 account setup](https://github.com/ejc3/aws/pull/1206) · [Family production plan and drill](https://github.com/dolphin-labs-hq/dolphin-labs/blob/main/docs/family/PRODUCTION.md)

| Copy | AWS owner and region | Retention and use |
| --- | --- | --- |
| RDS automated snapshots and transaction logs | `family-prod`, `us-west-1` to `us-west-2` | Seven-day automated-backup retention in Oregon. W6 restores in Oregon from the replicated automated-backup ARN, which is different from the production DB ARN. |
| Nightly PostgreSQL dump and checksum manifest | `family-backup`, `us-west-1` inbox replicated by S3 to `us-west-2` | Both buckets are versioned, bucket-owned and locked in compliance mode for 21 days. `family-backup-dump-purge` deletes each version when its lock ends. The backup account owns both regional keys and the S3 replication role. |
| Erasure ledger | `family-backup`, DynamoDB in `us-west-1` and `us-west-2` | Each replica has deletion protection and point-in-time recovery. The time-to-live attribute is `expiresAt`. The writer sets it 90 days ahead, beyond the longest kept database copy, and an entry has only random ids, kinds and times. |

Enable the dump storage only after the A1 production and backup accounts exist.
The jumpbox reads `dumps` from the root's `family_backup` Terraform output.
It supplies the bucket, key ARN and `family-prod-dump` task role to the O5
dump job. Use a fresh, known key under `dumps/` for each dump and manifest.
Write the dump to scratch task storage to calculate its length and checksum.
Upload each using a single HTTPS
`PutObject` with the inbox's exact SSE-KMS key ARN, `If-None-Match: *`,
and an S3 request checksum. Keep the SHA-256 manifest for restore validation.
[Uploading to an Object Lock bucket](https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock-managing.html#object-lock-uploading-objects)

O5 owns the execution role, database read grant and the scheduler's exact
pass-role scope. Upload the manifest after the dump. Verify the pair in the
backup account before using it to restore. The writer has no inbox read,
delete, retention or restore grant. Treat an HTTP 412 as an existing key.
Confirm the existing artifact from the backup account before recording success.
Fail visibly if the dump exceeds S3's 5 GB single-request limit.
Start with synthetic content. Object Lock cannot be disabled after creation,
and compliance retention cannot be shortened. Replicas keep the source
version's lock and use the Oregon dump key. Replication is asynchronous and
excludes delete markers.

**How a dump ends.** S3 gives lifecycle rules no deadline, so they are the second line. `family-backup-dump-purge` runs
every 6 hours and deletes each version, in both Regions, by its id once its 21 days are over. No other role may delete one.
`family-backup-dump-watch` can only list, and read the manifests, which have counts and nobody's row. `family-backup-dump-overdue-<region>` fires when either of them finds a dump 22 days
old, `family-backup-dump-unwatched-<region>` when nothing has looked for a day, and `family-backup-dump-purge-failed`
when no run of the purge was clean for a day. A deleted row can be in a dump made up to 7 days after someone asked, so the
dump is gone about 29 days after they asked, and an alarm leaves about a week. An upload that never finished is no version, and
only lifecycle ends it: `family-backup-dump-overdue-<region>` counts one 3 days old too.

**A whole copy of nothing.** `family-backup-dump-hollow` compares the newest dump with every one that is still kept. It fires when the newest has less than 70 percent
of the rows of any of them, a household or a table fewer, no row left in a table that no household is without, or another erasure ledger, when the
ledger's number went back, or when they can't be compared. Which it was stands in the log of `family-backup-dump-watch`. The good dumps are kept for 21
days from their upload, so there is that long to find out. It goes on through every further night. If the smaller database is right, such as after a restore,
`family_backup_dumps_accepted_from` names the upload time from which dumps count.

**Somebody has to be told.** The backup account has alerts of its own, on production's channels: `family_backup_alerts_enabled`,
then `scripts/family-alerts-secret.sh backup`. Dump storage cannot be switched on without them. The same switch gives
the account a monthly budget of $10, which mails the owner at 80% spent and when the month looks like going over it. With
everything on but the dumps themselves, the account comes to about $8, so the mail at 80% then comes in ordinary months. The number is
raised in review for that, and again when the copies of the encryption keys come to this account. Before anything real is
stored, the owner passes the link of Amazon's confirmation mail on without clicking it, the jumpbox confirms it, and each alarm is made to fire on purpose and seen to arrive.

The database has a storage key of its own, "Family production database key" below. A5 creates neither that key nor
the broker's. After O3 creates the encrypted Multi-AZ PostgreSQL instance under it, set `family_regional_rds_backup_enabled`
in the reviewed enablement change.
The plan compares the configured primary ARN with the existing DB's storage key,
verifies seven-day automated backups, and directs the copy to the recovery ARN.
Verify that the jumpbox role can describe each storage key and create the
RDS grant, and that RDS can use each regional key. A rendered key ARN does
not demonstrate those grants. The second-region recovery point is a launch
requirement. Confirm regional storage and transfer costs before enabling.

The ledger is written by production's API itself (dolphin-labs `apps/family/server/src/family/ledger.ts`), from
its own account. Each table's own policy lets in only that task role, to add an entry and to read one by its number, and only
in `us-west-1`. Nobody updates or deletes an entry, and DynamoDB ends each after 90 days. Only the role this
repository applies with changes the table, its expiry, its recovery or those policies. IAM can't refuse a write that
replaces an entry, so the writer does, by a condition on every write. An entry holds random ids, kinds, times and at most one
setting of a household: no name, address or birthday, and no hash of one. So there is no ledger key, for the owner either.
AWS's own replication is exempt from those refusals. Keep that: a replica that is refused for 20 hours becomes a
table of its own for good. The jumpbox uses the backup account's A1 bootstrap role for ledger replay. Both
replicas enable point-in-time recovery with a 35-day window.
The API writes once dolphin-labs' production stack is given the table's ARN too.
Keep the ledger disabled until its replay is built and tried (dolphin-labs `docs/family/PRODUCTION.md`, "The erasure ledger").
W6 checks the canary and verifies that the ledger includes
deletions through the recovery cutoff. DynamoDB replication is asynchronous.
Keep the restored stack private if the ledger's completeness is uncertain.

First, use synthetic data to verify the A5 write and restore contracts. For W6,
the owner and jumpbox repeat both restore paths with actual backup artifacts
in private Oregon scratch networks. Use the production account's backup ARN
for RDS and the backup-account jumpbox role for the dump. Drill tasks get
scratch credentials and a scratch token key. Disable SES, Apple sign-in,
review access and external notifications. Record the date, commit and
outcomes, then verify removal of scratch instances, snapshots and secrets.
**Name every restored test database `family-scratch-<date>`,** with deletion protection off and automated backups kept for 0 days.
In both accounts and both Regions, `family-scratch-expiry` marks one when it is 12 hours old, says so with
`family-scratch-ending-<region>` then and an hour later, and deletes it 12 hours after that mark, for good and with no final snapshot. If the function
was down, it still marks first and waits. `family-scratch-left-<region>` fires if one is still there.
**If a test copy has to become production, turn on deletion protection first.** Before serving traffic, name it under its
Region in the expiry module's `production` map in the affected account. In the backup account, do this before taking any
backups to remove the expiry function's permission to delete retained backups, and detach `family-backup-takes-no-snapshot`.
When the expiry function observes a protected scratch database, it invalidates any prior deletion notice. It never deletes a
protected database, one with no date, or any other name: after a real disaster the restored database is production. It
reports that one until `production` in `family-production-copies.tf` names it. It also reports automated backups kept from a deleted
database. In the backup account it deletes those of a scratch database at once. In the production account it cannot tell them from
production's own by permission, so a person deletes them. Until then they last as many days as the database's retention said. The same alarm
fires if production's own automated backups, in either Region, are set to go back more than 7 days, or really go back more than 9. `family-scratch-left` speaks only when it starts, so a second database left in the same Region raises no new
one: look at the list. No snapshot can be shared, exported, or copied to another Region or to AWS Backup, and the backup account takes none.
Delete a test database there with no final snapshot and without keeping its automated backups.
The production service stays isolated from the drill.

Record these results before public traffic:

1. A synthetic dump and manifest written by the designated production task arrive
   in Oregon with their checksums, original lock and expected KMS key. The same
   task is refused a read, deletion, version deletion, lock change, restore
   operation, and assumption of a backup-account administration role. Restore the Oregon dump into an isolated empty database and
   verify its manifest, restore list, row counts and known writes. Weekly scratch
   restores remain O5's responsibility.
2. The Oregon RDS automated-backup ARN has a recent restorable time. Restore it in
   Oregon to a private scratch instance at the selected time and in a separate
   trial at the latest restorable time. Record successful decrypt and verify
   the synthetic rows. The RDS targets are at most five minutes of data loss
   and under one hour to a working stack. The dump targets are at most 24 hours
   of data loss and under two hours to a working stack.
   Measure each path through the application and record the actual results.
3. Use a known pre-deletion point for both paths. Replay erasures after
   validating the ledger canary and coverage through the cutoff. Verify that
   deleted rows stay deleted and that a restored sign-in is refused. Once
   household encryption is in use, verify key-store recovery and reapply key
   destruction before serving. Time recovery through a passing isolated API
   and Zero smoke. Keep traffic off if the key or coverage is unavailable.
4. Record actual permanent version removal in both dump buckets. Keep the
   [privacy release](https://github.com/dolphin-labs-hq/dolphin-labs/issues/3589)
   on hold until the owner verifies the results below and approves the backup account's deletion control.
   Upload a synthetic dump and measure from its upload to the
   permanent removal of that version by ID in each Region. A delete marker is no proof. Then
   check that the purge is refused a version that is still locked, and that another
   role is refused one that is not. Then test each alarm by itself, on synthetic data, and let
   it return to OK before the next: `aws cloudwatch set-alarm-state` shows that each one
   reaches the owner on both channels. With a synthetic dump past its lock still there, take away
   the purge's permission to delete, and see `dump-purge-failed`. Switch off the watcher's schedule,
   and see both `dump-unwatched`. For
   `dump-overdue`, run a test copy of the watcher alone with `OVERDUE` set to one hour, over a
   synthetic dump two hours old whose lock still holds, and see a count above 0 for each
   bucket before the alarm. Also check that an administrator's copy of a dump, inside the
   bucket or between the two, is refused, and that replication still arrives.

[AWS RDS cross-region backup support](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Concepts.RDS_Fea_Regions_DB-eng.Feature.CrossRegionAutomatedBackups.html)
and [AWS S3 Lifecycle timing](https://docs.aws.amazon.com/AmazonS3/latest/userguide/how-to-set-lifecycle-configuration-intro.html)
describe the service constraints. The tests in this repository validate declared
policy and configuration with synthetic inputs. They do not write or restore
production data.

### Family's restores: who may start one

**A proposal, off, and not to be switched on yet:** neither the tasks nor their roles are made. The design is dolphin-labs' `docs/family/RESTORE-RUNNER.md`
(dolphin-labs-hq/dolphin-labs#9448). It is for both restores, of the key directory and of Family's own database.

`modules/family-restore-rules` is one organization rule on the account that runs them. It gives nobody a right:

| What | Who may |
| --- | --- |
| Say what runs: register the task definitions | the role this repository applies with, which starts no task at all in that account. For the key directory's restore a person has to accept each one as well ("Family recovery key") |
| Start one, and attach to it, in the one cluster made for it. Nothing else runs in that cluster | the owner's own role for a restore |
| Pass the tasks' roles, to a task alone | those two |
| Keep one running as a service | nobody. The role this repository applies with makes no service at all in that account, and nobody a daemon or a batch job: the account uses neither |
| Change the tasks' roles, the role that starts them, the owner's role, the cluster, the alarm, its topic or, by a signed-in request, a subscription; add a subscription | nobody, while the rule is on |
| Write to that topic, where an approval's code goes | the two functions of the recovery key, and AWS's own event rules |
| Change the role this repository applies with | that role alone |

So whoever decides what runs is never who starts it. Another Region needs no rule of its own: in the second one, production's and the backup account's rules let
through only what is named, and nothing of the container service is.

**To switch it on,** once the tasks, the roles and the alarm exist and with the owner's yes:

1. The tasks' roles and the owner's role have their policies written into them, and none attached. The owner's role is a role of that account.
2. Every subscription of the topic is there, since none can be added or taken away afterwards: the owner's mail and `family-<env>-recovery-phone`, and no other. The check of
   the recovery key says so ("Family recovery key"), and that nobody else may write there. The mail is confirmed by the jumpbox with `--authenticate-on-unsubscribe true`, as in "Family production: switching it on, in order", step 1.
3. `aws organizations list-policies-for-target` on the account shows room for one more. AWS allows ten.
4. Fill in `family_restores` for the environment, from the output `rule_inputs` of `modules/family-restore-tasks`, with `family-<env>-recovery-approver` and
   `-handout` as `publishers`, and `family_restore_records` with the buckets of the copies and of the records. The security
   trail then keeps each read and write there.
5. Run the check of the recovery key again, and each time the rule goes back on. It compares the restores' four roles with the reviewed ones. It also finds a service, a task, a daemon or a batch job with one of the restores' roles
   that somebody made while the rule was off, and which would go on.
6. Try each refusal in the account, beside the same call by whoever may, also with a task definition named without its revision. The owner starts an
   exact revision.

In the backup account the weekly test restore can then no longer be started by hand with the applying role. The owner's role starts it, and its policy
there says so before the rule goes on:

- `ecs:RunTask` on `task-definition/family-weekly-restore:*`, in the cluster `family-weekly-restore`;
- `iam:PassRole` for `family-weekly-restore` and `family-weekly-restore-execution`, to `ecs-tasks.amazonaws.com`;
- `scheduler:GetSchedule` on `schedule/family-weekly-restore/family-weekly-restore`, from which the command takes its network.

The schedule goes on as before: it has a role of its own, which this rule leaves alone.

**To change what it protects,** three applies: `rules_on = false` alone, then the change, then `true` again. A new image or task definition needs none of that.

**Cost:** the rule is free. The trail's extra entries are $0.10 for 100,000, for reads and writes: one write a minute comes to about 45,000 a month, and each
restore or drill reads every copy once. So $0.10 to $0.50 a month for each environment.

### Family production's nightly copy: its image

dolphin-labs makes the schedule `family-prod-dump`, its task and both image repositories (`apps/family/infra/modules/app/dump.tf`).
`modules/family-dump-image` keeps the schedule's program in step with the newest release that was tried. Switch:
`family_prod_dump_image_enabled`, off. It needs the release controls and the dump storage first, and a plan says so.

1. **Staging.** `family-dump-image.yml` builds the image, tries it, and publishes it to `family/dump`. A second job records
   `dump/<commit>` in the table of staging's proofs, beside the API's own entries, which it can't write. The API's job can't write these.
2. **Production.** After a release, `family-dump-release.yml` copies that image to `family-prod/dump` and asks the function
   `family-prod-dump-image` for it. No release of the API waits for this.
3. **The function** takes the newest revision of the task, puts in the new image, and runs it once with `check`, which looks whether the program
   can copy this database. Only then does the schedule get it, and one copy is started at once, at most one a day this way. A
   check that fails leaves the schedule as it was, and the workflow is red.

It never goes back to an older release's image: a newer program can copy an older database, an older one refuses new tables. Which is newer,
the API's own staging run says. A release that went back leaves its tables, so its image stays.
Each job has a role of its own, for that workflow on `main` in its own environment. None of them can read the database or a copy.

**Turning it on.** Each step is reviewed on its own; dolphin-labs' half is in `family-prod.tfvars.example`, in the same order:

1. Look at the production account's limit for functions first ("Family production API releases"), as this reserves one slot. Set
   `family_prod_dump_image_enabled = true` and apply: the roles, the three GitHub environments and the function. Then set the repository
   variable `FAMILY_DUMP_IMAGE` to `on` in dolphin-labs. Staging builds and proves an image from the next release on. Staging's stack has to have
   made the repository `family/dump` by then.
2. Apply dolphin-labs' production stack without `dump`. That makes the repository `family-prod/dump`.
3. Run `family-dump-release.yml` by hand with the newest release's commit and `only_copy` on. It copies the image and stops there. The digest is
   the one recorded under `dump/<commit>`.
4. Apply dolphin-labs' production stack with `dump` and that digest. **In the same step** set `family_backup_dumps_expected = true` here, so
   that there is never a schedule without the alarm for a missing night.
5. Start the task once by hand and watch it end well, before the first night.
6. Set the repository variable `FAMILY_PROD_DUMP` to `on` in dolphin-labs. Without it the schedule keeps its first image, and the first new
   table stops the copies.

**Later:**

- **After every apply of dolphin-labs' stack that changes the copy's task or its schedule,** run `family-dump-release.yml` by hand for the newest
  release. The function takes over the changed setting, and puts the right image back if the schedule was made anew or the apply was planned
  before a release. If that is forgotten, the next release does it, and until then `family-prod-dump-strayed` tells: the function looks twice a day whether
  the schedule still has what it was given, and whether the stack has changed the task since. An old run that is started again can't put it right and says so.
- **For a restore,** turn the schedule off. The function then answers `off` and connects to nothing. Turn it on afterwards, and run
  the workflow again.
- **To stop it,** set `FAMILY_PROD_DUMP` to something else. The schedule goes on with the image it has. Leave `family_prod_dump_image_enabled` on: the
  function's notes refuse to be deleted, so an apply with it off would stop halfway.
- **Don't rename `family-dump-release.yml`.** The function takes the workflow's run number for its order, and a renamed one starts at 1 again: it
  would answer `kept`, "a newer run was here", each time.

**Cost:** about $0.50 a month: the alarm and its number ($0.40), and for cents a few calls and a check of about a minute for each release, the notes and 30 days of log. The nightly copy
itself is dolphin-labs' and the backup account's.

### Family production's weekly test restore

`modules/family-weekly-restore`: every Sunday at 06:30 in Los Angeles a task in the backup account restores the newest finished nightly copy into a
database on its own disk, checks it, and is gone with it. Switch: `family_weekly_restore_enabled`, off. The program is dolphin-labs'
(`apps/family/server/src/weekly.ts`), in the nightly copy's own image. **Until `family_prod_dump_image_enabled` is on, that is production's own image,**
pulled from `family-prod/dump` there by its digest (`family_weekly_restore_image_digest`). After that `family-dump-release.yml` puts the image that
production's schedule was given at `family-backup/dump:current` here.

- **What it may do:** read the copies in `us-west-1`, with their key. It writes to nothing but its log, and its network lets nothing in and only
  https out. The first container fetches the copy, the second tests it. ECS gives a role to the whole task, so the second has the same one.
- **What it says:** one line in `/ecs/family-weekly-restore`, with counts and the kind of fault, never anything from a row.
- **The alarm** `family-backup-weekly-restore-overdue` fires after 8 days without a pass, so a day after a week that failed. A pass is a
  task that ran as the schedule starts it, and whose program ended by itself with exit code 0.
- **The alarm** `family-backup-weekly-restore-programs` fires if, twice running, the copy was made by another release's program than the one that tested it.
  Once is a release in between; twice means that one of the two has stopped following the releases.
- **What it doesn't show:** it replays no erasure ledger and doesn't touch the copy in `us-west-2` or RDS's own backups. The restore drill does
  (dolphin-labs `docs/family/PRODUCTION.md`, section 3).
- **What it does show:** the copy goes back whole into an empty database, with a household in it, the two scripts that have to run after a restore
  close every encrypted household, and Family's database program opens on it.

**Turning it on**, after the store for the copies, and once production's stack has `dump`:

1. Set `family_weekly_restore_disk_gib` to twice the production database's cap (`max_allocated_storage`).
2. Set `family_weekly_restore_image_digest` to production's `dump.image_digest`. Whenever that one changes, this one does in the same step.
3. Set `family_weekly_restore_enabled = true` and apply. The alarm fires until the first pass.
4. Start the task once by hand in the backup account, on a day with a copy younger than 30 hours, and watch it pass. **Start it as the schedule
   does,** without another command, setting or revision, or it doesn't count:
   ```bash
   aws scheduler get-schedule --region us-west-1 --group-name family-weekly-restore --name family-weekly-restore --query Target.EcsParameters |
     jq '{cluster: "family-weekly-restore", launchType: "FARGATE", taskDefinition: .TaskDefinitionArn, networkConfiguration: {awsvpcConfiguration:
       (.NetworkConfiguration.awsvpcConfiguration | {subnets: .Subnets, securityGroups: .SecurityGroups, assignPublicIp: .AssignPublicIp})}}' > start.json
   aws ecs run-task --region us-west-1 --cli-input-json file://start.json
   ```
   The alarm ends within 6 hours of the first pass. After a week that was missed it can take 18.

**For a real restore** there is another role, `family-backup-restore-reader`: it reads the copies in both Regions and nothing else, and only the
administration instances can take it, for an hour at a time. Both of them are in `us-west-1`. It comes with the store for the copies, and the weekly task can't use it.

**Cost:** about $1.50 a month: an hour of the task each week with 80 GiB of disk ($0.25), three numbers and two alarms in CloudWatch ($1.10), the image (under
$0.10), the log and the key's calls (cents). Reading the copies costs nothing within the Region.

### Family production database key

`family-production-database-key.tf` makes the key that production's database is stored under, with a replica in us-west-2 for the
database's copy there ([decided on 2026-12-02](https://github.com/dolphin-labs-hq/dolphin-labs/issues/3585#issuecomment-7348132612): a key of its own, apart from the key
broker's). It is off: `family_prod_database_key_enabled` is false.

**It comes before the database.** RDS can't change the key of a database that is there. Two roles may let RDS use it, and nobody can
read anything with it directly: `family-prod-terraform`, which makes the database, and the role this repository applies with, which
starts the copy in us-west-2 and restores from it. Nobody can delete it or switch it off. The key's own policy and a rule on
the production account both say so. Whoever could, could end the database and every copy of it.

1. Set the switch in a reviewed change. The plan adds six things: the key, its replica, an alias for each, the rule and its attachment.
   One changes in place, the function `family-watch`, which learns the rule's name. $2 a month, and up to $4 more after two years, since
   each year's new key material is counted.
2. `terraform output family_prod_database_key` has the two ARNs. As the role this repository applies with, `aws kms describe-key --key-id <ARN>`
   says `Enabled` in each one's Region. In us-west-1, `aws kms disable-key --key-id <ARN>` is refused. From the management account,
   `aws organizations list-policies-for-target` lists `family-prod-database-key-guard` for the production account.
3. The first ARN is `production.kms_key_arn` of the app's production stack. The database's copy takes the second by itself.
4. After the stack is applied, `aws rds describe-db-instances` names the first ARN as the database's `KmsKeyId`, before it holds anything. If
   it names another key, the database is made again while that is still easy.
5. While it is still empty, one snapshot is taken by the release role (`family-prod-api-ci`), as each release that changes the database does. The key's policy
   doesn't name that role, because RDS should work with the grant it has. This shows it.
6. The first copy in us-west-2 and the first restore from it show that the replica works. Nothing offline can.

## Access and trust boundaries

The Next.js containers have no cgroup memory or swap caps, individually or in their shared
`machine.slice`. Setup explicitly clears the former limits, including persistent
`systemctl set-property` overrides, without restarting containers or the host. The existing
host swapfile and earlyoom safeguard remain enabled. CPU, network and credential boundaries
are unchanged.

The fcvm staging coordinator has a main-only CI release path (`fcvm-fleet-ci.tf`). CI builds
and tests its ARM64 image, publishes an immutable commit tag, and invokes an image-only release
function. That function takes Terraform's backend lock, rolls out the new image and records
its digest in `/fcvm-fleet/stage/coordinator-image`; Terraform still checks the task's roles,
commands, networking and other infrastructure. The CI job then checks Access, relaunches one
tile in each half, and receives renderer frames over IPv4 under fresh DNS names. This can wake
the GPU fleet; a capacity shortage fails the live check. CI has no Terraform-state access,
administrator role or direct ECS permissions. Its deployed code has the coordinator's existing
fleet-account runtime permissions. Environment variables and the staging-only Access token
are provisioned by Terraform, with no manual CI setup. If CI releases between a saved
plan and its apply, an apply-time parameter-version check rejects the stale plan; run
a fresh plan. This check also detects a release attempt that rolled back to the same image.

Before enabling production on fcvm.dev, audit staging's legacy parent-zone certificates against
an independent Certificate Transparency inventory. Run `scripts/fcvm-parent-wildcard-audit.py
--check --expect <fingerprints...>` with the fleet administration role. For each expected leaf
missing from Secrets Manager, add `--public-chain <file.pem>` with its public leaf followed by its
intermediates. Each distinct leaf must have fresh revocation proof from the issuer's signed CRL.
After the staging cutover and approval, a different ACME account can request revocation by proving
control of every identifier on the certificate, including when the original signing key was lost.
[Let's Encrypt revocation guidance](https://letsencrypt.org/docs/revoking/)

The wall's broadcast switch is in `fcvm-fleet-broadcast.tf`. It admits 500 direct-stream
seats and serves later viewers through a private Amazon IVS channel with signed playback
tokens. Enable it only after both GPU image pins are deployed and scene authentication
works; then verify missing or forged direct tokens cannot receive frames and signed IVS
playback succeeds. The CI frame probe sends its direct token as the first WebSocket
message, and the image-only release role follows the coordinator's configured CPU and
memory size.

List current connection commands:

```bash
cd ~/aws
terraform output
```

The `ubuntu` account on ARM, x86, and `nextjs-dev` has stable aliases:

```bash
ssh fcvm-arm
ssh fcvm-x86
ssh nextjs
ssh io
```

The ARM host's inbound and outbound public address is reported by
`firecracker_dev_public_ip`. Terraform retains the secondary private address in
netplan after the public-address cutover.

Before releasing a previous ARM Elastic IP, update the active SSH aliases on every
running dev host that carries them. Terraform publishes new setup scripts but does
not rewrite an already-running host's `/home/ubuntu/.ssh/config.d-devhop`. Back up
that file, then atomically replace only the `HostName` for `fcvm-arm fcvm-metal-arm`
with the new address from the reviewed plan, preserving its owner and `0600` mode.
Verify `ssh -G fcvm-arm` and `ssh -G fcvm-metal-arm` both select the new address,
then verify an actual `ssh fcvm-arm hostname` from each running host before the old
address is released. This step updates the alias file only; running the full
`dev-selfupdate` script can restart unrelated services. Keep stopped dev hosts
stopped until the apply has published the updated S3 setup scripts; their next boot
then installs the new aliases. I/O and parallel boxes normally carry only inbound
hop authorization, so check whether they have an alias file before including them.


The aliases use Elastic IPs for the three long-lived `us-west-1` boxes and fixed private
address `172.31.48.10` for `io-box`. Dev servers carry a dedicated dev-hop key, not the
`fcvm-ec2` admin key, so ordinary dev-to-dev access does not grant an admin shell on a
jumpbox. Dev hosts have no authorized dev-to-jumpbox login or privileged delegation path;
the public SSH endpoint is still network-reachable. `pbox` launches the parallel boxes itself with a tag-scoped IAM
grant (`parallel-box-launch.tf`); the forced-command key it used to carry is gone. `gbox` launches the GPU test
box the same way (`gpu-box.tf`); both grants require their own launch template, so the two
cannot be combined into a launch neither allows.

The metal, Next.js, and temporary-compute roles use a shared SSM connectivity policy
without account-wide Parameter Store reads. Application parameter access is explicit;
the metal role retains its intended runner SSH key access, but cannot send commands to
AMI builders. Runner debug output uses that SSH path: the metal role explicitly denies
account-wide Run Command input/output listing and reads, which AWS cannot scope to a
runner. Its IPv6 assignment permissions cover only the two Terraform-managed metal ENIs.
The unused predecessor `aws-infrastructure-dev-instance-role` retains its role/profile
for history but has a protected Terraform-managed denial of all AWS actions.
Next.js can read only its two Cloudflare connector credentials and the
dev-only hop key through its setup policy, not the Cloudflare control-plane API token.
The separate Cloudflare Access service-token workflow is unchanged. Runner credential
retirement followed its own canary gates; the completed September 12 deployment and
real-job acceptance are recorded under GitHub Actions below.

`security-iam-passwords.tf` sets both accounts' IAM-user console-password minimum to
14 characters, requires uppercase/lowercase/number/symbol, and prevents reuse of the last
24 passwords. It adds no periodic expiry or account-wide password-change permission.
The checked-in import adopts main's existing singleton policy; recovery receives its
first custom policy. At the September 12 inventory, neither account had an enabled IAM
user console password, so this is a future-login guardrail. It does not create passwords,
change root/SSO credentials or MFA, or enable centralized root management. Those controls
are independent; [IAM password policies](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_credentials_passwords_account-policy.html)
do not govern root or [Identity Center authentication](https://docs.aws.amazon.com/singlesignon/latest/userguide/password-requirements.html).
Both policies were applied and independently read back on September 12 at 19:07 UTC:
all strength settings matched, with `ExpirePasswords=false`. The main root had MFA and
no access keys; recovery root had no password or keys. Centralized root management is
not enabled, and this audit did not verify the owner's Identity Center MFA settings.

`security-account-contacts.tf` manages only the SECURITY alternate contact in each
account, with title `Owner`, the existing `/alerts/email` address, and that account's
primary name/phone read directly from AWS. The owner approved these details on September
12, 2026. Primary, billing and operations contacts remain unchanged. Names and phone
numbers are not committed to Git; target contact fields are marked sensitive. The native
primary-contact data source still stores all returned contact/address fields in the
existing encrypted, access-restricted Terraform state, so raw plans/state remain private.
Before first creation, check `get-alternate-contact --alternate-contact-type SECURITY`
under each account's own credentials; an existing contact must be reviewed and imported
instead of silently overwritten. With this own-account provider routing, the import ID
is `SECURITY` for each resource. After apply, compare each contact to its own primary
name/phone and the approved alert address without printing personal values.

SSH and Eternal Terminal provide interactive access. `t-claude` supplies Claude's
phone-oriented remote-control workflow; Codex uses its own app-server remote-control
daemon. Conversation history is synchronized through `claude-code-sync`. On each metal
box, `fcvm-claude-rc.service` starts remote-control sessions at boot for the user's
active repositories under `/home/ubuntu`. A human prompt in the preceding 30 days qualifies a
checkout from an allowed origin; a `claude-interactive` marker alone qualifies it only for 3 days
after the marker was created.
The launcher uses the normal path-derived `t-claude` session so a later interactive
launch attaches to the same work when run from that repository root.

`agent-session-sync` also notices new clones and marked linked worktrees as they
appear. It records the Git directory's inode and filesystem UUID in `known.json`,
so an EBS device number changing on boot preserves the checkout's launch history.
When upgrading older state or using a filesystem without a UUID, the first scan
after a reboot preserves a known checkout with the same inode. Subsequent scans
can also compare device numbers within that boot.

An automatically opened Claude Remote Control window in a linked Git worktree closes after
48 hours if its transcript is still blank and the worktree has no recorded conversation.
Startup bookkeeping counts as blank. Other automatically opened windows keep the seven-day cutoff.
The watcher leaves open any window viewed in tmux, and keeps a window if it cannot verify the
conversation is empty. It keeps the transcript and remembers retirement across reboots. Running
`t-claude` yourself still works; to restore automatic startup for a checkout, remove
`claude-remote-retired` from that checkout's Git directory. The rule applies once the wrapper has
identified an unattended launch.

### OpenCode from a phone or tablet

Open [opencode.cc-games.dev](https://opencode.cc-games.dev/) in your browser and sign in through Cloudflare Access.
The connection is automatic: no server address, pairing link or OpenCode password. Add the site to your home screen
if desired. Only the owner is admitted; the tunnel also validates the Access token before reaching the container.

`opencode-web@` starts the existing OpenCode 2 shared server at boot inside the owner's container. It keeps the personal
model configuration and sessions; the inference key is read from `abliteration/api-key` into the process environment
at startup. `opencode-web-proxy@` supplies the private upstream credential after Cloudflare login, so it never reaches
the browser; the native server stays on loopback. The tunnel routes to the container only; there is no public web port
or OpenTunnel endpoint. The browser worker checks navigation against Access and opens sign-in automatically when an
API request confirms an expired login, then returns to OpenCode. It does not serve a cached offline app shell. The
reconnection page shows a retry action if the server remains unavailable rather than looping through sign-in. Restart
`opencode-web@<account>.service` inside that container after rotating the inference key.

An already cached copy from before this fix needs one visit to
[OpenCode's sign-in entry](https://opencode.cc-games.dev/auth/access-refresh) to receive the new browser worker after
login. Later visits and expired API connections use the automatic flow. Browser regression coverage is in
`scripts/test-opencode-access-flow.cjs` (requires nginx and Playwright Chromium/WebKit); the offline worker checks run
with `scripts/test-opencode-setup.py` in CI.

### fcvm boot benchmark (boot-race)

Boot-race runs on a dedicated Ohio Spot worker. On the primary FCVM ARM host,
use `scripts/benchmark-worker.sh up` from this checkout and save its returned
instance ID. Use `scripts/benchmark-worker.sh status` during startup, then
`scripts/benchmark-worker.sh ssh 'cloud-init status --wait'`. This only admits
a temporary SSH key for the primary ARM operator. The worker has no shared
dev-hop key, and uses IAM credentials from its own instance profile for the
benchmark. There is no credential copy or per-run jumpbox apply.

Only one worker fits its fixed network interface. Bootstrap checks `/dev/kvm`
and prepares disposable instance storage under `/mnt/nvme`. The worker bids up
to $2.50/hour for Spot. If capacity is unavailable at that price, `up` fails
without starting an on-demand instance. Use `scripts/benchmark-worker.sh ssh
'command'` to prepare and run from the worker. Copy results out before
`scripts/benchmark-worker.sh down <instance-id>`; the worker's disk and temporary
login key are not retained. A scheduler checks every five minutes and terminates
workers older than six hours. Its reserved IPv4 costs $0.005/hour (about
$3.65/month) even when the worker is down.

- The driver can launch only `c8g.medium` instances through the two boot-race
  templates, tagging instances, volumes and interfaces `Project=boot-race`. ECS
  runs go through the fixed `boot-race-launcher`. Run one campaign at a time:
  cleanup also removes the shared tagged EC2 resources and pushed ECR image.
- The reaper checks every 15 minutes. It terminates instances after 3 hours,
  stops tasks after 1 hour, and removes images and snapshots after a day. These
  age limits don't cap the number of concurrent launches.
- The `boot-race-monthly` budget alerts at $20 and blocks new driver work at $25
  of reported `Project=boot-race` costs. The denial leaves cleanup and reads
  available, including direct task stops in the boot-race cluster. Run `cleanup`
  and `leftovers` from a benchmark checkout that supports direct ECS stops: the
  budget blocks the legacy launcher because it can start tasks.
- Verify the `Project` billing tag is Active and the budget action is monitoring
  before the first campaign. Tag activation can take up to 24 hours. Budget data
  can lag by hours and excludes costs without the exact tag, including the
  dedicated Ohio worker. The $25 action is a backstop; the worker has its own
  Spot price and lifetime limits. AWS Budgets removes the
  deny at the start of the next month; an administrator can reverse it sooner.

The Fargate lane stays off: its ECR interface endpoints bill hourly and change
ECR DNS for every Ohio pbox. With the
[benchmark driver](https://github.com/ejc3/fcvm/tree/main/bench/boot-race), pass
`--lanes fcvm-file,fcvm-uffd,ec2-launch,ec2-start,ec2-hibernate,ecs-ec2,lambda-cold,lambda-warm`;
do not run the default nine-lane command. Restoring Fargate requires a separate
reviewed change with a reliable endpoint teardown.

After a campaign, copy the data out, run the benchmark's `cleanup` and
`leftovers`, then terminate the benchmark worker. The reaper does
not remove the pushed ECR image, so complete the harness cleanup. The uploaded
Lambda workload stays in the two inactive IAM-only functions and is replaced
on the next run. To remove the driver and disable the reaper, clean up any
leftovers first, then set `boot_race_enabled = false` and apply.

### Cloudflare Browser Run token

`cloudflare-browser-run` in Secrets Manager (us-west-1) holds a standing
Cloudflare token with Browser Run Write on this account and no other
permission (`browser-run.tf`), as JSON `{ account_id, api_token }`. The fcvm
render benchmark uses it for Browser Run's Chromium and its hosted Kitesurf
engine (`?browser=kitesurf`). Run the hosted Quick Actions benchmark on the
primary fcvm-arm instance. It fetches the credential there without a jumpbox
step. The secret accepts EC2 credentials issued to that instance or
administrators; the Cloudflare token accepts only its Elastic IPv4 and host
IPv6. A stop/start keeps those addresses; Terraform updates the grant on
replacement. Keep the token in the benchmark process environment and out of
arguments, logs, artifacts and disk. Browser usage is billable. Rotate with
`terraform apply -replace='cloudflare_account_token.browser_run[0]'`.

The dedicated Ohio benchmark worker can run the same hosted Quick Actions
directly alongside its local trials. It loads a separate Browser Run credential
from Secrets Manager; Cloudflare restricts that credential to the worker's
reserved public IPv4 and IPv6 addresses. Ordinary and member pboxes cannot
retrieve it. The worker makes the Cloudflare request itself, so the measured
latency includes the worker's network path. Delete the worker when done;
launching it and running browser trials can incur charges.

### Temporary EC2 Mac builds: `macpbox`

Run `pbox mac status` to see whether the shared Oregon M4 Pro is already allocated, and
`pbox mac quote` for the current hourly rate and 24-hour minimum. The `pbox mac` commands
call the existing `macpbox` launcher. Both spellings work on the jumpboxes, ARM, x86 and the
Next.js host and containers. `/infra/macpbox` in `us-west-1` holds public discovery metadata; no
Terraform state, credentials, or personal Mac login is needed to discover it.

To reuse a running Mac, create a workspace with a unique task name and connect to it.

```sh
pbox mac workspace ios-build-123
pbox mac ssh
# In the Mac shell, load the task's environment and enter its workspace.
source /Users/ec2-user/work/ios-build-123/env
cd /Users/ec2-user/work/ios-build-123/repos
```

Dev roles can inspect pricing and connect with their existing `~/.ssh/dev_hop` key; they cannot allocate a host, launch a Mac, pass a role,
or ask the jumpbox to execute a command. A stopped or missing Mac is reported, never
silently allocated or restarted by a status, SSH, or workspace command.
Installing the CLI does not grant a member account the owner's dev-hop key; an account
without an authorized SSH identity can still inspect status and pricing.
SSH is admitted only from the managed IPv4 addresses of those five AWS hosts;
Next.js containers use their host address. From a personal device, use an
existing SSH route to one of the AWS clients and run `pbox mac ssh` there.

Every **new** lease needs the owner's direct approval in the current conversation, after
showing the quote and minimum charge. The current Oregon M4 Pro host price is **$1.97/hour,
with a $47.28 minimum for 24 hours**, plus the 200 GB EBS root, public IPv4, and any data
transfer. Refresh the quote before seeking approval. Billing starts when `AllocateHosts`
succeeds, including if macOS fails to boot. Stopping or terminating the instance does not
release the host. The admin-only `pbox mac up` command is the explicit ephemeral-compute
exception: Terraform manages the durable template, networking, minimal instance profile,
and cleanup, without managing an allocated host, instance, or EIP. An ordinary apply
therefore cannot recreate a paid lease or reap one in use. No automatic renewal and no
separate host per agent.

After that direct approval, run the launcher on the **primary `jumpbox`** using its
instance-role session, with both explicit flags:
`pbox mac up --approved-minimum-24h --approved-usd-hour CAP`, replacing `CAP` with the
approved current hourly price. A higher live quote is refused. These flags record the
operator's decision; they never substitute for the owner's conversation approval.
The primary is the only paid launch executor, so separate agents or admin boxes cannot
race independent leases. `jumpbox-2` can inspect status/pricing and SSH to an active Mac;
if the primary is unavailable, recover it before starting another lease.

The cleanup checks every ten minutes. Its deadline is the host's actual allocation time
plus 24 hours, not a boot timestamp. It terminates the leased instance and retries host
release while AWS scrubs the Mac; scrubbing can take up to 4.5 hours. A pending cleanup
is not a confirmed release: check `pbox mac status` until AWS reports the host released.
Run that check on the primary jumpbox while AWS still retains the released host: the
admin CLI records the exact host/account/region release observation in its existing
local lease journal. That proof remains usable after AWS's recent-host history expires.
If history has already expired without recorded proof, the launcher stays blocked.
An administration agent must verify a successful `ReleaseHosts` event for that exact
host/account/region in CloudTrail before reconciling the journal; never blindly delete
the journal or treat a missing host or elapsed 24 hours as proof. The next allocation
still requires a fresh owner approval and current price check.
Push source and export needed build artifacts before the deadline; the root and local
scratch are disposable.

Agents share this Mac without sharing build state. Give each agent its own validated
workspace, Git worktree, DerivedData, Cargo target/cache, temporary files, logs, and ports.
Use explicit per-command paths such as `xcodebuild -derivedDataPath "$WORK/DerivedData"`
and `CARGO_TARGET_DIR="$WORK/target"`; do not change global Xcode defaults, Homebrew,
another agent's files, or the machine's boot state. Use scratch only after positively
identifying the local SSD and its mount; never format a guessed device or use the root
as an unlimited cache. Personal signing, Apple, browser, Claude, and Codex credentials
are not seeded or copied to the host. Only public SSH keys are authorized at bootstrap;
private admin and dev keys stay on their original Linux clients.

This is separate from the owner's personal `ssh mac` MacBook route below, which is unchanged.

### From the MacBook to the Next.js server

On the owner's Mac, `ssh nextjs` opens the owner's `ejc3` container on the Next.js server. It uses the Mac's existing
Touch ID SSH key; approve its authentication prompt when connecting. The public key is declared in
`local.nextjs_user_keys.ejc3` so access survives a rebuild. The Mac's SSH entry uses the server's stable Elastic IP.

### SSH to the MacBook: `ssh mac`

There is one way into EJ's MacBook Pro, the same from every box, and one alias for it, `mac`: Cloudflare Access in
front of macOS **Remote Login** (`127.0.0.1:22` on the Mac). No reverse tunnel, and no inbound port on the Mac or in
AWS. Send new headless Mac builds to the [physical mini](#agent-builds-on-the-physical-mini) to keep the laptop available.
A plain `ssh mac` can use its external drive, script System Events and Chrome, and drive the screen with
Peekaboo; `mac-gui <cmd>` runs a command in the logged-in GUI session for what needs the login keychain (signing).

| From | Service token (Secrets Manager) | Configured by |
|---|---|---|
| fcvm-arm, `ubuntu` | `macbook-ssh-access` (fcvm-arm's instance only) | `dev-user-data.tf` |
| nextjs-dev, `ejc3` only | `macbook-ssh-access-nextjs-ejc3` (`nextjs-dev-role`) | `nextjs-user-data.tf` |

fcvm-arm also takes it, without a reboot, from the daily `fcvm-mac-ssh-clients` association. Both run the one
installer in `mac-ssh-client.tf` (entry `mac` of `local.mac_ssh_macs`; [Colton's Mac](#ssh-to-coltons-mac-ssh-colton-mac)
is the other entry): `~/.ssh/config.d-mac` (`Host mac`: `macbook-ssh.cc-games.dev`
through `ProxyCommand ~/.ssh/mac-access-proxy %h`, the account's own `~/.ssh/to-mac` key, `HostKeyAlias
ejs-macbook-pro-via-fcvm` checked against `~/.ssh/known_hosts.mac`), the proxy command, and the pinned `cloudflared`
in `~/.local/bin`. Terraform never installs or copies the private key; restoring it is a prerequisite on a fresh root.
The installer retires the old names (`macbook`, `macbook-desktop`, the reverse-tunnel `mac` on `127.0.0.1:2222`)
and their files, backs `~/.ssh/config` up once per content (`config.before-mac.<hash>`), and is safe to rerun. Keep
the Mac logged in, awake and online: its connector is a LaunchAgent and runs only in the logged-in session. These
are local Mac services, not the optional EC2 Mac.

#### The MacBook: remote access and its scratch drive

How agents reach EJ's MacBook Pro over SSH, build on it, sign on it, drive its screen, and use its external scratch
drive. The Cloudflare side is [`macbook-ssh.tf`](macbook-ssh.tf), the clients' side
[`mac-ssh-client.tf`](mac-ssh-client.tf), and everything installed on the Mac for agents comes from
[`scripts/mac-setup.sh`](scripts/mac-setup.sh) (run it from fcvm-arm or nextjs-dev; it is idempotent).

##### MacBook: The route

```
fcvm-arm (ubuntu) / nextjs-dev (ejc3)                                          MacBook
ssh mac ─> cloudflared access ssh ─> Cloudflare Access ═══ tunnel macbook-ssh ═══> connector ─> 127.0.0.1:22
           (the account's own        (service tokens     macbook-ssh.cc-games.dev  (the Mac      Remote Login
            service token)            only, no person)                              dials out)   (keys only)
                                                                                                    │ mac-gui
                                                                                                    ▼
                                                                                      the GUI session (login keychain)
```

- **Access** (`macbook-ssh.tf`): the application on `macbook-ssh.cc-games.dev` admits the browser-manager owner
  policy (EJ, Google or one-time PIN) and one `non_identity` policy listing exactly the clients' service tokens. The
  connector also refuses a request without a valid Access token for the application.
- **The proxy command** reads the account's token from Secrets Manager for each connection and hands it to
  `cloudflared` through `TUNNEL_SERVICE_TOKEN_ID` and `TUNNEL_SERVICE_TOKEN_SECRET`, never its arguments (`ps` shows
  every argument to every user of a shared box). A rotation needs nothing on the boxes.
- **The connector** (`com.ejcampbell.macbook-ssh.cloudflared` on the Mac) is remotely managed: its ingress,
  `ssh://127.0.0.1:22`, comes from `macbook-ssh.tf` on apply.
- **nextjs-dev's token is box-wide in practice**: every account there has sudo and can read what `nextjs-dev-role`
  reads. It opens only the Access gate; the Mac still wants ejc3's key. The containerized nextjs box hands it to
  ejc3's container only.

##### MacBook: What works where

macOS decides what a program may do (TCC) by its *responsible process*. Every Remote Login session, and everything
it starts, is attributed to `/usr/libexec/sshd-keygen-wrapper`, so one set of grants covers every `ssh mac`:

| Need | How | Why it works |
|---|---|---|
| Builds on `/Volumes/Scratch` (a freshly built binary included) | plain `ssh mac` | Full Disk Access on `sshd-keygen-wrapper` ("Allow full disk access for remote users") |
| `osascript` to System Events and Google Chrome | plain `ssh mac` | Automation grants for `sshd-keygen-wrapper` (System Events, Chrome) |
| Screenshots, clicks, typing | `peekaboo` | the Peekaboo app holds Screen Recording and Accessibility; the CLI talks to it over its Bridge socket |
| The login keychain: `codesign`, `xcodebuild archive`/`-exportArchive` with signing, `security` on it | `mac-gui <cmd>` | runs `<cmd>` in the GUI session's launchd namespace (`sudo launchctl asuser`), where securityd serves the unlocked login keychain |

A plain Remote Login session cannot reach the login keychain (`errSecInternalComponent` from `codesign`, "User
interaction is not allowed" from `security`), whatever its grants; `mac-gui` is the one way to it. Until 2026-10-18
the route ended at a private desktop-session `sshd` on `127.0.0.1:22222` instead, which had the keychain but made
every new binary its own responsible process: each one stopped at a "would like to access files on a removable
volume" prompt on the screen and hung there. It was retired.

##### MacBook: The agent tools (`scripts/mac-setup.sh`)

All in `~/.local/bin` on the Mac, first on `PATH` in every SSH session (a managed block, `# >>> mac-setup >>>`, kept last in `~/.zshenv`, so nothing earlier in the file can put `/usr/bin` ahead of the shims):

- **`mac-gui [--timeout S] [--] CMD ...`**: runs CMD in the GUI session, keeping the working directory and
  environment (passed in a 0600 file, never on a command line); stdin, stdout, stderr and the exit status are CMD's,
  124 on timeout.
- **`mac-lease`**: the desktop lease, so two sessions' clicks, typing and app relaunches do not interleave. Advisory
  and lightweight: `mac-lease run NAME [--wait S] -- CMD` holds the lease until its command exits. Another call with the
  same name cannot take or release that lease. `take NAME` / `release NAME` hold it across several `ssh mac` calls
  (default ttl 600 s, renewable by taking it again). Waiters get first-come, first-served tickets that expire at their
  wait deadline. A `run` under your own explicit `take` leaves that lease and its expiry in place. `status` shows the
  holder. The `peekaboo` wrapper waits (up to `MAC_LEASE_WAIT`, default 120 s) before any click, typing, app, window,
  menu or dialog command while another session holds the lease; pass yours as `MAC_LEASE=NAME`. Looking (`see`,
  `image`, `capture`, `permissions`) never waits. Take the lease before anything that relaunches or signs out of an
  app (Chrome above all: a relaunch can sign App Store Connect out).
- **`mac-build`**: at most two heavy builds at once (`MAC_BUILD_SLOTS`). Shims named `swift`, `xcodebuild` and
  `xcrun` send `swift build|test|run`, xcodebuild actions and their `xcrun` forms through it, so every agent's builds
  take a slot without asking; a third waits and says so once. Waiting builds go first come, first
  served; a place in line ends with its build. `mac-build --status` shows who holds the slots and who waits (a build
  stopped for two minutes is left out). Four
  parallel Swift builds once pushed the load average to 62 and timed out even `ssh mac ps`. `simctl boot` (and
  `simctl bootstatus -b`) takes a slot too, held by a small background process until that simulator is shut down, the
  scripts that booted it have ended, or no build has used it for 30 minutes. That script's own builds run in the same slot, one
  at a time. Not counted: a simulator that `xcodebuild` boots itself and leaves up, one opened in Simulator.app, and
  tools called by full path (`/usr/bin/xcrun`).
- **`mac-device`**: a reservation for the attached iPhones. `mac-device take <udid|name> --owner TEXT --minutes N`, `release`, and
  `--status`; one file per phone in `~/agent-work/devices/`, written under a lock, expiring by itself; only the holder releases.
  `mac-device health` (run hourly by `mac-agents-md`, #1366) lists the devices with a 60-second limit; when
  `CoreDeviceService` hangs ("Timed out waiting for CoreDeviceService"), it kills that helper's pid under the login user,
  never while a phone is claimed, and logs it to `~/Library/Logs/mac-device-health.log`. It reports a hung service, and
  a phone `unavailable` for 3 hours as needing a person, in `--status` and `~/AGENTS.md`, never as "no phone".
  Xcode's components missing after an update, a licence to accept, and a toolchain without `devicectl` are each said as
  such, and restart nothing (#1414). `DEVELOPER_DIR` defaults to `~/Applications/Xcode.app` when that is installed.
- **`peekaboo`**: the Peekaboo CLI through the app's Bridge, with the lease check above. It runs
  `~/Library/Application Support/Peekaboo/cli-current/peekaboo`, the CLI matching the installed app.
- **Peekaboo itself**, pinned by `scripts/mac/peekaboo-install.sh` (openclaw/Peekaboo 4.9.5): the app in
  `~/Applications/Peekaboo.app`, the CLI release in `.../Peekaboo/cli-<version>`, `cli-current` pointing at the one for
  the installed app, and the LaunchAgent `com.ccgames.peekaboo` (`open -g -a ~/Applications/Peekaboo.app` at login; it
  replaces the hand-made `com.ejcampbell.peekaboo`). Both downloads are checked against their pinned sha256 and Team ID
  (`FWJYW4S8P8`, OpenClaw Foundation) on the Mac before anything is replaced. A running Peekaboo of another version is
  left alone, and `cli-current` keeps pointing at its own CLI. To update it, quit Peekaboo at the Mac and run the script
  again, or run `scripts/mac-setup.sh ALIAS --update-peekaboo`, which quits it, swaps it (the old app goes to
  `~/.local/state/mac-setup/backups`) and reopens it. An update from one release to the next keeps its privacy grants,
  because it has the same identifier and Team ID.
- **Peekaboo's permissions are a one-time step at the Mac, never scripted:** System Settings > Privacy & Security >
  Screen Recording and Accessibility, Peekaboo on. Then from a client, `ssh ALIAS 'peekaboo permissions status'`.
- `xcode-select` points at `/Applications/Xcode.app` (the Command Line Tools have no platform SDKs and no xcodebuild).

The same script sets up Colton's Mac: `scripts/mac-setup.sh colton-mac` from fcvm-arm.

##### MacBook: Permission prompts and other dialogs (policy)

- **Agents may approve permission prompts their own work triggers** (owner, 2026-10-18: "Click allow"): Automation,
  Accessibility, Screen Recording, Full Disk Access, keychain access for our signing. Prefer granting them to
  `sshd-keygen-wrapper` (Remote Login), the one identity every session shares. A toggle in System Settings asks for
  Touch ID or the password; that one goes to the owner, as does anything else asking for a password.
- **Never answer another app's own dialog**: a keychain password prompt from Roblox Studio, a mail account password,
  Time Machine offering to use Scratch, an app's sign-in. Report it (a screenshot and what it asks) and leave it.
- Take the lease before driving the screen, and release it when done.

##### MacBook: Signing (archive, export, upload)

From a plain `ssh mac`, the build runs as usual and only the signing steps go through `mac-gui`. A minimal check,
verified 2026-10-18 on a generated macOS app:

```bash
ssh mac 'cd /Volumes/Scratch/<project> &&
  mac-gui --timeout 1800 xcodebuild -scheme App -configuration Release \
    -archivePath build/App.xcarchive archive &&
  codesign -dv --verbose=2 build/App.xcarchive/Products/Applications/App.app 2>&1 | grep Authority'
#   Authority=Apple Development: ... (signed with the login keychain's identity)
```

`xcodebuild -exportArchive` and `xcrun altool`/`notarytool` go through `mac-gui` the same way. An upload that should
survive the SSH connection dropping runs as a one-off LaunchAgent in the GUI domain instead (`launchctl bootstrap
gui/$(id -u) job.plist` with `RunAtLoad` and no `KeepAlive`, logging to a file; `launchctl bootout
gui/$(id -u)/<label>` afterwards). TestFlight groups, testers and build assignment go through the App Store Connect
API with the `games-worth-watching/app-store-connect` key, not through Chrome.

##### MacBook: On the Mac

Rows marked *connector setup* come from `scripts/mac-ssh-connector-setup.sh mac` (run on a jumpbox; the same script as
Colton's Mac), rows marked *mac-setup* from `scripts/mac-setup.sh`. Run against the MacBook as it is, the connector setup
reloads nothing and changes nobody's access: its names are the ones the connector was set up with by hand, and the
managed block holds the same two keys.

| What | Where | State |
|---|---|---|
| Remote Login | System Settings > General > Sharing > Remote Login | on, Administrators only, "Allow full disk access for remote users" on |
| Keys only | `/etc/ssh/sshd_config.d/050-keys-only.conf` | `PasswordAuthentication no`, `KbdInteractiveAuthentication no` (connector setup checks it, and installs it when sudo allows) |
| Clients' keys | `~/.ssh/authorized_keys`, block `# >>> mac clients ...` | fcvm-arm `ubuntu`'s and nextjs-dev `ejc3`'s `to-mac` public keys (connector setup) |
| Host key | `/etc/ssh/ssh_host_ed25519_key.pub` | `host_key` of `mac` in `local.mac_ssh_macs` |
| Automation (`sshd-keygen-wrapper`) | System Settings > Privacy & Security > Automation | System Events and Google Chrome on |
| Agent tools | `~/.local/bin/{mac-gui,mac-lease,mac-build,mac-build-shim,mac-device,peekaboo}`, shims `swift`, `xcodebuild`, `xcrun` | `scripts/mac-setup.sh` |
| Peekaboo app and CLI | `~/Applications/Peekaboo.app`, `~/Library/Application Support/Peekaboo/cli-<version>` and `cli-current`, LaunchAgent `com.ccgames.peekaboo` | pinned (mac-setup); Screen Recording and Accessibility granted once at the Mac |
| `cloudflared` | `~/.local/bin/cloudflared` (2026.9.3; 2025.4.0 or later for `--token-file`) | pinned in `scripts/claw-master-mac-setup.sh`, `scripts/claw-master-windows-setup.sh` and `scripts/mac-ssh-connector-setup.sh` (connector setup) |
| Connector token | `~/.cloudflared/macbook-ssh.token`, mode 600 (from `macbook-ssh-tunnel-token`) | connector setup |
| Connector | `~/Library/LaunchAgents/com.ejcampbell.macbook-ssh.cloudflared.plist`, log `~/Library/Logs/macbook-ssh/cloudflared.log` | remotely managed (connector setup) |
| Scratch drive | `/Volumes/Scratch` (external APFS, 1.8 TB) | see below |
| Scratch cleanup | `~/.local/bin/mac-artifact-clean` via Remote Login | hourly timer in EJ's Next.js container |

##### MacBook: The scratch drive

The internal disk runs nearly full with the owner's own data, so builds go to the
external drive, one folder per project: `/Volumes/Scratch/<project>/`. For example
`dolphin-maps/` holds its checkout, `build/` (DerivedData, archives, result bundles:
`BUILD_DIR` in its scripts), `tours/` (screenshots) and `scratch/` (logs, helpers).
Never write a project's files into `~/src` loose.

Temporary files follow the same rule. Anything a session creates with `mktemp` (a test
run's DerivedData, a build's intermediates) lands in `TMPDIR`, which by default is on
the internal disk; one week of UI-test runs left 18 GB there and stopped every build
at the 12 GB floor. The managed `~/.zshenv` block (`scripts/mac/set-zshenv.sh`) points
`TMPDIR` at the folder named in `~/.config/mac-setup/tmpdir` when that file exists and
its disk is mounted, for every zsh, non-interactive SSH sessions included; with no file,
or the drive unplugged, the system default stays. On this Mac:
`ssh mac 'mkdir -p ~/.config/mac-setup && echo /Volumes/Scratch/tmp > ~/.config/mac-setup/tmpdir'`.

Xcode's DerivedData works the same way: when `~/.config/mac-setup/deriveddata` names a folder
on a mounted disk, `scripts/mac-setup.sh` sets Xcode's `IDECustomDerivedDataLocation` to it,
which every `xcodebuild` without `-derivedDataPath` then uses. On this Mac:
`ssh mac 'echo /Volumes/Scratch/DerivedData > ~/.config/mac-setup/deriveddata'`, then rerun
`scripts/mac-setup.sh`. With the drive unplugged, Xcode builds fail rather than fill the
internal disk.

On EJ's MacBook, the hourly Scratch cleaner starts when free space drops below
100 GiB. It removes `Build/Intermediates.noindex`, `Index.noindex`,
`ModuleCache.noindex` and `SDKExplicitPrecompiledModules` from recognized
Xcode DerivedData directories, oldest first, until the drive has 150 GiB free
or the eligible list is exhausted. An SDK module cache qualifies only when every
entry is a regular compiled module (`.pcm`, `.swiftmodule`) or timestamp file. The cleaner
checks that Scratch is mounted, that the build is inactive, and that its artifacts
have been unused for at least 14 days. Managed builds hold a shared lock for their
lifetime, including commands with custom slot counts or state directories.
Cleanup takes it exclusively for the final activity check and cache rename.

From fcvm-arm or nextjs-dev, run `ssh mac mac-artifact-clean` for a dry run.
Use `ssh mac mac-artifact-clean --apply` to apply the same policy immediately.
The most recent applied check is recorded in `~/.local/state/mac-artifact-clean/last-run.json`.
The `mac-artifact-clean.timer` systemd timer in the `ejc3` Next.js container
runs that same SSH command hourly. Remote Login has macOS permission to access the
external volume. The container’s journal records scheduling and connection failures.
To install or update the Mac-side commands, run `scripts/mac-setup.sh mac --artifact-cleaner-only`.
Setup enrolls the mounted external APFS volume's UUID in `~/.config/mac-setup/scratch-volume-uuid`.
If the disk is absent on first install, mount it and rerun that command. Setup also
installs the matching `mac-build` wrapper. Existing builds keep their slots during the upgrade.
Later runs clean only the enrolled volume.

Simulator devices are on the drive too: `~/Library/Developer/CoreSimulator/Devices` is a
symlink to `/Volumes/Scratch/CoreSimulator/Devices` (moved 2026-10-27, when they held 72 GB
of the internal disk; free space went from 18 GB to 88 GB). CoreSimulator needs two things
from the drive first, each a one-time step **(at the Mac)**, or it cannot create or read a
device there ("device remained in Creating state", Cocoa error 513):
- ownership on: `sudo diskutil enableOwnership /Volumes/Scratch`, then the drive's root back
  to the user: `sudo chown "$(whoami)":staff /Volumes/Scratch`;
- Full Disk Access for the simulator service: System Settings > Privacy & Security > Full Disk
  Access, add `/Library/Developer/PrivateFrameworks/CoreSimulator.framework/Versions/A/XPCServices/com.apple.CoreSimulator.CoreSimulatorService.xpc`.

Check it with a throwaway set before moving: `xcrun simctl --set /Volumes/Scratch/<dir>
create probe "iPhone 17" <runtime>` must list and boot. Then: `rsync -aH --delete` the folder
across while simulators run, `xcrun simctl shutdown all` and stop
`com.apple.CoreSimulator.CoreSimulatorService`, sync again, require identical listings, swap
in the symlink, and keep the old folder until `xcrun simctl list` shows the same device count.
(`ditto` folds `._` files into extended attributes, so its copy cannot be compared file for
file.) A tour's simulator is still deleted after use.

##### MacBook: Checks

```bash
# From fcvm-arm (ubuntu) or nextjs-dev (ejc3). The session comes from Remote Login: sshd-session under launchd.
ssh mac 'p=$$; while [ "$p" -gt 1 ]; do ps -o comm= -p $p; p=$(ps -o ppid= -p $p | tr -d " "); done'

# A program macOS has never seen reads the drive with no prompt ("read ok", not BLOCKED).
ssh mac 'd=$(mktemp -d); printf "#include <stdio.h>\nint main(int c,char**v){return fopen(v[1],\"r\")?puts(\"read ok\"),0:2;}\n" > $d/p.c &&
  clang -o $d/probe-$RANDOM $d/p.c && ($d/probe-* /Volumes/Scratch/.DS_Store & K=$!;
  for i in 1 2 3 4 5 6; do kill -0 $K 2>/dev/null || exit 0; sleep 1; done; echo BLOCKED; kill $K); rm -rf $d'

# Apple Events, Peekaboo, and the keychain through mac-gui.
ssh mac 'osascript -e "tell application \"System Events\" to get name of first process whose frontmost is true";
  osascript -e "tell application \"Google Chrome\" to get count of windows";
  peekaboo permissions status | head -3;
  mac-gui security show-keychain-info ~/Library/Keychains/login.keychain-db;
  mac-lease status; mac-build --status'

# Passwords are refused. This reads the methods the sshd offers, so it does not depend on the
# client: expect exactly "Authentications that can continue: publickey".
ssh mac 'ssh -v -o PubkeyAuthentication=no -o PreferredAuthentications=password,keyboard-interactive \
  -o NumberOfPasswordPrompts=0 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
  -p 22 ejcampbell@127.0.0.1 true 2>&1 | grep "Authentications that can continue"'

# Access lets a service token in and nobody else. Without credentials it answers with its login page:
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' https://macbook-ssh.cc-games.dev
#   expect: 302 https://ejc3.cloudflareaccess.com/...
```

The connector's health, from a jumpbox (only `cloudflare-tunnel-token` may read tunnel state; it goes to curl on
stdin, never argv):

```bash
{ set +x; } 2>/dev/null
T=$(aws secretsmanager get-secret-value --secret-id cloudflare-tunnel-token \
      --region us-west-1 --query SecretString --output text)
A=https://api.cloudflare.com/client/v4/accounts/12ea67fb7ced068de03f35c22688e436/cfd_tunnel
read -r ID STATUS < <(printf 'Authorization: Bearer %s\n' "$T" | curl -s -H @- "$A?name=macbook-ssh&is_deleted=false" \
  | python3 -c 'import json,sys; t=json.load(sys.stdin)["result"][0]; print(t["id"], t["status"])')
printf 'Authorization: Bearer %s\n' "$T" | curl -s -H @- "$A/$ID/connections" \
  | python3 -c 'import json,sys; print(sys.argv[1], len(json.load(sys.stdin)["result"]))' "$STATUS"
unset T
```

`healthy 2` (or any count above zero) is a pass; `down 0` or `inactive 0` is not.

**Symptom of a removable-volume prompt:** a build step that sits at 0% CPU for minutes. `sample <pid> 2` on the Mac
shows the main thread in `getcwd` or `open` on `/Volumes/Scratch`. Check the session's ancestry (above), then
"Allow full disk access for remote users" (System Settings > General > Sharing > Remote Login, (i)), before anything
else. A build that sits at "mac-build: waiting for one of 2 build slots" is the cap: `mac-build --status`.

##### MacBook: Recovery

- **`ssh mac` hangs or is refused**: on the Mac,
  `launchctl kickstart -k gui/$(id -u)/com.ejcampbell.macbook-ssh.cloudflared` and read
  `~/Library/Logs/macbook-ssh-cloudflared.log`. After a reboot nothing answers until someone logs in at the Mac.
- **`mac-gui` fails with a sudo error**: it needs passwordless `sudo` for `launchctl asuser` (the owner's account has
  it). **`codesign` asks for the keychain password**: that prompt is the owner's; report it.
- **A service token expired or leaked**: each lasts a year (`duration = "8760h"`), and an expired one is not
  replaced by an ordinary apply. Replace the one concerned from a fresh worktree,
  `terraform apply -replace=cloudflare_zero_trust_access_service_token.macbook_ssh_fcvm` (fcvm-arm) or
  `...macbook_ssh_nextjs_ejc3` (nextjs-dev). The same apply rewrites that client's secret, which the proxy command
  reads on every connection, so nothing changes on the box. Then check `ssh mac true` from that client.
- **Reloading the connector ends every session through it**, including the programs those sessions
  started. Start long jobs on the Mac detached (`nohup … &`, logging to a file on the scratch drive) or as a one-off
  LaunchAgent (above).
- **The connector token leaked**: anyone holding it can run a connector for this one tunnel, and nothing more: every
  request still has to pass Access. Rotating it replaces `cloudflare_zero_trust_tunnel_cloudflared.macbook_ssh` (a new
  tunnel id and token), which disconnects the Mac's connector, the only route in. So the new token goes over the
  temporary bootstrap route in [MacBook: Rebuilding from nothing](#macbook-rebuilding-from-nothing) (step 2), or at
  the Mac. Stop the connector first (`launchctl bootout gui/$(id -u)/com.ejcampbell.macbook-ssh.cloudflared`):
  Cloudflare refuses to delete a tunnel with active connections, and Terraform deletes this one before it creates the
  new one. Then, from a fresh worktree, `terraform apply -replace=cloudflare_zero_trust_tunnel_cloudflared.macbook_ssh`
  (its config and DNS record follow it, and `macbook-ssh-tunnel-token` gets the new token; delete the old tunnel in
  the API afterwards), install the new token as in step 3 of the rebuild (the script sees the token changed and reloads the connector), check `ssh mac`, and take the bootstrap
  route down again.

##### MacBook: Rebuilding from nothing

1. **Remote Login.** On the Mac: turn on Remote Login (Administrators) and "Allow full disk access for remote users".
   A reinstalled Mac has a new host key: replace the `host_key` of `mac` in `local.mac_ssh_macs` with
   `/etc/ssh/ssh_host_ed25519_key.pub`, read on the Mac.
2. **A way to reach it the first time.** Nothing reaches a wiped Mac. The Mac dials out to fcvm-arm with a tunnel-only
   key whose `ubuntu` `authorized_keys` line is
   `restrict,port-forwarding,command="/bin/false",permitlisten="127.0.0.1:2223",permitopen="127.0.0.1:9" ssh-ed25519 AAAA... <comment>`
   (`permitopen` pins local forwarding to a closed port), running
   `ssh -NT -o ExitOnForwardFailure=yes -o StrictHostKeyChecking=yes -R 127.0.0.1:2223:127.0.0.1:22 -i <key> ubuntu@<fcvm-arm's Elastic IP>`
   with fcvm-arm's host key pinned on the Mac from a machine that already trusts it, never accepted blind; and the
   Mac's `~/.ssh/authorized_keys` holds fcvm-arm `ubuntu`'s `to-mac.pub`.
3. **Everything else on the route, from a jumpbox:** `scripts/mac-ssh-connector-setup.sh mac --bootstrap-port 2223`.
   It makes Remote Login keys-only (`050-keys-only.conf`; when sudo needs a password it prints the command to type at
   the Mac), installs the pinned `cloudflared`, the token (`macbook-ssh-tunnel-token`, through ssh stdin, mode 600), the
   connector LaunchAgent `com.ejcampbell.macbook-ssh.cloudflared`, and the managed block of the clients' keys (fcvm-arm
   `ubuntu`'s and nextjs-dev `ejc3`'s `to-mac.pub`). Once `ssh mac` works, stop the bootstrap tunnel and remove its key
   line from fcvm-arm: Cloudflare is the only way in.
4. **The clients**: the `dev-user-data.tf` and `nextjs-user-data.tf` setups install `Host mac` (fcvm-arm at its next
   boot through `dev-selfupdate`, nextjs-dev through `setup-sync`).
5. **The agent tools**: `scripts/mac-setup.sh` from fcvm-arm. Then the first `osascript` to System Events and to
   Chrome from `ssh mac` each raise an Automation prompt for `sshd-keygen-wrapper`: Allow.
6. Run the checks above.

**History.** Until 2026-10-18 the Mac also kept reverse SSH tunnels to fcvm-arm (`127.0.0.1:2223`) and to nextjs-dev
(`127.0.0.1:2222`); the owner chose Cloudflare as the only route and both were retired. The same day the route moved
from Remote Login to a private desktop-session `sshd` (`127.0.0.1:22222`, for the keychain and Apple Events) and back
(issue #505): under it every new binary stopped at a removable-volume prompt, and Remote Login with Automation grants
plus `mac-gui` does everything it did.

### SSH to Colton's Mac: `ssh colton-mac`

The same shape as the MacBook (owner, 2026-10-19: "Colton and I ... from the nextjs server, and just me from fcvm"):
Cloudflare Access in front of the Mac's Remote Login at `colton-mac-ssh.cc-games.dev` (`colton-mac-ssh.tf`), a connector
LaunchAgent on the Mac, and the `mac-ssh-client.tf` installer on each client with alias `colton-mac` (entry `colton-mac`
of `local.mac_ssh_macs`, which pins the Mac's host key under `HostKeyAlias colton-mac`). No inbound port and no reverse
tunnel.

| From | Service token (Secrets Manager) | Configured by |
|---|---|---|
| fcvm-arm, `ubuntu` | `colton-mac-ssh-access-fcvm` (fcvm-arm's instance only) | `dev-user-data.tf` at boot, `fcvm-mac-ssh-clients` association daily |
| nextjs-dev, `colton` | `colton-mac-ssh-access-nextjs-colton` (`nextjs-dev-role`) | `nextjs-user-data.tf` (`setup-sync`, within 10 minutes) |
| nextjs-dev, `ejc3` | `colton-mac-ssh-access-nextjs-ejc3` (`nextjs-dev-role`) | `nextjs-user-data.tf` |
| EJ in a browser | the browser-manager owner policy | |

Each account has its own key, `~/.ssh/to-colton-mac`, made on its box by the installer **as that account** when missing
(only the public half is printed); the private half never leaves the box. The connector token's secret,
`colton-mac-ssh-tunnel-token`, is readable in AWS by administration only, but **the clients can read the token on the
Mac**: it is a 0600 file of the one account they all log in as. A connector run with it can only take this tunnel's
traffic and break connections; it cannot get in (Access gates every request) or pass for the Mac (clients pin its host
key). `scripts/mac-ssh-connector-setup.sh colton-mac`, run on a jumpbox, puts the Mac on the route:

- it checks that Remote Login offers `publickey` only, and otherwise installs the MacBook's keys-only drop-in
  (`/etc/ssh/sshd_config.d/050-keys-only.conf`) if `sudo` needs no password, or stops and prints the command to type at
  the Mac;
- the pinned `cloudflared` (verified on the Mac), the token through ssh stdin into `~/.cloudflared/colton-mac-ssh.token`
  (0600), and the LaunchAgent `com.ccgames.colton-mac-ssh.cloudflared`;
- a managed block in the Mac's `~/.ssh/authorized_keys` with the three clients' public keys (fcvm-arm's over ssh, each
  nextjs account's own file on the containerized box, found by its `Box=nextjs-ct` tag, over its own SSM command), each
  accepted only as exactly one `ssh-ed25519 <blob>`.

It reaches the Mac as `ssh colton-mac` from fcvm-arm; `--bootstrap-port PORT` points that alias at a temporary reverse
tunnel on fcvm-arm's `127.0.0.1:PORT`. On the containerized box (`nextjs-ct`), colton's and ejc3's containers have
`ssh colton-mac` (`local.nextjs_ct_mac_clients`), each with its own token: `colton-mac-ssh-access-nextjs-ejc3` is the
owner's (denied to every member's container) and `colton-mac-ssh-access-nextjs-colton` is denied to every member's
container but colton's (`nextjs-ct-user-data.tf`).

**First bring-up** (the Mac kept a temporary reverse tunnel to fcvm-arm's `127.0.0.1:2224`, set up by hand on 2026-10-19):

1. Apply. The association rewrites fcvm-arm's `colton-mac` alias to the Cloudflare route at once (the same
   `to-colton-mac` key and host key pin); nextjs-dev makes `colton`'s and `ejc3`'s keys at its next `setup-sync`.
2. From a jumpbox: `scripts/mac-ssh-connector-setup.sh colton-mac --bootstrap-port 2224`. It stops before the token
   and the connector if a client's key is not there yet or Remote Login still takes passwords (type the printed command at the
   Mac, then run it again).
3. Check from each client: `ssh colton-mac true` (fcvm-arm `ubuntu`, nextjs-dev `colton` and `ejc3`).
4. Retire the temporary tunnel: on the Mac, `launchctl bootout gui/$(id -u)/com.ccgames.fcvm-tunnel` and delete
   `~/Library/LaunchAgents/com.ccgames.fcvm-tunnel.plist`, `~/.ssh/fcvm-tunnel*` and `~/.ssh/known_hosts.fcvm-tunnel`
   (over `ssh colton-mac`); on fcvm-arm, delete the `restrict,...permitlisten="127.0.0.1:2224"...` line from
   `~/.ssh/authorized_keys`. Cloudflare is then the only way in.

Re-run step 2 without `--bootstrap-port` after adding a client or when a client's key changes. The script reloads the
connector only when its LaunchAgent or token changed, detached so the reload completes even though it ends the sessions
through it (the first run after the LaunchAgent took the MacBook's form, with `ProcessType` and a stdout log, reloads
it once). The agent tools are `scripts/mac-setup.sh colton-mac`. Keep the Mac logged in, awake and online, as for the MacBook. Rotation is the MacBook's:
`terraform apply -replace='cloudflare_zero_trust_access_service_token.colton_mac_ssh["nextjs-colton"]'` for one client
(its secret follows; nothing changes on the box), and a leaked connector token means replacing
`cloudflare_zero_trust_tunnel_cloudflared.colton_mac_ssh` with the connector stopped, then step 2 over a temporary route.

### SSH to Colin's Mac, and the pool on it: `ssh colin-mac`

Built exactly like Colton's (above): Cloudflare Access in front of the Mac's Remote Login at `colin-mac-ssh.cc-games.dev`
(`colin-mac-ssh.tf`), a connector LaunchAgent on the Mac, and the `mac-ssh-client.tf` installer with alias `colin-mac` (entry
`colin-mac` of `local.mac_ssh_macs`, user `colincampbell`, its host key read at the Mac on 2026-11-26). Clients, each with
its own token: fcvm-arm `ubuntu` (`colin-mac-ssh-access-fcvm`), Colin's own container (`colin-mac-ssh-access-nextjs-colin`,
denied to every other member's container) and the owner's (`colin-mac-ssh-access-nextjs-ejc3`, denied to every member's).
A Mac whose `host_key` is `""` in that map gets no client anywhere (`local.mac_ssh_pinned`).

**First bring-up**, with a temporary reverse tunnel that ends on fcvm-arm's `pcboot` account, never on `ubuntu`
("Machines outside AWS" in AGENTS.md). The port is the first of colin-mac's block in fcvm-arm's port registry
(`ports claim colin-mac`: 23440). Pass `--bootstrap-port` the port the tunnel was actually allowed on with `allow`.
`~/.ssh/to-colin-mac` is made only when missing, so a key already authorized on the Mac is kept:

1. Apply. fcvm-arm's `fcvm-mac-ssh-clients` association makes `~/.ssh/to-colin-mac` and the `colin-mac` alias.
2. On the Mac, System Settings > General > Sharing > Remote Login: on, for Colin's account only.
3. On fcvm-arm: `FCVM_HOST=<firecracker_dev_public_ip> scripts/windows-pc-bootstrap.sh print-mac colin-mac 23440`
   prints the Terminal paste (`scripts/mac/bootstrap-tunnel.sh` with the values filled in; nothing in it is secret). At the
   Mac, paste it into Terminal as Colin. It authorizes fcvm-arm's key, pins fcvm-arm's host key, prints the Mac's own
   tunnel key and keeps retrying the tunnel. On fcvm-arm, authorize that key for the tunnel only:
   `scripts/windows-pc-bootstrap.sh allow colin-mac 23440 '<the line it printed>'` (it expires in two days).
4. From a jumpbox: `scripts/mac-ssh-connector-setup.sh colin-mac --bootstrap-port 23440`. The connector token travels
   through ssh stdin only, from its administration-only secret.
5. From a jumpbox: `scripts/claw-master-mac-setup.sh colin-mac --default`. That is the pool's tunnel and `claude-pool`,
   a request to Anthropic through that tunnel (it stops here, nothing switched, unless one answers), then the pinned
   claw-master's own `agent install` and the same request through the agent (undone with `agent uninstall` if it fails): a launchd agent on `127.0.0.1:8445` and its proxy in Colin's
   `~/.claude/settings.json`, so plain `claude`, the desktop app's **local** Code sessions and the IDE extensions all use
   the pool. No fallback: while the pool is down, Claude's requests fail. `claw-master agent uninstall` on the Mac undoes it.
   Two things that look like a broken pool and are not (2026-11-26): the desktop app's Code tab defaults to a **cloud**
   environment, which runs on Anthropic's servers on the person's own account and weekly limit (pick environment
   **Local**); and Claude Code needs the person's own `/login` before it sends anything.
6. Check `ssh colin-mac true` from each client, then retire the tunnel: `scripts/windows-pc-bootstrap.sh retire
   colin-mac` on fcvm-arm, and close the Terminal window on the Mac.
7. From fcvm-arm: `scripts/mac-setup.sh colin-mac` (Peekaboo, `mac-gui`, `mac-lease`, the build cap, and `~/AGENTS.md`
   from `scripts/mac/member-mac-AGENTS.md`, the family-member template; only alias `mac` gets the owner's), then grant
   Peekaboo Screen Recording, Accessibility and Event Synthesizing at the Mac (`peekaboo permissions status`).

### SSH to the MacBook Air, and the pool on it: `ssh air`

A CI and agent machine (MacBook Air M2, macOS 27, set up 2026-11-27; owner, 2026-11-28: "not a personal machine"; its
runner is under "The MacBook Air" below), built like Colin's (above): Cloudflare Access in front of
its Remote Login at `air-ssh.cc-games.dev` (`air-ssh.tf`), a connector LaunchAgent on the Mac, and the `mac-ssh-client.tf`
installer with alias `air` (user `ejcampbell`, its host key read at the Mac). Clients, each with its own token, are the
owner's only: fcvm-arm `ubuntu` (`air-ssh-access-fcvm`) and the owner's container (`air-ssh-access-nextjs-ejc3`, denied
to every member's by the owner's one pattern). Bring-up is Colin's steps 1 to 7 with `air` for `colin-mac` and the port
from `ports claim air`; step 7 installs `scripts/mac/air-AGENTS.md`, the owner's laptop instructions (builds go to the
mini; no scratch drive and no attached phone, unlike `mac`).

### SSH to the leased MacRun Macs: `ssh macrun-06`, `ssh macrun-17`

The two rented CI Macs (`macrun-unit-06`, `macrun-unit-17`; `GITHUB-RUNNERS.md`), built like the Air's above (owner,
2026-12-26): Cloudflare Access in front of each one's Remote Login at `macrun-NN-ssh.cc-games.dev` (`macrun-ssh.tf`), a
connector LaunchAgent on the Mac, and the `mac-ssh-client.tf` installer with alias `macrun-NN` (user `runner`). Clients,
each with its own token, are the owner's only: fcvm-arm `ubuntu` and the owner's container.

Bring-up, per Mac: read its host key on the Mac (`/etc/ssh/ssh_host_ed25519_key.pub`) into `local.mac_ssh_macs`, apply
from a jumpbox, then run `scripts/mac-ssh-connector-setup.sh macrun-NN --lan <tailscale-ssh-alias-or-dest>` from either
a Mac on the owner's tailnet (with an admin AWS session) or a jumpbox using a `ProxyJump` SSH alias in `~/.ssh/config`
(the jumpbox itself does not run Tailscale). They are CI runners first: look, and clean up what a finished job left, but
nothing heavy while a job runs.

### SSH to Colin's PC, and its screen: `ssh colin-pc`, Windows-MCP

Colton's Mac's shape on a Windows PC (owner, 2026-10-20): Cloudflare Access in front of the PC's OpenSSH Server at
`colin-pc-ssh.cc-games.dev` (`colin-pc-ssh.tf`), a connector on the PC, and the `mac-ssh-client.tf` installer on each
client with alias `colin-pc` (entry `colin-pc` of `local.mac_ssh_macs`, which pins the PC's host key). No inbound port.

| From | Service token (Secrets Manager) | Configured by |
|---|---|---|
| fcvm-arm, `ubuntu` | `colin-pc-ssh-access-fcvm` (fcvm-arm's instance only) | `dev-user-data.tf` at boot, `fcvm-mac-ssh-clients` association daily |
| nextjs-ct, `colin` (his container only) | `colin-pc-ssh-access-nextjs-colin` (`nextjs-dev-role`; denied to every other member's container) | `local.nextjs_ct_mac_clients`, at the container's provision |
| EJ in a browser | the browser-manager owner policy | |

Unlike the Macs' LaunchAgents, the connector is a **SYSTEM task at boot** (`cloudflared colin-pc`), so the PC is
reachable before anyone logs in. Its token (`colin-pc-ssh-tunnel-token`, administration only) is in
`C:\ProgramData\cloudflared-colin-pc`, readable by SYSTEM and Administrators only; a client logs in as an administrator,
so it could read it there, with the same consequence as on the Macs (a rogue connector for this tunnel, never a way in).

**The screen** is [Windows-MCP](https://github.com/CursorTouch/Windows-MCP) (pinned): screenshots, the UI tree, clicks,
typing, shortcuts and app control, served by a per-user logon task in the PC user's own session on the PC's
`127.0.0.1:8000`, with anonymous telemetry off and a bearer key made on the PC. A client's Claude Code reaches it through
`scripts/windows/windows-mcp-bridge colin-pc`, a stdio MCP server that opens an ssh forward for the session and relays
with `mcp-remote` (locked in `scripts/windows/mcp-remote/`); the key reaches it in a 0600 header file, read once over ssh,
never an argument or an environment variable. `scripts/windows/windows-mcp-client-setup.sh colin-pc`, run as the client
account, installs both and adds the Claude entry; a nextjs-ct container's provision runs it for each PC of
`local.windows_mcp_pcs` the account reaches. The members' own machine tokens (Colton's Mac, Colin's PC) are denied to
every other member's container in one statement, `MemberMachineTokensOwnOnly`.

Windows-MCP is pinned to an upstream commit (`WINDOWS_MCP_COMMIT`, its source zip's sha256 checked on the PC), not PyPI
0.8.8. It keeps the PC user in charge: while they use the mouse or keyboard (and 10 seconds after), direct input
(Click, Type, Move, Scroll, Shortcut, switching windows) is refused with `USER_CONTROL`, and background tools
(PowerShell, screenshots, launching an app) still run. 0.8.8 instead latched in `USER_CONTROL` whenever its hook
missed a key-up (Win+L, an elevated window in front), refusing every tool until the server restarted.

`scripts/windows-pc-setup.sh colin-pc`, run on a jumpbox, puts the PC on the route and installs Windows-MCP: OpenSSH keys
only and on loopback only with its inbound firewall rule off, the clients' keys in a managed block of
`administrators_authorized_keys`, the pinned `cloudflared` (verified on the PC), the token through ssh stdin, the
connector task, and Windows-MCP. It also installs Google's `agy` CLI and the fleet's always-on model guide
for Antigravity, Claude Code and Codex in Colin's Windows profile. The `antigravity-colin-pc` association retries hourly
through fcvm-arm's existing SSH route, so an offline PC receives them when both machines are reachable. Colin signs in
with his own Google account. From an already-open Windows shell with an older PATH, use
`& "$env:LOCALAPPDATA\agy\bin\agy.exe"` in PowerShell. A fresh Windows login picks up `agy` by name.
A re-run changes only what differs; a connector restart runs from a one-off SYSTEM task,
since it ends the sessions through it.

**Never a key of the PC's on `ubuntu`** (AGENTS.md, "Machines outside AWS"). The first-contact reverse tunnel below ends
on `pcboot`, a system account on fcvm-arm with no shell (`pc_bootstrap_account` in `mac-ssh-client.tf`, installed with
fcvm-arm's ssh clients at boot and daily): its keys are in the root-owned `/etc/ssh/pcboot/authorized_keys`, each pinned
to its one port and expiring after two days, and its sshd `Match` block refuses Unix-socket and local forwards, agent,
X11 and a TTY. The tunnel is retired as soon as the Cloudflare route works. The clients' configs set `ForwardAgent no`
and `ForwardX11 no`, and whatever comes back from a PC is untrusted data.

**The enrollment service** (`pc-enroll.tf`, `scripts/pc-enroll.mjs`) is what replaces that bootstrap: at
`https://enroll.cc-games.dev`, behind Cloudflare Access for the owner only, a Lambda hands a PC listed in
`local.pc_enroll_pcs` its connector token and its clients' public keys after the owner logs in to Access on the PC. The
Lambda checks the Access token itself (the API Gateway origin is public; that check is the boundary), pins the PC's host
key at `/pc-ssh/<pc>/host-key` only when none is pinned (seeded from `local.mac_ssh_macs`), and lets only an owner
replace a pin (`POST /pcs/<pc>/host-key/replace`). It reads client keys from `/pc-ssh/<pc>/clients/<box>-<account>` and
refuses a PC until every slot holds one. The PC's script, the client keys' publishers and the bootstrap's removal come in
the next change; until then the steps below still apply. **Revoking a PC's connector**: rotate the tunnel's token first
(Cloudflare's "Rotate a compromised token"), then delete its connections (`cloudflared tunnel cleanup <tunnel>`, or the
tunnel connections DELETE API), or delete the tunnel. A rotation alone leaves a running connector connected; a cleanup
alone lets it reconnect.

**A new PC** (Colin's was set up this way on 2026-10-20):

1. Add its row to `local.mac_ssh_macs` and a `<alias>-ssh.tf` like `colin-pc-ssh.tf`; claim a port block for it
   (`ports claim <alias>`). After apply, fcvm-arm has `~/.ssh/to-<alias>`.
2. On fcvm-arm: `FCVM_HOST=<current-arm-public-address> scripts/windows-pc-bootstrap.sh print <alias> PORT` prints
   the one script the person at the PC pastes. Use the `firecracker_dev_public_ip` Terraform output for `FCVM_HOST`.
   Paste into PowerShell opened with **Run as administrator** (`scripts/windows/bootstrap.ps1` with this PC's values; publish
   it behind a Copy button). It installs OpenSSH closed to the network, authorizes fcvm-arm's key, and keeps a reverse
   tunnel, as `pcboot`, to fcvm-arm's `127.0.0.1:PORT`. It ends by printing the PC's own key: authorize it for that
   tunnel only with `scripts/windows-pc-bootstrap.sh allow <alias> PORT '<key line>'` (it writes pcboot's key file, with sudo).
3. From a jumpbox: `scripts/windows-pc-setup.sh <alias> --bootstrap-port PORT`. Then, on each client account,
   `ssh <alias> true` and `scripts/windows/windows-mcp-client-setup.sh <alias>`.
4. Retire the tunnel: on fcvm-arm `scripts/windows-pc-bootstrap.sh retire <alias>`, and on the PC
   `Unregister-ScheduledTask 'devbox tunnel'` (over `ssh <alias>`). colin-pc was bootstrapped on 2026-10-20 before
   pcboot existed: its key is a line in fcvm-arm `ubuntu`'s `~/.ssh/authorized_keys` (comment `windows-pc-BLD`, no
   expiry), to be deleted there by hand once its Cloudflare route works (ejc3/aws #557).

### The Mac mini: `ssh mini`, Steve's VM and the CI VM

EJ's Mac mini (Apple M5 Pro, 15 cores, 64 GB, 1.8 TB, macOS 27; on the home LAN, set up 2026-11-14) is reachable only
through Cloudflare, like Colton's Mac: nothing listens on the internet, and nothing in AWS reaches it but these routes.

| what | route | who | Terraform |
|---|---|---|---|
| the host, account `ejcampbell` | `mini-ssh.cc-games.dev` (SSH) | EJ in a browser; `ssh mini` as fcvm-arm `ubuntu` and nextjs-ct `ejc3` | `mini-ssh.tf` |
| VM `skevh` (Steve's) | `skevh-mac.cc-games.dev` (Screen Sharing), `skevh-mac-ssh.cc-games.dev` | dolphin-labs-hq GitHub members; `ssh skevh-mac` as nextjs-ct `skevh` | `mac-vms.tf` |
| VM `ci` | `ci-mac.cc-games.dev`, `ci-mac-ssh.cc-games.dev` | EJ in a browser; `ssh ci-mac` as fcvm-arm `ubuntu` and nextjs-ct `ejc3` | `mac-vms.tf` |

Each EC2 client has its own Access service token (`mini-ssh-access-*`, `mac-vm-<vm>-ssh-access-*`) and its own key
(`~/.ssh/to-<alias>`, made on the box by `mac-ssh-client.tf`); the mini and each guest authorize those keys in a managed
block. Holding `ssh mini` is holding both VMs as well (`tart exec <vm> ...` from the host).

From a person's own machine, as for the MacBook's old VMs:

```bash
cloudflared access tcp --hostname skevh-mac.cc-games.dev --url localhost:5901
open vnc://localhost:5901   # sign in as admin
ssh -o ProxyCommand='cloudflared access ssh --hostname %h' admin@skevh-mac-ssh.cc-games.dev
```

**What runs on the mini**, all as `ejcampbell`'s LaunchAgents, except one root daemon, `com.ejc3.xcode-setup`
("Xcode updates on the mini", below):

- `com.ejcampbell.caffeinate` (`caffeinate -ims`): the mini's default is sleep after one minute, which would take every
  route down as soon as nobody watches its screen.
- `com.ccgames.mini-ssh.cloudflared`: the host's connector.
- `com.ejcampbell.tart.skevh` and `com.ejcampbell.tart.ci`: `tart run --no-graphics <vm>` (Tart 2.38.0 in
  `~/Applications/tart.app`, linked at `~/.local/bin/tart`). `ci` also mounts the mini's `~/Applications/Xcode.app`
  read-only. A Mac runs at most two macOS VMs at once, so the mini is full: ci has 9 cores / 28 GB / 200 GB, skevh 4 /
  16 / 100.
  Keep the two guests' memory well under the host's 64 GB. A guest fills all of its RAM (with its own file cache too), and
  every page stays resident on the host, which also needs about 7 GB wired for itself. At 36 + 16 GB the host had 0.2 GB
  free and macOS's memory killer, jetsam, killed its daemons in a loop until it hung (2026-11-22, #999). The
  `JetsamEvent-*.ips` reports in `/Library/Logs/DiagnosticReports` list each process's resident size.
- Inside each VM, its own connector as the guest's `admin` (`com.ccgames.mac-vm-<vm>.cloudflared`), keys-only sshd.

**FileVault is on**, so the mini cannot log itself in: after a power cut or a reboot nothing above runs until someone
signs in at the mini or over Screen Sharing on the LAN. For a planned reboot, `sudo fdesetup authrestart` skips the
unlock once.

**Phones on the mini, for device builds.** Two iPhones are plugged into the mini by USB, paired with `ejcampbell`,
with Developer Mode on, and registered with the Apple developer team. Development builds signed on the mini install on
either. The two run different iOS releases, so a build can be checked on both.

| phone | iOS | name in the Apple team's device list |
|---|---|---|
| iPhone 14 Pro Max | 26 | `iPhone 14 Pro Max (Mac mini desk)` |
| iPhone 12 (added 2026-11-23) | 27 | `iPhone` |

`ssh mini 'xcrun devicectl list devices'` shows them (`physical`, `connected`). Each should read `paired`, Developer
Mode `enabled` and developer services available.

**Adding a phone** takes a person at it for two steps:
1. Plug it in, unlock it, tap **Trust This Computer** and enter its passcode. Until then `devicectl` reads
   `pairing in progress`.
2. Turn on Settings > Privacy & Security > **Developer Mode**. The phone restarts and asks to confirm.

Then, over `ssh mini`, `xcrun devicectl device info ddiServices --device <UDID>` mounts the developer disk image for the
phone's iOS. Check that its UDID is in the team's device list: App Store Connect API `GET /v1/devices?filter[udid]=`
with the `games-worth-watching/app-store-connect` key, and `POST /v1/devices` if it is missing. Xcode's automatic
signing (`-allowProvisioningUpdates`) adds a registered phone to the development profile on the next build. Keep
UDIDs out of this repository.

**The MacBook Air** (owner, 2026-11-28: "not a personal machine") is a pool Mac (owner, 2026-12-14: replaced
`macbook-kidsports-1` in `ios-pool` after `#1374`/`#1375`): its Tart VM `air-ci` (6 cores, 18 GB, internal NVMe,
Xcode 27B52 mounted read-only, iOS 26.5 simulator runtime) runs one runner, `air-1`, with `ios-pool`, `ios-queue`, `air`,
`tart-vm` and `ios-simulator`. Keep it with `scripts/mac-vm-setup.sh air-ci --lan air
--runners`, which retires `air-ci-1` and `air-sign-1` and keeps dolphin-labs' `ci-vm.sh` LaunchAgent for the VM rather
than adding a second; `--simulator-slots` installs the guest's disk cleaner there as on the mini, and `--drop-keychain`
deletes the build keychain the VM kept from its signing days.

The signing runner (dolphin-labs#1891, ejc3/aws#1349) was `air-sign-1` here from 2026-12-06 to 2026-12-14, in the
`dolphin-mac-signing` runner group (`runner-app.tf`, which admits only dolphin-labs' TestFlight workflows on `main`). No
identity was ever moved to it, and it was retired when the Air joined the pool: TestFlight uploads still sign in the
mini's `ci` VM (`gww-ios`). Because `air-ci` now runs pull requests' code, moving signing to the Air later needs a VM
cloned fresh for it (`mac-vm-setup.sh` refuses one without its `.signing-fresh` marker): then, in order, register the
signing runner there, merge dolphin-labs' change that asks for `[self-hosted, macOS, gww-signing]`, move the mini
keychain's Apple Development and Mac Installer Distribution identities into it, and run
`scripts/mac-vm-setup.sh ci --lan mini-lan --drop-keychain`.

**The CI VM's runners** are `mini-3` and `mini-4` (owner, 2026-11-28: two, not four; `mini-1` and `mini-2` are
retired, and the script deregisters them). To rebuild them, run
`scripts/mac-vm-setup.sh ci --lan mini-lan --runners` from the LAN Mac described below. It provisions Xcode,
the build tools in the guest (no signing keychain: its runners run pull requests' code), then registers each missing runner with the
`dolphin-labs-hq` organization. GitHub supplies `self-hosted`, `macOS` and `ARM64`. The script adds
`ios-pool`, `mini` and the legacy `gww-ios` label. Registration uses the operator's org-admin GitHub login.
Every Mac that serves dolphin-labs' CI (`mini-4`, `mini-3`, `macbook-kidsports-1`, `air-1`, `macrun-unit-06`, `macrun-unit-17`) carries
`ios-queue`, which its merge queue batches ask for, so a batch's swift test takes whichever is free. `mini-3` carries
`ios-queue` and `gww-ios` but not `ios-pool` or `mini`: no dolphin-labs PR job (they ask for `ios-pool`) and no
dolphin-maps job (they ask for `mini`) takes it, so one runner is always the batches' own. A TestFlight
upload (`gww-ios`) can take either, so one long job on `mini-4` does not hold every upload (dolphin-labs #5732). Already-registered runners are relabelled by the same script.
Every pool runner it registers (`mini-3`, `mini-4`) also carries `tart-vm`: they run in Tart VMs (a 1024x768
display, the `macos-tahoe-base` image), so a job that must run on one asks for `[self-hosted, macOS, ios-pool, tart-vm]`
(dolphin-labs #3618: its reader-scroll tests fail only on these VMs). `macbook-kidsports-1`, in the MacBook's
`kidsports-ci` VM, is not registered here and does not carry it.

Only `mini-4` also has `mini-simulator`. Use `runs-on: [self-hosted, macOS, mini-simulator]` for each
job that boots an iOS simulator. A single runner executes one job at a time across all eligible
repositories. Listeners also share `ios-simulator`: `mini-4`, `mini-3`, `macbook-kidsports-1` in the MacBook's
pool VM (`kidsports-ci`, as its own `admin`; the owner, 2026-11-27: "MacBook Pro can be used for Mac testing"), and the
rented `macrun-unit-06`. The MacBook's runner was out from 2026-12-06 to 2026-12-14 (#1285: its VM's data volume
filled, and it took dolphin-labs Mac jobs without starting a step); it came back once its VM was restarted, its disk
cleaned, and the hourly disk cleaner installed there (dolphin-labs #6312), and was retired from heavyweight `ios-pool`
jobs on 2026-12-14 (owner, #1374/#1375: 4 vCPU, 8 GB RAM, USB flash disk, Xcode 27A9275), then returned to `ios-pool`
and `ios-queue` on 2026-12-31 (owner) after moving to the new 2 TB NVMe SSD with 6 vCPU, 16 GB RAM and Xcode 27B52,
alongside the Air's `air-1` (6 vCPU, 18 GB RAM, internal NVMe, Xcode 27B52). A job that may run on any Mac's simulator asks
for `[self-hosted, macOS, ios-pool, ios-simulator]` and takes whichever is free, so several such jobs run at once; a job that needs the mini keeps `mini-simulator`. `scripts/simulator-listeners.sh` (an org-admin gh login,
`--dry-run` to look first) keeps the label on exactly those runners and on no other, through the runner-labels
API only: it never registers a runner or mints a token. It gives a label only to a Mac that dolphin-labs' `mac-ready.yml` has passed for
it in the last day, and otherwise starts that check and asks to be run again (#1468). Re-registering a runner
(`config.sh --replace`) resets its labels, so run it again after one; `mac-vm-setup.sh --runners` gives `mini-4` the label itself, and the MacBook's
runner is registered by kid-sports-highlights' `scripts/ci-vm.sh`. General builds and archives can still use all four mini runners. Setup adds a missing
simulator label to the existing registration through GitHub, preserving its other labels and active job.

Jobs that call `xcodebuild test` or `test-without-building` through PATH share two
test slots across all four mini runners. The third test command waits. Builds,
archives, and `build-for-testing` continue immediately. This caps concurrent test
commands; Xcode can start multiple simulators inside one command. A direct call
to `/usr/bin/xcodebuild` or `xcrun xcodebuild` also bypasses the PATH shim.

With four simultaneous simulator jobs, a Dolphin Maps ScreenTour on 2026-11-22
recorded VM loads of 137 to 1022 and 0–10% CPU for the app under test. Two slots
is the initial limit. Compare subsequent hang samples before changing
`CI_SIM_SLOTS`. In the VM, `/usr/local/libexec/mini-simulator/mac-build --simulator --status`
shows the test slot holders. To update the shim on a running CI VM without touching
registrations or restarting listeners, run `scripts/mac-vm-setup.sh ci --lan mini-lan --simulator-slots`
from the Mac on its LAN. The runners already search `/usr/local/bin` ahead of `/usr/bin`.

**The CI VM has Rust** (rustup 1.29.3, pinned by its SHA-256, into `admin`'s `~/.cargo`, with dolphin-labs'
pinned channel and the Apple targets), so a job building a crate as an Apple static library (dolphin-labs' `costume-apple`)
downloads no toolchain. `--runners` installs it; to add it to a running VM without touching anything else, run
`scripts/mac-vm-setup.sh ci --lan mini-lan --rust` from the Mac on its LAN. Keep `RUST_CHANNEL` in step with
dolphin-labs' `rust-toolchain.toml` (a build on another pin still has rustup fetch that one). The MacBook's VM gets the
same from dolphin-labs' `apps/native/scripts/ci-vm.sh rust`.

**The CI VM cleans its own disk** (#1021). On 2026-11-23 its 200 GB data volume had 1.6 GB free and iOS builds
failed with "No space left on device": 44 runner simulators held 64 GB, DerivedData 7.3 GB and the temp folders
7.7 GB, and nothing in the VM cleaned any of it. The same install as the test slots (`--runners` or
`--simulator-slots`, idempotent) puts `ci-disk-clean` in `/usr/local/libexec/mini-simulator` and the LaunchAgent
`com.ejcampbell.ci-disk-clean` in `/Library/LaunchAgents`, loaded in `admin`'s session (where the simulators live),
hourly and at load, at the lowest CPU and I/O priority. Like the runners, it relies on `admin`'s auto-login session:
without one it does not run. It acts only while `/System/Volumes/Data` has under 30 GB free
or is at least 85% used, and stops as soon as neither holds. First it erases, largest first, simulators that are
`Shutdown` and whose `device.plist` is 6 hours old (`xcrun simctl erase` keeps each device and its UDID, so the
runners' named devices stay where jobs look; erasing the 32 stale ones freed about 27 GB). Then it removes entries
of `~/Library/Developer/Xcode/DerivedData` and of `admin`'s TMPDIR that nothing has modified for 24 hours and no
process has open, oldest first. A simulator named for a runner (`mini-N`) is erased only while that runner has no
job (no `Runner.Worker` under `~/runners/mini-N`, checked again just before the erase); every other simulator and
every DerivedData entry wait while the mac-build cleanup admission lock or any slot lock is held; a temp entry needs
only its own checks, repeated just before it goes. Until 2026-11-24 every action waited for the whole VM to be idle,
which under steady CI never happened: the volume filled and two runners crashed (#1033). Last, it removes repository
checkouts from each runner's work folder (`~/runners/<runner>/_work/<repository>`; never the runner's own `_actions`,
`_temp`, `_tool` or `_PipelineMapping`) untouched for 24 hours, oldest first, and only while that runner is running and
idle (its `Runner.Listener` and no `Runner.Worker` under its folder, checked again just before the checkout is renamed
out of the work folder in one step and then deleted), so a job that starts afterwards checks out again into an empty
folder. Under 15 GB free an idle runner's checkout goes whatever its age. A runner reuses one checkout per repository,
so these grow with the repositories it serves: the MacBook's `kidsports-ci` VM, which had no cleaner, was 95% used on
2026-12-14, 18 GiB of it checkouts of two repositories (dolphin-labs #6312). Nothing else
under `~/runners` is visited. It logs counts and bytes only, to `~/Library/Logs/ci-disk-clean.log`. In the VM,
`/usr/local/libexec/mini-simulator/ci-disk-clean --dry-run` shows what it would free. Nothing outside a VM reads its
free space yet: no metric or alarm covers a runner's disk (dolphin-labs #4837).

**The CI VM runs one `swift test` at a time** (#1075). Four concurrent `swift test` jobs on the VM's 9 vCPUs starved
WebKit's GPU process: a WKWebView probe answered in 0.1 s on a quiet VM and in 15-16 s under that load, and
dolphin-labs' reader tests failed, while one run at a time passes. The same install links `/usr/local/bin/swift`, which
the runners find ahead of `/usr/bin`, to `swift-test-shim`. It hands every command straight to `/usr/bin/swift` except
`swift test` (the first argument), which first takes the VM's single test slot: an flock on
`/Users/Shared/swift-test/slot.1`, one directory for the VM whatever a job sets HOME to. The shim holds the lock and
runs the real `swift test` as its child, passing on INT, TERM, HUP and QUIT and ending the way it did, so the slot frees
the moment that test ends and nothing it leaves running keeps it. A job that has to wait says so once in its log
(`swift test: waiting for the VM's test slot`) and starts as soon as the slot frees; `cat /Users/Shared/swift-test/slot.*`
shows who holds it. Builds, `xcodebuild`, `xcrun swift test` and a direct `swift-test` are not affected (only `swift test`
through PATH takes the slot), and a `swift test` started inside one that holds the slot runs at once. An unmanaged
`/usr/local/bin/swift` stops the whole install, as an unmanaged `xcodebuild` does.

**The CI VM restarts a hung coreaudiod** (#1068). On 2026-11-25 at 06:01 UTC the VM's `coreaudiod` stopped answering
and stayed that way. From then on, every process that touched CoreAudio blocked for good: WebKit's GPU process,
AVPlayer, CoreSimulator's device I/O. Every dolphin-labs native test run failed. The same install puts
`ci-coreaudio-check` beside the disk cleaner and loads the root LaunchDaemon `com.ejcampbell.ci-coreaudio-check`
(`/Library/LaunchDaemons`), every 5 minutes and at load. Each run asks CoreAudio for the default output device in a
child process. The child has 60 seconds to load CoreAudio and say it is ready, then the request itself has 10;
any answer counts as alive, and a probe that fails is logged once and never causes a restart. When there is no answer, it kills `coreaudiod`
(`killall -KILL`; launchd starts it again) once no runner has a job, or after 30 minutes of no answer even with a job
running, since a job that touches audio is already stuck. It restarts at most once every 15 minutes, then asks again.
It logs outcomes and minutes only, to `/Library/Logs/ci-coreaudio-check.log`.

**The CI VM allows simulator apps the microphone before any job asks** (dolphin-labs #4265). When an app in an iOS
simulator starts its audio, coreaudiod asks tccd whether it may use the input device, and tccd charges the request to
`com.apple.CoreSimulator.SimulatorTrampoline`. With no `kTCCServiceMicrophone` decision for that client, tccd logs
`AUTHREQ_PROMPTING` and waits on a consent prompt nobody can answer on a VM, and the simulator's audio never starts. On
2026-12-05 the `ci` VM's user TCC database had no such row, and tccd logged that prompt, never answered, at the first
simulator audio start after each coreaudiod start; dolphin-labs' UI tests failed with the simulator's audio dead.
tuist/tuist#14183 found the same on its runner VMs. The same install puts `ci-simulator-microphone` beside the others
and loads the root LaunchDaemon `com.ejcampbell.ci-simulator-microphone`, at load (so at every boot) and every 5 minutes.
Each run reads the CI user's decision and, unless it is already allowed, writes the row GitHub's macOS runner images
ship (actions/runner-images `configure-tccdb-macos.sh`: a bundle-ID client, `auth_value` 2). Writing that database needs
root with SIP disabled. A decision recorded while a prompt is already pending does not free the coreaudiod waiting on
it: that coreaudiod needs one restart. It logs only what it changed or could not change, to
`/Library/Logs/ci-simulator-microphone.log`.

**The CI VM keeps its clock right and its runners running** (#1148). On 2026-11-28 the Air's `air-ci` VM was 17
minutes behind after the host slept. Every token its runner signed had already expired, GitHub answered with its generic
"registration has been deleted", and the runner stopped for good (`no retry needed`), its LaunchAgent loaded but not
running, for seven hours. The same install puts `ci-runner-keepalive` beside the others and loads the root LaunchDaemon
`com.ejcampbell.ci-runner-keepalive`, every 5 minutes and at load. Each run sets the clock from `time.apple.com` with
`sntp -sS`, then kickstarts each of the CI user's `actions.runner.*` LaunchAgents that launchd has loaded but is not
running, at most once every 15 minutes per runner. A runner stopped on purpose (`svc.sh stop` unloads it) is left
alone. It logs corrections of 5 seconds or more and each kickstart, to `/Library/Logs/ci-runner-keepalive.log`.

The MacBook also has one registered runner, `macbook-kidsports-1` in its `kidsports-ci` VM, with custom labels
`ios-simulator`, `ios-pool`, `ios-queue` and `macbook` (returned to `ios-pool` and `ios-queue` on 2026-12-31 after
upgrading to 6 vCPU / 16 GB RAM / 2 TB NVMe SSD / Xcode 27B52). It is registered by kid-sports-highlights' `scripts/ci-vm.sh`: a re-registration
(`config.sh --replace`) resets its labels. Run `scripts/simulator-listeners.sh` after one: it puts back `ios-simulator`,
`ios-pool`, `ios-queue`, `ios-fast` and `ios-audio` on exactly the runners its `MANAGED` list names for each (#1364). Its guest gets the same disk cleaner, runner
keepalive, test slots, coreaudiod check and microphone decision as the mini's VM from
`scripts/mac-vm-setup.sh kidsports-ci --lan mac --simulator-slots` (over `ssh mac`, below). That is the only mode the script accepts
for this VM: it reaches the VM through the MacBook's Tart with `TART_HOME=/Volumes/Scratch/.tart-kidsports`, and
creates, restarts or registers nothing there. Add `mini` to a job's labels to require the mini. The Default runner group allows five private repositories, `dolphin-labs`,
`dolphin-films`, `dolphin-maps`, `kid-sports-highlights` and `vail-ski-day`. A new repository needs access to the group before its labels can
match. An organization runner administrator can grant access with
`gh api -X PUT orgs/dolphin-labs-hq/actions/runner-groups/1/repositories/<repo-id>` and verify it with
`gh api orgs/dolphin-labs-hq/actions/runner-groups/1/repositories --jq '.repositories[].full_name'`.

**Family's TestFlight job (`dolphin-labs-hq/dolphin-labs`, `testflight-family.yml`).** It runs on the
mini's CI VM (`[self-hosted, macOS, gww-ios]`: `mini-3` or `mini-4`) and signs with that VM's build keychain, as GWW's
`testflight.yml` does. Its role, `dolphin-labs-family-testflight`
(`dolphin-labs-family-testflight.tf`), admits only that workflow on `main` in the `testflight-family`
environment. Terraform creates that environment, limited to `main`, with the variables
`FAMILY_TESTFLIGHT_ROLE_ARN`, `FAMILY_BUNDLE_ID`, `FAMILY_API` and `FAMILY_ZERO_URL`. The role's variable is not
named `AWS_TESTFLIGHT_ROLE_ARN`, because that name is GWW's repository variable. The environment holds no
secrets. The beta review contact is set in App Store Connect itself.

**Production's build of the same app** (`dolphin-labs-family-testflight-prod.tf`): the same workflow, asked for
`production`, in the environment `testflight-family-prod` with a role of its own and production's three addresses. It is
refused until `family_production_build` there says `"on"`, which is the owner's yes and a pull request of its own. From then on
staging is no longer built under Family's app id, and the next build on a phone is production's.

**Costume Party's internal TestFlight job (`testflight-costume.yml`).**
`dolphin-labs-costume-testflight.tf` creates the `dolphin-labs-costume-testflight`
role and `testflight-costume` environment in `dolphin-labs-hq/dolphin-labs`.
The environment permits only `main`. The role's OIDC trust also pins that branch,
this workflow, the environment, and the organization and repository IDs.

`costume_testflight_bundle_id` and `costume_testflight_spotify_client_id` default
to the shipped app's public identifiers: the bundle ID App Store Connect lists for
Dolphin Labs Costume Party, and the Spotify PKCE client ID (no secret) its
TestFlight archive of 2026-10-30 carries, the "Costume Party" app in the Spotify
Developer Dashboard. They are defaults in the file, not `terraform.tfvars`, because
applies run from a fresh worktree of `origin/main`, which never sees that ignored
file. Terraform checks for a dotted bundle ID and a 32-character alphanumeric client
ID; set one to `null` to leave its GitHub variable unset, and the workflow then
fails before building.

Terraform supplies `COSTUME_API` from Costume staging and
`COSTUME_TESTFLIGHT_ROLE_ARN` from the dedicated role. Verify all four variables
with `terraform output dolphin_labs_costume_testflight`. These identifiers are
plain GitHub environment variables and appear in Terraform plans and outputs;
keep their values and raw output out of git and public issues. The role reads
`games-worth-watching/app-store-connect` from AWS Secrets Manager; GitHub holds
no signing secret. Before dispatching the merged workflow from `main`, complete
the data cutover in dolphin-labs-hq/dolphin-labs#2503, confirm that the existing
App Store Connect key and CI signing setup cover the app's team, and check the
next build number against App Store Connect.

#### Agent builds on the physical mini

Use `ssh mini` from fcvm-arm as `ubuntu` or the Next.js `ejc3` container for new macOS CLI builds,
scripts, and Apple silicon compiler work. This uses the existing host login. Install or refresh its two
build slots with `scripts/mac-setup.sh mini` from either client. New SSH shells automatically queue
`swift build|test|run` and Xcode build actions through the same `mac-build` helper as the MacBook.
For other heavy commands use `mac-build COMMAND ...`. The host shares physical memory with both Tart
VMs. Limit SwiftPM to two build workers initially and inspect `mac-build --status` before a large build.

The CI VM shares the host's cores as well, so while a CI job runs in it only one host build starts at a time; with no
CI job, two. `mac-build` asks the VM itself (`tart exec`, about 5 seconds, only when a second build wants to start), and
no clear answer counts as a CI job. A build that runs already is never stopped, so a CI job can still start beside two.
`mac-setup.sh mini` writes the VM's name to `~/.config/mac-setup/ci-vm`; a Mac without that file has two slots.
On 2026-12-22 the mini reached a load of 487 with both slots taken, a simulator booted outside them and a CI job in
the VM, and a merge batch's simulator did not start within 5 minutes.

The same setup installs the iOS app toolchain on the host (`scripts/mac/ios-toolchain.zsh`: Node, pnpm,
XcodeGen, Ruby 3.3 and CocoaPods, each pinned, under `~/agent-tools`; `source ~/agent-tools/env.zsh`) and
writes the machine's `~/AGENTS.md` (`~/CLAUDE.md` links to it) from `scripts/mac/mini-AGENTS.md` and what is
on the machine: the toolchain, the attached iPhones and the development-signing keychains made for agents.
A LaunchAgent rewrites it hourly, so its device list stays current. It says how to sign a device build
here (the login keychain refuses SSH sessions), and that a real-device check is the agent's to run on the
attached phones (`devicectl` does not list App Store or TestFlight apps). After a merge that changes
`scripts/mac-setup.sh`, `scripts/mac/` or `scripts/claude-allow-bash-hook.*`, the PR watch re-runs `scripts/mac-setup.sh mini` on fcvm-arm (the
jumpbox has no route to the mini).

Give each task its own checkout and build products. To build an exact committed Swift package from a
Linux checkout, run the following in Bash. Copy any needed uncommitted inputs explicitly.

```bash
set -o pipefail
work=$(ssh mini 'mktemp -d "$HOME/agent-work/task.XXXXXXXX"') &&
git archive HEAD | ssh mini "tar -xf - -C '$work'" &&
ssh mini "cd '$work' && swift build --jobs 2"
```

Keep reusable work under that task directory, use its own DerivedData for Xcode, and return needed
artifacts before removing your task directory. The mini account defaults to its full Xcode at
`~/Applications/Xcode.app` for `swift test`, `xcodebuild`, and SDK selection. An explicit
`DEVELOPER_DIR` takes precedence. After installing or upgrading Xcode, rerun `scripts/mac-setup.sh mini` once its
components are installed (next section) and the owner has accepted its licence, if it has a new one. Until the new version passes those checks,
new SSH sessions use the system-selected Command Line Tools. Existing iOS CI and TestFlight workflows
have provisioned Xcode and signing in the runners. Jobs that require the mini also need its `mini`
runner label. Use the MacBook for work tied to its desktop, personal keychain, or attached device.

#### Xcode updates on the mini: `com.ejc3.xcode-setup`

The App Store updates `~/Applications/Xcode.app` by itself but does not install the components it ships. Until someone
does (`xcodebuild -runFirstLaunch`, as an administrator), `devicectl` waits for a password and no phone can be used. On
2026-12-14 that went unnoticed for a week (#1414). A root LaunchDaemon now does it, `scripts/mac/xcode-setup`: at boot, when
Xcode's `version.plist` or `Info.plist` changes, and every ten minutes, because launchd does miss changes. With nothing to do it
asks Xcode two questions, as the login user, and logs nothing.

From fcvm-arm, run the verifier and read the daemon’s latest state.

```bash
scripts/mac-setup.sh mini --xcode-setup verify
ssh mini 'cat /Library/com.ejc3.xcode-setup/state /Library/com.ejc3.xcode-setup/log'
```

**Install or update from a separate local administrator account at the mini's console.** Use an administrator account whose
home, shell startup files and private checkout of `ejc3/aws` are inaccessible to the shared build account, `ejcampbell`.
Both `ssh mini` and `ssh mini-lan` enter the shared account. The remote setup command refuses all privileged operations.
In the separate administrator's Terminal, run these commands from that checkout using the system Command Line Tools.

```bash
(
  set -e
  export PATH=/usr/bin:/bin:/usr/sbin:/sbin
  export DEVELOPER_DIR=/Library/Developer/CommandLineTools
  /usr/bin/git fetch origin main
  commit=$(/usr/bin/git rev-parse FETCH_HEAD)
  stage=$(/usr/bin/mktemp -d "$HOME/.xcode-setup.XXXXXXXX")
  trap '/bin/rm "$stage/xcode-setup"; /bin/rmdir "$stage"' EXIT
  /usr/bin/git show "$commit:scripts/mac/xcode-setup" > "$stage/xcode-setup"
  /usr/bin/sudo /usr/bin/env -i /usr/bin/perl "$stage/xcode-setup" install --commit "$commit" --user ejcampbell
)
```

The daemon and its records live in `/Library/com.ejc3.xcode-setup`. Its job definition lives in
`/Library/LaunchDaemons/com.ejc3.xcode-setup.plist`. Install the current daemon before using the licence command below. If it reports a pending licence,
read it and answer from the separate administrator account at the console.

```bash
/usr/bin/sudo /usr/bin/env -i TERM=xterm /usr/bin/perl /Library/com.ejc3.xcode-setup/xcode-setup licence --user ejcampbell
```

To uninstall the daemon, run this only when removal is intended.

```bash
/usr/bin/sudo /usr/bin/env -i /usr/bin/perl /Library/com.ejc3.xcode-setup/xcode-setup uninstall
```

Ordinary `scripts/mac-setup.sh mini` installs the user tools and reports when the daemon needs an administrator update.
The remote verification output comes through the shared login. A local administrator can independently run
`/usr/bin/env -i /usr/bin/perl /Library/com.ejc3.xcode-setup/xcode-setup verify` at the console.

- **A swapped bundle is never run as root.** The login user can write `~/Applications`, so checking the bundle there and
  then running it would leave a gap. The daemon copies the bundle into a folder only root can open (APFS clones: no extra
  space), and checks and runs only that copy: every file root's and writable by nobody else, and
  `codesign --verify --deep --strict` finding Apple's signature as `com.apple.dt.Xcode` over all of it. Moving Xcode to a
  root-owned folder instead would have broken the CI VM's mount, and `/Applications` is no better: administrators can write it.
  What is left: any genuine Apple Xcode passes, an older one included, and it installs only Apple's own packages. An
  Xcode unpacked from a `.xip` by the login user is refused, because its files are not root's. The login user can always
  keep the daemon waiting, by holding a build slot or a phone; that costs them only their own phones.
- **It never accepts a licence.** `-runFirstLaunch` would, so it runs only when `-license check` says the current one is
  already accepted. Otherwise the state is `licence`, and the owner uses the local licence command above to read it from the
  verified copy. `sudo xcodebuild -license` would run the login user's bundle as root.
- **It waits** for running builds and claimed phones, for up to 55 minutes at a time, then again ten minutes later at most. After an hour
  of waiting, new `mac-build` jobs let it go first, each for an hour at most. While the components install (30 minutes at most), new `mac-build` jobs
  and `mac-device` commands wait, and say so. No phone can be claimed while components are missing.
- **The states:** `ready`, `waiting`, `installing`, `licence`, `refused` and `failed` (both tried again after 6 hours, when
  the daemon is installed again, and a refused bundle also when Xcode is replaced), `unknown` (something did not answer) and `absent`. `mac-device --status` and
  `~/AGENTS.md` repeat it while components are missing.
- **`verify`** needs no password. It checks the owner and mode of each file and parent folder and the loaded job, and shows
  the test the daemon ran on itself, under launchd, when it was installed: a dry run, two made-up unsigned bundles it must
  refuse, and the real Xcode copied, verified and asked as root. Install again to repeat it. It stops short of
  `-runFirstLaunch`, which only a real update exercises.

**Rebuilding it**, from a Mac on the mini's LAN that has `ssh mini-lan` (below),
an Identity Center AdministratorAccess session (`aws sso login`) and `gh` signed in as an org admin of dolphin-labs-hq
(`admin:org` scope):

```sshconfig
Host mini-lan
    HostName EJs-Mac-Mini.local     # its Bonjour name: its LAN address has already changed once
    User ejcampbell
    IdentityFile ~/.ssh/to-mini     # authorized on the mini by hand at setup
    IdentitiesOnly yes
    HostKeyAlias mini-lan           # the host key is checked under this name, whatever the address
    StrictHostKeyChecking yes
```

```bash
scripts/mac-vm-setup.sh skevh --lan mini-lan                  # prints the guest's host key: pin it in mac-ssh-client.tf
scripts/mac-vm-setup.sh ci --lan mini-lan
scripts/mac-ssh-connector-setup.sh mini --lan mini-lan        # the host's connector and clients' keys
scripts/mac-ssh-connector-setup.sh skevh-mac --lan mini-lan   # inside the VM, through tart exec
scripts/mac-ssh-connector-setup.sh ci-mac --lan mini-lan
scripts/mac-vm-setup.sh ci --lan mini-lan --runners
```

The host's keys-only Remote Login drop-in needs sudo, which needs the mini's password: the connector script stops
and prints the one command to type at the mini. For the Xcode setup daemon, use the separate local administrator procedure above. Everything
else needs no password.

#### Mac mini: what bit during setup (2026-11-14)

Kept so the next machine goes faster.

- **Driving a Mac over Screen Sharing from an agent.** No desktop computer-use tools were in the session; Peekaboo's
  CLI (`~/.local/bin/peekaboo`, 4.9.5) did it. `peekaboo list` is gone in v4 (`peekaboo window list --app "Screen
  Sharing" --json` gives window ids). `peekaboo see` failed with "ScreenCaptureKit is quarantined";
  `screencapture -x -o -l <window_id> out.png` works.
- **Clicks went to the wrong app.** `peekaboo click` hits whatever is frontmost: the first clicks landed in the Claude
  app, not the mini. Bring Screen Sharing forward first (`osascript -e 'tell application "Screen Sharing" to activate'`;
  `peekaboo app switch` refuses without consent, and System Events' AXRaise needs assistive access), then
  `peekaboo click --foreground --global --at X,Y`, where X,Y is the window's origin plus the screenshot's pixel
  position halved (Retina).
- **`peekaboo type` reports "did not return an accepted outcome" even when the text arrived.** Check with a screenshot.
- **Shift does not survive Screen Sharing.** Typed into the mini, `~` arrived as a backtick, `&&` as `77`, `>>` as
  `..`, capitals as lower case. Type only unshifted characters: the mini's key went in as `curl -so k.sh
  <this Mac's LAN address>/k.sh; sh k.sh`, served for a minute by `python3 -m http.server 80 --bind 0.0.0.0` (port 80
  on one address needs root on macOS; on 0.0.0.0 it does not).
- **Turning on Remote Login also turned on "Allow full disk access for remote users".** Left on: the VMs and their
  launchd agents are managed over SSH.
- **The README was stale about the MacBook.** Its `ejc3` and `skevh` VMs no longer existed (`tart list` showed only
  `gww-ci`, plus `kidsports-ci` under `TART_HOME=/Volumes/Scratch/.tart-kidsports`); those two CI VMs come from
  `ci-vm.sh` in dolphin-labs and kid-sports-highlights. The `ejc3` VM's routes in `mac-vms.tf`, with no VM behind
  them, were removed on 2026-11-15.
- **Checking the change on a Mac.** Homebrew's Terraform is 1.5.7 and cannot parse this configuration (`ephemeral`,
  `removed`, `import` with `for_each`); 1.10.3 can, but the `ejc3/cloudflare` provider fork has no `darwin_arm64`
  build, so `terraform validate` runs only on Linux (CI's `drift.yml`). `scripts/test-mac-ssh-client.py` fails ten
  installer tests on macOS on `main` too: the installer uses GNU `sed -i`.
- **The mini's LAN address changed under a running session.** It first answered on the address of a USB Ethernet
  adapter; when that adapter moved to another machine, the other machine kept that address and the mini came back on
  another one. ssh refused the new key at the old address ("REMOTE HOST IDENTIFICATION HAS CHANGED"), which is how it
  was caught, and the Xcode copy running at the time stopped part-way. Reach the mini by its Bonjour name with a
  `HostKeyAlias` (above), and check a long copy's exit status: zsh has no `PIPESTATUS`, so
  `cmd | tee log; echo ${PIPESTATUS[0]}` prints nothing.
- **Every clone of the base image has the same SSH host keys.** ghcr.io/cirruslabs/macos-tahoe-base ships them baked
  in (dated 2026-08-18), private halves included, so `skevh` and `ci` came up with identical keys and anyone with the
  public image holds them: pinning one would identify nothing. `mac-vm-setup.sh` now makes each guest its own once
  (`ssh-keygen -A`, marker `/etc/ssh/.host-keys-made-by-mac-vm-setup`). The MacBook's `gww-ci` and `kidsports-ci`
  were cloned from the same image and were not changed.
- **A fresh Mac has no `python3`**: only Apple's stub, which pops the developer-tools installer on the Mac's screen
  instead of running. `mac-vm-setup.sh` checks for a VM with `tart get`.
- **Growing a guest's disk can fail while it is still booting**, and `set -e` then ended the first run with no message.
  It now says so; running the script again finishes it (the disk went from 41 to 93 GB on skevh).
- **`gh auth refresh` in a terminal tab stopped at "Authenticate Git with your GitHub credentials? (Y/n)"**, which an
  agent cannot answer there. `GH_PROMPT_DISABLED=1 gh auth refresh ...` skips the prompt and prints the device code.
  Approving it in the browser can first offer single sign-on for another org the account belongs to: "Continue"
  skips it.
- **The runners registered but could serve nothing at first**: the org's Default runner group lists repositories
  ("selected") and its list was empty (above).
- **The MacBook's AWS SSO session had expired**: `aws sso login` before the `--lan` installs, which read the
  administration-only connector tokens.
- **The base image download is slow**: 27.3 GB compressed from ghcr.io at about 1% a minute. Start `tart pull` first.
- **The connector script read fcvm-arm's client key over ssh with the jumpbox's `fcvm-ec2` key**, which the MacBook
  does not have: its only key to fcvm-arm is a security key, and the call sat waiting for a touch. Every client's key
  is now read through Run Command, as the nextjs-ct ones already were, so a `--lan` run needs only the admin AWS session
  and no ssh to fcvm-arm.
- **The first `ssh skevh-mac` from Steve's container after an idle hour failed with `NoCredentials`** in the Access
  proxy; every retry connected. `nextjs-ct-imds` issued an expired session on request, an `aws sts assume-role` run
  of over a second, and the CLI waits one second, once: it hung up (the broker logged `BrokenPipeError`) and the next
  call found the session cached. Any member's first AWS call after an idle hour could fail the same way. The broker now
  issues every container's session at start and renews it in the background before a request would have to.
- **Running `scripts/test-mac-ssh-client.py` on the MacBook took `ssh mac` down** (Cloudflare 1033 for the fcvm agents
  until it was noticed). The connector's reload runs detached; in the test it outlived its temp dir, so its bare
  `launchctl` fell through to the real one and booted out the real `com.ejcampbell.macbook-ssh.cloudflared`. The test
  now pins `launchctl` to its stub. If it happens again: `launchctl bootstrap gui/$(id -u)
  ~/Library/LaunchAgents/com.ejcampbell.macbook-ssh.cloudflared.plist`.

## Google Antigravity CLI

`agy` is installed in `~/.local/bin` for `ubuntu` on both jumpboxes and both metal
boxes, and in the `ejc3`, `colton`, `connor` and `colin` Next.js containers. The Mac setup installs it for
`mac`, `air`, `mini`, `colton-mac` and `colin-mac`. Run `agy --version` in the account that will use it.
While fcvm-arm is running it checks those five Macs hourly through their existing SSH routes, so a sleeping
laptop can receive the install when it wakes. Each account manages its Google sign-in separately. The CLI
updates itself on use.

The operator installs the reviewed model guide manually on both administration hosts. The other selected
accounts receive it through provisioning. Codex and Claude use their global instruction files even when a
repository has its own root. Antigravity reads its own global rule in `~/.gemini/config/rules/`.

On first installation in a development profile with no CLI settings file, the installer creates
`~/.gemini/antigravity-cli/settings.json` with `toolPermission` set to `always-proceed`. A normal `agy` session then runs
tools without an approval prompt, subject to the account's ask and deny rules. Choose another
Tool Permission in `/config` to change it. Later installs preserve that choice. On an administration
host, set the preference in the account directly after reviewing it.

## Start a Codex session

Codex is installed per Unix account on the metal boxes, `jumpbox-2`, and `nextjs-dev`.
Authentication is deliberately not stored in Terraform. On a fresh account, SSH in as the
person who will own the sessions and complete the one-time logins. That person needs
Codex access in their ChatGPT account/workspace, the current ChatGPT app with Remote
available, and device-code login enabled by either their account or workspace admin.

```bash
codex --version
codex login --device-auth
codex login status

gh auth login
gh auth setup-git
```

Device authentication prints a URL and one-time code for a browser or phone. Use the same
ChatGPT account and workspace that will open the remote session. Device-code login may
first need to be enabled in the account's ChatGPT security settings or by its workspace
administrator. `~/.codex/auth.json` is a persistent credential: never copy it between
users, print it, or commit it. See the official
[Codex authentication guide](https://learn.chatgpt.com/docs/auth).

GitHub authentication is separate from Codex. The metal boxes have a limited PAT fallback
for a brand-new bootstrap, but each person should run `gh auth login` for their own
identity. On `nextjs-dev`, log in as `colton`, `connor`, `ejc3`, or `skevh` rather than sharing
credentials, then also run:

```bash
vercel login
claude login
```

Claude login is also personal and persistent on each metal box. After the first login,
start the already-enabled boot service once if the machine is currently running:

```bash
claude login
claude auth status
sudo systemctl start fcvm-claude-rc.service
systemctl status fcvm-claude-rc.service --no-pager
```

The service checks `claude auth status` on every boot and skips cleanly if the login is
missing or expired. To seed a new repository, open it once with
`t-claude --remote-control`; a host-local marker makes subsequent boots include it while
it remains recent. All metal repositories share one tmux server and one aggregate service,
so do not restart or stop this service just to refresh one repository: that can end every
managed and interactive `t-claude` session on the host. Check the most recent aggregate
result with `cat ~/.local/state/fcvm-claude/last-start`.

Refresh the generated instructions that seed app-created Codex sessions:

```bash
# ubuntu on a metal box or jumpbox-2
sudo codex-agents-refresh

# a personal account on nextjs-dev
sudo kid-agents-refresh "$USER"
```

The first command inventories the repositories under `/home/ubuntu`. The second points a
kids' session at that user's published project and explains that its `ndev` service is
already running. Both write `~/Documents/Codex/AGENTS.md`.

Enable remote control only after `codex login` succeeds:

```bash
sudo systemctl enable --now "codex-rc@$USER.service"
systemctl status "codex-rc@$USER.service" --no-pager
codex remote-control start --json
```

When the launcher opens a repository in Codex, it runs the automated welcome message
read-only and restores the account and project's configured permissions for your first turn.
Continuing the same thread preserves its history.

Open Remote in ChatGPT while signed in to that same account and workspace. If it asks for
a manual pairing code, generate one with:

```bash
codex remote-control pair
```

The command creates a short-lived code; see the official
[remote-control CLI reference](https://learn.chatgpt.com/docs/developer-commands?surface=cli#cli-codex-remote-control).
Remote control is currently marked experimental upstream.

A phone-created task starts in
`~/Documents/Codex/<date>/<task>/`, which is an empty scratch directory, not a checkout.
The generated parent `AGENTS.md` tells Codex where the real repositories are. Name the
repository in the first prompt; if no repository is named, the agent should ask instead
of editing the scratch directory. For a terminal session that should start in this
repository directly:

```bash
cd ~/aws
codex
```

The ChatGPT client sends the approval and sandbox mode for each remote thread, and those
settings override `~/.codex/config.toml`. Enable the Remote setting called dangerous mode
only when full host access is intended. These EC2 development machines are designed as
the external isolation boundary; the generated config supplies their real project roots
when the app selects workspace-write mode.

Once enabled, `codex-rc@` returns on every boot. Machine convergence also enables it when
it sees an existing login. `nextjs-dev` refreshes the seed files, updates
Codex/Claude/Vercel, and restarts enabled agent services nightly. Codex, GitHub, Vercel,
and Claude remain four independent logins.

## Firecracker development

The two metal boxes are the main `fcvm` workstations:

- ARM64 uses `m8gd.metal-24xl`; x86 uses `c5d.metal`.
- Both are persistent Spot instances with `stop` interruption behavior and static EIPs.
- Their EBS roots survive a normal stop/start: 1,000 GiB on ARM and 300 GiB on x86.
- Instance-store NVMe is for VM images, build output, caches, and temporary Btrfs data.
  It is erased by a stop, Spot interruption, or host loss.
- ARM nested virtualization requires the custom fcvm kernel and patch set documented in
  `AGENTS.md`; `uname -r` reports `<version>-fcvm-<build-sha>` on a correctly installed
  host.
- An hourly Lambda queries a 12-hour range of five-minute peak CPU points. Any returned
  point at or above 5% keeps the instance running; otherwise it stops the instance and
  sends an SNS notification.

Terraform manages the configuration of a stopped metal box, but an `aws_instance` resource
does not itself wake an already-stopped instance. Unlike `io-box`, ARM and x86 currently
have no `aws_ec2_instance_state` wake resource. A normal plan/apply therefore will not wake
them. Do not hide a mutating AWS CLI call in a script: either obtain explicit authorization
for the break-glass start procedure in `AGENTS.md`, or add and review a Terraform-modeled
lifecycle first. Persistent Spot can start only after its request reaches
`disabled / instance-stopped-by-user`.

The idle check is a cost-saving heuristic, not proof of 12 uninterrupted idle hours. The
current Lambda accepts 12 returned CPU datapoints even though a complete 12-hour,
five-minute series contains about 144; missing metric periods can therefore count as idle.

## Shared high-speed I/O

`io-box` exports its local 1.25 TB NVMe disk as private NFSv4.2. ARM, x86, Next.js, and
new parallel boxes receive a bounded soft automount:

```text
/mnt/io -> 172.31.48.10:/  (the server's `/srv/io` export)
```

Use it for bulk scratch, caches, and reproducible artifacts. Do not put the only copy of
source or results there: every stop creates a new empty filesystem. Clients idle-unmount
after ten minutes so a stopped server does not block boot or hang a shell indefinitely.

NFS (2049) is admitted only from the subnets its clients live in,
`local.io_box_nfs_client_cidrs` in `io-box.tf`: the dev fleet's `10.0.1.0/24` and `10.0.2.0/24`,
and the parallel boxes' `172.31.48.0/20` in us-west-2d. It is never a whole VPC: a security
group cannot be referenced across the inter-region peer, so the source CIDR is the only
filter. A new NFS client in another subnet needs that subnet added there
(`scripts/test-io-box-nfs.py` fails until it is). The export line in `/etc/exports.d` is
rendered from the same list by an SSM association (`io_box_exports`) that runs whenever the box is up, because
`user_data` is ignored after creation: the server and the security group cannot disagree.

The I/O watchdog queries CPU, disk bytes, and network bytes over the same intended 12-hour
window. A returned five-minute point with CPU at least 5%, disk I/O at least 1 MiB, or
network I/O at least 64 MiB keeps it up. Missing I/O series currently count as zero, so
this is also a heuristic rather than a continuity guarantee. Wake it through the modeled
Terraform state resource:

```bash
terraform apply -target=aws_ec2_instance_state.io_box
```

A normal full `terraform apply` also reconciles that resource to `running`; the target is
just the narrow wake command. The root EBS volume survives the stop; `/mnt/io` data does
not.

## On-demand parallel compute

For an EC2 Mac, start with `pbox mac status` and `pbox mac quote`. See the
[Mac lease and workspace instructions](#temporary-ec2-mac-builds-macpbox).

Eight independent boxes (`parallel-box`, `parallel-box-2` .. `parallel-box-8`), each with its own
persistent work volume (300 GB for box 1, 100 GB for the others), so eight jobs can run at once.
From ARM or x86:

```bash
pbox flavors               # the menu: vCPU, memory, local disk, what each is for, rough price
pbox status                # every box, with the flavor each runs as
pbox up compute-48         # launch box 1 as a flavor (required), then connect
pbox up 3 memory-96        # launch box 3 (independent volume and lifecycle; 1-8)
pbox capacity 3 kvm-64     # score Spot locations for a 64-core KVM host without launching
pbox up 3 kvm-64 --regions us-east-1,us-west-2  # try home first, then these regions with disposable storage
pbox up 3 kvm-96 --local-nvme   # require disposable local NVMe for a KVM workload
pbox up 3 kvm-192 --local-nvme  # the same on 192 vCPU
pbox up 3 kvm-amd-96   # bare metal AMD EPYC, x86_64 (below)
pbox up 3 kvm-nested-2  # /dev/kvm in a 2 vCPU x86_64 VM, not bare metal (below)
pbox up 3 kvm-96 --local-nvme --min-memory 384  # of those, only the types with at least 384 GiB
pbox up 3 kvm-192 --open   # the same, open to the internet with a public IPv6 /80 for fcvm VMs (below)
pbox up 3 kvm-gpu-96 --on-demand   # buy this one launch on-demand, not spot (about 3x the price; below)

pbox up 3 kvm-gpu-96 --lease 3h   # not terminated for idleness for 3 hours (30m to 12h; below)
pbox ssh [N]
pbox down [N] --instance i-...   # terminate that instance; keep that box's /mnt/work (the id is required)
```

**`/mnt/work` is cleaned hourly and after boot** (`pbox-work-clean.tf`, `scripts/pbox-work-clean.py`). Build caches
(`node_modules`, `.next`, `.open-next`, `__pycache__`, `.venv`, pnpm and npm caches, a Cargo `target` or anything with
a `CACHEDIR.TAG`) go after 2 days unused, top-level task directories (`/mnt/work/*`) after 7, and while the volume is
over 85% full the oldest idle task directories go until it is under 70%. A directory with a process in it (cwd, open
file, mapping, loop device, bind mount), anything changed in the last 24 hours, or anything with a `.pbox-keep` file
anywhere inside it is never touched. **Put a `.pbox-keep` in any directory you need for longer than 7 days**
(`touch /mnt/work/<dir>/.pbox-keep`). Each run's removals and freed bytes are in the journal (`journalctl -u
pbox-work-clean`) and its summary in `/mnt/work/.pbox-clean.log`; `sudo pbox-work-clean` (no `--apply`) lists what
the next run would remove.

`up` needs a flavor (`pbox-flavors.tf`), and with none it prints the menu and launches nothing. A flavor is a shape and
a size: `compute` (2 GiB per vCPU, CPU-bound work), `general` (4 GiB), `memory` (8 GiB, memory-bound work), `storage`
(8 GiB plus local NVMe at `/mnt/nvme`, gone with the box: local-disk-bound work), each in 32, 48, 96 and 192 vCPU, and
`kvm-64`, `kvm-96` and `kvm-192` (bare metal with `/dev/kvm` and IPv6 forwarding on, slow to boot, the owner's slots
only). `kvm-nested-2` is a VM with `/dev/kvm` (below). Pick the smallest that fits the work: a smaller box costs less and finds Spot capacity more often.

For a single VM or a test lane, `kvm-64` tries `c7g.metal` (128 GiB), `m7g.metal` (256 GiB), then
`r7g.metal` (512 GiB). All three use Graviton3 and EBS scratch. The fifth candidate for `kvm-96`, `r8g.metal-24xl`, also uses EBS
and has 768 GiB of RAM. CPU KVM launches try the home AZ first, where the slot keeps its persistent `/mnt/work`.
Pass `--fallback` to try all configured fallback regions, or `--regions` to limit that search. A fallback box gets a
fresh `/mnt/work` that is deleted with the box. Copy results out before termination.

Use `--local-nvme` with `pbox up N kvm-96` or `pbox up N kvm-192` when a workload needs both KVM and disposable local
disks. With kvm-96 the flag tries only `c8gd.metal-24xl` and `m8gd.metal-24xl`; with kvm-192 only `c8gd.metal-48xl`,
`c9gd.metal-48xl` and `m8gd.metal-48xl` (six, three and six instance-store disks, 11,400 GB in all, made one RAID0 at
`/mnt/nvme`). It refuses an occupied slot with another instance type and leaves that box alone. `pbox capacity N
kvm-96 --local-nvme` (or kvm-192) checks those same candidates.

Add `--min-memory GIB` when the job's measured peak does not fit the flavor's smallest type: of the local NVMe types it
tries only those with at least that much memory (`kvm-96`: `c8gd.metal-24xl` has 192 GiB and `m8gd.metal-24xl` 384;
`kvm-192`: 384, 384 and 768). `pbox up N kvm-96 --local-nvme --min-memory 384` tries `m8gd.metal-24xl` alone. A floor no
type meets launches nothing, and an occupied slot with a smaller type is left alone, as above.

`kvm-nvme-64` tries `c6gd.metal` (128 GiB), `m6gd.metal` (256 GiB) and `m7gd.metal` (256 GiB): older-generation
64-vCPU Graviton bare metal with 3.8 TB of local NVMe, for ARM generation comparisons. All three are offered in
us-east-2a/b/c (checked 2027-01-01).

`kvm-net-96` is a `c8gn.metal-24xl`: 96 vCPU, 192 GiB and 300 Gbit/s of network, where the `kvm-96` types have 40. Use it
only for work bound by the network, such as starting VMs whose snapshots are in S3.

`kvm-amd-96` is a `c8a.metal-24xl` (AMD EPYC, x86_64, 96 vCPU, 192 GiB, EBS only), then an `m8a.metal-24xl` (384 GiB):
about $1.77/hr spot in us-east-2c and $5.17 on-demand for the c8a ($5.84 for the m8a, checked 2026-12-27). Use it to run
or measure KVM on AMD, or on x86 without a GPU. us-east-2, us-east-1 and us-west-2 offer both types; us-west-1 offers
neither. Its spot placement score in the home AZ was 1 of 10 when added, so expect to need `--fallback`. Like
`kvm-gpu-96` below, it launches with the x86_64 build of the image; it has no GPU step and does not reboot.

`kvm-nested-2` gives `/dev/kvm` in an ordinary 2 vCPU x86_64 VM, for work that needs KVM but not bare metal. It tries
`c8i.large`, `m8i.large`, `c8i-flex.large`, then `m8i-flex.large` (4 or 8 GiB), EBS only, with the x86_64 image and
`--cpu-options NestedVirtualization=enabled`. No reboot, and the owner's slots only. The launching machine needs AWS CLI
2.33.21 or later; an older one launches nothing and says so. Spot in us-east-2c was about $0.04 to $0.05/hr; us-east-2,
us-east-1, us-west-2 and us-west-1 offer all four (checked 2027-01-02). Do not compare timings with bare metal: every
guest here is a nested one.

`kvm-gpu-64` is a `g5g.metal` (Graviton2, 64 vCPU, 128 GiB, two NVIDIA T4G) for GPU passthrough into fcvm microVMs:
`/dev/kvm`, the SMMU on, `vfio-pci` loaded at boot, and every NVIDIA function bound to `vfio-pci` by a persistent
`driverctl` override (no NVIDIA driver on the host). `ubuntu` may open `/dev/vfio/*` (group `kvm`) and has an unlimited
memlock, so a rootless fcvm can use them; `/etc/pbox-gpu` lists each GPU and its IOMMU group, and `up` fails unless every
one is on `vfio-pci`. us-east-2 does not offer the type, so it launches at a fallback site with a fresh work volume. A GPU
flavor implies `--fallback`: home first, then every fallback region that offers the type (us-east-1 and us-west-2 for
this one), best spot placement score first:

```bash
pbox up 3 kvm-gpu-64
```

When a region refuses on a quota, `pbox` names the limit (`MaxSpotInstanceCountExceeded` and the spot vCPU quota code,
`VcpuLimitExceeded` and the on-demand one, or `InstanceLimitExceeded`) with its value, first cancels any spot request in
that region still open or active after its instance is gone (they count against the spot quota for up to half an hour
after a terminate) and retries once, then moves on to the next region.

`kvm-gpu-96` is a `g4dn.metal` (x86_64 Intel, 96 vCPU, 384 GiB, eight NVIDIA T4, 1.8 TB of local NVMe at `/mnt/nvme`, about
$4/hr spot) set up the same way. us-east-2c offers it, so `pbox up 3 kvm-gpu-96` launches at home on the persistent work
volume. It is x86, as `kvm-amd-96` and `kvm-nested` are: the launch templates boot arm64 Ubuntu, so `pbox` passes the x86_64 build of the same image
with `--image-id` (`var.parallel_box_ami_ohio_x86` at home, each fallback site's by name, published in
`/infra/parallel-box`; IAM allows each by exact ARN). Its first boot puts `intel_iommu=on iommu=pt` in a GRUB drop-in and
reboots once, and `up` waits through that reboot before checking the GPUs.

Both GPU flavors count against the "All G and VT Spot Instance Requests" quota (`L-3819A6DF`) where they launch:
`pbox-flavors.tf` requests 96 vCPU (one box of the largest GPU flavor) in us-east-2, us-west-2 and us-east-1 at apply when the current
quota is lower. The launcher tries the flavor's types in
turn in the availability zone of the persistent work volumes, and IAM allows exactly the flavors' types. One shared
watchdog checks every five minutes and terminates any box after 30 minutes below 5% CPU with no disk or network
activity (512 MiB of EBS or instance-store reads or writes, or 64 MiB of network, in any five minutes keeps it).

`pbox up N FLAVOR --on-demand` buys that one launch on-demand; every other launch stays spot. Use it for work a spot
reclaim would lose, or when spot capacity for the type is short, as it often is for the bare-metal GPU types. It costs about
3x spot: `up` prints each type's on-demand list price (`kvm-gpu-96`, a `g4dn.metal`, is about $7.82/hr on-demand in us-east-2
against about $4 spot). It counts against the region's on-demand vCPU quota, "Running On-Demand G and VT instances"
(`L-DB2E81BA`) for the GPU flavors and "Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances" (`L-1216C47A`) for
the rest, not the spot quota; `up` names it with its value, and a `VcpuLimitExceeded` refusal moves on to the next type or
region. The box launches from its own on-demand launch template (`parallel-box-3-ondemand`; `parallel-box-fallback-ondemand`
at a fallback site), which Terraform makes from the same definition as the spot one, without spot options. `pbox status`
shows it as ON-DEMAND, and the idle watchdog terminates it after 30 idle minutes like a spot box. It works with `--fallback`,
`--regions`, `--open` and the GPU flavors; it is refused for other commands and for a member's pbox, whose grant allows spot
only. `parallel_box_spot = false` still switches every launch to on-demand at once, with an apply.

Interactive and GPU work has idle stretches: between a finished setup and the next test, or while a failed test is read.
`pbox up N FLAVOR --lease DURATION` (`90m`, `2h`, `1h30m`; 30 minutes to 12 hours) tags the box `PboxLeaseUntil` with the
lease's end, and the watchdog does not terminate it for idleness until then; after that the normal rule applies. The
watchdog ends any lease at 12 hours from launch, whatever the tag says. **A leased box costs money for the whole lease**,
busy or not: a `kvm-gpu-96` is about $4/hr spot, so a 12-hour lease is about $50. `pbox status` shows
`lease: until HH:MM UTC (Xh Ym left)` or `lease: ended`. The lease is set at launch only; a running box keeps what it has
(`pbox down N --instance ID --force`, then `up` again with `--lease`). Members' boxes take no lease.

Several jobs share the eight slots, and a slot can hold a different instance minutes after a script looked it up. `pbox up`
ends with `launched box=N ... id=i-...` (with ` failed=<reason>` and exit 1 when the box was launched but did not come up),
so scripts carry that id and use `pbox ip|ssh|down N --instance i-...`, which refuse when the slot holds another instance;
they never re-resolve a slot by name. `pbox down` requires the id (#1077): `pbox down N` alone prints what the slot holds
(instance, launch time, `PboxLaunchedBy`, owner, lease) and terminates nothing, because on 2026-11-25 another session's
`pbox down N` ended a leased, busy box. `down` also refuses a leased box whose lease has not ended unless `--force`, except for the box's own owner naming the instance.

Every owner's launch is tagged `PboxOwner`: `--owner TOKEN`, else `PBOX_OWNER`, else the host plus this Claude session
(`CLAUDE_CODE_SESSION_ID`). `ip`, `ssh`, `down`, and an `up` that finds the slot running, refuse a box another token owns
unless `--force-other-owner`, so one session's command cannot end, reuse or attach to another's box. A box from before
the tag is anyone's. To share boxes across sessions (a watcher in another process), set the same `PBOX_OWNER` in each. A caller with no `CLAUDE_CODE_SESSION_ID` (cron, systemd, Codex, a plain shell) gets the host name as its owner, so it
should set `PBOX_OWNER` to share boxes with a session.
`pbox status` shows the owner beside the lease. A member's box carries no owner tag and a member's `pbox down` needs no id.

Use only `pbox` (or `scripts/parallel-box.sh`, which is the same script) for this
lifecycle. Terraform owns the durable half -- work volumes, security groups, key pair and
one launch template per box -- while the instances themselves are deliberately not in state.
That removes the old hazard entirely: an unrelated full apply can no longer propose
terminating a box in the middle of a live job.

### A box open to the internet, with public IPv6 for fcvm VMs

```bash
pbox up 3 kvm-192 --open   # prints:  ipv6:  <prefix>/80 (fcvm --network routed --ipv6-prefix <prefix>/80)
pbox ssh 3
sudo fcvm podman run --name web --network routed --ipv6-prefix <prefix>/80 nginx:alpine
```

`--open` gives the box a second security group, `parallel-box-open` (`ohio-pbox.tf`), that lets every protocol and port in
from `0.0.0.0/0` and `::/0`, and asks EC2 for one delegated IPv6 /80 on its primary interface. fcvm's routed mode gives each
VM an address in that /80, so each VM can be reached from the internet on its own public IPv6. **Everything is exposed, not
only the VMs**: the group applies to the box's own public IPv4 and IPv6 addresses, so any port anything on the box listens on
is reachable by anyone. A plain `pbox up` never attaches the group. `up` prints the /80 and adds `ipv6_prefix=<the /80>` to
its last line; `pbox status` shows it while the box runs.

`--open` launches only in the home AZ: the fallback sites' VPCs have no IPv6, so it is refused with `--fallback` and
`--regions` (and when home has no capacity, exits 3 without offering them). It is refused for every command but `up`, and
for a member's pbox. A box already running without it is kept as it is: `pbox down N --instance ID`, then `pbox up N FLAVOR --open`.

## On-demand GPU box

Small NVIDIA instances for measuring browser games on real graphics hardware; every dev
box renders WebGL in software. There are four independent slots, so four GPU jobs can run
at once. Slot 1 is `gpu-box` and is what every command means without a slot; slot N (2-4) is
`gpu-box-N`. From `nextjs-dev`:

```bash
gbox up [N]       # launch slot N from its launch template: tries g4dn.xlarge, g5.xlarge,
                  # g6.xlarge, g4dn.2xlarge in each us-west-2 AZ until one has capacity
gbox status [N]   # type, GPU, and its on-box shutdown timer
gbox status all   # every slot
gbox ssh [N]
gbox ip [N]
gbox down [N]     # terminate that slot only; nothing on it persists
```

Each slot has its own launch template of the same name, which writes the slot's `Name` tag, so
`gbox` never tags anything itself. Terraform owns the four launch templates, the security group (SSH in from `nextjs-dev`'s Elastic
IP only; out only to web, DNS and NTP, so the box cannot reach the fleet's NFS scratch) and the
tag-scoped managed policy `gpu-box-control` on `nextjs-dev-role`; the instance is never in
state. The grant launches only these templates, only those four types, only the template's root
disk shape, and only terminates the four tagged slots. Each costs money only while it runs: the
parallel-box watchdog terminates it after 30 minutes below 5% CPU (and without disk or network activity) and at `gpu_box_max_hours`
(4) from launch, and the box arms its own shutdown timer as a backup. All slots share the
us-west-2 "Running On-Demand G and VT instances" quota (`L-DB2E81BA`): four `g4dn.xlarge`
need 16 vCPUs, and 32 covers four of the largest type (`g4dn.2xlarge`).

`gbox up native` is the owner's disposable factory-tile diagnostic: stock Canonical Ubuntu
24.04 on exactly `g4dn.xlarge`, with no fallback type or instance profile. It applies security
updates, reboots, runs the pinned public fcvm tile preparation (NVIDIA 580.196.07, Podman
4.9.3), then reboots again before publishing its ready marker. It has the same SSH-only
security group and dev-hop public key, and carries no AWS or personal credentials. An
absolute on-box timer survives both reboots and ends it 30 minutes from launch; the
independent watchdog enforces the same age and removes duplicate native slots. Use
`gbox ssh native`, copy diagnostics out, then `gbox down native`; nothing persists.

## Temporary EBS for agents

Permanent fleet infrastructure remains Terraform-managed. As a deliberate runtime
exception, development boxes have a narrow IAM policy for temporary working volumes:

- region must be `us-west-1` or `us-west-2`;
- volume type must be encrypted `gp3`;
- creation must include the tag `DevEBS=true`;
- attach/detach is allowed only between tagged volumes and tagged dev instances;
- deletion is allowed only for tagged volumes.

EBS volumes are availability-zone scoped. An agent must create the volume in the same AZ
as its target instance, mount it safely by volume ID rather than a guessed NVMe name, and
delete it when no longer needed. This permission does not make `/mnt/io` persistent.

## Kids' Next.js environment

`nextjs-dev` hosts separate Unix, GitHub, Vercel, Claude, and Codex identities for Colton
and Connor. It is intentionally on-demand after repeated Spot reclamations made the URLs
unavailable.

Inside a project:

```bash
ndev
```

`ndev` derives a stable port, registers the hostname, and enables a systemd service.
`cloudflared` dials out to Cloudflare, so there are no inbound web ports and `next dev`
remains bound to `127.0.0.1`.

**Deleting a checkout unpublishes it.** `ndev@<label>` has an `ExecCondition` that skips
the start when the published directory is gone, leaving the unit inactive instead of
restarting it. `ndev-prune` (root) then removes every project whose directory no longer
exists: it disables the unit, deletes its env file and drop-in, and drops every registry row
that carries its hostname or its directory (so a pinned alias in the other zone goes too),
then rebuilds each affected zone, restarting a tunnel only if its config changed. A project
whose directory still exists is never touched, and a pinned route whose directory is gone is
not re-added at boot. `ndev-register`, `ndev-prune` and the setup script's registry writes
share one lock (`/var/lib/ndev/.lock`). If a zone's rebuild or restart fails, prune keeps
that project's records and retries the zone on its next run; if the directory has come back
by then, the project is published again. It runs on every setup run, in `setup-sync` before
the health check, and nightly from `ndev-prune.timer`; `sudo ndev-prune` runs it
immediately. DNS needs nothing because each zone has a single wildcard record.

**Hourly worktree cleanup.** At 30 minutes past each UTC hour, `nextjs-worktree-prune.timer` retires
finished linked Git worktrees of the host's `ubuntu` account and of every running account container, at
most 20 per account per run, oldest first. It does this on every run, so the disk does not have to fill first.

*Nothing goes until a person says so.* `nextjs_worktree_removals_approved` in `nextjs-worktree-prune.tf` is `"no"`.
While it is, the job watches and lists, and never moves or deletes anything: no worktree, no build output, no archive.
Every run writes the list by name in each account, `~/.local/share/worktree-archive/next.txt`: `go` for what would go
next, `wait` for what it still has to watch for 7 days. Set it to `"yes"` only when the owner has read the lists and
agreed. Set back to `"no"`, it stops again, and what is being held then stays held until it is `restore`d.

*What it takes.* A worktree goes only when all of this is true. Anything unknown, unreadable or changing keeps it.

- **Published.** `HEAD` is reachable from a branch or pull request head that GitHub lists when asked
  (`git ls-remote`, which costs no API budget; never a local ref). A squash-merged or closed pull request
  counts, because GitHub keeps its head. No open pull request has its branch or its commit, so an agent
  waiting on a merge queue keeps its worktree until the pull request closes. It is not on the default branch,
  and its origin is not a fork, a shallow clone or a partial one.
- **Nothing unsaved.** No staged, unstaged, untracked or hidden change; no stash made from it; no unfinished
  merge, rebase or bisect; no lock, submodule, or ref or configuration of its own. `git status` says so, and so
  does a comparison of every file with the commit that uses no Git setting or filter.
- **Unused for 7 days.** Its reflog, its `HEAD` commit and every file in it are older than that. File change
  times count as well as modification times. The clock is compared with GitHub's first.
- **Watched, and quiet, for those 7 days.** Every hourly run notes in `.quiet.json`, beside the archives, since when it has
  seen no process in each worktree. A reboot ends every agent's process at once, so an empty process table proves
  nothing: a worktree goes only after the whole idle time has been watched without one. A process seen in it, a host
  process in the account's home, a look that failed, or an hour without a look starts the time again; a restart that fails is noted in `/var/lib/nextjs-worktree-prune` and owed to the next run. A newly installed job therefore removes nothing for its first 7 days.
- **Claimed by nobody.** No process works in it, runs or maps a file from it, has a file or socket of its open, sees
  it through another mount, or names it on its command line or in its environment. No published site, cron job, user
  service, shell setting, script in `~/.local/bin`, or link (in the home, in a tool's folder, or within four levels of
  another checkout's top) leads to it. It is not marked interactive or in `agent-active-dirs`, and no Claude or
  Codex record from those 7 days names it, tool output aside. Other agents' conversation databases cannot be read by
  entry, so a name anywhere in one written in those 7 days keeps the worktree.
- **What it claims to be.** A real directory on the home's disk, owned by the account, registered with its
  repository, directly in a known folder: `~`, `~/src`, `~/projects`, `~/worktrees`, `~/wt`, `~/.cache/*-wt`,
  or a repository's `.claude/worktrees` or `.codex/worktrees`. Never the main checkout. A folder that is not a
  worktree is never touched.

*How it goes.* In two steps, three days apart.

1. What Git would not bring back is packed into
   `~/.local/share/worktree-archive/<repository>/<worktree>-<path hash>-<commit>-<time>.tar.gz` (mode 0600) and read
   back: ignored files, files whose bytes differ from the commit's, folders and their modes, and the worktree's own Git
   files. Only a build tool's own entries in an ignored `node_modules`, `.next` or `target` are left out: installed
   packages, caches, Cargo profiles. A file somebody put loose beside them is archived; one that looks like the tool's
   own, or is deeper inside, such as an edit to an installed package, is not. Local refs
   under `refs/worktree-archive/` keep every commit its reflog names, so nothing depends on GitHub keeping a branch.
   Then the worktree is locked and renamed into `.removing/` beside the archives, and every check runs again
   there, with GitHub and `/proc` asked afresh. If anything differs, it goes straight back.
2. After three days every check runs once more, on the worktree and on the archive. If a file, a Git record, a process
   or a pull request has changed, any session has named it, or the hourly looks saw somebody in it or were interrupted, it goes back and is left alone for 7 days.
   Otherwise Git deletes it, without `--force`. If a check cannot be made, it stays held.

Each run first undoes or finishes whatever an interrupted one left. Branches are never deleted.

*Undo.* `~/.local/share/worktree-archive/restore` lists what can come back, and `restore <worktree path>` puts one
back: the very same folder during the three days, and afterwards its commit, branch, ignored files and
reflog from the archive. Extended attributes, sockets and pipes are not kept; a file with a `user.` attribute keeps its
worktree, and so does a folder its owner may not write to. Every step is a line in `removals.jsonl` there: path, commit, branch and archive. Archives and their refs
are kept for 90 days. One archive holds at most 1 GiB, and all of an account's at most 20 GiB; a worktree that would
pass either limit stays, as it does when fewer than 4 GiB are free.

*Build output.* Under disk pressure only, the job also deletes ignored `node_modules`, `.next` and `target`
directories, at most three levels down, from worktrees nobody uses or claims, watched as above, and in which Git and every
file have been idle for 7 days, even if the worktree itself must stay. One that holds anything but its tool's own entries stays.

*Looking.* `python3 scripts/nextjs-worktree-prune.py --explain`, run in an account, prints every worktree there
with the reason it would go or stay, and removes nothing (`wait`: only the watch still keeps it). `sudo nextjs-worktree-prune` previews all accounts
as counts, and each run's journal gives the same counts of what stays and why; `--only <account> --limit 1` narrows a
run, which still removes nothing without `--apply --removals-approved yes`. When an account cannot be listed, it is left alone and the run ends as incomplete;
`sudo journalctl -M <account> -t nextjs-worktree-prune-worker` on the host shows why (omit `-M <account>` for
`ubuntu`). Any other cleaner of these worktrees should hold `flock ~/.cache/worktree-cleanup.lock` while it
removes; this one does, and stops if it is taken. The dedicated SSM association installs the timer without rerunning
Next.js setup or starting a cleanup.

**Hourly worktree cleanup on fcvm-metal-arm.** That host keeps the earlier job, for its `ubuntu` account only:
`fcvm-worktree-prune.timer` (`--host-only`: no containers, no `machinectl`), from its own association and
`scripts/nextjs-worktree-prune*.py`; `sudo fcvm-worktree-prune --host-only` previews it there. It acts only when at
least 90% of blocks or inodes are unavailable, or fewer than 20 GiB are available, takes the oldest first, and stops
when space recovers.
A clean worktree goes when its `HEAD` is merged: in the upstream default branch, or in a merged pull request whose
final head is that commit or descends from it. A worktree may hold ignored
files (`.scratch/`, `.env.local`): before removal they are packed into
`~/.local/share/worktree-archive/<repo>/<worktree>-<path hash>-<head>-<UTC time>.tar.gz`
(mode 0600, with a `MANIFEST.json`), written as `ubuntu` rather than root, read back
through gzip to its end with every member's content hash compared, synced, and
published without replacing an existing file. A `node_modules`, `.next` or
`target` directory that Git ignores as a whole is left out; one inside other
ignored files is kept. Restore an archive with `tar -xzf <archive>`; it unpacks
into `worktree/`. A worktree is kept instead when its ignored files (build output
included) hold a nested repository, a file another account owns or one on another
disk, a file that changes from when it is listed until just before removal, or more than
1 GiB, or when fewer than 4 GiB are free. A clean worktree whose `HEAD` is not
merged also qualifies when that commit is on a branch that exists on GitHub now
(confirmed against GitHub's branch tip, so a branch deleted upstream does not
count) and Git has not used the worktree for 14 days, with the same idle test as
below. Each applying run deletes archives older than 90 days; the preview never does.
Untracked or modified files still keep a worktree.
After the worktree pass and under the same pressure test, it also
deletes regenerable build output from idle linked worktrees, oldest first, and
stops once space recovers: only `node_modules`, `.next` and `target` directories
at most three levels below the worktree root, each a real directory on the same
disk, owned by `ubuntu`, ignored by Git and holding no tracked file. A worktree
qualifies only when it is not locked, not marked interactive, not in use, its
`HEAD` commit and newest `HEAD` reflog entry are over 7 days old, and no other
file in it was modified in 7 days (file mtime; not the index's time, which any
`git status` rewrites, nor ctime, which any new hard link changes). A worktree
holding a nested clone (a `.git` entry below its root) is skipped, and a process
running or mapping a file from it counts as use. Each directory is measured, then
the whole check runs again, and only then does `rm -rf --one-file-system` remove
it as `ubuntu`; a directory `rm` cannot fully remove is counted once. The run logs counts and sizes only,
starts no new pass after 35 minutes, and the preview reports what it would free.

**Memory pressure history.** `nextjs-memory-history.timer` samples the shared host
every 30 seconds. The recorder keeps bounded, root-only files in
`/var/log/nextjs-memory`, on the host's EBS volume. These put memory, swap and
pressure alongside container cgroup usage and the largest processes. They
record process names and counters; they do not read command lines, environment
variables or process contents. Inspect the files after an incident to see which
workloads were growing before the box became unreachable. The separate SSM
association follows replacement hosts and installs only the recorder and its
timer. It does not rerun Next.js provisioning or restart any existing service.

**The zone follows the account, not a flag.** `colton` and `connor` publish to
`https://<name>.cc-games.dev`; `ejc3` and `skevh` publish to `https://<name>.dolphin-labs.dev`.
`/usr/local/bin/ndev-zone` is the single source of truth for user -> zone -> tunnel, and
`ndev-register` refuses a hostname outside the caller's zone -- it runs as root through
sudoers, so that check is a privilege boundary, not a convenience.

Each zone has its own tunnel, its own credentials, its own registry, and its own
`cloudflared@<zone>.service`, so a bad ingress rewrite on one project cannot take the other
project's URLs down. Access gates both: `cc-games.dev` through Google or one-time PIN
against an email allowlist, `dolphin-labs.dev` through GitHub against membership of the
`dolphin-labs-hq` organization. A separate service token supports non-interactive checks.
One host there is public on purpose: `maps.dolphin-labs.dev` is Dolphin Maps production, served by the Worker
`dolphin-maps-prod`, with its own record and an Access application that bypasses the gate for that host only
(`dolphin-labs-zone.tf`). `ndev` cannot serve that name.

**Cross-zone routes.** The serving host, `nextjs-ct`, adds `local.nextjs_pinned_routes` to the routes published by
each container. OpenCode uses a pin to serve its cross-zone hostname. A change to the pins reaches the host through
setup-sync. The host rebuilds each affected zone’s ingress from the new configuration.

The first stage of the family dashboard retirement removes the `family.cc-games.dev` pin. The dashboard continues
serving its original `ejc3-family.dolphin-labs.dev` address. Its checkout and stored data stay on the host.
The wall-screen Access application still requires an enrolled WARP device or the home proxy's service token for
`/tv`, `/ink` and `/api/device/*`. The compiled-asset application still allows `/_next/*`.

Before retiring either Access application or its credentials in a separate change, verify the updated tunnel
configuration on the serving host. `cloudflared tunnel --config /etc/cloudflared/config-cc-games.dev.yml ingress
rule https://family.cc-games.dev/tv` must select the final `http_status:404` rule. Check that the cc-games tunnel
is connected and an authenticated request to the alias returns 404. Confirm that the original dolphin-labs address
still reaches the dashboard.

Once credentials exist and their units have been enabled, services and remote-control
agents start at boot. A reboot restores the published URLs without another interactive
login.

### The containerized replacement (nextjs-ct)

`nextjs-ct` (`nextjs-ct.tf`, `nextjs-ct-user-data.tf`, `scripts/nextjs-ct/`) is being built next to
`nextjs-dev` and takes its Elastic IP at the cutover; until then it serves nothing. On it every account,
`ejc3` included, lives in a container of its own and nobody works on the host:

- **Getting in** is unchanged: `ssh <user>@<box>`. The host's sshd checks the person's own
  `~/.ssh/authorized_keys` and relays the session into their container (`nextjs-ct-enter`), so shells,
  commands, scp, sftp, rsync, git and agent forwarding work as before. `-L` reaches only the person's own
  container (`ssh -L 3000:10.88.N.2:3000 ...`). An admin enters a container from the `ubuntu` account with
  `sudo machinectl shell <user>@<user>`.
- **Inside**, the person is root (sudo, no password), installs what they like, and runs the same `ndev`,
  Claude, Codex and t-claude as before, plus the jumpboxes' pinned Terraform (for dolphin-aws's
  `scripts/apply.sh`). Their home is the host's `/home/<user>`, mounted in. Ports are the
  container's own: two people can both use 3000.
- **Publishing**: `ndev` records the project in the container; `nextjs-ct-ndev-sync` on the host checks it
  and routes `<label>.<zone>` from that zone's `cloudflared` to `<container address>:<port>`.
- **AWS**: `aws` and the SDKs work inside with no setup. The container's `169.254.169.254` is the host's
  `nextjs-ct-imds`, which hands out a session of `nextjs-dev-role` narrowed by a session policy: no
  container gets the tunnel credentials, the setup scripts or the SSM agent channel; only the owner's
  gets other roles (the Dolphin apply role), the hop key, the Google Docs token and the owner's boxes. A
  member's session also carries that member's managed policy (`nextjs-ct-member-<user>`), which admits their
  own wbox, pbox and gbox (`member-boxes.tf`) and nothing of anyone else's: their own two secrets, launches
  only from their own launch templates with their own Name tags, start, stop and terminate only their own,
  attach only their own volumes, pass only their own wbox role. Nor can a member read the output of the owner's
  `wbox run` (the `wbox-output-<account>` bucket).
- **The boxes**: `wbox`, `pbox` and `gbox` are in every container and act on that person's own boxes. A member
  may forward a port to their own wbox or gbox through ssh (`ssh -L 8443:<own wbox address>:8443 ...`), and
  their container is refused the private addresses of every other member's wbox and gbox. A pbox is different:
  it is in Ohio, reached at its public address, and its security group admits SSH from anywhere, so another
  member CAN reach its SSH port. The boundary there is the per-member SSH key (`member-box/<person>/ssh-key`),
  which every other member's session is denied. Both the keys and the member wbox passwords are a boundary only
  once they have been rotated at the cutover (below): on nextjs-dev every account has sudo and the role reads all of
  them, so any member could have saved another member's.
- **The Macs**: `ssh mac` (the MacBook) from `ejc3`'s container only, and `ssh colton-mac` from colton's and ejc3's:
  the same Cloudflare route as every other box (`mac-ssh-client.tf`), each with that account's own Access token, which
  every other member's AWS session is denied (`local.nextjs_ct_mac_clients`).

What carries over at the cutover, and how: `scripts/nextjs-ct/host/nextjs-ct-migrate` (homes, published
projects, crontabs, then the SSH host keys at the final pass). Some secrets are rotated at the cutover rather than
before it, because on nextjs-dev every account has sudo and the role reads them, and on nextjs-ct a member reads
only their own:

- **The members' box keys and wbox passwords**, after the final copy and before anyone is let in (in the same
  apply as `nextjs_ct_serving = true`): with no member box running, `terraform apply` with
  `-replace='tls_private_key.member_box["<person>"]'` and `-replace='random_password.member_wbox_admin["<person>"]'`
  for each of colton, connor, colin and skevh, and on nextjs-ct `sudo rm -f /home/<person>/.ssh/member-box` (the
  copied homes hold the old private key, which `pbox` and `gbox` would otherwise keep using). Nothing is pushed to
  a box: every member box is a fresh instance per launch, takes the key and the password from the launch template
  and Secrets Manager at its first boot, and the templates update their default version.
- **The owner's wbox password** (`wbox/administrator-password`), once everyone is in a container: `terraform apply
  -replace=random_password.wbox_admin` and then, from ejc3's container, `wbox up` and
  `wbox run 'net user Administrator (Get-SECSecretValue -SecretId wbox/administrator-password -Region us-west-1).SecretString'`
  (the owner's box keeps its disk and sets the password only at its first boot).

The cutover plan is in the pull request that added the container layer.

### Dolphin SSH through Cloudflare

`ssh.dolphin-labs.dev` reaches this host's existing SSH daemon on `127.0.0.1:22`
through the Dolphin tunnel. A dedicated Access application (`dolphin_ssh` in
`dolphin-labs-zone.tf`, pinned by audience in `cloudflared`) overrides the wildcard
and admits `dolphin-labs-hq` GitHub members plus dedicated per-developer SSH service
tokens (which cannot reach `*.dolphin-labs.dev` web previews). First pass Access
(browser GitHub sign-in or a per-developer service token), then authenticate to SSH
with your existing key. This does not grant any new Unix accounts or change direct
public SSH/ET access. For the owner's Dolphin checkout, use the `ejc3` account.

On a Mac or Linux client with `cloudflared` installed:

```bash
ssh -o 'ProxyCommand=cloudflared access ssh --hostname %h' \
  ejc3@ssh.dolphin-labs.dev
```

Add `-i /path/to/your/private-key` if the key is not already in your SSH agent/config.
Cloudflare opens a browser for GitHub sign-in when your Access session needs renewal.
The server's connector credential is never needed on the client. Plain SSH to this
hostname without the proxy command will not work. Phone SSH apps that cannot run
`cloudflared` need a separately configured supported network/client path; this route
does not configure WARP or an iOS VPN. See the [Cloudflare SSH client guide](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/use-cases/ssh/ssh-cloudflared-authentication/).

`ndev-rebuild` always retains this static Dolphin-only SSH route, and `ndev-register`
reserves its hostname so a project cannot replace it. Other project routes and the
kids' tunnel are unchanged. Local cloudflared ingress requires a connector restart,
not SIGHUP; only a zone whose config changes is restarted, briefly disconnecting its
existing tunnel sessions. An unchanged rebuild does not restart either connector.

### Colton Games Cloudflare staging and previews

The `colton-games-stage` Worker is deployed from `CoderColton/colton-games` with Wrangler
and OpenNext. Terraform owns the Worker envelope and its Worker-native Access boundary;
Workers Builds owns versions, application assets, bindings, and deployments. This prevents
an infrastructure apply from replacing an application bundle.

The existing Worker is adopted through the checked-in import block with both `workers.dev`
and preview URLs still disabled, matching its current remote state. Read the plan and stop if
it proposes creating, replacing, or deleting the Worker or changing its deployed code.

The checked-in Worker-native Access application uses a `worker` destination with no domain.
That single application follows every request routed to this Worker, including its
`workers.dev` hostname once enabled, immutable and branch previews, future Custom Domains,
and future zone routes. It reuses the family email allowlist and the non-interactive Access
service-token policy. The URL switches intentionally remain off until the application has
been applied and a second clean plan confirms the policy attachment. Do not use hostname
wildcard applications or a generic REST/local-exec bridge as a substitute.

The pinned fork manages the account's `cc-games.workers.dev` label, a dedicated deployment
API token, the GitHub repository connection, separate staging and preview triggers, and
their complete build-time environment maps. The ordinary `cloudflare-tunnel-token` is
account-owned and cannot call Workers Builds. The aliased provider instead reads the raw
user-owned control token ephemerally from `cloudflare-workers-builds-control-token`, so
its value is not persisted in Terraform state; do not reuse, copy, or replace the ordinary
Cloudflare credential.

Open [Create Additional Tokens](https://dash.cloudflare.com/profile/api-tokens) and choose
**Use template** for that template, not the Custom Token builder: API Tokens Edit is
unavailable in the Custom Token permission list. Keep the template's User → API Tokens →
Edit permission (called API Tokens Write by the API), then add account-level Workers
Builds Configuration Edit and Workers Scripts Read scoped only to account
`12ea67fb7ced068de03f35c22688e436`. Those permissions let Terraform configure Builds and
mint the narrower Workers Scripts Write token that build jobs receive. Store the raw
control-token string in the existing Secrets Manager container without JSON wrapping.
Terraform creates the deploy token; do not make or paste a second deploy credential.

The other one-time prerequisite starts in Cloudflare: Workers & Pages →
`colton-games-stage` → Settings → Builds → Connect → GitHub. The `CoderColton` repository
owner must then authorize the Cloudflare Workers and Pages GitHub App for **only**
`CoderColton/colton-games`; `ejc3` has write access, not administration access, and cannot
make the grant. The
[GitHub App page](https://github.com/apps/cloudflare-workers-and-pages) is a reference,
not the primary setup entry point because a bare install can miss the Cloudflare account
connection context. When authorization returns to Cloudflare, **stop**: do not select,
save, or connect the repository and do not create build settings in the dashboard.
Terraform owns those objects. It cannot perform the interactive GitHub grant, and the
repository-connection API has no read/list endpoint or import path, so an out-of-band
connection cannot be adopted safely. The managed resource is protected from destroy and
its last confirmed UUID exists only in versioned, encrypted Terraform state.

The managed builds are:

| Deployment | Branches | Build command | Deploy command |
|---|---|---|---|
| Production staging | `main` | `npm run cf:build` | `npm run cf:deploy:built` |
| Pull-request preview | all except `main` | `npm run cf:build` | `npm run cf:upload:built` |

Use `/` as the root directory and Node 24 from the application's `.nvmrc`. Preview builds
must remain limited to trusted branches because they inherit the staging Worker's bindings
and secrets. `stage.colton-games.com` and the production Vercel serving path remain outside
this change until the domain is deliberately moved to Cloudflare.

Roll this out in order; do not collapse the safety gates into one apply:

1. After signed provider `5.24.0` is visible in the Terraform Registry, update only its
   stale lock selection, then initialize without allowing any further lock changes:

   ```bash
   terraform providers lock \
     -platform=linux_arm64 -platform=linux_amd64 \
     registry.terraform.io/ejc3/cloudflare
   git diff -- .terraform.lock.hcl
   terraform init -lockfile=readonly
   terraform validate
   ```

   The diff must change only the `ejc3/cloudflare` block to signed `5.24.0` hashes for
   both platforms. Commit that lock update. Do **not** use broad `terraform init -upgrade`;
   it can advance unrelated providers allowed by their `~>` constraints.
2. Leave both `colton_games_workers_builds_enabled` and
   `colton_games_worker_urls_enabled` false. Save and review a targeted backend-versioning
   plan, then apply that exact plan:

   ```bash
   terraform plan \
     -target=aws_s3_bucket_versioning.terraform_state \
     -out=/tmp/colton-games-backend-versioning.tfplan
   terraform show -no-color /tmp/colton-games-backend-versioning.tfplan
   terraform apply /tmp/colton-games-backend-versioning.tfplan
   aws s3api get-bucket-versioning --bucket ejc3-terraform-state \
     --region us-west-1 --query Status --output text
   ```

   Require the saved plan to contain only the versioning resource, require `Enabled` after
   applying it, then wait **at least 15 minutes** for S3 versioning to propagate.
3. After that wait, apply only the control-token container. This legitimate Terraform
   state write is also the versioning probe. Again, save and review the targeted plan,
   then apply that exact plan:

   ```bash
   terraform plan \
     -target=aws_secretsmanager_secret.cloudflare_workers_builds_control_token \
     -out=/tmp/colton-games-control-token-container.tfplan
   terraform show -no-color /tmp/colton-games-control-token-container.tfplan
   terraform apply /tmp/colton-games-control-token-container.tfplan
   aws s3api head-object --bucket ejc3-terraform-state \
     --key aws-infrastructure/terraform.tfstate --region us-west-1 \
     --query VersionId --output text
   ```

   Require the saved plan to contain only the empty secret container. The backend object's
   `VersionId` must then be non-empty and not `null` or `None`. Stop if it is not: do not
   create a deployment token or repository connection without a verified versioned state
   write.
4. Keep both gates false and return to a full saved plan:

   ```bash
   terraform plan -out=/tmp/colton-games-base.tfplan
   terraform apply /tmp/colton-games-base.tfplan
   terraform plan
   ```

   The saved plan should contain only the account Workers subdomain and any other already
   reviewed base configuration from this change. It must not create Builds credentials,
   connections, triggers, or environment maps; update the Worker; change Access; or
   destroy anything. Apply the saved plan immediately and require the follow-up plan to
   be empty.
5. Create and store the raw control token, then have the `CoderColton` repository owner
   complete the repository-only GitHub App authorization.
6. Change only `colton_games_workers_builds_enabled` to true. Re-plan immediately. This
   stage may create only the narrow deploy API token, its Builds registration, and the
   repository connection. It must not create either trigger or environment map, update
   the Worker, or change Access. Apply, then require an empty follow-up plan.
7. Change only `colton_games_worker_urls_enabled` to true. The plan should contain one
   in-place Worker update plus the two triggers and their two environment maps. The
   trigger dependency guarantees the already-protected URL surfaces are enabled before a
   GitHub event can deploy. Apply, immediately run a fresh plan, and require it to be
   empty. Only then verify an unauthenticated request is denied and the existing Access
   service token succeeds.
8. While pull request `CoderColton/colton-games#26` is still open, cause a `synchronize`
   event with a new commit and verify both its protected immutable preview and branch
   alias. A preview cannot exist while `previews_enabled` is false, so do not perform this
   check before step 7 or after merging the pull request.
9. Only after that preview succeeds, merge pull request #26 to `main`. Verify the
   resulting staging build and protected `workers.dev` deployment.

Every gate change is a reviewed, committed Terraform change. Do not disable either gate
after its protected resources exist; `prevent_destroy` is intended to stop that rollback.

### Games Worth Watching: the App Store Connect key for TestFlight

Terraform creates only the container `games-worth-watching/app-store-connect` (us-west-1, `dev-ai-services.tf`);
TestFlight uploads from nextjs-dev stay unavailable until it holds a key. Once, after the apply:

1. In App Store Connect, Users and Access, Integrations, App Store Connect API, create a team key with the **Admin**
   role (cloud signing creates the distribution certificate, which App Manager may not). Download its `.p8` file (Apple names it
   `AuthKey_<KEY_ID>.p8`) into the current directory, and note the Issuer ID, the Key ID and the developer Team ID.
2. On a jumpbox, put the four values as one JSON object without echoing them, then delete the file:

   ```bash
   read -rs ISSUER; read -rs KEY_ID; read -rs TEAM
   set -o pipefail
   jq -n --arg i "$ISSUER" --arg k "$KEY_ID" --arg t "$TEAM" --rawfile p "AuthKey_${KEY_ID}.p8" \
     '{ISSUER_ID: $i, KEY_ID: $k, TEAM_ID: $t, PRIVATE_KEY: $p}' \
     | aws secretsmanager put-secret-value --region us-west-1 \
         --secret-id games-worth-watching/app-store-connect --secret-string file:///dev/stdin \
     && rm "AuthKey_${KEY_ID}.p8"
   unset ISSUER KEY_ID TEAM
   ```

   The `.p8` file is the only copy (App Store Connect does not offer it again), so it is removed only after the
   upload succeeds; on a failure, fix the cause and run the pipeline again.

Only administration, nextjs-dev's role, fcvm-metal-arm's instance (dev-server-role pinned by `ec2:SourceInstanceARN`,
so fcvm-metal-x86 cannot), and the dedicated TestFlight upload roles can read it. Family and Costume use the
workflow-specific roles described above. `dolphin-labs-testflight`,
`kid-sports-highlights-testflight` and `vail-ski-day-testflight` each accept GitHub OIDC only from their own repository's
`.github/workflows/testflight.yml` on `main`. The outputs `kid_sports_highlights_testflight` and `vail_ski_day_testflight` supply those
repositories' three Actions variables; the key value stays in Secrets Manager. Every account on nextjs-dev has
sudo, so treat the key as readable by that whole box (accepted by the owner, 2026-10-17). Revoke it in App Store Connect
and put a new one the same way to rotate.

### Astryx Swift: self-serve TestFlight invitations

`https://astryx-join.dolphin-labs.dev` (`astryx-join.tf`) is a public form: anyone types an @meta.com address, passes
Cloudflare Turnstile, and the Worker adds the address to the Astryx Swift beta group "Meta (self-serve)" through the App
Store Connect API. There is no sign-in (an Access gate would cost a Zero Trust seat per person), so an address is not
proven when it is typed; the invitation can only be accepted from that inbox, and 5 requests per IP an hour and 500 a
day bound abuse. Nothing is built until the key's secret exists; the first apply after that builds the whole host. Once:

1. In App Store Connect, Users and Access, Integrations, App Store Connect API, Team Keys, create a key named for this
   use with the **App Manager** role (the lowest that manages testers; not Admin, and never the Games Worth Watching
   key). Download its `.p8` file (`AuthKey_<KEY_ID>.p8`) into the current directory and note the Issuer ID and Key ID.
2. With credentials for the **astryx account** (from the owner's container, the `terraform_role` in SSM `/infra/astryx`;
   from a jumpbox, the account's OrganizationAccountAccessRole), create the secret with the three values as one JSON
   object without echoing them, then delete the file:

   ```bash
   read -rs ISSUER; read -rs KEY_ID
   set -o pipefail
   jq -n --arg i "$ISSUER" --arg k "$KEY_ID" --rawfile p "AuthKey_${KEY_ID}.p8" \
     '{ISSUER_ID: $i, KEY_ID: $k, PRIVATE_KEY: $p}' \
     | aws secretsmanager create-secret --region us-west-1 --name astryx/testflight-asc-key \
         --description "App Manager key for Astryx Swift TestFlight invitations (astryx-join.tf)" \
         --secret-string file:///dev/stdin >/dev/null \
     && rm "AuthKey_${KEY_ID}.p8"
   unset ISSUER KEY_ID
   ```

3. Apply. Terraform puts an administration-only read policy on the secret and builds, in order, the record, the KV
   namespace for the limits, the Turnstile widget (managed, this host only), the Worker with the key and the widget's
   secret as its secrets, the route, and last the Access bypass for exactly this host. The widget needs Turnstile write
   on the provider token `cloudflare-tunnel-token` (AGENTS.md, "Astryx Swift TestFlight invitations").

Rotate: create a new App Manager key, `put-secret-value` the same JSON to `astryx/testflight-asc-key` (astryx account), apply, then
revoke the old key. Stop: revoke the key in App Store Connect (invitations fail at once); to remove the host too,
`aws secretsmanager delete-secret --force-delete-without-recovery --secret-id astryx/testflight-asc-key` and apply.

Limits: Apple allows 10,000 external testers per app; a new build version needs Beta App Review before the group's
testers get it.

### Colton Games accounts: sign-in, site admins and push

`colton-games-accounts.tf` holds what the site's accounts features need outside the games
repository. Sign-in is optional and stays off in an environment until that environment has
`AUTH_GOOGLE_ID`, `AUTH_GOOGLE_SECRET` and `AUTH_SECRET`. Production and non-production share
no credential, so a session, an admin grant or a push subscription made in one means nothing
in the other.

Four JSON secrets in us-west-1 hold the values that come from outside. Terraform creates the
containers; the owner puts the values.

| Secret | JSON keys (all strings) | Readers besides administration | Written to Vercel |
|---|---|---|---|
| `colton-games/prod/auth` | `AUTH_GOOGLE_ID`, `AUTH_GOOGLE_SECRET` | none | Production |
| `colton-games/prod/push` | `NEXT_PUBLIC_VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY`, `VAPID_SUBJECT` | none | Production |
| `colton-games/nonprod/auth` | as `prod/auth` | dev-server-role, nextjs-dev-role | Preview |
| `colton-games/nonprod/push` | as `prod/push` | dev-server-role, nextjs-dev-role | Preview |

`AUTH_SECRET` is in none of them: Terraform generates one per environment and writes it to
Vercel only, as it does for `MP_COOKIE_SECRET`. `SITE_ADMIN_EMAILS` is in none of them
either (see "Site admins" below). Every variable is sensitive in Vercel, each has
exactly one target, and nothing goes to Development. `NEXT_PUBLIC_VAPID_PUBLIC_KEY` is the one name the browser sees, because a push
subscription needs the public key in the page.

`colton_games_accounts_ready` in the same file is the gate. Reading a secret that has no
value fails every plan of this repository, so Terraform reads only the secrets the gate
names and writes only their variables. It starts empty. Change its default in a commit, not
with `-var`: a later plan without the flag would propose deleting the variables.

**Site admins.** `SITE_ADMIN_EMAILS`, the Google addresses of the site's admins, comes from the
`colton_games_site_admins` key of the `people/addresses` secret (`people.tf`): one list for `prod`
(written to Production) and one for `nonprod` (written to Preview), with that environment's `auth`
secret and under the same gate. The repository holds no address. To change them, put the secret's
JSON again with the new lists under that key (the same `put-secret-value` command as for `people/addresses`
above); a plan on any jumpbox reads it, so there is no per-machine file. From there the addresses exist
in Terraform state and in Vercel, and nowhere else: not in a repository, and not in a colton-games
secret's JSON. The rules:

- Write each address in lower case, one per entry, with no space. That is how the site
  compares them, and it silently drops an entry it cannot read; here the plan refuses it.
- No duplicates, at most 20 per environment.
- `[]` means that environment has no site admins. No variable is written for it.
- A placeholder is refused where it would be written. If an environment's `auth` secret is
  in the gate and its list still holds an address at a reserved example domain, the plan
  fails. On the site a non-empty list switches off the admin panel's password, so a list
  nobody owns would leave nobody able to open the panel.
- Every machine that plans needs the same entry. One without it sees the placeholders and
  is refused by the rule above, so it cannot replace the real list by accident.
- A refusal names the variable and never an address.

`ACCOUNT_SAVES` is the site's switch for keeping a signed-in player's saved games in their
account. The site reads exactly `on`; unset is off. It is not a secret, so it has no
container and is not sensitive. A second gate, `colton_games_account_saves_targets`, names
the Vercel targets that get it, each on its own. It started empty and its default now names
production, the one to name: the site trusts no preview address for saves, so the switch does nothing on
Preview. A target cannot be named before its `auth` secret is in the first gate.

The owner's steps, in order:

1. Merge with the gate empty, then plan and apply on a jumpbox. Expect 13 to add (four
   secrets, four secret policies, one IAM policy with two attachments, two generated
   `AUTH_SECRET`s), none in Vercel, and an empty follow-up plan.
2. Create two Google OAuth clients of type "Web application", one per environment. Give
   each the redirect URI `https://<hostname>/api/auth/callback/google` for every hostname
   that serves its environment:
   - production: `cc-games.org`, and `colton-games.vercel.app` because Vercel's own name also
     serves. The other production names redirect to `cc-games.org` before sign-in starts.
   - non-production: each dev-box site (`<name>.cc-games.dev`) and `http://localhost:<port>`
     for a local run. A preview needs none. Google accepts no wildcard and a preview's
     address is new with every deploy, so on a Vercel deployment the site offers sign-in
     only at its registered hostnames (the two production ones above): a preview shows no
     sign-in button and its `/api/auth/*` routes answer `404`.

   A Google Cloud project whose consent screen is in testing admits only its listed test
   users, so production's must be published.
3. Put each `auth` value from a JSON file only you can read, then remove the file. The JSON
   has exactly two keys, `AUTH_GOOGLE_ID` and `AUTH_GOOGLE_SECRET`; one that still has a
   `SITE_ADMIN_EMAILS` key is refused by name at step 5.

   ```bash
   aws secretsmanager put-secret-value --region us-west-1 --secret-id colton-games/<env>/auth \
     --secret-string file://<a 0600 JSON file> && shred -u <that file>
   ```

4. Check the `colton_games_site_admins` key of the `people/addresses` secret holds the real addresses for
   `prod` and for `nonprod`, or `[]` for an environment without admins.
5. Set the gate's default to `["prod/auth", "nonprod/auth"]` in a commit, then plan and apply.
   Expect eight `vercel_project_environment_variable.colton_games_accounts` to add
   (`AUTH_SECRET`, `AUTH_GOOGLE_ID`, `AUTH_GOOGLE_SECRET` and `SITE_ADMIN_EMAILS`, once for
   `production` and once for `preview`; one fewer for an environment whose list is `[]`)
   and nothing else. The plan refuses, naming the secret and key or the variable and never
   the value, when a key is missing, a value is in the wrong key, both environments were
   given the same OAuth client, or an admin list is malformed or still a placeholder.
6. Redeploy production. A deployment reads its environment when it is built; previews get
   theirs on their next build.
7. Verify:
   - `terraform output colton_games_accounts_vercel_env` lists the four names under each target,
     and a new plan is empty.
   - `curl -s -o /dev/null -w '%{http_code}\n' https://cc-games.org/api/auth/providers` prints
     `200`. It prints `404` while sign-in is off.
   - Signing in on production works. An account on the list is a site admin there, and any
     other account is not.
   - On a dev box, `aws secretsmanager get-secret-value --region us-west-1 --secret-id
     colton-games/prod/auth --query Name --output text` fails with `AccessDeniedException`,
     and the same command for `colton-games/nonprod/auth` prints the name.
8. Account saves, when the site has them and only after step 7 passes for production:
   - Nothing is applied by hand. The saves migration
     (`supabase/migrations/20261004000000_account_saves.sql` in the games repository) is
     applied by `games-mp-migrate` when the games change merges to `main`. Before the
     switch, check it arrived, or the site offers saves with no tables behind them:
     `aws dynamodb get-item --region us-west-1 --table-name games-mp-releases --key
     '{"id":{"S":"schema#main"}}'` shows `siteNewest` at that file or a later one.
   - The default of `colton_games_account_saves_targets` is `["production"]` (set in a
     commit, as any later change to it is). Plan and apply. Until it has been applied,
     expect one to add,
     `vercel_project_environment_variable.colton_games_account_saves["production"]`, and
     nothing else.
   - Redeploy production.
   - Verify: `terraform output colton_games_accounts_vercel_env` now lists `ACCOUNT_SAVES`
     under `production` only, and `curl -s -o /dev/null -w '%{http_code}\n'
     https://cc-games.org/storage-bridge` prints `200`. It prints `404` while saves are off.

   To switch saves off again, take the target out of the default and apply, then redeploy.
9. Push, when the site has it: run `npx web-push generate-vapid-keys` once per environment,
   put `colton-games/prod/push` and `colton-games/nonprod/push` (`VAPID_SUBJECT` is an
   `https://` address of the site), add both names to the gate and repeat steps 5 to 7.

Later changes: a new admin list is an edit of `terraform.tfvars`, one apply and a redeploy.
A new OAuth client is one `put-secret-value` of the whole JSON, one apply and a redeploy. `terraform apply
-replace='random_password.colton_games_auth_secret["production"]'` makes a new `AUTH_SECRET`
and signs everyone out of that environment. The values pass through Terraform state, which
only administration can read, like the other games secrets.

Not managed here: the Google OAuth clients (Google has no API for them), a stable hostname
for preview sign-in, and the database. The Supabase project came from the Vercel
integration; Production and Preview already hold its URL, its server key and
`SKYHOOK_LEADERBOARD_ENVIRONMENT`. The accounts migrations in the games repository need no
step here: `games-mp-migrate` applies every file under its `supabase/migrations` when it
merges to `main`, before that release is promoted (`docs/games-multiplayer.md`, "Site
migrations"). A dev box reads `colton-games/nonprod/*` itself and makes its own `AUTH_SECRET`.

### Dolphin Maps road tiles

`dolphin-maps-tiles.tf` creates the private `dolphin-maps-tiles` R2 bucket for nationwide road tiles under
`tiles/<id>.json`, without an expiry rule or a public URL. Its bucket-only object Read/Write token supplies
`R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` and `R2_BUCKET` to the main-only `osm-tiles` GitHub
environment in `dolphin-labs-hq/dolphin-maps` and to the `dolphin-maps/tiles-upload` secret in us-west-1.
The weekly uploader on fcvm-arm reads that secret after retrieving the completed build from its pbox. Anyone with
access to fcvm-arm's instance credentials has the same bucket access. The dev-role grant is restricted to that
instance, and the secret's resource policy is installed before its first value. The administration token stays
ephemeral. The bucket and
one-time credential have replacement guards. A separate Maps change binds `TILES` in staging and production and
adds the uploader after this infrastructure exists; this apply does not deploy either Worker.

## GitHub Actions and package infrastructure

The `workflow_job` webhook launches one-time Spot runners from prebuilt ARM64 or x86 AMIs.
Labels select the architecture; the launcher tries several metal families when capacity is
scarce, moving a family that just failed for capacity to the back of that order. Each new
instance carries `RunnerRegistrationProtocol=ddb-v2`. After GitHub configuration, bootstrap
validates the exact identity in `.runner`, conditionally records `State=registered` under its
instance ARN in DynamoDB, and starts the service only after that identity is confirmed.
Registrations are ephemeral, one job each, but a host whose job succeeded can take another:
it waits three minutes, and a `completed` event with queued work behind it, or a later
`queued` event, claims the host through a conditional update of its row and brokers it a
fresh instance-bound credential. A host whose job failed, or that nobody claims, powers off.

Cleanup runs every five minutes. A registered `ddb-v1` or `ddb-v2` runner is checked by its exact
GitHub runner id, and one with no row is reaped after its lease through a conditional
`State=reaping` claim on that row, so a bootstrap arriving at the same moment finds the row
taken and does not start the service. A missing row beside evidence that the runner did
register (GitHub still lists it, a `RunnerSeenAt` stamp, or a renewed lease) is a lost row,
and the instance is held to the age ceiling rather than reaped. Instances launched before the tag
existed keep the roster-based rules: a renewed lease or a `RunnerSeenAt` stamp holds them
on roster absence, and a readable roster that has never listed one expires its lease.
Cleanup also reaps stalled launches, terminates jobs running for more than three hours,
counts queued jobs to retry scale-up, and deregisters, then terminates, an idle registered
runner whose architecture has nothing queued.

A runner instance lives at most **13 hours 30 minutes**, checked on the five-minute poll,
so the observed maximum is that plus one interval. Past 12 hours it drains:
GitHub-idle means terminate now, and a job already in flight is left to finish. 13h30m is
the hard ceiling, computed from the instance's launch time alone and applied whatever the
runner is doing and whatever GitHub says, so a wedged host cannot outlive it. A ceiling
termination that never saw the runner idle logs `HARD-CEILING KILL`; that job will appear
on GitHub as "the self-hosted runner lost communication with the server", which is
otherwise indistinguishable from an AWS Spot reclaim.

The EC2 hard-ceiling pass completes before cleanup reads the PAT or calls GitHub, so GitHub
latency cannot defer the bound.

Terraform owns both halves of that webhook: it generates the HMAC secret, sets it on the
`ejc3/fcvm` hook through the `integrations/github` provider, and passes the same value to
the Lambda. There is no operator-held copy to fall out of sync -- which it did, silently
and completely, until 2026-08-07. That ownership takes effect at the one-time hook import
and the first apply after it (see Prerequisites); a state that has not run them yet still
has the pre-Terraform secret live on the hook.

The maximum is eight arm64 and four x86 runners (`local.runner_max_by_arch`), counted as
runners GitHub can actually hand a job to rather than instances that merely exist, so a
wedged box cannot hold a slot. Each scale-up decision emits a `GitHubRunners` metric and a structured log line. Two alarms
watch them: `runner-scale-up-starved` fires when queued work goes unserved for two hours
(a wedged pool, or one genuinely that far behind — a single poll cannot tell them apart,
because a host that wedges mid-job keeps reporting `busy` to GitHub), and
`runner-zero-online` fires within ten minutes when jobs are queued and nothing is online
or booting to take them.
Runner roots and instance-store data are disposable. The metal dev boxes can
[look up a lost runner by instance ID](GITHUB-RUNNERS.md#look-up-a-lost-metal-runner)
for 30 days, including AWS Spot evidence and controller-initiated terminations.
See `GITHUB-RUNNERS.md` for the
webhook, AMI, lease, health, and cleanup internals.

Runner-image publication is a separate privilege from running CI. The replacement
`github-actions-ami-builder` role trusts only the `ejc3/fcvm` environment
`runner-ami-publish`. That environment permits only the `main` branch, requires
approval from `ejc3`, and disables administrator bypass. Collaborators can still
launch ordinary CI; publishing a shared runner image requires the owner's explicit
approval of the exact commit. `ejc3` may approve their own dispatch. Do not approve a
publication without reviewing the workflow and all build inputs at that commit.

The environment settings are versioned in `.github/runner-ami-environment.json`.
They are applied with the operator's existing GitHub CLI login; Terraform's
webhook-only PAT cannot administer repository environments, and personal GitHub
credentials must not be copied into Terraform state or fleet secrets. To recover
this GitHub prerequisite, create/update the environment, then add its sole branch
policy only if the read-only policy listing does not already contain it:

```bash
gh api --method PUT repos/ejc3/fcvm/environments/runner-ami-publish \
  --input .github/runner-ami-environment.json
gh api repos/ejc3/fcvm/environments/runner-ami-publish/deployment-branch-policies
# Only when the main branch policy is absent:
gh api --method POST repos/ejc3/fcvm/environments/runner-ami-publish/deployment-branch-policies \
  -f name=main -f type=branch
```

Read back the environment and branch policies before creating/enabling the AWS role.
There must be no other allowed branch/tag, reviewer, or bypass. Credential migration
has separate deployment gates; merging source is not evidence that a gate is live:

1. Create the replacement builder role/profile and own-instance bootstrap grant.
2. Deploy the backward-compatible runner controller and expiry cleanup. Its
   `iam:PassRole` grant is independently restricted to the existing runner role and
   EC2, with explicit denies for other roles/services. Verify the deployed code and
   full IAM allow/deny cases before changing bootstrap. The controller-only stage
   keeps the PAT-reading document and its instance-role permissions intact.
3. Publish this source's instance-bound bootstrap only after controller acceptance, then verify
   a real trusted CI registration/job and drain instances booted with the old script.
   Non-secret IAM fixtures test authorization, not registration or job execution.
   New hosts register for one job, delete their bootstrap credential before service
   startup, and power off when the service ends; EC2 then terminates them. At this
   intermediate stage the old PAT grant and broad SSM attachment remained; the
   separately verified cutoff below removes them.
   The runner release and asset checksums are pinned and automatic updates disabled;
   review each release bump before GitHub's 30-day update deadline (immediately for
   required critical fixes), following the [runner update procedure](GITHUB-RUNNERS.md#instance-bound-single-job-bootstrap).
   A daily main-only `Runner Release Freshness` workflow fails when a newer stable
   version exists; it never upgrades or deploys automatically. Keep its scheduled
   runs and GitHub failure notifications enabled.
4. Retire runner PAT reads and the broad SSM attachment only after those tests. Narrow
   the remaining controller EC2 launch resources after all launched resources carry
   the required tags. The old CI authority is retired separately, only after the
   protected `fcvm` AMI workflow has adopted the replacement builder role/profile.

Keep each gate in a reviewed Terraform change with a fresh plan. The optional cleanup
scans only bootstrap metadata/tags after every hard-ceiling termination attempt and
deletes only positively identified, expired controller credentials. Its work is bounded;
repeated truncation or held/error records require investigation, not a claim that every
orphan has expired out of AWS. See [controller-first migration](GITHUB-RUNNERS.md#controller-first-credential-migration)
for the protocol and failure behavior. An additive apply alone does not close the old
PAT or CI escalation paths.

This source removes the September 12 temporary runner IAM fixtures. Apply cleanup only
after the before/after IAM checks and real post-cutoff trusted job pass, including
own-token deletion before job startup and automatic host termination. Require a fresh
full plan destroying only the two small canary hosts and their two non-credential
parameters, then verify both instances, their disposable roots, and parameters are gone.
No live runner, role/profile, Lambda, network, backup, or real credential is removed.
`RemoveAfter=2026-09-13` was a reminder, not automatic expiry; a merge does not stop billing.
See the [exact fixture gates and cleanup scope](GITHUB-RUNNERS.md#temporary-runner-credential-boundary-acceptance).
The checker and result tests remain for later reviewed acceptance windows.
Cleanup was applied on September 12 and independently verified at 19:09 UTC: both
fixture instances terminated, their two disposable roots and interfaces disappeared,
and both non-credential parameters were absent. No development disks were removed.

The repository also manages:

- a private CodeArtifact npm repository in `us-west-2`;
- an owner-approved GitHub OIDC role for runner AMI builds;
- retired shared main/staging CI identities with explicit denial of all AWS actions;
- credential-free Terraform validation on pull requests, main pushes, a daily schedule,
  and manual dispatch.

The historical `drift.yml` now runs **Terraform Validation**: formatting, locked provider
installation with `-backend=false`, configuration validation, and CI boundary tests. It
does not request an OIDC token, assume an AWS role, or read state or secret payloads.
Full Terraform plans run only on an administration jumpbox. Even a read-only plan loads
credential-bearing state and configures privileged Cloudflare/GitHub providers; calling
that permission set read-only would not prevent administrator access through those secrets.
A green validation check is not evidence of zero live drift.

CI identity retirement was separate from runner bootstrap and controller hardening.
The September 12, 2026 IAM deployment (`2968911`, PRs #104 and #105) removed the
runner's reusable PAT access and broad SSM attachment, narrowed controller launch and
runner IPv6 permissions, closed metal-host account-wide command-output reads, and
retired the unused predecessor dev role with an explicit Deny-all. The exact rendered
policies passed AWS allow/deny simulations; real before/after EC2-role canaries proved
own-versus-other SSM and DynamoDB access, and the post-cutoff PAT simulation changed
from allowed to explicit Deny. Dev SSH/SSM remained healthy. The real post-cutoff
[trusted ARM64 job](https://github.com/ejc3/fcvm/actions/runs/34672446556/job/103600236701)
then passed at 18:43:15 UTC: the controller launched it under the narrowed policy,
its own role assigned IPv6 and deleted the one-use credential at 18:28:49 before
job startup at 18:28:52. The guest powered itself off; EC2 reported
`Client.InstanceInitiatedShutdown` and terminated it by 18:49:37, with its exact root
volume and ENI absent. This is actual post-cutoff acceptance, not only simulation.

## Bootstrap, authentication, and convergence

Large instance setup scripts are rendered by Terraform and versioned in S3. Metal boxes run
`dev-selfupdate.service` at boot: it compares the architecture script checksum and replays
the complete bootstrap only when the published script changed. Inspect:

```bash
cat /var/lib/dev-selfupdate/status
sudo less /var/log/dev-selfupdate.log
```

Do not casually run `dev-selfupdate.sh` to deploy one small edit; it reapplies the whole
machine configuration. Existing personal `gh auth login` state is preserved. The
`github-pat-ejc3` secret provides a fresh-box fallback and a separately scoped credential
for `claude-code-sync`; it must never overwrite a person's GitHub login.

Next.js users authenticate independently. Jumpboxes intentionally leave interactive
Claude/Codex login to the operator rather than storing those device credentials in
Terraform.

The distributed accounts' agent instructions are `agents-md.tf` (AGENTS.md from ejc3/agents-md) and
`agent-local-md.tf` (`~/.claude/local.md`, which is kept out of every repository). Each `local.md` is the
administration-only secret `agent-local-md/<machine>/<account>`, gated by `local.agent_local_md_ready`. On a cold start,
apply once with its gate false (that creates the secret), put its value from a 0600 file on a jumpbox, then set the gate
to true and apply again. To change one later, put the new value and apply:

```bash
# from the box's live file, copied to a 0600 file here
umask 077; f=$(mktemp); ssh ... 'cat ~/.claude/local.md' > "$f"
aws secretsmanager put-secret-value --region us-west-1 --secret-id agent-local-md/fcvm-metal-arm/ubuntu \
  --secret-string "file://$f"
```

Codex's `~/.agents/skills` mirrors `~/.claude/skills` by a manual step (`AGENTS.md`, "Agent instructions come from
ejc3/agents-md"): nothing here installs the skill checkouts, so nothing installs the mirror either.

The administration agent's own credentials (`github-admin-tokens.tf`) are containers that only the jumpbox role can
read. Terraform creates them empty and they are filled once by hand, in the owner's browser session, because neither
GitHub nor Vercel creates the first such credential by API. On a cold start, after the containers exist:

- `github-app/aws-admin`: create the GitHub App from a manifest (GitHub's app-manifest flow: post the manifest to
  `https://github.com/settings/apps/new`, click Create, exchange the returned code with
  `POST /app-manifests/{code}/conversions`), store `{app_id, slug, client_id, private_key, webhook_secret,
  installations}` as JSON, install the app on each owner with all repositories, and record the installation ids
  (`GET /app/installations` with the app's JWT). `scripts/github-app-token.py OWNER` then mints tokens.
- `github-admin-token/<owner>`: a fine-grained token per owner, all repositories, with the permissions listed in
  `AGENTS.md`; the longest expiry the owner allows.
- `vercel-admin-token`: a full-account token from the owner's Vercel account settings (Tokens, scope Full Account).

Put each value from stdin or a 0600 file, never on a command line:

```bash
read -rs T; printf %s "$T" | aws secretsmanager put-secret-value --region us-west-1 \
  --secret-id vercel-admin-token --secret-string file:///dev/stdin; unset T
```

dolphin-maps' loops in Lambda (`dolphin-maps-loop.tf`) need their own GitHub App before they can run, then a
switch-over in a fixed order so the loops never run in both places:

1. **The app.** Create `dolphin-maps-loop` from a manifest the same way: no webhook, repository permission
   `contents: write` only, installed on dolphin-labs-hq with only `dolphin-maps` selected. The conversion answers
   with `id`, `slug` and `pem`; the secret takes them renamed, as `dolphin-maps-loop.tf` documents:
   `jq '{app_id: .id, slug: .slug, private_key: .pem, installations: {"dolphin-labs-hq": <installation id>}}'`
   over the 0600 file holding the conversion, piped into `put-secret-value` for `github-app/dolphin-maps-loop`
   (stdin, never a command line). Stored as returned, the loop cannot mint a token and every pass fails.
   The loops commit straight to dolphin-maps' main, which has no ruleset today; if it ever gets one, add this app
   as a bypass actor first or every pass fails.
2. **The first deploy.** Set dolphin-maps' repository variables from output `dolphin_maps_loop` and run its
   `deploy-loop.yml` on main; it uploads the bundle and updates the four functions' code (the handler stays
   `index.handler`). Invoke each once by hand and read its journal: `{"mode": "sweep"}` any time, `{"mode": "refit"}` any time (it reads no page; its journal record is the refit's log, and its duration is the number to check against the 12-minute guard deadline), `{"mode": "games"}` any time once `balldontlie/api-key` has a value (four Ball Don't Lie calls; its journal record is each read), `{"mode": "live"}`
   only inside a route's morning window (weekdays 06:00-08:55 Los Angeles time): outside one the live handler returns
   before reading a secret or writing a record, so it proves nothing.
3. **The switch-over, back to back:** set dolphin-maps' repository variable `LOOPS_RUN_IN_AWS` to `true` (its
   `scrape-live.yml`, `scrape-weekly.yml` and `refresh-games.yml` then stand down), then set
   `dolphin_maps_loop_enabled = true` here and apply (the schedules and the not-running alarms come on). To go back, the reverse order: the gate false and
   apply first (the schedules stop), then the variable false (the GitHub loops resume).
4. **The signals pass** (`dolphin-maps-loop-signals`, nightly 02:30), on its own switch, since it has no GitHub
   Actions copy: after the apply, add `dolphin-maps-loop-signals` to dolphin-maps' repository variable
   `LOOP_LAMBDA_FUNCTIONS` (output `dolphin_maps_loop`) and run `deploy-loop.yml`. From a metal box, store
   `dolphin-maps/drives-read`: a read-only token for the drives database alone (the Turso platform API's
   `auth/tokens?authorization=read-only` for that database, with `turso/api-token`), the database's https URL, and the
   id of the account whose drives it reads, as JSON `DRIVES_DB_URL`, `DRIVES_DB_TOKEN`, `DRIVES_OWNER_ID`, from stdin.
   The box's role can put it and cannot read it back. Invoke `{"mode": "signals"}` once by hand and read
   `journal/signals/` (counts only), then set `dolphin_maps_signals_enabled = true` and apply.
5. **The trivia pass** (`dolphin-maps-loop-trivia`, daily 03:30, `dolphin-maps-trivia.tf`), on its own switch: after the
   apply, on a jumpbox add `TRIVIA_QUEUE_TOKEN` to `dolphin-maps/trivia`: production's value from
   `workers-prod/dolphin-maps`, merged into the JSON Terraform seeded (keep the four `R2_` keys), from stdin or a 0600
   file, never on a command line. Add `dolphin-maps-loop-trivia` to `LOOP_LAMBDA_FUNCTIONS`, run `deploy-loop.yml`,
   invoke `{"mode": "trivia"}` once by hand and read `journal/trivia/`, then set `dolphin_maps_trivia_enabled = true`
   and apply.

Every setup script also gives an account that has no user-level agent instructions a
starting file (`user-agents.tf`): `~/.codex/AGENTS.md`, which Codex reads, with
`~/.claude/CLAUDE.md`, which Claude Code reads, as a symlink to it. The text is
`scripts/user-agents.md` and nowhere else. `user-agents-seed` only creates: an account that
already has either file is left exactly as it is, so a re-run changes nothing and an edit
made on the box is kept. Changing `scripts/user-agents.md` therefore reaches new accounts
only. It applies to `ubuntu` on the metal boxes and admin boxes and to every account on
`nextjs-dev`, and arrives with the setup script: at first boot on a fresh box, through
`setup-sync` on `nextjs-dev`, at the next boot on a metal box, and on an admin box only when
its setup script is re-run. Once a box has the script, an account can also seed itself by
running `user-agents-seed`.

## Where alerts go

Every alarm and alert in this account publishes to one SNS topic, `cost-alerts` (`cost-alerts.tf`). It is emailed
to the owner, and `alert-telegram.tf` also sends it to Telegram as short readable lines:

- an alarm entering ALARM is "🔴 name: the first sentence of its description";
- "✅ name recovered after N min" follows only an ALARM that was sent;
- an alarm that fires more than 3 times in 6 hours sends one "🔁 … is flapping" and is muted for 6 hours;
- anything else (budgets, the security digest, auto-reboot) is its subject and the start of its body.

The bot is set up once by the owner: create it with @BotFather (`/newbot`) and send it any message. The chat id is
`message.chat.id` in `https://api.telegram.org/bot<token>/getUpdates`. Then, from a 0600 file holding
`{"bot_token": "...", "chat_id": "..."}`:

```bash
aws secretsmanager put-secret-value --region us-west-1 --secret-id alerts/telegram --secret-string file://<file>
```

Until the secret has a value, the function does nothing. Its own failures (`alert-telegram-errors`) still reach the
email.

### Family production's changes at Cloudflare

`family-prod-change-watch.tf` tells the owner, by mail and Telegram, of changes to Family production at Cloudflare that
are not a release. It is on (`family_prod_change_watch_enabled`). The file's header has what it watches, what to do at
the first apply, and the drill to run on staging.

### Family staging's alarms

`family-staging-alerts.tf` is the way to the owner for alarms raised inside Family's staging account (email and Telegram,
`modules/family-alerts`), with alarms on sign-in mail that bounced, and on a database that can be restored to nothing newer than an
hour ago. The owner agreed to it on 2026-12-23 (under $3 a month, with Family's own Telegram bot).

**In this order:**

1. **Tell the owner first,** then apply. Nothing has to be there before it, and no private value is needed.
2. **Right after the apply, on the jumpbox,** give the bot its two values. They come from `family/telegram-bot` and `alerts/telegram` in this account. **The first has to be filled once, by the owner:** the
   token from the chat with @BotFather, put in on the jumpbox. And the owner presses Start in the chat with the bot, or it may not write. In a chat with one person,
   Telegram's number for it is the same for every bot. This puts both into the empty secret in Family's staging account, and shows neither:

   ```bash
   set -o pipefail
   family() { # an aws command in the Family account
     local id ak sk st; id=$(terraform output -json family_terraform | jq -r .account_id)
     read -r ak sk st < <(aws sts assume-role --role-arn "arn:aws:iam::${id}:role/OrganizationAccountAccessRole" \
       --role-session-name family-alerts --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text)
     [ -n "$st" ] || { echo "no session in the Family account" >&2; return 1; }
     AWS_ACCESS_KEY_ID=$ak AWS_SECRET_ACCESS_KEY=$sk AWS_SESSION_TOKEN=$st aws "$@"
   }
   value() { aws secretsmanager get-secret-value --region us-west-1 --secret-id "$1" --query SecretString --output text; }
   { value family/telegram-bot && value alerts/telegram; } |
     jq -sce '{bot_token: .[0].TELEGRAM_BOT_TOKEN, chat_id: (.[1].chat_id | tostring)}
       | select((.bot_token | type == "string") and (.chat_id | test("^[1-9][0-9]*$")))' | tr -d '\n' |
     family secretsmanager put-secret-value --region us-west-1 --secret-id family-alerts/telegram \
       --secret-string file:///dev/stdin --query Name --output text
   ```

   It answers `family-alerts/telegram`. If it says anything else, one of the two has no value, or the owner's chat is a group: then ask the owner.
3. **The confirmation mail.** Amazon sends the owner one mail, "AWS Notification - Subscription Confirmation". **The owner doesn't click the link in it,** but copies it and
   gives it to whoever works on the jumpbox, never into an issue or a pull request. A subscription confirmed by a click can be ended by anybody who has one of its mails.
   The jumpbox confirms it, in the same shell, with the `TopicArn` and the `Token` from the link:

   ```bash
   family sns confirm-subscription --region us-west-1 --authenticate-on-unsubscribe true --topic-arn "$TOPIC" --token "$TOKEN"
   ```

   The link is good for two days, and then Amazon ends the waiting subscription by itself: apply again, and a new mail comes. If the link was clicked, end that
   subscription (`family sns unsubscribe`) and apply again.
   `family sns get-subscription-attributes` has to say `ConfirmationWasAuthenticated: true`.
4. **See one arrive:** `family cloudwatch set-alarm-state --region us-west-1 --alarm-name family-staging-mail-bounced --state-value ALARM --state-reason "a test"`,
   then the same with `OK`. The owner says that both came, by mail and on Telegram. If Telegram stays silent, the owner opens the bot and presses Start, since a bot can't
   write first.
5. **Look at every alarm once.** One that went off before both ways worked told nobody, and CloudWatch says nothing again while it stays on:

   ```bash
   family cloudwatch describe-alarms --region us-west-1 --alarm-name-prefix family- --query 'MetricAlarms[?StateValue!=`OK`].[AlarmName,StateValue]' --output text
   ```

   It has to answer nothing, 20 minutes after the apply at the latest. Otherwise look for the cause. If it is a real one, set that alarm to `OK` as in step 4: CloudWatch then finds
   it still on and tells the owner.
6. **In dolphin-labs,** the staging stack is applied with the output `family_staging_alerts` (dolphin-labs-hq/dolphin-labs#8877). It brings the app's own alarms.
   Where Terraform's outputs can't be read, both ARNs follow from the account number in `/infra/family`: the topic `family-alerts` and the configuration set
   `family-staging-sign-in`, in us-west-1.
7. **Only when that apply is done and staging has sent a sign-in code after it,** `family_staging_sign_in_events_enabled`, in a change of its own. **Any earlier, staging could
   no longer send sign-in codes.** The plan refuses it while the API may not send with the new settings.
   To see it once, ask staging three times for a sign-in code for the SES mailbox simulator's bounce address (in SES's documentation).

**Back,** in the opposite order: step 7's switch off, then dolphin-labs' stack without the output, then this one off.

### Family, seen from outside

`family-outside.tf` asks Family's public staging address every minute whether its API and its sync service answer, once
over IPv4 and once over IPv6. After 5 failed or missing minutes in a row, `family-staging-not-answering` goes off: one
message for the whole outage. A release takes staging away for about 2 minutes and stays under that.
It also speaks when the API reports its deletion sweep late, or says nothing it knows of it, for 5 minutes, and when the public certificate has under
14 days left, and again under 7.

When the API says `visitorAddress` is neither on nor off for 10 minutes, `family-staging-visitor-address` says so (an
API without the word counts for neither; its first reading may send one recovery).

After the apply, look at `family-staging-not-answering` once: it must be OK within 10 minutes. Until its first results
arrive it may send one ALARM and one recovery. The sweep and certificate alarms may each send one recovery too.

The API also says whether its database's access rules are as they were set. Two more alarms read that:
`family-staging-database-rules-differ` goes off at the first reading that they aren't, and
`family-staging-database-rules-unclear` after 5 readings in a row, one a minute, in which the API couldn't tell or didn't
say. Minutes in which Family is away count for neither, so a release or an outage leaves both as they are. The first clears
only when an API says `ok`. Each may send one recovery at its first reading. What to do is in dolphin-labs
`docs/family/PRODUCTION.md`, "A database rule changed".

## Backups, safety, and cost controls

A one-shot offline comparison of two restored, detached encrypted gp3 volumes is available
in the staging recovery account. The default `offline_ebs_compare = null` creates nothing.
Tag the two verified restore outputs with the same `Incident` and with
`EvidencePhase=before` and `EvidencePhase=after`. Supply their exact IDs, size in GiB,
and a UTC window of at most 24 hours using a private Terraform variable file. An optional
lowercase SHA-256 of a hostname enables exact-match counting without putting the hostname in
the configuration. Confirm the staged plan creates only the isolated lab and its attachments.

The temporary inspector has no Internet route, public address, login key or IAM profile.
It drops its network interface before mounting the volumes read-only with journal replay
disabled. Read the `EVIDENCE_RESULT` line from the inspector's latest EC2 console output.
It contains separate host and guest counts for selected persistence locations, bounded
plain-text log tails, and samples from persistent journals. An empty result is not a
comprehensive malware or log scan. Return the input to `null` and
apply cleanup from main. The lab owns the attachments but does not own or delete the evidence
volumes. Keep the variable file, plan and results private.

- AWS Backup covers the ARM and x86 roots, the Next.js root, the original jumpbox home
  volume, and the `jumpbox-2` root with daily, weekly, and monthly retention.
- The parallel box's persistent `/mnt/work` volume is protected from Terraform destroy but
  is **not backed up**. `prevent_destroy` is not a backup; keep important results elsewhere.
- The legacy primary vault keeps its governance Vault Lock. Existing primary and
  original `us-east-1` history retain their lifecycles; neither receives new scheduled
  fleet copies. The active recovery pipeline below replaces the old staging-copy
  path without replacing live disks or deleting that existing history.
- Daily cost reports, AWS Budget notifications (`daily-cost-alert`, all services, $200/day;
  `ec2-daily`, EC2 compute + EC2-Other, $150/day), runner-count/age alarms (from the
  `GitHubRunners` metrics the runner cleanup publishes every 5 minutes, with
  `runner-cleanup-silent` when it stops), the per-repo `too-many-app-runners-<label>` alarms,
  the `runner-scale-up-starved` alarm, and instance-status alarms publish through SNS/email.
  Account billing alerts are off, so nothing here reads `AWS/Billing`.
- The original jumpbox's protected home volume and the fully reproducible `jumpbox-2`
  provide two administration recovery paths.
- Terraform state is encrypted in S3 and locked with DynamoDB.

The active backup pipeline keeps **one new long-term history**, in the recovery account's
`ejc3-backup-recovery` logically air-gapped vault in **us-east-1**, separate from the
source account and region. It is immediately compliance-locked and uses an AWS-owned
key. The already-created empty west1 air-gapped vault remains untouched and receives
no new copies. Empty vaults have no backup-storage charge.

`fleet-backup-recovery` copies only the five configured fleet volumes. Unencrypted
ARM, x86 and jumpbox-home snapshots go directly to the final vault. The aws/ebs-encrypted
Next.js and jumpbox-2 roots first copy to `ejc3-backup-dr-cmk` in the main account's
us-east-1 region, then across accounts within that region. Live disks are not migrated.
Final retention uses the original UTC backup date: the first of a month gets 365 days,
other Sundays 30 days, and other days 7 days. This does not depend on temporary-copy TTLs.

Daily backup plans write to the unlocked `ejc3-backup-processing` vault
with **no expiration while a copy is pending**. Only confirmed final copies permit
source cleanup. The controller keeps the latest CMK checkpoint for each encrypted root
until a verified successor exists: deleting every checkpoint would force expensive
full transfers again. Older checkpoints are removed only with complete copy lineage.
Recovery-point deletion is granted only by those two temporary-vault policies. AWS
Backup also forwards the underlying EC2 deletion using the controller's credentials;
that permission requires Backup in `aws:CalledVia`, our snapshot owner and pipeline
tags. Direct EC2 deletion remains explicitly denied. The two untagged bootstrap CMK
seeds were removed after verification; their exact-snapshot exceptions are disabled
by the completed cutover. The controller cannot
delete legacy history or final recovery points. Copy failures retain pending
data and raise alarms rather than silently expiring it. Stalled cleanup costs storage.

The September 8, 2026 cutover followed five successful detached-volume restore tests
(including validation and test-volume removal), verified final-copy lineage for all
five new captures, and actual removal of all seven disposable processing/bootstrap
snapshots. Both current CMK checkpoints, ten final points, and all 97 legacy points
and their lifecycles were preserved. The two fleet selections now use the daily
processing plans; the old plans remain for history but no longer select fleet volumes.
Both rollout gates stay true. Monthly restore tests remain scheduled for the eighth
at 12:00 UTC; the past one-off definitions are retained only for audit.

For a genuinely new deployment, cold bootstrap must start with both cleanup and
selection-cutover gates false. Do not reset the gates on this deployed pipeline. Bootstrap
leaves the existing daily/weekly/monthly plans and their selections unchanged; it seeds
from their latest recovery points and has no recovery-point deletion permission.
Roll out with fresh full Terraform plans in this order:

1. Apply the new destination/controller with both gates false. Require recent
   COMPLETED final points for all five exact source ARNs, both required CMK checkpoints
   encrypted with `alias/fleet-backup-dr`, and completed job-to-point lineage.
2. Set `backup_initial_capture_at` in `backup-restore-canary.tf` to a future UTC minute
   and apply the one-off processing capture. It backs up the same five volumes into
   the processing vault with no expiration and the required provenance tag, without
   moving either existing backup selection. Keep both cleanup and cutover gates false.
3. Set `backup_initial_restore_at` in `backup-restore-canary.tf` to a UTC minute at
   least 30 minutes in the future. Once step 1 has verified all five initial final
   copies, steps 2 and 3 may be applied together and run in parallel: restoring from
   the final vault does not depend on the new processing capture finishing. These
   are date/year crons, not recurring tests. The restore plan selects the latest
   completed point per volume, which may be a newer copy arriving during capture;
   record the actual recovery-point ARNs used by its jobs and verify their copy lineage.
4. Before enabling any recovery-point cleanup, require both independent checks:
   the five new processing captures have exact COMPLETED final copies and both CMK
   successor checkpoints; and all five initial restore jobs are COMPLETED, validation
   SUCCESSFUL, with test resources successfully deleted. Metadata verification does
   not prove guest data or boot integrity. Inspect copy/restore logs; do not infer
   success from Terraform apply.
   If a restore attempt fails, repair the evidenced cause, retain its job history,
   and set a new future `backup_initial_restore_at` for the same one-off plan.
   The controller checks a current-attempt job for every configured source volume.
   Rescheduling does not clear a preceding failure: the new job must complete,
   validate, and delete its test resource first. Missing or unfinished current jobs
   alarm after the one-hour start window plus one hour of propagation grace.
   Older jobs still receive validation/cleanup, and their failures remain in AWS
   job history and logs. Require all five jobs from the new attempt to pass.
5. Set only `backup_recovery_cleanup_enabled=true` and apply the two temporary-vault
   cleanup grants and controller update. Existing selections must remain unchanged.
   Verify the five processing captures and superseded CMK checkpoints actually disappear,
   not merely that deletion returned HTTP 200; keep each newest checkpoint. A permission
   failure must retain data, not lead to a broad identity-policy deletion grant.
   AWS can return HTTP 200 yet leave a point `EXPIRED` when its forwarded EC2 call
   fails authorization. Inspect the recovery point's status message and CloudTrail;
   after repair, the controller retries only expired points with the same complete
   final-copy lineage (and a strictly newer verified successor for CMK checkpoints).
   An expired processing retry also checks its provenance tag. Errors remain visible
   until the point disappears. Verify underlying snapshot absence as well.
6. Only after that cleanup acceptance succeeds, set `backup_recovery_cutover_enabled=true`
   and apply the two changed selections plus the controller's acceptance handoff.
   Their preconditions reject cutover while cleanup is disabled; replacement creates
   the new selection before removing the old one. This verified handoff retires the
   one-off health check so eventual AWS job-history expiration cannot create a false
   alarm; monthly per-volume restore checks and historical test-volume cleanup continue.
   Verify an EBS `copySnapshot` event reports incremental copying on a
   subsequent cycle before claiming measured incremental-transfer savings. Keep the
   past one-off capture and restore definitions for audit; their explicit years prevent
   recurring test jobs.

Main-account us-east-1 EBS `copySnapshot` completion events are retained for seven days
in CloudWatch Logs `/aws/events/fleet-backup-copy-snapshots`. Correlate each event's
source and destination snapshot IDs with Backup copy-job lineage before using its
`detail.incremental` value as evidence for the CMK checkpoint leg. This log does not
recover old events or prove the service-owned final air-gapped storage leg.

Existing recovery points keep their original lifecycles and age out normally; switching
selections does not shorten them. Never bulk-delete old history. Preserve the unmanaged
`fcvm-backups` vault's two indefinitely retained snapshots. Do not add compliance locks
to the temporary processing/checkpoint vaults. Final-vault immutability is not absolute
protection against AWS account closure.

The recovery plan `fleet_monthly_detached_ebs` runs on the eighth at 12:00 UTC. It
restores encrypted, detached test volumes only: no instance launch, volume attach,
or administrator role. Both initial and monthly tests explicitly use the recovery
account's us-east-1 `alias/aws/ebs` key: copied restore metadata can still reference
the original source-account key. This changes only test volumes, not live disks or
the final vault's AWS-owned encryption. Validation checks metadata/isolation, not
filesystem contents or bootability. The restore role also needs `kms:ReEncryptFrom`
on the final vault's exact service-owned source key, through EC2 in the recovery
region. Without it, EC2 initially returns a volume ID but the volume disappears
when asynchronous key authorization fails. The pinned provider does not expose
the air-gapped key, and its standard-vault data source rejects this vault type.
`backup_recovery_source_key_arn` therefore pins the exact public key ARN verified
with `DescribeBackupVault`; the vault has `prevent_destroy`. Recheck the pin against
live vault metadata after any deliberate vault recovery/replacement. It does not
grant access to every key in other accounts.
AWS Backup starts cleanup after successful validation (or the two-hour validation
window); the controller checks expected per-volume jobs and backs up cleanup after four hours.
Require a real successful restore/validation/cleanup cycle before claiming recovery
testing is proven. Five east1 tests cost $7.50 plus roughly $0.094 per hour retaining
all restored volumes. At September 7 pricing and measured written snapshot sizes,
east1 air-gapped storage starts around $39.85/month (693 GiB at $0.0575), plus roughly
$5.78 for the two rolling CMK checkpoints (115.5 GiB at $0.05). These are baseline
estimates, not a fixed bill: changed blocks, temporary-source lifetime, old history
aging out, transfer, KMS/API usage and restore tests add cost. A one-day source TTL
would retain nearly a continuous extra baseline; cleanup after verified completion
avoids that steady-state design, but slow or failed copies still accrue storage.

The jumpbox's gp3 volumes are capped at 125 MB/s. Never run broad recursive searches across
`/home/ubuntu` or `/tmp`; one such scan saturated both disks and made SSH unusable. Scope
searches to the repository, prefer `rg`, and move large scans/builds to ARM or the parallel
box.

## Regional security defaults

`security-defaults.tf` manages 136 account settings: four defaults across 17 enabled
regions in both the main and recovery accounts (34 account/region combinations).
Coverage is `ap-south-1`, `ap-northeast-{1,2,3}`, `ap-southeast-{1,2}`, `ca-central-1`,
`eu-central-1`, `eu-north-1`, `eu-west-{1,2,3}`, `sa-east-1`, `us-east-{1,2}` and
`us-west-{1,2}`. Newly enabled regions must be added explicitly; this does not enable
opt-in regions. `security-regions.tf` reuses the existing primary/DR providers and
adds only the missing regional aliases, with the existing recovery-account admin role.

- EBS encryption by default protects new volumes and new snapshot copies. Existing
  disks and snapshots are not re-encrypted; snapshots of an existing volume still
  inherit that volume's encryption. No KMS key is created or changed. The deferred
  existing-disk migration is not part of this rollout. See [EBS encryption defaults](https://docs.aws.amazon.com/ebs/latest/userguide/encryption-by-default.html).
- Snapshot `block-all-sharing` prevents new public sharing and also blocks public
  access to already-public owned snapshots. Private sharing and cross-account backups
  remain allowed. It does not erase the underlying public permission: disabling the
  block could re-expose old public snapshots. EBS-backed AMI public sharing is a
  separate control. See [snapshot public-access blocking](https://docs.aws.amazon.com/ebs/latest/userguide/block-public-access-snapshots.html).
- IMDS `HttpTokens=required` is the default for future launches, not hard enforcement:
  explicit launch options can override it. Existing instances are not changed. The
  pinned provider also writes `no-preference` for the regional endpoint/tag defaults
  and `-1` for the hop limit, matching the September 8 inventory's unset values.
  Review any non-default regional metadata setting before applying. See [regional IMDS defaults](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/configuring-IMDS-new-instances.html).
- SSM document public sharing is blocked by the regional service setting
  `/ssm/documents/console/public-sharing-permission = Disable`. This prevents new public
  shares; it does not revoke existing public shares or affect private account sharing,
  use of AWS-owned documents, SSH, or Session Manager. September 12 preflight found
  public sharing permitted in all 34 pairs, with two owned documents and no public
  shares. Require `get-service-setting` to report `Disable` everywhere after apply.
  The Terraform resource has `prevent_destroy` because removing it would reset the
  service default and permit public sharing again. See [SSM document sharing](https://docs.aws.amazon.com/systems-manager/latest/userguide/documents-ssm-sharing.html#block-public-access).

These settings have no recurring service subscription and create no detectors, log
pipelines, keys or compute. Ordinary future storage, copy and KMS usage still costs
money; in particular copying with a different key can require a full snapshot copy.
This is separate from the approved paid monitoring foundation, not evidence
that security logging/detection is active. Public SSH/ET, Cloudflare Access service-token access and
the verified backup plans, recovery history and cleanup permissions remain unchanged.

Before applying, read the full fresh plan: expect only these regional account settings,
no instance, volume, backup or access-policy changes. Inventory owned publicly restorable
snapshots in both accounts using `describe-snapshots --owner-ids <account-id>
--restorable-by-user-ids all` in every listed region; investigate any result before
changing its public visibility. After applying, require an empty follow-up plan and
read back `get-ebs-encryption-by-default`, `get-snapshot-block-public-access-state` and
`get-instance-metadata-defaults` in all 34 combinations. Expect `true`,
`block-all-sharing` and `AccountLevel.HttpTokens=required`, respectively. Account defaults
do not prove existing hosts or disks have been remediated.

## Security monitoring rollout

The owner approved the monitoring foundation on September 8, 2026, at approximately
$9/month fixed plus metered usage. Deployment requires the reviewed-plan, regional
compatibility and delivery gates below; approval is not evidence of live delivery. The
owner separately approved paid scanning on September 12, 2026. Live readback now
confirms the five-account/region Config, Security Hub CSPM and Inspector stage described
below is enabled; the known alert's actual mailbox receipt was independently verified
before rollout. Service enablement is not a claim that all findings are remediated.

`security-monitoring.tf` and `modules/security-region/main.tf` define the monitoring
foundation in both accounts across all 17 currently enabled regions (34 account/region
pairs). The foundation records organization-wide management events and object access
to the Terraform-state and dev-script buckets, enables base GuardDuty, and records
traffic for the three active VPCs. Regional EBS, IMDS and snapshot-sharing defaults
and the free external-access analyzers have independent owners; these monitoring
modules do not recreate them. Monitoring does **not**
migrate existing disks, restrict the required public SSH/ET access, remove Cloudflare
service-token access, or change the verified backup pipeline.

For a new deployment, roll out the foundation first with
`local.security_posture_enabled = false`. After delivery acceptance, a usage/cost review
and separate owner approval, enable that single bootstrap gate
for Config, Security Hub CSPM foundational checks and Inspector EC2/Lambda scanning:
main account `us-west-1`, `us-west-2`, `us-east-1`, and recovery account `us-west-1`,
`us-east-1`. The final recovery vault is in `us-east-1` and must not be omitted.
Config records global IAM once per account; EC2 instances, interfaces and volumes use
daily recording to bound runner churn, so those posture checks can lag by 24 hours.
Daily recording produces a configuration item only when the last recorded state has
changed; it is not a daily charge for every unchanged resource. Other supported
resources are recorded continuously. This uses the existing CSPM API, not the newer
Security Hub Essentials bundle. See [Config recording](https://docs.aws.amazon.com/config/latest/developerguide/select-resources.html)
and [CSPM pricing](https://aws.amazon.com/security-hub/cspm/pricing/).

GuardDuty uses the pinned provider's `aws_cloudcontrolapi_resource` for the single
`AWS::GuardDuty::Detector`, because its typed detector feature enum predates
`AI_PROTECTION` and `AI_ANALYST`. This is still Terraform-managed, without a second
CloudFormation stack or provisioning script. The initial request explicitly disables
every regionally supported optional feature, including AI Protection and runtime agents.
`AI_ANALYST` is specified only in the ten regions where AWS currently offers GuardDuty
Investigation; the explicit regional list lives in the module. The September 8
single-region compatibility check confirmed that requesting this unavailable feature
in `us-west-1` is rejected even with status `DISABLED`; no detector was created.
See [GuardDuty Investigation availability](https://docs.aws.amazon.com/guardduty/latest/ug/guardduty-investigation.html).
Supported features must be present and disabled in live readback. A documented
unavailable feature may be absent or disabled, but any unexpected enabled feature or
nested agent still fails the postconditions. Missing fields are never a blanket
substitute for disabling supported features. Regional handler support must still be
verified during deployment: schema validation is not proof that each regional service
accepts every feature. Do not silently omit an unsupported feature or accept an
unreviewed provider upgrade. See [CreateDetector defaults](https://docs.aws.amazon.com/guardduty/latest/APIReference/API_CreateDetector.html)
and [Cloud Control resource](https://registry.terraform.io/providers/hashicorp/aws/6.64.0/docs/resources/cloudcontrolapi_resource).
The pinned generic resource has no import handler. Preserve versioned Terraform state;
if its state entry is lost, recover the reviewed state version rather than creating a
second detector. A failed live-property postcondition requires an administrator to
diagnose and review a repair or future typed-resource migration; it does not perform
automatic remediation. Never remove `prevent_destroy` merely to make a plan pass.

After the separate 136 regional defaults, 36 external-analysis resources and two
global S3 controls, the monitoring foundation adds 293 managed Terraform resource
instances plus one existing SNS topic-policy update; the posture gate adds 45 more.
These are source counts, not
a substitute for the fresh plan. Many are free control settings or permissions, not
individually billed workloads. No existing compute, volume or backup resource should
be replaced by this rollout.

Security findings, root-account activity (including read-only management calls),
and high-risk IAM, network, KMS and backup changes reach the `cost-alerts` SNS topic
through the digest Lambda in `security-alert-digest.tf` (since 2026-10-19, when one email
per finding update reached 3,608 in a day and SNS disabled email on the topic): each
finding is mailed once, immediate sources at once and Security Hub and Inspector in a
digest, at most one message a minute. Inspector and GuardDuty use their native
finding events only; their Security Hub imports are excluded from forwarding to avoid
duplicate notifications. Foundational checks and other Security Hub products retain
their existing notification path. Normal processing/checkpoint cleanup does
not page the owner; deletion attempts against legacy/final backup history do. Every
region has two disjoint forwarding rules sharing one encrypted 14-day dead-letter
queue; each event pattern stays within AWS's default 2,048-character limit. A
five-minute read-only watchdog verifies enabled rules, exact event filters and targets
(destination, execution role, retries and DLQ), and queued events in all 34 pairs,
plus the digest pipeline behind the central rule (its event source, its topic, its
flush schedule and its DLQ).
It alternates regional failure-metric queries between the two rules: each rule is
sampled every ten minutes with a fifteen-minute lookback, preserving the approved
CloudWatch retrieval budget. Central delivery metrics are still sampled every five
minutes. Independent missing-heartbeat and Lambda-error alarms cover observer failure.
It never consumes or deletes queued events.
Both the regional audit rule and the central notification rule use
`ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS`: forwarding to a custom bus does
not provide a documented exemption from the read-only management-event rule state.
Their event patterns stay unchanged, and the watchdog checks both states. See
[AWS read-only management-event routing](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-service-event-cloudtrail-management.html).
Regional event-bus forwarding targets retain their execution roles and regional DLQs,
but omit `retry_policy`: AWS rejects that setting for
[event-bus targets](https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_events_targets.EventBusProps.html).
The central SNS target still has a one-day/185-attempt retry policy; the watchdog's
Lambda target retains its five-minute/two-attempt policy. Target readback checks this
distinction exactly rather than ignoring retry settings.
The S3 audit archive has 90-day **governance** retention and one-year expiry; privileged
administrators can bypass governance, unlike the recovery vault's compliance lock.
Config/Session Manager records use a separate versioned bucket. Only standard SSM shell
sessions are transcribed; SSH, Eternal Terminal and SSM port forwarding are not. The
builder instance role receives only bucket-location/encryption metadata reads and
transcript-prefix writes, not transcript reads or broader S3 access. Runner/builder
and shared jumpbox role grants follow their existing optional-resource gates.

An apply is not delivery proof. Require a fresh empty plan, then read back trail logging
status and recent digest/log objects, all three flow-log delivery statuses/objects,
regional detector/feature/analyzer configuration, event targets and DLQ policies,
three clean watchdog executions, and five healthy delivery alarms. Confirm SNS metrics
and the actual email for a known event. A GuardDuty sample finding is a **synthetic
service write** and sends a real notification; use it only as an explicitly authorized
acceptance canary, not as a read-only check. Without an observed matching event, record
the end-to-end alert path as unproven. A later posture rollout also requires Config
recording/delivery, enabled CSPM standards and Inspector coverage checks; managed/agentless
scan coverage is not established merely by enabling the service.

September 8, 2026 deployment receipt: infrastructure revision `80bbd3a` was applied and
a fresh full Terraform plan reported no changes. Readback verified 34 base-only GuardDuty
detectors, 70 routes (68 regional forwarding targets, the central SNS target and the
watchdog schedule target), three clean watchdog executions and five healthy delivery
alarms. The RSA-2048 signature of one initial main-account `us-west-1` CloudTrail digest
was verified; it referenced zero log files, and no event-log bodies were read. Event-log
hashes/full-chain integrity, actual email receipt, an SSM session transcript and a
flow-log object from the quiet `us-west-2` VPC were then unproven. The September 12
checks below close those delivery gaps.

September 12, 2026 acceptance: the owner-authorized GuardDuty high-severity sample
`570453a9836e4b60be3faecb4ec18612` (`Backdoor:EC2/C&CActivity.B!DNS`, severity 8,
`sample=true`, fictitious instance `i-99999999`) was created at 18:06 UTC. The regional
forwarder and central SNS target each recorded one successful invocation, and SNS
recorded one publication, two deliveries to its existing email/Lambda subscriptions,
and zero failures. A preceding severity-2 SSH sample was below the intended notification
threshold. Read-only access to the owner's configured mailbox verified the exact positive
sample message received at 18:06:30 UTC; this closes the delivery gate without inferring
mailbox receipt from SNS metrics or claiming the owner had read the message.
Four clean 34-region watchdog
executions and all five healthy alarms were read back. A bounded standard SSM shell
session on fcvm produced a 426-byte encrypted, versioned transcript whose unique test
marker was verified after the session terminated. Retained September 9 S3 flow-log
objects match the exact active west2 flow-log ID; west2 compute was stopped during
this check and no extra instance was launched. All three flow logs report successful
delivery and have matching objects. CloudTrail digest signatures, chain links and
referenced log hashes were verified with the official CLI for a bounded 15:00–17:00 UTC
window across all 34 account/region pairs (102/102 digests and 1,074/1,074 logs valid).
This window is not a claim of integrity for all historical log objects; audit log
bodies were not printed or sent to development hosts.

September 12 paid-posture acceptance: all five Config recorders report recording and
successful snapshot delivery. Exact snapshot objects from every pair are nonempty,
AES256-encrypted and versioned in the separate records bucket. Four pending channels
received one owner-authorized `DeliverConfigSnapshot` acceptance trigger each; the
recovery account's west1 channel delivered naturally. All five AWS Foundational Security
Best Practices subscriptions report `READY`; Inspector EC2 and Lambda report `ENABLED`.
The first enrollment outlasted three provider create waiters but completed in AWS;
only independently verified resources may have their timeout taints cleared, never
disable/recreate working scanners to recover from a waiter timeout. Creation waits
are now explicitly bounded at 20 minutes for these two resource types.

Initial coverage verified successful package scans for ten Lambda functions and all
six running EC2 instances, including both temporary runner acceptance hosts. The stopped
x86 and I/O boxes had inactive coverage in this initial inventory. The other three
posture pairs had no EC2 instances or Lambda functions to scan. Inspector uses its hybrid EC2 mode, so
agentless fallback may incur temporary snapshot charges. ECR, Lambda code and code
repository scanning remain disabled; GuardDuty optional protection and runtime agents
remain outside the approved base-only scope. Following the deduplication rule rollout,
three consecutive 34-pair watchdog runs at 18:53, 18:58 and 19:03 UTC were clean, and
all five delivery alarms were healthy.

Initial findings are a remediation backlog, not a failed deployment or a clean audit.
The bounded 19:03 UTC inventory found active high/critical package findings; exact
resource, package and remediation evidence is retained privately. Fixes require
package-owner, vendor-version and Ubuntu ESM entitlement checks; not every flagged
package has a currently available vendor fix.
Do not replace fcvm's custom nested-virtualization kernel or restart shared development
sessions as a side effect of a scanner rollout. Security Hub also reports intentional
public SSH/ET and disabled optional-service recommendations, alongside genuine control
gaps requiring separate review. No findings were suppressed or archived. Config's daily
EC2 inventory and initial control evaluation can lag; freshly enabled services may
temporarily retain stale failed controls. Recheck the actual service and resource
before treating every failed control as a new outage or authorizing extra paid services.

### Threat model and package-remediation priority

These are trusted-admin development hosts: owner/root access is intentional, not an
isolation failure. Application origins remain private behind Cloudflare Access, while
public SSH on 22 and Eternal Terminal on 2022 remain explicit requirements. This is
restricted application ingress, not zero public attack surface.

The intended impact boundary is explicit: a development-host compromise is bad;
a jumpbox compromise is catastrophic because it exposes AWS administrator authority,
Terraform state and control-plane credentials. Assume an attacker who compromises a
dev host can become root and take its instance-role credentials. Even then, that host
must have no path to jumpbox authority: no admin SSH key, forced-command key, SSM
command permission, or queue/other privileged delegation through a jumpbox. Dev-side
automation must use narrow, resource/tag-scoped IAM directly, never an admin-host hop.
This is an authorization boundary, not a claim that public jumpbox SSH is unreachable.
Jumpbox-facing vulnerabilities, agent/tool inputs and credential protection merit
stricter treatment than routine development-host package hygiene.

Prioritize exploitable public-facing vulnerabilities, authentication bypass, exposed
credentials, unauthorized AWS privileges, and unexpected public routes. Also prioritize
malicious webpages, repositories or build inputs gaining host execution, and escapes
across intended VM/sandbox boundaries. Outbound access and Cloudflare authentication
do not eliminate these risks.

Local-only privilege escalation affecting users already trusted with root is routine
maintenance unless it crosses another meaningful boundary. Scanner severity alone does
not justify purchasing Ubuntu Pro, rebooting shared hosts, removing development tools
or replacing fcvm's custom kernel. Review exploitability and actual exposure, then
schedule targeted maintenance. Under the owner's September 12 direction, ordinary
development-package findings are lower priority than these access and credential boundaries;
Ubuntu ESM enrollment is deferred, not an outstanding deployment gate. Dolphin's
installed kernel update still awaits a separately scheduled reboot; this policy does
not authorize interrupting shared sessions. Vendor fixes for every reported issue
are not yet available, and this risk acceptance does not mean the packages are fixed.

Keep scanners, alerts and the remediation backlog enabled. Preserve the dev-to-admin
credential boundary, credential-free ordinary CI, protected backups and Access policies.

**Outside users.** Two surfaces now let people outside the owner reach AWS resources this
repo runs. Unlike the dev hosts, they are not behind Cloudflare Access, and their users are
not trusted: multiplayer players get no shell anywhere, while a runner job gets root on its own
disposable VM (the `runner` account has passwordless sudo), so the boundary there is the VM,
its instance role and its network, not the account:

- **Games multiplayer.** The public lobby at `cc-games.org` (canonical; `cc-games.net` and
  `cc-games.app`, which is blocked on a school network, redirect to it)
  launches Fargate match engines, and anyone on the internet can connect to `play.cc-games.org`,
  `play.cc-games.net` or `play.cc-games.app`, one internet-facing ALB.
  A WAF (per-IP rate limit, AWS managed rules), join tokens, an origin allowlist, per-IP
  limits in the router and router-only engine ingress protect it. The engines' task role has
  no permissions and their egress is HTTPS-only. Their images deploy automatically: a push
  to colton-games `main` reaches production engines (and the router, and every migration) with
  no human step, and any branch's code runs in preview engines only. The lobby's launch limits are pinned by
  Terraform. The lobby holds no ECS permission: it can only invoke a launch function that
  builds every `RunTask` from fixed settings and refuses above AWS's own ceiling on concurrent
  engines (smaller for preview). The sweeper enforces that ceiling and each task's lifetime
  (about 4h15) every minute as a backstop, and only while its sweeps and `StopTask` calls
  succeed. See the threat model in
  [`docs/games-multiplayer.md`](docs/games-multiplayer.md).
- **Runners for other repos.** Every writer on `CoderColton/colton-games` and
  `dolphin-labs-hq/dolphin-labs` can run any code on our x86 spot runner VMs. They are
  ephemeral and have no inbound access, and the tokens that register them are out of reach.
  See "Threat model: runners for other repos" in [`GITHUB-RUNNERS.md`](GITHUB-RUNNERS.md).

For both, prioritize cost abuse (launches and VMs someone else can start), anything that
reaches an admin credential or another tenant's work, and anything that turns a public
request into host execution. Each document lists its open gaps and how to shut it off.

### Incremental monitoring cost

September 8, 2026 rate checks put the watchdog's CloudWatch component around **$8.06 per
30-day month**, not the whole monitoring bill: 622,080 metric queries (including the
higher São Paulo rate), four custom metrics and five standard alarms. The trail's
rotating customer key adds about $1/month. The first management-event trail copy has
no CloudTrail event charge; selected S3 data events cost $0.10 per 100,000 events.
Lambda, SQS, SNS, KMS requests, S3 storage/requests and flow-log delivery are additional.
See [CloudWatch pricing](https://aws.amazon.com/cloudwatch/pricing/),
[CloudTrail pricing](https://aws.amazon.com/cloudtrail/pricing/) and
[KMS pricing](https://aws.amazon.com/kms/pricing/).

Usage-based rates in the primary region include GuardDuty management analysis at
$4.40/million events and flow/DNS analysis at $1.10/GB, plus flow-log delivery to S3 at
$0.335/GB. The approved posture stage adds Config at $0.003/continuous or $0.012/daily
configuration item and CSPM at $0.001/security check. Security Hub service-linked
Config rule evaluations are not separately charged. Recent measured EC2 usage
(777.46 instance-hours over September 1–7, both accounts) and ten covered functions
including the new watchdog imply roughly **$10–13/month for Inspector** if that usage
continues; agentless scanning can also create billable temporary EBS snapshots.
See [GuardDuty](https://aws.amazon.com/guardduty/pricing/),
[Config](https://aws.amazon.com/config/pricing/), [CSPM](https://aws.amazon.com/security-hub/cspm/pricing/)
and [Inspector pricing](https://aws.amazon.com/inspector/pricing/).

For scale only, an assumed month with one million GuardDuty events, 5 GB analyzed logs,
5 GB flow-log delivery, 1,000 daily and 2,000 continuous Config items, and 10,000 CSPM
checks would be about **$59–62** including the above fixed components and projected
Inspector, before storage/API charges. Those event/configuration volumes are examples,
not measured forecasts or a spending cap. Review Cost Explorer usage types and GuardDuty
usage statistics after the first complete week; initial Config inventory, rapid runner
churn or unusually noisy network activity can raise the bill. The existing account-wide
cost alerts remain useful, but do not enforce a monitoring-only budget limit.

## Organization policy types

`security-organization.tf` lists the kinds of policy that the organization may use. Each kind is turned on for the whole
organization, so turning one on is a change of its own, before anything uses it.

**`RESOURCE_CONTROL_POLICY`** lets a policy on one account say who may reach that account's resources, whatever the
resources' own policies say. Its first use is Family's lock tables (`modules/family-key-locks`).

- **By itself it changes nothing in any account.** AWS attaches one policy of its own, `RCPFullAWSAccess`, to the root, every OU
  and every account. It lets everything through and grants nothing, and it can't be detached. AWS: until you attach policies of
  your own, ["all your existing IAM permissions continue to operate as they did"](https://docs.aws.amazon.com/organizations/latest/userguide/orgs_manage_policies_rcps_evaluation.html).
- **It never reaches** the management account's own resources, or calls that a service-linked role makes
  ([AWS](https://docs.aws.amazon.com/organizations/latest/userguide/orgs_manage_policies_rcps.html)).
- **Each policy of this kind is for one account,** never the root or an OU. A test lists the files that may have one, and each
  comes with a test of its own.

**Apply it by itself.** The plan must show one change, `aws_organizations_organization.security` updated in place, with
`RESOURCE_CONTROL_POLICY` added and nothing taken away. The provider then makes one call, `EnablePolicyType`.

**Check an account that has nothing to do with it, before and after,** for example Dolphin's, with its own role. Name things that the
role can really reach today. Each call has to succeed before the change, and give the same answer after it:

```bash
aws s3api get-bucket-location --bucket <one of its buckets>
aws dynamodb describe-table --region <region> --table-name <one of its tables> --query Table.TableArn
aws secretsmanager describe-secret --region <region> --secret-id <one of its secrets> --query ARN    # never its value
aws kms describe-key --region <region> --key-id <a key it manages itself, not one of AWS's> --query KeyMetadata.Arn
```

Then see that something which crosses accounts still works, since that is what this kind of policy could stop: the next
scheduled backup copy to the recovery account, and one deploy by a role that GitHub signs in to. From the management account:

```bash
aws organizations list-roots --query 'Roots[].PolicyTypes'                  # the three kinds, each ENABLED
aws organizations list-policies --filter RESOURCE_CONTROL_POLICY            # only RCPFullAWSAccess, until something uses it
aws organizations list-policies-for-target --filter RESOURCE_CONTROL_POLICY --target-id <the other account>   # the same
```

**To turn it off,** first take away whatever uses it, then take `RESOURCE_CONTROL_POLICY` out of the list and apply. AWS [detaches every
policy of that kind and does not delete them](https://docs.aws.amazon.com/organizations/latest/userguide/disable-policy-type.html), so after turning it on again, apply
to attach them again. In an emergency, one call from the management
account does it: `aws organizations disable-policy-type --root-id <root> --policy-type RESOURCE_CONTROL_POLICY`. AWS does that in the background: it is
done when `aws organizations list-roots` no longer lists the kind, and only then does the call that was refused get tried again. Once Family's lock
tables rely on it, that opens them to a mistake in their own policies, so put it back the same day.
**Never take out `SERVICE_CONTROL_POLICY`:** it would detach every account's guard at once.

## Account-wide S3 public-access blocking

`security-s3-account.tf` manages two global account controls, one each for main
and recovery, with all four S3 Block Public Access flags enabled. They cover current
and future buckets/access points in every region; unlike the future-only EBS defaults,
these controls can also block existing public access. They do not rewrite bucket
policies/ACLs, migrate disks, create paid monitoring services, or change public SSH,
Cloudflare service-token access or the verified backup pipeline.

Before deployment, the September 8, 2026 16:41 UTC read-only inventory found six main
account buckets and no recovery-account buckets. All six already had all four
bucket-level blocks, `BucketOwnerEnforced`, no bucket policies, no effective public
ACL grants and no S3 website configuration. All 34 regional access-point listings
and both multi-region listings were empty. No objects were enumerated or read.
Private operator evidence is in
`/tmp/aws-guardrails-review.inJgVqJ5/s3-public-metadata.json` and
`s3-access-point-metadata.json`; these ephemeral files are not cold-bootstrap inputs.
Recheck metadata if inventory changes before apply.

S3 combines account, bucket and access-point settings using the most restrictive
values. Fixed-principal private sharing remains possible; a public bucket policy can
cause `RestrictPublicBuckets` to block even its otherwise private cross-account grants.
Review intended S3 websites/sharing before changing these controls, and do not disable
the account block to make an unreviewed public policy pass. See
[AWS Block Public Access semantics](https://docs.aws.amazon.com/AmazonS3/latest/userguide/access-control-block-public-access.html).
Expect a fresh full plan with exactly two account-setting creates and no bucket,
object, policy or backup changes. After applying, require an empty follow-up plan and
read back `s3control get-public-access-block --account-id <account-id>` under each
account's verified credentials: all four flags must be true. Account-wide settings
propagate globally but not necessarily simultaneously across regions.

## External access findings

`security-external-access.tf` creates 34 external-access analyzers: one `ACCOUNT`
analyzer named `security-external-access` in each account/region covered by the
regional defaults above. It reuses the same providers and does not enable regions.
AWS lists external analysis at [no additional charge](https://aws.amazon.com/iam/access-analyzer/pricing/);
paid internal-access/unused-access analyzers and paid custom policy checks are not
enabled. Terraform also owns the two required `AWSServiceRoleForAccessAnalyzer` roles,
one per account (36 resources total). Each account's analyzers depend on its own role
to avoid racing first-time service-role creation. Only Access Analyzer can assume
this read-only, service-owned resource-metadata role; its trust/permissions are defined
by AWS, not custom grants to operators or workloads. No workload role gains permissions.
See [service-role boundary](https://docs.aws.amazon.com/IAM/latest/UserGuide/access-analyzer-using-service-linked-roles.html).

This reports supported resource-policy access from outside the account, including
public and cross-account sharing. It is not an access-control enforcement or proof
that all identity-policy escalation paths are closed. Intentional sharing between
the main and recovery accounts can generate findings because each account is its
own trust boundary. One finding shape is archived automatically: AWS Backup's own temporary share of an EBS
snapshot with its service account while it copies into the air-gapped vault (us-west-1 and us-east-1; #577).
No other finding is archived; inspect their resource,
principal and policy before deciding whether access is intended. Creating an analyzer
does not change public SSH, Cloudflare service-token access, disks or backup sharing.

This free stage does not add email delivery. Findings are available through the
Access Analyzer API; the separately reviewed monitoring stage can forward finding
events later. After the fresh full plan/apply, verify all 34 analyzers have exactly
`type=ACCOUNT` and `status=ACTIVE` using `list-analyzers`/`get-analyzer`, then inspect
active findings with `list-findings`. Allow the documented analysis delay (policy
changes can take up to 30 minutes); an immediately empty list is not a completed
security audit. Do not silently create a second analyzer or replace an existing
one if preflight finds account-level analysis already configured.

## Host access audit

`access-audit.tf` and `scripts/access-audit.py` report two kinds of activity to the operator:

- **Registered paths opened on a host.** The agent watches a private list of files and
  reports each open by another process, with the reader's executable, pid, user, command
  line, its process ancestry (pid and start time of each parent) and, when the reader's
  environment carries one, its `SSH_CONNECTION`. That variable is whatever the reader's
  environment says, so treat it as a lead, not proof of the source. It also reports when a
  registered file is modified, replaced or removed, and when its own sensor degrades.
- **Registered principals used anywhere.** Each registered host has an IAM principal whose
  policy denies everything. CloudTrail still records every call it makes, and a rule in each
  of the 17 enabled Regions forwards those calls to the `access-audit` bus in us-west-1.
  This covers every management event and the S3 data events the account trail already
  selects. Data-plane calls the trail does not record (an S3 object read in another bucket,
  a Lambda invoke) are not seen.

Everything that says *which* hosts, files and principals are registered is private. It is
held only in the `access-audit/config` secret and in Terraform state. Nothing in this
repository, its tests or its pull requests names it, and nothing should.

### What fires

| Signal | Where it shows | Alarm |
| --- | --- | --- |
| Registered path opened | operator email (per report, at most 20 per 10 minutes per host), `/security/access-audit` log stream for the host, `AccessAudit/FileRead` | `access-audit-file-read` |
| Registered path changed, sensor degraded or silent | the same three | `access-audit-tamper` |
| Registered principal made an API call | operator email naming caller, action, source IP and user agent; `AWS/Events TriggeredRules` for `access-audit-notify` | `access-audit-principal-use` |
| Agent stopped reporting (stopped, killed, host down) | no heartbeat for 15 minutes | `access-audit-heartbeat-<host>` |
| Principal notification could not be delivered | `AWS/Events FailedInvocations` | `access-audit-delivery` |

The `access-audit` CloudWatch dashboard shows all of them and the latest host reports.

**After a delivery failure, empty its dead-letter queue.** A forward or notification that fails
lands in a dead-letter queue (`access-audit-forward-dlq` in the Region of the failed rule, or
`security-central-delivery-dlq` in us-west-1 for the notification) and is kept 14 days. While it is
there, the security observer's `security-delivery-QueuedEvents` alarm stays in ALARM, so a later,
unrelated failure raises no new alarm. Once the cause is fixed, drain the queue into a private file
(the events carry the call or report that was missed, so keep them), deleting each batch only after
it is saved, until the queue is empty; the alarm then returns to OK:

```bash
( umask 077; set -euo pipefail
  Q=$(aws sqs get-queue-url --region <region> --queue-name <queue> --query QueueUrl --output text)
  while :; do
    batch=$(aws sqs receive-message --region <region> --queue-url "$Q" --max-number-of-messages 10 \
      --wait-time-seconds 5 --visibility-timeout 120 --attribute-names All)
    [ -n "$batch" ] && [ "$(jq '.Messages | length' <<<"$batch")" -gt 0 ] || break
    jq -c '.Messages[]' <<<"$batch" >> dead-letters.jsonl
    jq -r '.Messages[].ReceiptHandle' <<<"$batch" | while read -r handle; do
      aws sqs delete-message --region <region> --queue-url "$Q" --receipt-handle "$handle"
    done
  done
  aws sqs get-queue-attributes --region <region> --queue-url "$Q" --attribute-names \
    ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible ApproximateNumberOfMessagesDelayed )
```

It is empty only when all three counts are 0. A message a failed run left in flight stays invisible for
the 120-second visibility timeout: if any count is not 0, wait two minutes and run it again (the file is
appended to, so nothing already saved is lost). Read `dead-letters.jsonl`, act on it, then shred it.

This is the same for the other security dead-letter queues.

### Sensors

- **Linux:** fanotify permission events. The opener is held only while the agent reads its
  `/proc` entry, then always allowed, so even a reader that exits at once is identified.
  Opens are matched by inode, so a read through a hard link or another mount of the same
  file is reported under the registered path, with `opened_path` naming the one used.
  Files replaced or recreated are re-marked by the integrity check.
- **macOS:** `eslogger open` runs as its own launchd job (`<label>.helper`; the label is
  `local.<service name>` unless the registry sets `launchd_label`) and
  writes into a root-only FIFO the agent reads, so only `/usr/bin/eslogger` needs Full Disk
  Access. Give it that once: System Settings, Privacy & Security, Full Disk Access, **+**,
  Cmd-Shift-G, `/usr/bin/eslogger`. Until it has it, or whenever it stops, atime polling still
  reports reads (without the reader's identity) and the agent sends one `sensor silent`
  report. eslogger does not report processes in its own login session, which matters only
  when testing by hand. eslogger events are matched by path, so a read through a hard link
  under another name is caught by the atime poll (atime is per inode) without the reader's
  identity. Executables in `ignore_executables` are ignored by both.

### Rollout

The secrets are containers first, then values, then the full build, the same order as
other private values in this repository.

1. Merge, then on a jumpbox apply with the default `enable_access_audit = false`. This creates
   only the two empty secret containers and the always-present bus, roles, alarms and dashboard.
2. Write the registry. Read it from a file you then delete; never put it on a command line:

   ```bash
   aws secretsmanager put-secret-value --region us-west-1 --secret-id access-audit/config \
     --secret-string file://registry.json && shred -u registry.json
   ```

   Shape (placeholders):

   ```json
   {"hosts": {"example-host": {
     "principal": "example-principal-name",
     "files": [
       {"path": "/home/example/.config/example/settings", "owner": "example", "mode": "0600",
        "content": "key={{principal_access_key_id}}\nsecret={{principal_secret_access_key}}\n"},
       {"path": "/home/example/.example/notes", "owner": "example", "watch": false,
        "content": "{{random_hex:32}}\n"}
     ],
     "ignore_executables": [],
     "service_name": "example-name"
   }}}
   ```

   Templates: `{{principal_access_key_id}}`, `{{principal_secret_access_key}}`,
   `{{ssh_private_key}}` and `{{ssh_public_key}}` (one key pair generated per install), and
   `{{random_hex:N}}`. `service_name` (optional, default `hostmetricsd`) names the installed
   service and its paths; `launchd_label` (optional, `local.` prefix) overrides the macOS label.
   `watch: false` places a file without watching opens of it; use it for
   files that ordinary tools read on every run. `age_days` (default 120) back-dates each file.
   Choose paths no routine job reads: backup agents, indexers and file-sync clients would page
   you. The installer refuses to overwrite any file it did not place, and refuses a path whose
   directories include a symlink the file's owner could have made.
3. Set `enable_access_audit` to `true` in a commit, plan, read the plan, apply. Creating the
   principals and their keys trips the existing IAM-change security alerts; that is expected.
4. Install on each host. On the jumpbox, take that host's bundle from the generated secret and
   pipe it with the agent to the host (directly, or through the dev box that reaches it):

   ```bash
   # umask 077 in a subshell: bundle.json holds the reporter key, the planted key and any generated SSH private key,
   # so it is created 0600 and never readable by another account, even before the shred.
   # set -e and the EXIT trap: a failed copy or install fails the whole command, and the bundle is shredded either way.
   ( umask 077
     set -euo pipefail
     trap 'status=$?; shred -u bundle.json 2>/dev/null || true; exit "$status"' EXIT
     aws secretsmanager get-secret-value --region us-west-1 --secret-id access-audit/bundles \
       --query SecretString --output text | jq -c '."example-host"' > bundle.json
     scp scripts/access-audit.py example-host:/tmp/access-audit.py
     ssh example-host 'sudo python3 -I /tmp/access-audit.py install && rm /tmp/access-audit.py' < bundle.json )
   ```

5. Prove the delivery path without touching a registered file:
   `sudo python3 -I /usr/local/libexec/hostmetricsd/hostmetricsd test-alert` sends one email and
   log line labelled TEST, and exits nonzero naming any destination (log, metrics, email) that did not take it. With a `service_name`, the path is `/usr/local/libexec/<name>/<name>`.

Re-running the install replaces only files the agent placed and that are unchanged since. It stops the
running agent first, so the replaced files do not page as tamper, and starts it again at the end; an install
that fails in between leaves the agent stopped, which `access-audit-heartbeat-<host>` reports within 15
minutes, and re-running the install starts it.
`sudo python3 -I /usr/local/libexec/hostmetricsd/hostmetricsd uninstall` stops the service and
removes only those files. If an install fails part-way, fix the bundle and re-run the install:
it records each file as it is placed, so the retry takes over the ones already there. Removing a
host from the registry and applying deletes its principal, reporter, stream and heartbeat alarm.

### Tests

- `python3 -S -B scripts/test-access-audit.py`: offline (signing against the AWS-published
  SigV4 example, bundle validation, file placement and its refusal to overwrite, the eslogger
  stream and FIFO reader, reporting limits, integrity, and the Terraform boundaries).
- `sudo python3 -S -B scripts/test-access-audit-live.py`: the live Linux fanotify sensor.

## dolphin-labs news pass

dolphin-labs' team-news pass and its X-posts step run in the Dolphin account, from `dolphin-labs-hq/dolphin-aws`
(`news.tf`): the functions `dolphin-labs-news-pass` and `dolphin-labs-news-x`, their journal bucket, secrets, deploy
role and alarms. This account held the first copies until 2026-10-22; nothing of them is left here.

## Private browser manager

The application, its `browserctl` CLI and the CDP bridge for scripted jobs live in the public repository
[ejc3/browser-manager](https://github.com/ejc3/browser-manager): installation, usage, the viewer, the security model and
development are documented there. This repository provisions what it runs behind: the dedicated tunnels, DNS records,
owner-only Access applications and service tokens for `browsers.cc-games.dev` (fcvm-metal-arm) and
`mac-browsers.cc-games.dev` (the personal Mac), and the secrets that carry their credentials (`browser-manager.tf`,
`browser-manager-mac.tf`). It does not modify Dolphin Labs or its tunnel. Only the owner has Access permission.

### 1. Apply on your administration host

Use this repository's Terraform 1.10.3 and existing backend/provider setup. Review the plan
for the whole stack; do not use `-target` to bypass unrelated changes. No Terraform plan or
apply runs on the browser/dev host, and it does not delegate one to a jumpbox.

```bash
umask 077
bm_handoff=$(mktemp -d)
terraform init -lockfile=readonly
terraform plan -out="$bm_handoff/plan"
terraform apply "$bm_handoff/plan"
terraform output -raw browser_manager_env > "$bm_handoff/browser-manager.env"
```

The hostname is fixed at `browsers.cc-games.dev`. Terraform creates a dedicated tunnel,
DNS record, and owner-only Access application using the existing Google/one-time-PIN providers.
It does not reuse the kids' family policy or Dolphin's GitHub policy. The browser host needs no Terraform,
AWS administration credentials, or Cloudflare account API token.

Terraform stores the raw connector token in AWS Secrets Manager as
`browser-manager-tunnel-token` in `us-west-1`. The shared ARM/x86 dev-server instance role
can read only this secret through its dedicated policy. Fetching it requires no additional
AWS login; the Next.js, runner, and temporary-compute roles do not receive this grant.

Transfer the public environment file privately to the browser host, owned by the browser
user with mode `0600`. On the ARM/x86 host, retrieve the connector token as `ubuntu`:

```bash
umask 077
install -d -m 0700 /home/ubuntu/.config/browser-manager
bm_token_tmp=$(mktemp /home/ubuntu/.config/browser-manager/.tunnel-token.XXXXXX)
if aws secretsmanager get-secret-value --region us-west-1 \
  --secret-id browser-manager-tunnel-token --query SecretString --output text > "$bm_token_tmp" \
  && test -s "$bm_token_tmp"; then
  mv -f "$bm_token_tmp" /home/ubuntu/.config/browser-manager/tunnel-token
else
  rm -f "$bm_token_tmp"
  echo 'Tunnel token retrieval failed; the existing token file was preserved.' >&2
fi
```

The connector token and saved Terraform plan are sensitive. Do not print or check them in.
The application receives the public Access settings; only `cloudflared` receives the token
file path. A public URL cannot work until both this apply and the host installation are done.

Terraform also creates separate Cloudflare Access service tokens for OpenClaw viewers of
the AWS and Mac browser hosts. Each is accepted only by its exact Access application, and
the origin independently verifies that the signed JWT's `common_name` equals that token's
client ID. The client ID is public application configuration. The secrets are stored in
AWS Secrets Manager as `browser-manager-openclaw-access` and
`browser-manager-mac-openclaw-access`, and also in sensitive Terraform state. Resource
policies deny direct reads by dev and CI roles. Account administrators can still change
those policies; this is not an immutable boundary against an administrator.

The local Mac uses its existing AWS SSO login to assume
`browser-manager-openclaw-client`. That role can read only those two viewer secrets; it has no
Cloudflare administration, tunnel, or other Secrets Manager access. Configure the local
profile after apply. Obtain `browser_manager_openclaw_client_role_arn` with Terraform
on the administration jumpbox and hand that public ARN to the Mac operator; do not
run Terraform on the Mac. For this account the commands are (no credential value):

```bash
aws configure set profile.browser-manager-openclaw role_arn \
  arn:aws:iam::928413605543:role/browser-manager-openclaw-client
aws configure set profile.browser-manager-openclaw source_profile AdministratorAccess-928413605543
aws configure set profile.browser-manager-openclaw region us-west-1
```

Both service-token resources have `prevent_destroy`: replacing one changes the client ID
pinned in the browser-manager environment. Do not remove the guard for an ordinary
apply. A deliberate replacement requires a coordinated maintenance deployment: save
the corresponding `browser_manager_env` or `browser_manager_mac_env` output,
reinstall/restart that origin with its environment,
refresh the local viewer session, and verify both machine access and unauthenticated
denial. The existing owner-login policy stays attached throughout. A stale origin must
fail closed, not accept an arbitrary replacement service identity.

### 2. Install on the browser host

On fcvm-metal-arm, as `ubuntu`, the checkout is `~/browser-manager` (a clone of the public repository) and the
installer gets the transferred environment file and the tunnel token retrieved above:

```bash
git clone https://github.com/ejc3/browser-manager ~/browser-manager && cd ~/browser-manager
npm ci --ignore-scripts && npm run build
./scripts/install.sh /home/ubuntu/.config/browser-manager/browser-manager.env /home/ubuntu/.config/browser-manager/tunnel-token
```

To update: `git pull`, `npm ci --ignore-scripts && npm run build`, and rerun the installer with only the environment
file (the tunnel unit is left as it is). The installer restarts `browser-manager.service`, which restarts every desktop
(profiles and logins are kept); ask before doing it while someone may be using one. A desktop on an external profile
(`--profile`) can come back in an error state after that restart, because Chrome leaves its `Singleton*` lock links
behind: once `pgrep -f <profile path>` shows nothing, unlink the three links and `browserctl start <name>`.

### OpenClaw viewers

The OpenClaw viewer credentials are the service tokens above. On the Mac, from a clone of the public repository, with
the allowed hosts and the Access team in the environment (the helper takes them from nowhere else):

```bash
export BM_VIEWER_PROFILES='{"https://browsers.cc-games.dev":"secure-browser-viewer","https://mac-browsers.cc-games.dev":"secure-mac-browser-viewer"}'
export BM_ACCESS_ISSUER=https://ejc3.cloudflareaccess.com
aws --profile browser-manager-openclaw secretsmanager get-secret-value \
  --secret-id browser-manager-openclaw-access --query SecretString --output text \
  | node scripts/configure-openclaw-viewer.mjs secure-browser-viewer
aws --profile browser-manager-openclaw secretsmanager get-secret-value \
  --secret-id browser-manager-mac-openclaw-access --query SecretString --output text \
  | node scripts/configure-openclaw-viewer.mjs secure-mac-browser-viewer
```

An expired AWS SSO session must be renewed with `aws sso login --profile AdministratorAccess-928413605543` first; the
helper does not copy administrator credentials or bypass a failed login.

### Connector rotation

The AWS browser connector secret is Terraform-managed. For an intentional rotation, bump
`random_bytes.browser_manager_tunnel_secret.keepers.rotation`, review a fresh full plan, and
apply the in-place tunnel update and new Secrets Manager version. Never replace the tunnel,
DNS, Access application, or Mac connector. Read the replacement secret directly on ARM
using its instance role into a private temporary file, verify it, and atomically install it
as `~/.config/browser-manager/tunnel-token` (owner `ubuntu`, mode `0600`). Restart only
`browser-manager-tunnel.service`; the browser manager and its desktops stay running.
After a suspected exposure, also invalidate existing connections for this exact tunnel
through Cloudflare's connections API, then verify the new connector is ready. Rotation
alone prevents new connections with the old credential but does not disconnect old ones.
Never print either token or place it in command arguments, Git, or a dev-host AWS admin session.
Installed connector units read a local file; they do not automatically refresh from Secrets
Manager. A stopped AWS browser host (including x86) is not verified by an ARM rotation:
leave it stopped, and refresh its token through its own instance role before restarting
its connector on the next authorized boot. Do not start an extra replica against a different
browser manager, because Cloudflare would distribute traffic between unrelated desktops.
See [Cloudflare token rotation and connection invalidation](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/remote-tunnel-permissions/#rotate-a-compromised-token).

September 12, 2026 receipt: revision `cc87713` rotated the AWS tunnel in place and
published a new Secrets Manager version. ARM fetched it using its own instance role;
the installed file was verified `ubuntu:ubuntu`, mode `0600`. Existing connections were
invalidated and a new connector became healthy. The browser-manager process stayed
running; unauthenticated access returned the Access login redirect and the dedicated
service-token request reached the application with HTTP 200. The Mac tunnel was not
changed, and x86 remained stopped with the next-boot refresh requirement above.

### The personal Mac

`https://mac-browsers.cc-games.dev` is an independent browser manager on the personal Mac (native Chrome; see the public
repository), not the optional AWS Mac instance, with its own tunnel and Access application. Never run its connector with
the AWS browser tunnel token: Cloudflare would load-balance between two machines' browser lists.

Terraform runs only on the jumpbox. After reviewing/applying the full plan, export
`terraform output -raw browser_manager_mac_env` into a private environment file. The Mac's
connector credential is stored in Secrets Manager as `browser-manager-mac-tunnel-token`;
it is also sensitive Terraform state. Transfer that token and public environment file over
the existing authenticated SSH connection, owned by the Mac user and mode `0600`. Do not
print tokens or place them in Git, command arguments, browser profiles or LaunchAgent XML.
For later credential retrieval, the Mac's existing SSO administrator session can assume
`browser-manager-mac-connector`, which can read only that connector secret. No AWS
credentials are required by the running browser-manager or tunnel process.

The Mac still runs the application from an old checkout of this repository, project path
`/Users/ejcampbell/src/aws-browser-manager/browser-manager`. Do not `git pull` it: this repository no longer contains
the application, and pulling would delete the code its LaunchAgents run. The macOS installer keeps its installation tied
to that exact project path ("Another checkout owns this installation; keep its fixed path"), so move to the public
repository by putting its clone at the same path, in one sitting (the LaunchAgents keep running the old code until the
installer restarts them):

```bash
mv ~/src/aws-browser-manager ~/src/aws-browser-manager.before-public
mkdir ~/src/aws-browser-manager
git clone https://github.com/ejc3/browser-manager ~/src/aws-browser-manager/browser-manager
cd ~/src/aws-browser-manager/browser-manager && npm ci --ignore-scripts && npm run build
node scripts/install-macos.mjs /absolute/private/browser-manager.env
```

Remove `~/src/aws-browser-manager.before-public` once the Mac URL works.

## File map

| Area | Main files |
|---|---|
| Backend, providers, VPC, routing | `main.tf`, `.terraform.lock.hcl`, `variables.tf`, `runner-vpc.tf` |
| Admin hosts | `jumpbox.tf`, `jumpbox2.tf`, `jumpbox2-user-data.tf` |
| Metal dev boxes | `firecracker-dev.tf`, `x86-dev.tf`, `dev-user-data.tf` |
| Shared dev setup | `dev-instance-common.tf`, `dev-selfupdate.tf`, `dev-hop-key.tf`, `dev-ebs.tf` |
| Kids' environment | `nextjs-dev.tf`, `nextjs-user-data.tf`, `cloudflare.tf` |
| Shared I/O and burst compute | `io-box.tf`, `parallel-box.tf`, `parallel-box-watchdog.tf`, `scripts/parallel-box.sh` |
| GitHub runners and OIDC | `runner-autoscale.tf`, `runner-webhook-front.tf`, `runner-repos.tf` (per-repo tokens for the other repos' runners), `github-actions.tf`, `GITHUB-RUNNERS.md` |
| Recovery and monitoring | `backups.tf`, `backup-security.tf`, `security-monitoring.tf`, `security-alert-digest.tf` (security alerts reach `cost-alerts` through a digest Lambda: each finding mailed once, GuardDuty, CloudTrail audit and Access Analyzer at once, Security Hub and Inspector in a digest at most every 10 minutes, never more than one message a minute), `security-hub-automation.tf` (main-account control findings that are true by design, suppressed with the reason: no-NAT public IPs, GuardDuty and Inspector plans off for cost, the custom Config role, the nextjs-ct session policies, and key-only SSH on exactly the named groups until the Cloudflare VPN replaces it), `default-security-groups.tf` (every VPC's default security group, emptied), `modules/security-region/main.tf`, `cost-alerts.tf`, `fcvm-ec2-key-backup.tf` |
| Regional account defaults | `security-defaults.tf`, `security-regions.tf`, `modules/security-defaults/main.tf` |
| Free external-access findings | `security-external-access.tf` |
| Global S3 public-access defaults | `security-s3-account.tf` |
| The Dolphin member account: account and OU, its Terraform state bucket and the `dolphin-terraform` apply role that only nextjs-dev may assume (box-wide), Identity Center sign-in (owner admin, Steve read-only). Its own resources live in `dolphin-labs-hq/dolphin-aws` | `dolphin-account.tf`, `dolphin-bootstrap.tf`, `dolphin-identity-center.tf` |
| The astryx member account (Astryx sync): account and OU with a us-west-1 SCP, its Terraform state bucket, the `astryx-terraform` apply role (fcvm-arm pinned, and the owner's nextjs-ct container), `/infra/astryx`, and staging's hostname, tunnel and Access on `/native/login`. Its own resources live in `ejc3/astryx-infra` | `astryx-account.tf`, `astryx-stage.tf` |
| Private browser desktops (AWS and personal Mac) | `browser-manager.tf`, `browser-manager-mac.tf` (the app: github.com/ejc3/browser-manager) |
| Owner-approved shared EC2 Mac build lease | `mac-dev.tf`, `mac-dev-secrets.tf`, `mac-dev-teardown.tf`, `mac-pbox-tools.tf`, `scripts/macpbox.py`, `scripts/macpbox-cleanup.py` |
| SSH to EJ's MacBook and Colton's Mac through Cloudflare Access (`ssh mac`, `ssh colton-mac`): tunnels, Access, per-client service tokens, the clients' installer and the Mac-side connector setup | `macbook-ssh.tf`, `colton-mac-ssh.tf`, `mac-ssh-client.tf`, `scripts/mac-ssh-connector-setup.sh` |
| The metal boxes' box tools (pbox, gbox, wbox, codex-restart) kept equal to main daily, not only at boot | `metal-box-tools.tf` |
| The Macs' agent tools and the pinned Peekaboo | `scripts/mac-setup.sh`, `scripts/mac/` (`peekaboo-install.sh` holds the pin) |
| The dev accounts' agent instructions: AGENTS.md from ejc3/agents-md, and `~/.claude/local.md` from administration-only secrets (never in git) | `agents-md.tf`, `agent-local-md.tf` |
| The owner's hook that answers Claude Code's Bash approval prompts, on the owner's three dev accounts and own Macs; how to remove it is in `AGENTS.md` | `claude-allow-bash-hook.tf`, `scripts/claude-allow-bash-hook.pl` (what it decides), `scripts/claude-allow-bash-hook.py` (the installer), `scripts/mac-setup.sh` |
| Colton Games' production domains on Vercel (`cc-games.org`, canonical; `cc-games.net`, `cc-games.app`, `ccgames.app` and `colton-games.com` redirecting to it) | `vercel.tf`, `vercel-cc-games.tf` |
| Colton Games accounts (Google sign-in, site admins, browser push): per-environment secret containers, the generated `AUTH_SECRET`s and the Vercel variables written from them | `colton-games-accounts.tf` (keys, gate and bring-up order in its header) |
| tmux-scroll release pin, tag + sha256 (every aarch64 box; `fcvm-metal-x86` keeps its copy until the release has an x86_64 asset). t-claude is pinned (`local.tclaude_ref`) only on the jumpboxes; the metal boxes and nextjs-dev follow its `main` | `tmux-scroll.tf`, `scripts/admin-tmux-tclaude.sh` |
| Windows playtest box (g4dn.xlarge, Server 2025, persistent D: game disk, reachable from the dev boxes only, `wbox up` / `wbox down` / `wbox run` / `wbox launch`, stops after 1 idle hour) | `wbox.tf`, `scripts/wbox.sh` |
| Each member's own wbox, pbox and gbox (fixed private IPs, per-person keys, passwords and instance roles; `wbox` / `pbox` / `gbox` act on the member's own box when run from their account) | `member-boxes.tf`, `member-wbox.tf`, `member-pbox.tf`, `member-gbox.tf`, `scripts/wbox-member.sh` |
| Shared claw-master server (t4g.micro at 10.0.1.50 holding the Claude subscription logins; boxes authenticate with certificates, Macs and a Windows PC through a Cloudflare tunnel, each with an Access service token; no password, nothing inbound) | `claw-master-server.tf`, `claw-master-tunnel.tf`, `scripts/claw-master-login.sh --server`, `scripts/claw-master-enroll.sh`, `scripts/claw-master-mac-bundle.sh`, `scripts/claw-master-windows-setup.sh` |
| Sandbox and host cost survey (weekly, public results: `LEADERBOARD.md` and https://ejc3.github.io/sandbox-bench/) | `sandbox-bench.tf`, ejc3/sandbox-bench |
| Codex refresh (one nightly SSM association at 09:00 UTC per jumpbox and metal box) and `codex-restart` (see running vs installed, restart deliberately) | `codex-update.tf`, `scripts/codex-restart.sh` |
| Claude Code update (daily SSM association running `claude update` as ubuntu on the jumpboxes and metal boxes) | `claude-update.tf` |
| Starter user-level agent instructions (`~/.codex/AGENTS.md` with `~/.claude/CLAUDE.md` linked to it), created only for an account that has neither | `user-agents.tf`, `scripts/user-agents.md` (the text), `scripts/user-agents-seed.sh` |
| Games multiplayer (ECS match engines, `play.cc-games.org`, `play.cc-games.net` and `play.cc-games.app`) | `games-multiplayer.tf`, `games-multiplayer-bringup.tf`, `games-multiplayer-deploy.tf` (automatic deploys: poller, builds, releases, migrations), `games-multiplayer-edge.tf` (WAF, access logs, router autoscaling, health alarms), `games-multiplayer/` (launch, poller, release and sweeper functions, bring-up steps, buildspecs), `docs/games-multiplayer.md` |
| Imagine (`ejc3/imagine`: a collaborative editor's backend on ECS, zero tasks while unused, behind a host rule on the games load balancer at `imagine.play.cc-games.app`) | `imagine.tf` (bring-up order in its header), `imagine/scale.py` (the function that wakes, sleeps and rolls the service) |
| dolphin-films (`dolphin-labs-hq/dolphin-films`: a Next.js site on Vercel with Google sign-in and a Turso store; its credentials per environment, and its CI runners) | `dolphin-films.tf` (secret containers and readers; bring-up order in its header), `runner-repos.tf` and `runner-app.tf` (served under the `dolphin` label) |
| Whose an old Lights sign-in is: the rights on its records' bucket, and the key that is made once and never replaced ("Lights: whose an old sign-in is" above) | `lights-owners.tf`, `scripts/lights-owners.py check stage` |
| Lights staging photo reader and scheduled inventory check. After the Lights Worker deploys or a key rotates, load its managed Bedrock settings and the API key and project ID from this account's `browserbase/credentials`. | `scripts/workers-stage-secrets.sh lights` |
| The keys that set the switches of the Dolphin site's sync, one for production and one for staging, for its Workers and for dolphin-labs' two switch workflows. After an apply that makes or rotates one, run its environment's loader. | `dolphin-sync-config.tf`, `scripts/workers-prod-secrets.sh dolphin-labs`, `scripts/workers-stage-secrets.sh dolphin-labs` |
| The keys that can only stop a Dolphin Sports feature flag, one for production and one for staging, for the owner's dev container; each read is told on `cost-alerts`. After an apply that makes or rotates one, run both loaders. How to revoke one is in the file's header. | `dolphin-flags-stop.tf`, `scripts/workers-prod-secrets.sh dolphin-labs`, `scripts/workers-stage-secrets.sh dolphin-labs` |
| Dolphin Sports production scorebooks on `gamesworthwatching.com`. After a production deploy or key rotation, load the two fetch keys from the Dolphin news Lambdas’ existing `scrapingdog/api-key` and `browserbase/credentials` secrets in the Dolphin account, and TheRundown’s key (its betting lines, dolphin-labs #2205) from `therundown/api-key` there. | `scripts/workers-prod-secrets.sh dolphin-labs` |
| Dolphin Maps production (`maps.dolphin-labs.dev`, public, served by the Worker `dolphin-maps-prod`; its secrets are `workers-prod/dolphin-maps` in the Dolphin account) | `dolphin-labs-zone.tf`, `scripts/workers-prod-secrets.sh dolphin-maps` |
| Host access audit (reports opens of registered paths on hosts and any use of registered principals; the registry is private; rollout in "Host access audit" above) | `access-audit.tf`, `scripts/access-audit.py` |
| Staging and packages | `dev-staging-account.tf`, `dev-staging-bootstrap.tf`, `codeartifact.tf` |

`AGENTS.md` contains the deeper operational constraints, nested-virtualization details,
persistent-Spot recovery procedure, and live-system safety notes that an automation agent
must read before changing the repository.

## Family rehearsal: a whole restore, tried on made-up households

`family-rehearsal.tf` holds the AWS side of a key directory of its own beside staging's (dolphin-labs-hq/dolphin-labs
`docs/family/KEY-RESTORE.md`): a sign-in, three keys, two lock tables, a store for copies with its log, and three roles. It is off, it
stands for 28 days at most, and nothing in it lasts. The order for on and off is at the top of the file.

- **After the apply that switches it on,** before the directory's next deploy, on the jumpbox:
  `python3 scripts/family-rehearsal-check.py "$(terraform output -raw family_rehearsal_admin_role)"`. AWS's own simulator has to say that
  the three roles reach nothing else in the account. It changes nothing.
- **Before that deploy too,** on the owner's own machine: the same script with the ARN of `family-stage-read`. Both tables have to refuse that role
  a whole row and the lock. If one doesn't, `reader_role_arn` goes out again before the deploy.
- **While it is there,** the role `family-stage-read` may read its minute's lines (log group `/family/family-stage-rehearsal-copies`) and ask
  both lock tables whether a row is there and when it was wiped. Each such request names what it wants
  (`--projection-expression 'id, wipedAt'`): one that names nothing, or the lock itself, is refused by the tables.
- **The try itself** needs the place for restores and the recovery key. `tried = true` adds a task of its own, `family-stage-restore-rehearsal`,
  its records, and what its sessions may: open this directory's copies, and write its locks and wrapped keys. That task gets no session for
  anything else, and no other task gets one for this. An approval says `purpose: rehearsal` and `environment: rehearsal`.
  Its container is called `rehearsal`, so an attach says `--container rehearsal`. Its image goes into `rehearsal_image` (`family-restore-tasks.tf`). **First thing after `endpoints_until`:** one read of the us-west-2 table
  from inside the task. Nobody has seen yet that the session's rule on the network holds for an endpoint to another Region.
- **From its last day on** the owner gets a message daily that names what is still there. It deletes nothing.
- **Cost:** about $3 for four weeks. A budget tells at $5 and at $10, some hours late, and stops nothing.

## Family: the owner's own sign-in for restores

`family-owner-sign-in.tf` holds a sign-in that is the owner's alone: a plain user in the account that runs the restores, with hardware keys, which
can choose the three roles for a person and do nothing else. **Off.** The order for on, and for mending it, is at the top of the file.

- **Nobody but the owner** sets its password or registers a key, on AWS's website, on a device that no program drives. Terraform makes neither.
- **Before the rule goes on:** `scripts/family-owner-sign-in-look.py before …` refuses while a key is missing or anything else is there. The same after a mend.
- **How a step goes:** sign in with a key, choose the role ("Switch Role") within the hour, then open the command window (CloudShell). First line:
  `aws sts get-caller-identity` shows the role. Approving and starting never in the same window. Delete the window's environment before a run and
  after it, and sign out.
- **Once a day** a look from the management account tells the owner what isn't as it was made. A program with administrator rights there could silence that look.
- **Not seen yet:** that the command window works as the chosen role, that a role can't be chosen after 61 minutes, and that the terminal to a restore opens from it.

## Family restores: where one runs

`family-restore-tasks.tf`, from `modules/family-restore-tasks`. **Off for staging.** The design is dolphin-labs `docs/family/RESTORE-RUNNER.md`.
Staging's first; production's will be the same in the backup account under `family-prod`.

In order, each a reviewed change of the locals in that file, applied by the jumpbox:

1. `enabled = true`. Makes the cluster (nothing else runs in it, a terminal into a task is not recorded), its network, the two
   task roles, the person's role, the locked bucket for the run records, the alarm and its mail, the image repositories, and
   the role one workflow of dolphin-labs pushes with. **Then confirm the mail subscription** with authentication needed to
   unsubscribe: `aws sns confirm-subscription --topic-arn <topic> --token <from the mail> --authenticate-on-unsubscribe true`.
2. After the recovery key is applied: `practice_key = true`, which gives the build the practice key's ARN. Then run the workflow `family-restore-image` in dolphin-labs on `main` (its own page says what it needs), and put the digest it
   reports in `image`. A task definition then exists, and the recovery key's `family_recovery_key_restores` can take this
   module's output `restores`.
3. `endpoints_until` before a run: a time in UTC, at most 24 hours away. Four private endpoints in one zone stand until then, and five with a
   rehearsal. **AWS's scheduler deletes them itself at that time,** whatever became of the run, and the next apply finds them gone.
   Before the first run see it happen once: a time half an hour away, and after it
   `aws ec2 describe-vpc-endpoints --filters Name=vpc-endpoint-type,Values=Interface` names none. The task itself is stopped by hand, or by its own end.

A practice run, from the administration machine in the person's role (made-up copies only; the image can do nothing else):

```
# once: made-up copies under the practice key (dolphin-labs services/identity/test/restore-practice-copies.mjs), synced to its bucket
aws ecs run-task --cluster family-stage-restores --task-definition family-stage-restore-keys:<revision> --launch-type FARGATE \
  --enable-execute-command --network-configuration 'awsvpcConfiguration={subnets=[<subnet>],securityGroups=[<group>],assignPublicIp=ENABLED}'
aws ecs execute-command --cluster family-stage-restores --task <task> --container restore --interactive \
  --command '/nodejs/bin/node /app/restore/runner/main.ts attach'
aws ecs stop-task --cluster family-stage-restores --task <task>
```

**The first line of the first practice run: does a terminal attach?** The task runs without any Linux capability, and AWS puts the terminal's own
program into it. If none attaches, stop there: nothing else is accepted before that.

**No image that opens something real is built without the evidence's bucket in its settings:** without it the restore's program puts the evidence beside the records, where it would be locked for a year.

**A restore's evidence** goes into a bucket of its own, `<name>-restore-evidence-<account>`, under `restore-evidence/<restore id>/`. It is confidential, so
nothing in it is locked, no older version is kept, and AWS deletes each file about 14 days after it was made. The records of the runs are locked for a year in theirs, and
AWS deletes them after 400 days. The organization's rule keeps both buckets' own rules as they were made. **To mend one,** that rule comes off first: `rules_on = false` in `family_restores`, a reviewed change, or by hand
in the main account. `family-watch` tells the owner each time it comes off or goes on. It can't shorten the lock of a record that is there.

| File | Who writes it |
| --- | --- |
| `for-gathering.json`, `evidence.json` | the key restore's task |
| `family-list.json` | the task `<name>-restore-list` in Family's own account, which isn't built yet. Nobody reaches the database with `psql` |
| `family-removed.json`, a second evidence file of Family's | the task `<name>-restore-removed` there, not built yet either |
| `stated.json` | the person who restores, in the role `<name>-restore-person` |
| `for-the-owner/<restore id>/to-tell.txt`, `replay.txt` and `hand-over.txt` | the tasks `<name>-restore-to-tell`, `-replay` and `-hand-over` there, not built yet |

Only the key restore's task reads the evidence, not even the person; what lies under `for-the-owner/` only the person reads. The bucket refuses every other writer, the role this repository applies with included, and nobody deletes a file by hand. Each is written once, so every upload says `--if-none-match '*'`. One that was wrong, or a run that broke off, is written
again as `family-list-2.json`, `evidence-2.json` and so on.

The program asks for a restore id and a new pair (any made-up ones), shows what to approve, and takes the code from the approval's
message. An exact revision is named: whoever names none gets the newest.

**When a newer program is needed,** its image goes into `image`, and the apply registers a new revision. The one before stays, startable and accepted, so the owner can accept the new one while the old one still serves. Each start names its revision.
Once the new one has opened a copy, the old one is taken back with `"op": "withdraw"`, for good.

Cost, list prices: nothing while off. Enabled: the bucket and repositories, cents; a run, a few cents of compute. With the
endpoints there, about $0.04 an hour, $0.06 with a rehearsal, for a day at most.

Until the owner has a sign-in of their own, the person's role in staging is taken from the administration machine.

**Once the owner has it,** a machine starts nothing there any more. For the days of a rehearsal `machine_starts_a_rehearsal` (`family-restore-tasks.tf`) lets the administration
machine start and attach to the rehearsal's task alone, in the role `family-stage-restore-starter`. Each attach names the container: `--container rehearsal`. With the restores' rule on,
its `starter` in `family_restores` comes and goes in the same change. The approvals stay the owner's. That role can't stop a
task: if one hangs, the person stops it, with `aws ecs stop-task` as above.

