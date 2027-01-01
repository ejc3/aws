# runner-app.tf
#
# Self-hosted runners for repos other than ejc3/fcvm (step 2; step 1 is runner-repos.tf, the
# per-repo controller tokens). ejc3/fcvm keeps its own metal controller in runner-autoscale.tf,
# untouched. These repos get ephemeral x86 SPOT VMs from a separate, much smaller controller:
#
#   GitHub workflow_job --> front (runner-webhook-front.tf, routes by repository.full_name)
#                              |-- ejc3/fcvm --> github-runner-webhook (metal, unchanged)
#                              '-- served repo --> github-app-runner (this file)
#   EventBridge, every 2 min --> github-app-runner reconcile
#
# The policy lives in runner-app/app_runner.py: one runner per queued job, no reuse, reap what
# never registered, sat idle or outlived any job. A job opts in with
#
#   runs-on: [self-hosted, <repo label>, <size>]      # e.g. [self-hosted, cc-games, xl]
#
# and nothing else; a job asking for any other label is never served here.
#
# SIZES. Diversified x86 compute pools: each type in turn, in every zone of the region before the next type. x86 because every
# one of these pools scored 9/10 for spot placement in us-west-1 against 3/10 for arm64
# (2026-09-27), and the repos' toolchains (Playwright webkit, semgrep, SwiftShader) are known
# good there. c7a first: its vCPUs are whole cores, and this work is CPU-bound.
locals {
  runner_app_sizes = {
    xl = ["c7a.16xlarge", "c7i.16xlarge", "c8i.16xlarge", "c6a.16xlarge", "c6i.16xlarge"]
    l  = ["c7a.8xlarge", "c7i.8xlarge", "c8i.8xlarge", "c6a.8xlarge", "c6i.8xlarge"]
    # `l` for what lands and releases (dolphin-labs' merge queue batches and main's own CI, GITHUB-RUNNERS.md): a runner
    # of this size carries the label `lq`, not `l`, so it takes only `lq` jobs, and the controller
    # launches for them ahead of every other queued job (PRIORITY_SIZES in app_runner.py).
    lq = ["c7a.8xlarge", "c7i.8xlarge", "c8i.8xlarge", "c6a.8xlarge", "c6i.8xlarge"]
    # `l` for the jobs that go ahead of even the merge queue's: dolphin-labs' data refresh
    # validations and its production releases (its PRIORITY_RUNNER_SIZE variable). A runner of
    # this size carries `lp` alone, and the controller launches for it first (PRIORITY_SIZES).
    lp = ["c7a.8xlarge", "c7i.8xlarge", "c8i.8xlarge", "c6a.8xlarge", "c6i.8xlarge"]
    # Two more sizes are not listed here: `sq`, `s` in the `lq` lane, for that lane's jobs that use a core or two, and
    # `sp`, `s` with `lp`'s rank, for the merge queue's tick. The controller derives both from `s` (app_runner.py
    # SMALL_PRIORITY_SIZE, SMALL_FIRST_SIZE), as it derives `prod-l` from `l`, so the Lambda environment does not carry
    # another type list (GITHUB-RUNNERS.md, Pattern C).
    m = ["c7a.4xlarge", "c7i.4xlarge", "c8i.4xlarge", "c6a.4xlarge", "c6i.4xlarge"]
    s = ["c7a.2xlarge", "c7i.2xlarge", "c8i.2xlarge", "c6a.2xlarge", "c6i.2xlarge"]
  }

  # vCPUs of one host of each size. Every type listed under a size has this many: these are all
  # 4 vCPUs per "xlarge", which the controller's precondition below checks by each type's name.
  # The one map the controller counts vCPUs by (each repo's `vcpus`, and each host's Vcpus tag).
  runner_app_size_vcpus = { xl = 64, l = 32, lq = 32, lp = 32, m = 16, s = 8 }

  # One entry per served repo. `max` bounds that repo's concurrent hosts; it is separate from
  # fcvm's per-architecture caps, so these repos can never take fcvm's metal.
  #
  # `max_vcpus` (optional) bounds the vCPUs of a repo's concurrent hosts as well: a launch waits
  # when the vCPUs in use (live hosts, and launches not listed yet, each by its own size) plus
  # those of the size the job asks for would pass it. `max` stays as a host-count backstop. A repo
  # without `max_vcpus` is capped by hosts alone. No repo sets it now: the budgeted repos' vCPU caps come from their
  # group (burst_max_vcpus per repo, throttled_vcpus for the whole group), and are counted the same way.
  #
  # The dolphin repos share the `dolphin` selector and one budget bucket (runner_budget_groups). The first three
  # share the dolphin-linux organization runner group; other Dolphin repos still register per repo. `alarm` keeps their existing
  # per-repo diagnostics distinct even though they share a workflow label.
  #
  # ejc3/imagine has the owner of ejc3/fcvm, so nothing here may rest on the owner: its runners
  # register to https://github.com/ejc3/imagine only (a repository-level runner is never given
  # another repository's job), serve only jobs whose every label is in its own set, and its
  # deliveries are routed here by repository.full_name while fcvm's still go to the metal webhook. ejc3/constellation
  # is the same shape: its own label, registration, routing, caps and budget bucket.
  #
  # `image` (optional) names a prebuilt image from runner-app-image.tf, built for that same repo. The repo's hosts then
  # boot the newest available build of it that this account's pipeline made and tagged, and Canonical's Ubuntu 24.04,
  # with a log line saying so, when there is none. A repo without `image` boots Canonical's image, as before.
  #
  # A repo in a budget group (runner_budget_groups, below) also sets `throttled_max`: its host cap while its group is
  # throttled, when the group's repos together are also held to the group's throttled_vcpus. While the group is in
  # burst it gets the group's burst ceilings instead. `max` (and `max_vcpus`, where set) stay a hard backstop in both modes, and setting `max = 0`
  # still stops a repo outright. For these repos `max` is the burst host ceiling, 64.
  runner_app_repos = merge({
    "CoderColton/colton-games"      = { label = "cc-games", max = 8, image = "colton-games-runner" }
    "dolphin-labs-hq/dolphin-labs"  = { label = "dolphin", max = 128, throttled_max = 8, image = "dolphin-labs-runner" }
    "dolphin-labs-hq/dolphin-films" = { label = "dolphin", max = 64, throttled_max = 2, image = "dolphin-films-runner", alarm = "dolphin-films" }
    "dolphin-labs-hq/dolphin-maps"  = { label = "dolphin", max = 64, throttled_max = 2, image = "dolphin-maps-runner", alarm = "dolphin-maps" }
    "ejc3/imagine"                  = { label = "imagine", max = 64, throttled_max = 8, image = "imagine-runner" }

    # dolphin-family: the same shape as dolphin-maps, behind its own token gate (below).
    "dolphin-labs-hq/dolphin-family" = { label = "dolphin", max = 64, throttled_max = 2, alarm = "dolphin-family" }

    # constellation: the same shape as imagine, behind its own token gate (below). Its Rust suite asks for `xl` and its
    # other jobs for `l` or `s`; throttled, 4 hosts, which its group's 74 vCPUs fill before then with `l` and `xl` jobs.
    # Canonical's image: its jobs bring their toolchains through setup actions (GITHUB-RUNNERS.md, "ejc3/constellation").
    "ejc3/constellation" = { label = "constellation", max = 64, throttled_max = 4 }
  }, local.dolphin_runner_pool_expansion_active)

  # BUDGET. Each group is a leaky bucket of dollars (runner-app/app_runner.py, "budget buckets"; GITHUB-RUNNERS.md,
  # "Budget buckets"). It refills at daily_usd a day, continuously (daily_usd / 86400 a second), and holds at most
  # capacity_days of it, so a quiet stretch banks room for a busy day. It drains by what the group's live hosts cost at
  # runner_cost. While the bucket is healthy the group's repos burst to burst_max hosts and burst_max_vcpus vCPUs each;
  # when it would clip, they fall back to their throttled caps: each repo its throttled_max hosts, and the group's repos
  # together throttled_vcpus vCPUs (below), so throttled spend is at most the refill and the bucket cannot drain further.
  #
  #   throttle  when the level is under reserve_fraction of capacity, or would reach zero within lookahead_hours at the
  #             current burn (counting the host about to be launched);
  #   resume    only once the level is back to resume_fraction of capacity and the projection is clear (hysteresis).
  #
  # Throttling never terminates a host; it only stops launches past the throttled caps, and the jobs wait in the queue as
  # at any cap. To change a budget, change daily_usd here (or a default below) and apply; the bucket keeps its level,
  # and only the refill rate and the capacity change.
  #
  # The dolphin repos share one bucket: they share the `dolphin` label and one owner. dolphin-family draws on it once its
  # token gate is on (a repo outside runner_app_config is not served and is not counted). colton-games is in no group.
  # constellation has a bucket of its own, as imagine does: one owner's two repos, each with its own budget.
  runner_budget_defaults = {
    capacity_days   = 2   # the bucket holds two days' budget ($100 at $50/day)
    burst_max       = 64  # hosts per repo in burst: the most hosts 512 vCPUs can be (64 `s`)
    burst_max_vcpus = 512 # vCPUs per repo in burst
    # Throttle when the bucket would empty within this long at the current burn. One repo at its full burst (512 vCPUs
    # of `s`, $14.85/h at us-west-1's price, $12.16/h at Ohio's) loses $12.77/h ($10.08/h) net of the refill, so a 1-hour
    # lookahead would never fire before the $15 reserve; 2 hours throttles it at about $25.50 ($20.20).
    lookahead_hours       = 2
    reserve_fraction      = 0.15 # throttle also when the level is under this fraction of capacity ($15)
    resume_fraction       = 0.30 # back to burst only at this fraction ($30), so the mode does not flap
    throttled_alarm_hours = 8    # alarm when a group was throttled in more than this many of the last 24 hours
  }
  runner_budget_groups = {
    imagine = { daily_usd = 50, repos = ["ejc3/imagine"] }
    dolphin = {
      # Doubled on 2026-12-02 (owner: "our runners are clogged, double limits"): twice the burst ceiling of the
      # defaults (128 hosts, 1,024 vCPUs per repo; dolphin-labs' `max` backstop 128) and twice the budget, so the
      # bigger burst does not throttle at once. us-west-1's spot quota (app_runner_spot_quota, below) is the limit above it.
      burst_max       = 128
      burst_max_vcpus = 1024
      # After launch week the controller automatically returns to this standing budget.
      daily_usd = 240
      launch_week = {
        start     = "2026-11-28T17:04:30Z"
        end       = "2026-12-05T17:04:30Z"
        daily_usd = 384
      }
      repos = concat(local.dolphin_runner_pool_repos, ["dolphin-labs-hq/dolphin-family"])
    }

    # Its own bucket once constellation_token_ready is on (no bucket, metric or alarm before: runner_budget_served).
    constellation = { daily_usd = 50, repos = ["ejc3/constellation"] }
  }
  # throttled_vcpus: the vCPUs the group's repos may hold together while throttled. The refill rate (daily_usd / 24 an
  # hour), less the overhead of every host the throttled caps allow (the sum of the group's throttled_max, each at
  # host_hour_usd), at vcpu_hour_usd (both the dearest region's, runner_cost), rounded down: imagine 72 vCPUs (8 hosts,
  # $50 a day), dolphin 362 (14 hosts, $240 a day; 584 at $384 during launch week) and constellation 74 (4 hosts, $50 a day).
  # Held there, the group spends no more than it refills. A group holding nothing may still launch one host of any size
  # (app_runner.py ensure_runner), so a job larger than this cap never waits forever; one `xl` host alone ($1.74/h) is
  # still under the refill ($2.08/h).
  runner_budget_host_cost = { for name, g in local.runner_budget_groups : name =>
    sum(concat([0], [for r in g.repos : try(local.runner_app_repos[r].throttled_max, 0)])) * local.runner_cost.host_hour_usd
  }
  runner_budget = { for name, g in local.runner_budget_groups : name => merge(local.runner_budget_defaults, g, {
    throttled_vcpus = max(0, floor((g.daily_usd / 24 - local.runner_budget_host_cost[name]) / local.runner_cost.vcpu_hour_usd))
    launch_week = try(merge(g.launch_week, {
      throttled_vcpus = max(0, floor((g.launch_week.daily_usd / 24 - local.runner_budget_host_cost[name]) / local.runner_cost.vcpu_hour_usd))
    }), null)
  }) }
  # repo => its group's name.
  runner_app_budget_group = merge([for name, g in local.runner_budget_groups : { for repo in g.repos : repo => name }]...)

  # COST. Constants, never the pricing APIs at run time, each set slightly high on purpose: the bucket should throttle a
  # little early rather than late. The first two are the dearest region's (us-west-1): they hold for a host in any region
  # without prices of its own below, for a host not launched yet, and for throttled_vcpus, so that a throttled group stays
  # within its refill wherever its hosts land.
  runner_cost = {
    # Spot, us-west-1, every type in runner_app_sizes on 2026-10-17 (describe-spot-price-history, both AZs):
    # s (2xlarge) $0.175-0.205/h = $0.0218-0.0257 per vCPU-hour; l (8xlarge) $0.605-0.664/h = $0.0189-0.0208;
    # xl (16xlarge) $0.986-1.351/h = $0.0154-0.0211. 0.027 is above the dearest (c7a.2xlarge, $0.0257).
    vcpu_hour_usd = 0.027
    # Per host-hour, whatever its size: its public IPv4 address, $0.005/h (AWS's charge for every public IPv4 address
    # since 2024-02-01), plus its 80 GB gp3 root volume at $0.096/GB-month in us-west-1 (80 x 0.096 / 730 h = $0.0105/h).
    # $0.0155/h, rounded up.
    host_hour_usd = 0.016
    # The cheaper regions' own [vcpu_hour_usd, host_hour_usd], for the hosts that run there (app_runner.py host_rate).
    regions = {
      # Ohio, where all but 2 of the 32,527 launches of 2026-12-19 06:00Z to 12-24 06:00Z went. Spot there over those five
      # days (describe-spot-price-history, averaged over time, us-east-2a, which took 99.8% of them): c7a.8xlarge $0.640/h
      # ($0.0200 per vCPU-hour), c7a.2xlarge $0.169 ($0.0211), c7a.16xlarge $1.156 ($0.0181); the dearest type launched
      # there, c8i.2xlarge, $0.0213. 0.022 is above each, and above every two-day average of the three c7a types since
      # 2026-11-20 (the highest: $0.687, $0.175 and $1.244/h). One price per vCPU serves every size: `s` is 5% above `l`.
      # Per host-hour: the same $0.005/h address plus 80 GB of gp3 at $0.08/GB-month in Ohio, $0.0138/h, rounded up.
      "us-east-2" = [0.022, 0.014]
    }
  }

  # A repo whose token gate is false is left out of the controller's REPOS as well: with no token its every reconcile
  # reports "skipped: no controller token", which withholds the aggregate Repo=ALL metric for every repo and fires
  # github-app-runner-reconcile-silent.
  runner_app_config = {
    for repo, c in local.runner_app_repos : repo => {
      label      = c.label
      max        = c.max
      max_vcpus  = try(c.max_vcpus, null) # null: no vCPU cap, hosts alone
      image      = try(c.image, "")       # "": Canonical's image
      pat_secret = contains(keys(local.dolphin_runner_pool_expansion), repo) ? "" : "github-runner/repo-pat/${repo}"
      sizes      = local.runner_app_sizes
      vcpus      = local.runner_app_size_vcpus
      # Every entry carries app_repo so the map stays one type; empty means "no app, use the PAT".
      app_repo = contains(local.runner_app_github_app_repos, repo) ? repo : ""

      # "": in no budget group, capped by max and max_vcpus alone (colton-games).
      budget_group  = lookup(local.runner_app_budget_group, repo, "")
      throttled_max = try(c.throttled_max, c.max)
      # The most this repo may hold in any mode, which its too-many alarms watch: its burst ceilings within its hard
      # backstop for a budgeted repo, else its caps.
      peak_max = contains(keys(local.runner_app_budget_group), repo) ? min(c.max, local.runner_budget[local.runner_app_budget_group[repo]].burst_max) : c.max
      # Dolphin Labs' one production host (`prod-l`, an `l`) launches outside the repo's vCPU ceilings, within its
      # host backstop and the pool's shared ceiling (app_runner.py PROD_SIZE), so its alarm peak carries that host too.
      # Admission limits are unchanged: this is read by the alarms alone.
      peak_max_vcpus = (contains(keys(local.runner_app_budget_group), repo)
        ? (try(c.max_vcpus, null) == null ? local.runner_budget[local.runner_app_budget_group[repo]].burst_max_vcpus : min(c.max_vcpus, local.runner_budget[local.runner_app_budget_group[repo]].burst_max_vcpus))
        + (repo == "dolphin-labs-hq/dolphin-labs" && local.dolphin_runner_pool_active ? local.runner_app_size_vcpus.l : 0)
      : try(c.max_vcpus, null))
    } if lookup(local.runner_app_token_gates, repo, true)
  }

  # Repos whose controller token comes from the runners GitHub App (github-app/runners, below) rather than a year-long PAT:
  # the app is installed on these. A repo outside an owner the app can be installed on (CoderColton's colton-games: the app
  # would need Colton's own account) keeps its PAT. The PAT stays the fallback until the app is proven in production.
  # ejc3/imagine takes the app's token once the app is installed on ejc3 (selected repositories: imagine only) and that
  # installation is in github-app/runners; until then app_token() finds no ejc3 installation and its PAT is used.
  # ejc3/constellation likewise: an ejc3 installation may select imagine and constellation, and nothing else of ejc3's.
  # The runners app (dolphin-labs-runners) is private to dolphin-labs-hq today, so it has no ejc3 installation and both
  # use their PATs (GITHUB-RUNNERS.md, "Controller tokens from a GitHub App").
  # dolphin-family is not here: it uses its own controller token until the runners app's installation is widened to it.
  # Permit the two named additions in the installation scope before turning on their pool service, so adding them
  # in GitHub settings cannot temporarily invalidate the existing repos' installation tokens.
  runner_app_github_app_repos = concat(
    ["dolphin-labs-hq/dolphin-labs", "dolphin-labs-hq/dolphin-films", "dolphin-labs-hq/dolphin-maps", "ejc3/imagine", "ejc3/constellation"],
    keys(local.dolphin_runner_pool_expansion),
  )
  # Only the repos actually served (runner_app_config is gated): a repo whose token gate is still false adds no hosts, so
  # counting its cap would loosen the combined alarm before it serves anything. Each repo counts the most hosts it may
  # hold in any mode (peak_max): a budgeted repo's burst ceiling of 64, which is exactly the most hosts its 512 vCPUs can
  # be (64 `s`), so no lower host count is safe.
  runner_app_max_total = sum([for c in values(local.runner_app_config) : c.peak_max])

  # The repos with a vCPU ceiling in some mode (every budgeted repo, and any with max_vcpus): each gets a vCPU alarm at
  # its peak (too_many_app_runner_vcpus_per_repo).
  runner_app_vcpu_capped = { for repo, c in local.runner_app_config : repo => c if c.peak_max_vcpus != null }

  # The groups with at least one served repo: each gets a bucket, its metrics and its alarms.
  runner_budget_served = { for name, g in local.runner_budget : name => g if var.enable_github_runner && length([for r in g.repos : r if contains(keys(local.runner_app_config), r)]) > 0 }

  # Canonical's own account. Its images, and this account's own prebuilt images tagged by runner-app-image.tf's
  # pipeline, are the only ones this controller may launch.
  runner_app_ami_owner = "099720109477"
}

# ============================================ regions
# Where the app runners may run, in launch order, PRIMARY FIRST (owner, 2026-12-12), the fcvm runners' pattern
# (runner-vpc.tf, local.runner_regions). Ohio's spot for these pools was about 45% under us-west-1's on 2026-12-12
# (c7i.8xlarge $0.40/h against $0.77/h, c7i.2xlarge $0.13 against $0.21; placement score 9 in both), and this pool
# costs $40-140 a day. A launch walks every subnet and instance type of the primary, then the next region's
# (app_runner.py launch()); a refusal that holds for a whole region (its spot quota, an authorization, no image there)
# moves it on to the next region, and only the last region's refusal is raised. Each region launches its own copy of a
# repo's prebuilt image (runner-app-image.tf copies every build to the other regions) and is skipped while it has none
# and another region has one. Every listed region is read whenever hosts are counted, reconciled or reaped, and a read
# that fails in any of them fails closed. IAM allows exactly the listed regions' subnets, security groups, images and
# instances. The control plane (the bootstrap credentials in SSM, the tables, the tokens, the metrics) stays in
# us-west-1, and a host in any region reads its credential there (runner-app/bootstrap.sh).
#
# Rollback: put "us-west-1" first (launches go there again; Ohio's hosts are still counted and reaped), or drop
# "us-east-2" once no app runner is left in Ohio (a region left out is no longer reaped).
locals {
  # Ohio first since AWS granted its raised spot quota (ohio_spot_standard, ohio-pbox.tf: 5,632, case 179705082000731,
  # 2026-12-12). Before that, Ohio's 3,072 already peaked at 2,000-2,544 vCPUs a day with the fcvm runners and the
  # parallel boxes, so the app pools there first would have pushed the fcvm metal runners to us-west-1.
  runner_app_regions = ["us-east-2", "us-west-1"]
  runner_app_networks = var.enable_github_runner ? {
    "us-west-1" = { subnets = local.runner_launch_subnets, security_group = aws_security_group.runner_app[0] }
    "us-east-2" = { subnets = aws_subnet.ohio_runner, security_group = aws_security_group.ohio_runner_app[0] }
  } : {}
  # The zone a region's walk starts in; its other zones follow in their usual order. Ohio's us-east-2c: from 2026-12-19
  # 06:00Z to 12-24 06:00Z its c7a.8xlarge was the cheapest of the three in every hour ($0.572/h on average, against $0.640
  # in us-east-2a and $0.643 in us-east-2b), and c7a.2xlarge cost the same as in us-east-2a within 2%. Over the 33 days from
  # 2026-11-21 it was the cheapest on 25, by $0.07 on average. A constant, not a price read at launch: choosing the zone
  # by the day before, once a week, would have cost slightly more over those weeks.
  runner_app_first_zone = { "us-east-2" = "us-east-2c" }
  # The controller's LAUNCH_NETWORKS: each subnet a [subnet_id, availability_zone] pair (Lambda's environment is 4 KB).
  runner_app_launch_networks = var.enable_github_runner ? [for r in local.runner_app_regions : {
    region            = r
    security_group_id = local.runner_app_networks[r].security_group.id
    subnets = [for subnet in concat(
      [for s in local.runner_app_networks[r].subnets : s if s.availability_zone == lookup(local.runner_app_first_zone, r, "")],
      [for s in local.runner_app_networks[r].subnets : s if s.availability_zone != lookup(local.runner_app_first_zone, r, "")],
    ) : [subnet.id, subnet.availability_zone]]
  }] : []
  # For IAM: built from the same entries, so a pool the controller tries is always one it may launch into.
  runner_app_subnet_arns = var.enable_github_runner ? flatten([for r in local.runner_app_regions : local.runner_app_networks[r].subnets[*].arn]) : []
  runner_app_sg_arns     = var.enable_github_runner ? [for r in local.runner_app_regions : local.runner_app_networks[r].security_group.arn] : []
  # The regions the prebuilt images are copied to: every listed region but the one they are built in.
  runner_app_image_copy_regions = [for r in local.runner_app_regions : r if r != local.runner_control_region]
}

# ============================================ network
# No inbound at all: a runner only dials out (GitHub, package mirrors). Nothing may SSH in,
# not even another runner; operators use SSM Session Manager.
resource "aws_security_group" "runner_app" {
  count       = var.enable_github_runner ? 1 : 0
  name        = "github-app-runner-sg"
  description = "Ephemeral app-repo runners: no inbound, outbound internet"
  vpc_id      = aws_vpc.runner[0].id

  egress {
    from_port        = 0
    to_port          = 0
    protocol         = "-1"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
    description      = "Internet access"
  }

  tags = { Name = "github-app-runner-sg" }
}

# ============================================ controller
data "archive_file" "runner_app" {
  type        = "zip"
  output_path = "${path.module}/.terraform/github-app-runner.zip"

  source {
    content  = file("${path.module}/runner-app/app_runner.py")
    filename = "app_runner.py"
  }
  source {
    content  = file("${path.module}/runner-app/bootstrap.sh")
    filename = "bootstrap.sh"
  }
  # The packing host (dolphin-labs#14508): the rule both sides use, and the files the host's user data carries.
  dynamic "source" {
    for_each = toset(["packing.py", "packing_driver.py", "packing_host.py", "packing_vm.sh", "packing_probe.sh", "packing_boot.sh"])
    content {
      content  = file("${path.module}/runner-app/${source.value}")
      filename = source.value
    }
  }
}

resource "aws_iam_role" "runner_app_lambda" {
  count = var.enable_github_runner ? 1 : 0
  name  = "github-app-runner-lambda"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

# The job host's own role. Jobs here run other people's code (every writer on the served repos,
# and their dependencies), and anything on the host can use this role through IMDS. So it can do
# exactly one thing: read and delete ITS OWN bootstrap credential, the parameter the controller
# tagged with this instance's ARN. Not fcvm's github-runner-instance-role, which also carries SSM
# agent connectivity, account-wide DescribeNetworkInterfaces, the session-audit bucket write and a
# row in fcvm's registration table, and would pass on any grant later added for fcvm's runners.
# The host needs nothing else: IPv6 is assigned at launch, and there is no SSM agent use.
resource "aws_iam_role" "runner_app_instance" {
  count = var.enable_github_runner ? 1 : 0
  name  = "github-app-runner-instance-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
    }]
  })

  tags = { Name = "github-app-runner-instance-role" }
}

resource "aws_iam_role_policy" "runner_app_instance" {
  count = var.enable_github_runner ? 1 : 0
  name  = "consume-own-bootstrap-credential-only"
  role  = aws_iam_role.runner_app_instance[0].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ConsumeOwnBootstrapCredential"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter", "ssm:DeleteParameter"]
        Resource = "arn:aws:ssm:us-west-1:${data.aws_caller_identity.current.account_id}:parameter/github-runner/bootstrap/*"
        Condition = {
          StringEquals = { "ssm:resourceTag/InstanceArn" = "$${ec2:SourceInstanceARN}" }
          Null         = { "ec2:SourceInstanceARN" = "false" }
        }
      },
      {
        # Another host's still-booting credential stays unreadable even if a broad SSM Allow
        # is ever attached here by mistake.
        Sid      = "DenyOtherBootstrapCredentials"
        Effect   = "Deny"
        Action   = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParameterHistory", "ssm:GetParametersByPath", "ssm:DeleteParameter"]
        Resource = "arn:aws:ssm:us-west-1:${data.aws_caller_identity.current.account_id}:parameter/github-runner/bootstrap/*"
        Condition = {
          StringNotEqualsIfExists = { "ssm:resourceTag/InstanceArn" = "$${ec2:SourceInstanceARN}" }
        }
      },
      {
        Sid         = "DenyEveryOtherParameterPayload"
        Effect      = "Deny"
        Action      = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParameterHistory", "ssm:GetParametersByPath"]
        NotResource = "arn:aws:ssm:us-west-1:${data.aws_caller_identity.current.account_id}:parameter/github-runner/bootstrap/*"
      },
      {
        Sid      = "DenyBulkAndHistoricalParameterPayloads"
        Effect   = "Deny"
        Action   = ["ssm:GetParameters", "ssm:GetParameterHistory", "ssm:GetParametersByPath"]
        Resource = "*"
      },
    ]
  })
}

resource "aws_iam_instance_profile" "runner_app" {
  count = var.enable_github_runner ? 1 : 0
  name  = "github-app-runner-profile"
  role  = aws_iam_role.runner_app_instance[0].name
}

# Launch, tag and terminate only github-app-runner instances, only from Canonical's images or this
# account's own images tagged Purpose=github-app-runner-image (runner-app-image.tf), only into the
# runner subnets with github-app-runner-sg and github-app-runner-profile (whose
# role can consume its own bootstrap credential and nothing else), or for dolphin-labs' hosts the profile of their own
# that also reads its CI store (dolphin-labs-ci-store.tf). Broker a host's own
# bootstrap credential exactly as fcvm's controller does. Read only the served repos'
# controller tokens.
resource "aws_iam_role_policy" "runner_app_lambda" {
  count = var.enable_github_runner ? 1 : 0
  name  = "github-app-runner"
  role  = aws_iam_role.runner_app_lambda[0].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "OwnLogs"
        Effect = "Allow"
        Action = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = [
          "arn:aws:logs:us-west-1:${data.aws_caller_identity.current.account_id}:log-group:/aws/lambda/github-app-runner",
          "arn:aws:logs:us-west-1:${data.aws_caller_identity.current.account_id}:log-group:/aws/lambda/github-app-runner:*",
          "arn:aws:logs:us-west-1:${data.aws_caller_identity.current.account_id}:log-group:/aws/lambda/github-app-runner-reconcile",
          "arn:aws:logs:us-west-1:${data.aws_caller_identity.current.account_id}:log-group:/aws/lambda/github-app-runner-reconcile:*",
        ]
      },
      {
        Sid      = "ReadServedRepoTokens"
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = concat([for repo in local.runner_extra_repos : aws_secretsmanager_secret.github_runner_repo_pat[repo].arn], [aws_secretsmanager_secret.github_app_runners[0].arn])
      },
      {
        Sid    = "ResolveUbuntuImage"
        Effect = "Allow"
        Action = "ssm:GetParameter"
        # Canonical's public parameter names a different AMI in each region: each runner region's own
        # (amd64 for x86 VMs, arm64 for dolphin-labs' opt-in bare-metal KVM lane).
        Resource = flatten([for r in local.runner_app_regions : [
          "arn:aws:ssm:${r}::parameter/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id",
          "arn:aws:ssm:${r}::parameter/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id",
        ]])
      },
      {
        # Describe calls take no resource ARN, so the region is the bound: the runner regions, and no other.
        Sid       = "DescribeInstances"
        Effect    = "Allow"
        Action    = ["ec2:DescribeInstances", "ec2:DescribeImages"]
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = local.runner_app_regions } }
      },
      {
        Sid      = "LaunchCanonicalImagesOnly"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = [for r in local.runner_app_regions : "arn:aws:ec2:${r}::image/*"]
        # Canonical's public images report ImageOwnerAlias "amazon", and IAM evaluates
        # ec2:Owner as that alias, not Canonical's account id; with the id alone every launch
        # was refused on the image. The controller resolves the AMI from Canonical's SSM
        # parameter, so this only bounds it to AWS-published images.
        Condition = {
          StringEquals = { "ec2:Owner" = [local.runner_app_ami_owner, "amazon"] }
        }
      },
      {
        # The owner widened the Canonical-only rule for this alone (GITHUB-RUNNERS.md, "Prebuilt images"): an image this
        # account owns AND that carries the tag only runner-app-image.tf's pipeline puts on at CreateImage. Not fcvm's
        # Purpose=github-runner images, and no image of any other account.
        Sid      = "LaunchPrebuiltRunnerImages"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = [for r in local.runner_app_regions : "arn:aws:ec2:${r}::image/*"]
        Condition = {
          StringEquals = {
            "ec2:Owner"               = data.aws_caller_identity.current.account_id
            "aws:ResourceTag/Purpose" = local.runner_app_image_purpose
          }
        }
      },
      {
        Sid      = "LaunchIntoRunnerSubnetsWithAppGroup"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = concat(local.runner_app_subnet_arns, local.runner_app_sg_arns)
      },
      {
        Sid      = "LaunchTaggedAppInstance"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = [for r in local.runner_app_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:instance/*"]
        Condition = {
          StringEquals = { "aws:RequestTag/Role" = "github-app-runner", "ec2:MetadataHttpTokens" = "required" }
          ArnEquals    = { "ec2:InstanceProfile" = aws_iam_instance_profile.runner_app[0].arn }
        }
      },
      {
        # dolphin-labs' hosts have a profile of their own, which also reads its CI store (dolphin-labs-ci-store.tf), and no
        # host tagged with another repository may be launched with it.
        Sid      = "LaunchDolphinLabsInstance"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = [for r in local.runner_app_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:instance/*"]
        Condition = {
          StringEquals = { "aws:RequestTag/Role" = "github-app-runner", "aws:RequestTag/Repo" = local.dolphin_labs_ci_store_repo, "ec2:MetadataHttpTokens" = "required" }
          ArnEquals    = { "ec2:InstanceProfile" = aws_iam_instance_profile.runner_app_dolphin_labs[0].arn }
        }
      },
      {
        Sid      = "LaunchTaggedAppENI"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = [for r in local.runner_app_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:network-interface/*"]
        Condition = {
          StringEquals = { "aws:RequestTag/Role" = "github-app-runner" }
          ArnEquals    = { "ec2:Subnet" = local.runner_app_subnet_arns }
        }
      },
      {
        # A spot launch through RunInstances also creates a spot-instances-request, which IAM
        # authorizes as its own resource; without this every launch is UnauthorizedOperation.
        # The instance statement above still decides WHAT may launch (tag, profile, IMDSv2).
        Sid      = "LaunchAppSpotRequest"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = [for r in local.runner_app_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:spot-instances-request/*"]
      },
      {
        Sid      = "LaunchEncryptedAppVolume"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = [for r in local.runner_app_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:volume/*"]
        Condition = {
          StringEquals = { "aws:RequestTag/Role" = "github-app-runner" }
          Bool         = { "ec2:Encrypted" = "true" }
        }
      },
      {
        Sid      = "TagOnlyDuringAppLaunch"
        Effect   = "Allow"
        Action   = "ec2:CreateTags"
        Resource = flatten([for r in local.runner_app_regions : [for kind in ["instance", "volume", "network-interface"] : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:${kind}/*"]])
        Condition = {
          StringEquals                = { "ec2:CreateAction" = "RunInstances", "aws:RequestTag/Role" = "github-app-runner" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["Name", "Role", "Repo", "Size", "Vcpus", "JobId", "InspectorEc2Exclusion", "RunnerGroup"] }
        }
      },
      {
        Sid      = "DenyTagChangesOutsideLaunch"
        Effect   = "Deny"
        Action   = ["ec2:CreateTags", "ec2:DeleteTags"]
        Resource = "*"
        Condition = {
          StringNotEqualsIfExists = { "ec2:CreateAction" = "RunInstances" }
        }
      },
      {
        Sid      = "TerminateAppRunnersOnly"
        Effect   = "Allow"
        Action   = "ec2:TerminateInstances"
        Resource = [for r in local.runner_app_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:instance/*"]
        Condition = {
          StringEquals = { "aws:ResourceTag/Role" = "github-app-runner" }
        }
      },
      {
        Sid      = "PassRunnerRoleToEC2Only"
        Effect   = "Allow"
        Action   = "iam:PassRole"
        Resource = [aws_iam_role.runner_app_instance[0].arn, aws_iam_role.runner_app_dolphin_labs[0].arn]
        Condition = {
          StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" }
        }
      },
      {
        Sid         = "DenyPassingOtherRoles"
        Effect      = "Deny"
        Action      = "iam:PassRole"
        NotResource = [aws_iam_role.runner_app_instance[0].arn, aws_iam_role.runner_app_dolphin_labs[0].arn]
      },
      {
        # The same instance-bound handoff fcvm uses (runner-bootstrap.tf): created only after
        # launch, tagged with that instance's ARN, which is the only one its role may read. The parameter is always
        # in us-west-1; the ARN names the region the host was launched in, any listed one.
        Sid      = "BrokerInstanceBoundBootstrapCredential"
        Effect   = "Allow"
        Action   = ["ssm:PutParameter", "ssm:AddTagsToResource"]
        Resource = "arn:aws:ssm:us-west-1:${data.aws_caller_identity.current.account_id}:parameter/github-runner/bootstrap/*"
        Condition = {
          StringEquals = { "aws:RequestTag/Role" = "github-runner", "aws:RequestTag/Fleet" = "github-app-runner" }
          StringLike   = { "aws:RequestTag/InstanceArn" = [for r in local.runner_app_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:instance/i-*"] }
        }
      },
      {
        # One launch claim per job (app_runner.py claim()): conditional put, release on failure.
        Sid      = "LaunchClaims"
        Effect   = "Allow"
        Action   = ["dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:Query"]
        Resource = aws_dynamodb_table.runner_app_claims[0].arn
      },
      {
        # The sweep hands each open job to a delivery of its own (app_runner.py, "open jobs"): the deliveries' function
        # invokes itself, one level deep, and nothing else. By name: a reference would be a cycle.
        Sid      = "HandJobsToDeliveries"
        Effect   = "Allow"
        Action   = "lambda:InvokeFunction"
        Resource = "arn:aws:lambda:us-west-1:${data.aws_caller_identity.current.account_id}:function:github-app-runner"
      },
      {
        # Jobs lost with a reclaimed spot host (app_runner.py, "spot reruns"): one record per logical job, created and
        # moved between states only by conditional writes, so a job is rerun at most once.
        Sid      = "SpotReruns"
        Effect   = "Allow"
        Action   = ["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query"]
        Resource = aws_dynamodb_table.runner_app_reruns[0].arn
      },
      {
        # The budget buckets (app_runner.py update_bucket): a consistent read, then a write conditional on the version.
        # The same table keeps the group wait, where each repo's queue scan stopped (scan/<repo>), the pools that
        # recently refused capacity (pools/refused) and the jobs the last reconcile left waiting for the tick (queue/<repo>),
        # and the runs the tick need not read again (quiet/<repo>), when the reconcile last read each run (runs/<repo>), and the
        # switch between the list of open jobs and the tick (switch/open-jobs), which only a person writes.
        Sid      = "BudgetBuckets"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem"]
        Resource = aws_dynamodb_table.runner_app_budget[0].arn
      },
      {
        # Its own runner-count and vCPU metrics, which the alarms below read.
        Sid       = "PublishRunnerCounts"
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = "GitHubAppRunner" } }
      },
      {
        # Only this fleet's credentials: fcvm's share the path and the Role tag, not Fleet.
        Sid      = "DeleteBrokeredCredentialOnly"
        Effect   = "Allow"
        Action   = "ssm:DeleteParameter"
        Resource = "arn:aws:ssm:us-west-1:${data.aws_caller_identity.current.account_id}:parameter/github-runner/bootstrap/*"
        Condition = {
          StringEquals = { "aws:ResourceTag/Role" = "github-runner", "aws:ResourceTag/Fleet" = "github-app-runner" }
        }
      },
    ]
  })
}

locals {
  # Absent at 0: the environment is near its 4 KB.
  runner_app_packing_env = var.dolphin_packing_max_hosts == 0 ? {} : { DOLPHIN_PACKING_MAX = tostring(var.dolphin_packing_max_hosts) }
  runner_app_env = var.enable_github_runner ? {
    # Lambda's environment is 4 KB in all. peak_max and peak_max_vcpus are for the alarms only, and the size lists are
    # the same for every repo: they go once, in REPO_SHARED, which the controller folds into each repo's config.
    REPOS             = jsonencode({ for repo, c in local.runner_app_config : repo => { for k, v in c : k => v if !contains(["peak_max", "peak_max_vcpus", "sizes", "vcpus"], k) } })
    REPO_SHARED       = jsonencode({ sizes = local.runner_app_sizes, vcpus = local.runner_app_size_vcpus })
    RUNNER_APP_SECRET = aws_secretsmanager_secret.github_app_runners[0].name
    CLAIMS_TABLE      = aws_dynamodb_table.runner_app_claims[0].name
    RERUNS_TABLE      = aws_dynamodb_table.runner_app_reruns[0].name
    # Every runner region's network, in launch order (local.runner_app_regions): what the controller launches into,
    # and the regions it reads, counts and reaps.
    # (The older LAUNCH_SUBNETS and SECURITY_GROUP_ID are gone: with them beside it the environment measured 4,176 bytes
    # and Lambda refused it, 2026-12-12. The controller reads them only when LAUNCH_NETWORKS is unset.)
    LAUNCH_NETWORKS   = jsonencode(local.runner_app_launch_networks)
    INSTANCE_PROFILE  = aws_iam_instance_profile.runner_app[0].name
    RUNNER_ACCOUNT_ID = data.aws_caller_identity.current.account_id
    # A VM is registered in about two minutes; metal needed fifteen.
    BOOT_GRACE_MINUTES   = "10"
    IDLE_MINUTES         = "10"
    MAX_LIFETIME_MINUTES = "180"
    VOLUME_GB            = "80"

    # Every repo the runners app is meant to cover, token gates or not: what an installation may select.
    APP_INSTALLATION_REPOS = jsonencode(local.runner_app_github_app_repos)
    # Group creation does not change registration. Activate only once the runtime app has the org permission.
    DOLPHIN_POOL_GROUP_ID = local.dolphin_runner_pool_active ? github_actions_runner_group.dolphin_linux[0].id : "0"
    DOLPHIN_POOL_REPOS    = jsonencode(local.dolphin_runner_pool_repos)
    DOLPHIN_PROD_GROUP_ID = local.dolphin_runner_pool_active ? github_actions_runner_group.dolphin_production[0].id : "0"
    DOLPHIN_KVM_MAX       = tostring(var.dolphin_fcvm_kvm_max_runners)
    DOLPHIN_NESTED_MAX    = tostring(var.dolphin_nested_kvm_max_runners) # 0: the nested lane is off

    # The budget buckets (locals above): one item per group in BUDGET_TABLE.
    BUDGET_TABLE = aws_dynamodb_table.runner_app_budget[0].name
    BUDGET_GROUPS = jsonencode({ for name, g in local.runner_budget : name => merge({
      daily_usd       = g.daily_usd, capacity_days = g.capacity_days, burst_max = g.burst_max, burst_max_vcpus = g.burst_max_vcpus,
      lookahead_hours = g.lookahead_hours, reserve_fraction = g.reserve_fraction, resume_fraction = g.resume_fraction,
      throttled_vcpus = g.throttled_vcpus
    }, g.launch_week == null ? {} : { launch_week = g.launch_week }) })
    VCPU_HOUR_USD = tostring(local.runner_cost.vcpu_hour_usd)
    HOST_HOUR_USD = tostring(local.runner_cost.host_hour_usd)
    REGION_COST   = jsonencode(local.runner_cost.regions)
  } : {}
}

resource "aws_lambda_function" "runner_app" {
  count            = var.enable_github_runner ? 1 : 0
  filename         = data.archive_file.runner_app.output_path
  source_code_hash = data.archive_file.runner_app.output_base64sha256
  function_name    = "github-app-runner"
  role             = aws_iam_role.runner_app_lambda[0].arn
  handler          = "app_runner.handler"
  runtime          = "python3.12"
  timeout          = 120
  # The first reconcile used 104 of the default 128 MB (boto3 alone is most of it); a larger
  # listing would run out. 256 MB also doubles the CPU share, which shortens every round.
  memory_size = 256

  # Webhook deliveries only (#1258): the 2-minute reconcile and 1-minute tick run in runner_app_reconcile.
  # Ten at a time (#1401). At one, on 2026-12-19 the function was busy up to 56 s of a minute, throttled 1,800 to
  # 4,700 times an hour and dropped 25 to 79 deliveries an hour at the 300-second event age, with up to 156 deliveries
  # arriving in a minute (65 at the 99th percentile) and a launch taking about 6 s (90th percentile). Ten covers that
  # 99th-percentile minute with every delivery a launch (65 x 6 s / 60 s = 6.5). A job's claim stops two deliveries
  # launching for one job, and the decision lock (app_runner.py, decision_lock) serializes each cap scope's decisions,
  # so the caps hold as they did at one; the launches, and the scopes, overlap. The dolphin budget group is one scope,
  # so its decisions (claims, the caps, the bucket; no EC2 listing outside the production and KVM lanes, and GitHub only
  # when the job's record is over 5 s old) still go one at a time, and its waiters hold slots: each delivery logs its
  # wait and hold ("decision lock"), and a wait that runs out of time is counted as LaunchRefusals Reason=decision-lock.
  # Ten also bounds the EC2 and GitHub calls in flight.
  reserved_concurrent_executions = 10

  environment {
    variables = merge(local.runner_app_env, local.runner_app_packing_env)
  }

  tags = { Name = "github-app-runner" }

  lifecycle {
    precondition {
      # Lambda refuses an environment over 4 KB, measured as the JSON of the variables, quotes and escapes included (the
      # sum of keys and values read 3,670 where Lambda measured 4,176 and refused it, 2026-12-12). jsonencode escapes a
      # little more than Lambda counts, so this errs on the safe side. LAUNCH_NETWORKS grows with the regions.
      condition     = length(jsonencode(local.runner_app_env)) <= 4096
      error_message = "github-app-runner's environment is over Lambda's 4 KB: shorten REPOS, BUDGET_GROUPS or LAUNCH_NETWORKS."
    }
    precondition {
      condition     = length(jsonencode(merge(local.runner_app_env, local.runner_app_packing_env))) <= 4096
      error_message = "github-app-runner's environment with DOLPHIN_PACKING_MAX is over Lambda's 4 KB."
    }
    precondition {
      # Each listed region has a network, and is one whose expired bootstrap credentials fcvm's cleanup sweeps: it judges
      # a credential's InstanceArn tag against its own runner regions and us-west-1 (runner-autoscale.tf,
      # bootstrap_instance_arns), so an app runner in any other region would leave its expired credential behind.
      condition = length(local.runner_app_regions) > 0 && length(distinct(local.runner_app_regions)) == length(local.runner_app_regions) && alltrue([
        for r in local.runner_app_regions : contains(keys(local.runner_app_networks), r) && contains(concat(local.runner_regions, ["us-west-1"]), r)
      ])
      error_message = "Every region in runner_app_regions needs an entry in runner_app_networks and must be a fcvm runner region or us-west-1 (fcvm's cleanup sweeps those regions' bootstrap credentials)."
    }
    precondition {
      condition = !local.dolphin_runner_pool_active || alltrue([
        for repo in local.dolphin_runner_pool_repos : try(local.runner_app_config[repo].label == "dolphin" && local.runner_app_config[repo].app_repo == repo, false)
      ])
      error_message = "The Dolphin runner pool needs its GitHub group and each pool repository enabled on the runners app."
    }
    precondition {
      # The vCPU caps count a host by its size, so every type listed under a size must have that size's vCPUs. These
      # pools are all 4 vCPUs per "xlarge" (c6a/c6i/c7a/c7i/c8i): an N-xlarge type has 4N.
      condition = alltrue(flatten([
        for size, types in local.runner_app_sizes : [
          for t in types : try(4 * tonumber(regex("\\.([0-9]+)xlarge$", t)[0]), -1) == lookup(local.runner_app_size_vcpus, size, 0)
        ]
      ]))
      error_message = "Every instance type under a size in runner_app_sizes must have runner_app_size_vcpus[size] vCPUs."
    }
    precondition {
      # A repo may boot only an image built for it: the controller asks for the image's Repo tag to be the repo's own.
      condition     = alltrue([for repo, c in local.runner_app_config : c.image == "" || try(local.runner_app_images[c.image].repo, "") == repo])
      error_message = "A repo's `image` must name an entry of runner_app_images (runner-app-image.tf) whose repo is that repo."
    }
    precondition {
      # A repo draws on at most one bucket, and every repo a group names is one this file serves.
      condition     = length(local.runner_app_budget_group) == length(flatten([for g in values(local.runner_budget_groups) : g.repos])) && alltrue([for r in keys(local.runner_app_budget_group) : contains(keys(local.runner_app_repos), r)])
      error_message = "Every repo in runner_budget_groups must be in runner_app_repos, and in only one group."
    }
    precondition {
      # A budgeted repo's throttled caps sit inside its hard backstop, and the thresholds are ordered.
      condition = alltrue([for repo, c in local.runner_app_config : c.budget_group == "" || (c.throttled_max <= c.max && can(local.runner_app_repos[repo].throttled_max))]) && alltrue([
        for g in values(local.runner_budget) : g.daily_usd > 0 && g.capacity_days >= 1 && 0 < g.reserve_fraction && g.reserve_fraction < g.resume_fraction && g.resume_fraction <= 1 && g.lookahead_hours > 0
      ])
      error_message = "A budgeted repo needs throttled_max <= max; each group needs daily_usd > 0, capacity_days >= 1, lookahead_hours > 0 and 0 < reserve_fraction < resume_fraction <= 1."
    }
  }

  depends_on = [aws_iam_role_policy.runner_app_lambda, aws_iam_role_policy.runner_app_dolphin_labs, aws_iam_role_policy.runner_app_dolphin_labs_ci_store]
}

# Scheduled reconcile and tick off the webhook delivery slot (#1258): runs the exact same code
# and IAM role with its own reserved_concurrent_executions = 1, so 25-70s reconciles and 15-29s
# ticks no longer throttle GitHub webhook deliveries into the 300s AsyncEventsDropped cliff.
# Per-job conditional claims in CLAIMS_TABLE (and PROD_LANE_CLAIM for the single production lane)
# prevent duplicate launches across the two functions, and the decision lock (app_runner.py,
# decision_lock) keeps their decisions and the deliveries' from passing a cap together.
resource "aws_lambda_function" "runner_app_reconcile" {
  count            = var.enable_github_runner ? 1 : 0
  filename         = data.archive_file.runner_app.output_path
  source_code_hash = data.archive_file.runner_app.output_base64sha256
  function_name    = "github-app-runner-reconcile"
  role             = aws_iam_role.runner_app_lambda[0].arn
  handler          = "app_runner.handler"
  runtime          = "python3.12"
  timeout          = 120
  memory_size      = 256

  reserved_concurrent_executions = 1

  environment {
    variables = merge(local.runner_app_env, local.runner_app_packing_env)
  }

  tags = { Name = "github-app-runner-reconcile" }

  depends_on = [aws_iam_role_policy.runner_app_lambda, aws_iam_role_policy.runner_app_dolphin_labs, aws_iam_role_policy.runner_app_dolphin_labs_ci_store]
}

# Deliveries arrive asynchronously from the front. No retry after an error: a retry after a
# launch could double it, and the one-minute tick and two-minute reconcile cover anything dropped.
# maximum_retry_attempts governs function errors only: Lambda already retries a THROTTLED event,
# with backoff, until it is maximum_event_age_in_seconds old (#1401's drops were events that aged
# out that way). 300 s stays: by then the one-minute tick has run five times, and a longer age would
# only slow github-app-runner-delivery-drops.
resource "aws_lambda_function_event_invoke_config" "runner_app" {
  count                        = var.enable_github_runner ? 1 : 0
  function_name                = aws_lambda_function.runner_app[0].function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 300
}

resource "aws_lambda_function_event_invoke_config" "runner_app_reconcile" {
  count                        = var.enable_github_runner ? 1 : 0
  function_name                = aws_lambda_function.runner_app_reconcile[0].function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 300
}

resource "aws_cloudwatch_event_rule" "runner_app_reconcile" {
  count               = var.enable_github_runner ? 1 : 0
  name                = "github-app-runner-reconcile"
  description         = "Launch for uncovered queued jobs and reap idle or stuck app runners"
  schedule_expression = "rate(2 minutes)"
}

resource "aws_cloudwatch_event_target" "runner_app_reconcile" {
  count = var.enable_github_runner ? 1 : 0
  rule  = aws_cloudwatch_event_rule.runner_app_reconcile[0].name
  arn   = aws_lambda_function.runner_app_reconcile[0].arn
  input = jsonencode({ reconcile = true })
}

resource "aws_lambda_permission" "runner_app_reconcile" {
  count         = var.enable_github_runner ? 1 : 0
  statement_id  = "AllowEventBridgeReconcile"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.runner_app_reconcile[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.runner_app_reconcile[0].arn
}

# The tick (app_runner.py tick()): every minute, launch for queued jobs without any webhook.
# Shares runner_app_reconcile's serialized slot so reconcile and tick never overlap each other,
# while leaving runner_app free for webhook deliveries (#1258).
resource "aws_cloudwatch_event_rule" "runner_app_tick" {
  count               = var.enable_github_runner ? 1 : 0
  name                = "github-app-runner-tick"
  description         = "Launch for queued app-runner jobs without waiting for a workflow_job webhook"
  schedule_expression = "rate(1 minute)"
}

resource "aws_cloudwatch_event_target" "runner_app_tick" {
  count = var.enable_github_runner ? 1 : 0
  rule  = aws_cloudwatch_event_rule.runner_app_tick[0].name
  arn   = aws_lambda_function.runner_app_reconcile[0].arn
  input = jsonencode({ tick = true })
}

resource "aws_lambda_permission" "runner_app_tick" {
  count         = var.enable_github_runner ? 1 : 0
  statement_id  = "AllowEventBridgeTick"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.runner_app_reconcile[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.runner_app_tick[0].arn
}

# The sweep (app_runner.py, "open jobs"): every minute, a machine for each open job that is short of one. It runs among the
# deliveries, so that a long reconcile cannot hold it up. The list of open jobs decides unless its switch is off, and then
# the tick above does: whichever is not in charge returns at once.
resource "aws_cloudwatch_event_target" "runner_app_sweep" {
  count = var.enable_github_runner ? 1 : 0
  rule  = aws_cloudwatch_event_rule.runner_app_tick[0].name
  arn   = aws_lambda_function.runner_app[0].arn
  input = jsonencode({ sweep = true })
}

resource "aws_lambda_permission" "runner_app_sweep" {
  count         = var.enable_github_runner ? 1 : 0
  statement_id  = "AllowEventBridgeSweep"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.runner_app[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.runner_app_tick[0].arn
}

# ============================================ alarms
# The alarms that mean a pool's jobs are waiting or its launcher has stopped also go to the Dolphin account's
# dolphin-alerts topic (#1261): dolphin-aws's router (alerts-github.tf) opens one GitHub issue per alarm in
# dolphin-labs-hq/dolphin-labs, comments on a new episode and closes it on OK. Until now they reached only cost-alerts
# email, and on 2026-12-04 queued-too-long-dolphin, reconcile-silent and spot-quota went red with no issue. The router
# asks the Dolphin account for the alarm's state and finds none for an alarm of this account, which it treats as a
# notification to trust (current_state() None), so it needs no change. The pool's own repository is dolphin-labs, so the
# per-label alarms route only for the dolphin label; the stall alarms with no label (reconcile-silent, tick-silent, the
# spot quota and the Dolphin backstop) route as they are. github-app-runner-errors stays on email (567 transitions from
# 11-15 to 12-04). Trust runs this account into the Dolphin account only: dolphin-security.tf lets exactly these alarms
# publish (RunnerStallAlarms), and nothing there reaches back.
locals {
  runner_stall_actions = [aws_sns_topic.cost_alerts.arn, data.aws_sns_topic.dolphin_alerts.arn]
  runner_stall_alarm_arns = var.enable_github_runner ? concat(
    [for a in [aws_cloudwatch_metric_alarm.app_runner_reconcile_silent, aws_cloudwatch_metric_alarm.app_runner_spot_quota,
      aws_cloudwatch_metric_alarm.app_runner_spot_usage, aws_cloudwatch_metric_alarm.app_runner_backstop_waiting,
      aws_cloudwatch_metric_alarm.app_runner_tick_silent, aws_cloudwatch_metric_alarm.app_runner_lq_starved,
      aws_cloudwatch_metric_alarm.app_runner_waiting_with_room,
    aws_cloudwatch_metric_alarm.app_runner_decision_lock, aws_cloudwatch_metric_alarm.runner_webhook_front_throttles] : a[0].arn],
    [for a in aws_cloudwatch_metric_alarm.mac_runner_down : a.arn],
    [for a in aws_cloudwatch_metric_alarm.mac_runner_flapping : a.arn],
    [for a in aws_cloudwatch_metric_alarm.mac_runner_busy_drop : a.arn],
    [for a in [aws_cloudwatch_metric_alarm.app_runner_queued_too_long, aws_cloudwatch_metric_alarm.app_runner_queue_unread,
    aws_cloudwatch_metric_alarm.app_runner_poller_unlaunched] : a["dolphin"].arn if contains(keys(a), "dolphin")],
  ) : []
}

# Separate from too-many-runners (which counts Role=github-runner, fcvm's metal only).
# One claim per job (app_runner.py claim()). Items expire by their own `expires_at`; TTL only
# garbage-collects them a day later.
resource "aws_dynamodb_table" "runner_app_claims" {
  count        = var.enable_github_runner ? 1 : 0
  name         = "github-app-runner-claims"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "repo"
  range_key    = "job"

  attribute {
    name = "repo"
    type = "S"
  }

  attribute {
    name = "job"
    type = "S"
  }

  ttl {
    attribute_name = "ttl"
    enabled        = true
  }

  point_in_time_recovery {
    enabled = false
  }

  tags = { Name = "github-app-runner-claims" }
}

# One item per failed or cancelled job that one of these hosts ran (app_runner.py, "spot reruns"): whether AWS reclaimed
# the host mid-job, and whether the job was rerun. Items say what happened and are kept a week (TTL); nothing here is
# precious, so no point-in-time recovery.
resource "aws_dynamodb_table" "runner_app_reruns" {
  count        = var.enable_github_runner ? 1 : 0
  name         = "github-app-runner-reruns"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "repo"
  range_key    = "job"

  attribute {
    name = "repo"
    type = "S"
  }

  attribute {
    name = "job"
    type = "S"
  }

  ttl {
    attribute_name = "ttl"
    enabled        = true
  }

  point_in_time_recovery {
    enabled = false
  }

  tags = { Name = "github-app-runner-reruns" }
}

# One item per budget group (app_runner.py, "budget buckets"): {level_usd, updated_at, rate_usd_h, throttled, spend,
# version}. Also the controller's other small state: waiting/<group>, scan/<repo> (where the queue scan resumes) and
# pools/refused. Nothing here is precious: a missing item starts full, a missing cursor starts at the oldest run and a
# missing pool list tries every pool in order, so no point-in-time recovery.
resource "aws_dynamodb_table" "runner_app_budget" {
  count        = var.enable_github_runner ? 1 : 0
  name         = "github-app-runner-budget"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "group"

  attribute {
    name = "group"
    type = "S"
  }

  point_in_time_recovery {
    enabled = false
  }

  tags = { Name = "github-app-runner-budget" }
}

# The controller publishes GitHubAppRunner/LiveRunners (Repo=ALL and per repo) and LiveVcpus (per
# repo) on every 2-minute reconcile. AWS/EC2 has no per-tag instance count, so this is the only
# reliable one. The combined cap is the sum of the most hosts each repo may hold in any mode
# (peak_max: a budgeted repo's burst ceiling, else its `max`), so above it the controller is over-launching whatever the
# sizes.
resource "aws_cloudwatch_metric_alarm" "too_many_app_runners" {
  count               = var.enable_github_runner ? 1 : 0
  alarm_name          = "too-many-app-runners"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 3 # 15 minutes
  threshold           = local.runner_app_max_total
  alarm_description   = "More app-repo runners than every served repo's cap allows, for 15+ minutes - the controller is over-launching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  namespace           = "GitHubAppRunner"
  metric_name         = "LiveRunners"
  dimensions          = { Repo = "ALL" }
  statistic           = "Maximum"
  period              = 300
  treat_missing_data  = "notBreaching"
}

# No count at all for 15 minutes means the reconcile is not running, so nothing reaps hosts
# or enforces lifetimes. Missing data is the signal here.
resource "aws_cloudwatch_metric_alarm" "app_runner_reconcile_silent" {
  count               = var.enable_github_runner ? 1 : 0
  alarm_name          = "github-app-runner-reconcile-silent"
  comparison_operator = "LessThanThreshold"
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  threshold           = 0
  alarm_description   = "github-app-runner published no runner count for 15 minutes: its reconcile (reaping, lifetimes) is not running"
  alarm_actions       = local.runner_stall_actions
  ok_actions          = local.runner_stall_actions
  namespace           = "GitHubAppRunner"
  metric_name         = "LiveRunners"
  dimensions          = { Repo = "ALL" }
  statistic           = "SampleCount"
  period              = 300
  treat_missing_data  = "breaching"
}

# us-west-1's Standard spot vCPU quota (L-34B43A08, "All Standard (A, C, D, H, I, M, R, T, Z) Spot Instance Requests"),
# which every app pool shares with the metal dev boxes and the fcvm runners' fallback (runner-autoscale.tf). Since the
# app runners moved to Ohio first (runner_app_regions) us-west-1 is their fallback too; Ohio's quota, which they share
# with the fcvm runners and the parallel boxes, is ohio_spot_standard in ohio-pbox.tf and counts app_runner_pool_peak_vcpus
# on top of what it held before. This one is kept, not lowered: it is what the fallback launches against. At 1,148 it
# stopped the Dolphin pool on 2026-12-04 (issue #1250): once #1249 raised the pool's own backstop to 1,024 vCPUs,
# RunInstances answered MaxSpotInstanceCountExceeded with the pool near 20 hosts and colton-games' runners beside it.
# The app pools at their peaks: the Dolphin pool 1,024 (DOLPHIN_GROUP_MAX_VCPUS, its production host inside it),
# imagine and constellation 512 each (burst_max_vcpus), colton-games 512 (8 hosts, up to `xl`), 2,560 in all; the two
# metal boxes add 192, so 3,072 leaves about 300 for the rest. A full fcvm fallback (up to 1,408) still meets it: Ohio is
# that pool's primary. The current value is read at plan time and only ever raised (pbox-flavors.tf's pattern); the
# apply files a RequestServiceQuotaIncrease, which AWS may grant in part or after review. AWS granted 1,600 of the 3,072
# on 2026-12-04 (support case 179635742000083, open for an appeal; issue #1259), so the pools' ceilings together can
# still ask for more than the quota: app_runner_spot_usage, below, says when that is near.
locals {
  # The app pools at their peaks together, as above: Dolphin 1,024, imagine 512, constellation 512, colton-games 512.
  app_runner_pool_peak_vcpus  = 1024 + 512 + 512 + 512
  app_runner_spot_quota_vcpus = 3072
}

data "aws_servicequotas_service_quota" "app_runner_spot" {
  service_code = "ec2"
  quota_code   = "L-34B43A08"
}

resource "aws_servicequotas_service_quota" "app_runner_spot" {
  service_code = "ec2"
  quota_code   = "L-34B43A08"
  value        = max(local.app_runner_spot_quota_vcpus, data.aws_servicequotas_service_quota.app_runner_spot.value)
}

# A launch the spot quota refused (GitHubAppRunner/LaunchRefusals, Reason=spot-quota: app_runner.py count_refusal) in
# two five-minute periods running: jobs are queueing behind the quota, not the controller's caps. Counted only when the
# LAST region a launch could try refused: a quota refusal in Ohio that the launch fell back from is
# Reason=fallback-spot-quota, published for the dashboard and not alarmed (the fallback worked). The backstop
# refusals (Reason=pool-hosts, pool-vcpus) are published beside it for the dashboard and are not alarmed: a burst at the
# pool's ceiling is the ceiling working.
resource "aws_cloudwatch_metric_alarm" "app_runner_spot_quota" {
  count               = var.enable_github_runner ? 1 : 0
  alarm_name          = "github-app-runner-spot-quota"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  threshold           = 1
  alarm_description   = "The spot vCPU quota (L-34B43A08) of the last app runner region a launch could try refused launches for 10+ minutes: jobs queue behind it (issue #1250)"
  alarm_actions       = local.runner_stall_actions
  ok_actions          = local.runner_stall_actions
  namespace           = "GitHubAppRunner"
  metric_name         = "LaunchRefusals"
  dimensions          = { Reason = "spot-quota" }
  statistic           = "Sum"
  period              = 300
  treat_missing_data  = "notBreaching"
}

# Decisions that gave up waiting for the decision lock (app_runner.py LOCK_MAX_WAIT_SECONDS, #1404): 10 or more in five
# minutes, counting the deliveries, the reconcile and the tick. Each is a job left to the tick, which launches only a few
# a minute. A few refusals are normal: from 2026-12-21 00:00Z to 12-22 11:00Z the metric was above 0 in 16 of 35 hours
# and never above 5 in five minutes. The threshold rests on ONE burst: at 11:20Z on 12-22, 43 `lq` jobs brought 21
# refusals and more than half of the jobs waited over 5 minutes, for some of that time with room in the pool. It will fire
# on most such bursts until a decision holds the lock for less (#1465); measure it again then. It does not see the smaller
# cases of 09:40 and 10:50 that day (3 refusals each): a count that low is also reached when nobody waits long.
resource "aws_cloudwatch_metric_alarm" "app_runner_decision_lock" {
  count               = var.enable_github_runner ? 1 : 0
  alarm_name          = "github-app-runner-decision-lock"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  threshold           = 10
  alarm_description   = "10 or more app runner launch decisions in five minutes gave up waiting for the decision lock (LaunchRefusals Reason=decision-lock), so their jobs wait for the tick. See #1465."
  alarm_actions       = local.runner_stall_actions
  ok_actions          = local.runner_stall_actions
  namespace           = "GitHubAppRunner"
  metric_name         = "LaunchRefusals"
  dimensions          = { Reason = "decision-lock" }
  statistic           = "Sum"
  period              = 300
  treat_missing_data  = "notBreaching"
}

# A runner region that refused a launch outright (an authorization, an image: Reason=fallback-refused), which the launch
# fell back from, in two five-minute periods running. Jobs still run in the next region, so nothing queues and the
# stall alarms stay quiet; but no later round fixes it, and every launch pays the refused call first. Read the
# github-app-runner log for "refused job ... leaving <region>" (an UnauthorizedOperation carries the encoded message
# for `aws sts decode-authorization-message`). Missing data is no refusal.
resource "aws_cloudwatch_metric_alarm" "app_runner_region_refused" {
  count               = var.enable_github_runner ? 1 : 0
  alarm_name          = "github-app-runner-region-refused"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  threshold           = 1
  alarm_description   = "An app runner region refused launches outright (not capacity, not quota) for 10+ minutes and the launches fell back to the next region: read the github-app-runner log for 'leaving <region>'"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  namespace           = "GitHubAppRunner"
  metric_name         = "LaunchRefusals"
  dimensions          = { Reason = "fallback-refused" }
  statistic           = "Sum"
  period              = 300
  treat_missing_data  = "notBreaching"
}

# How much of us-west-1's quota is in use (AWS/Usage ResourceCount, Standard/Spot vCPUs, as a share of SERVICE_QUOTA(): the
# quota as it is, whatever was asked for), over 80% in two five-minute periods running. It fires before launches are
# refused, while one pool's burst is filling the room another pool needs (issue #1259: 1,120 of 1,148 at 03:15 on
# 2026-12-04, when dolphin-labs and colton-games were both refused). The fcvm runners' fallback and the metal boxes
# count too: they share the quota.
resource "aws_cloudwatch_metric_alarm" "app_runner_spot_usage" {
  count               = var.enable_github_runner ? 1 : 0
  alarm_name          = "github-app-runner-spot-quota-usage"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  threshold           = 80
  alarm_description   = "us-west-1 spot vCPUs in use above 80% of the quota (L-34B43A08) for 10+ minutes: the next burst there is refused (issue #1259)"
  alarm_actions       = local.runner_stall_actions
  ok_actions          = local.runner_stall_actions
  treat_missing_data  = "notBreaching"

  metric_query {
    id          = "usage"
    return_data = false
    metric {
      namespace   = "AWS/Usage"
      metric_name = "ResourceCount"
      dimensions  = { Service = "EC2", Resource = "vCPU", Type = "Resource", Class = "Standard/Spot" }
      stat        = "Maximum"
      period      = 300
    }
  }

  metric_query {
    id          = "pct"
    expression  = "usage / SERVICE_QUOTA(usage) * 100"
    label       = "Spot vCPUs in use, % of quota"
    return_data = true
  }
}

# Per repo: the combined alarm above fires only when EVERY repo is saturated together, so one
# repo over-launching on its own would go unseen. Each repo's LiveRunners above the most it may hold in any mode
# (peak_max: a budgeted repo's burst ceiling; a burst within it is the bucket's to allow, not an over-launch).
# Named after the repo's label, or its `alarm` where two repos share a label.
resource "aws_cloudwatch_metric_alarm" "too_many_app_runners_per_repo" {
  for_each            = var.enable_github_runner ? local.runner_app_config : {}
  alarm_name          = "too-many-app-runners-${try(local.runner_app_repos[each.key].alarm, each.value.label)}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 3 # 15 minutes
  threshold           = each.value.peak_max
  alarm_description   = "More ${each.key} app runners than its cap of ${each.value.peak_max}, for 15+ minutes - the controller is over-launching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  namespace           = "GitHubAppRunner"
  metric_name         = "LiveRunners"
  dimensions          = { Repo = each.key }
  statistic           = "Maximum"
  period              = 300
  treat_missing_data  = "notBreaching"
}

# Per repo with a vCPU ceiling: the host alarm above sees only the backstop, and a repo over-launching large hosts passes
# its vCPU ceiling long before its host count (9 `xl` hosts are 576 vCPUs). Each such repo's LiveVcpus above its peak
# (peak_max_vcpus: a budgeted repo's burst ceiling of 512, plus Dolphin Labs' one 32-vCPU production host, else its max_vcpus).
resource "aws_cloudwatch_metric_alarm" "too_many_app_runner_vcpus_per_repo" {
  for_each            = var.enable_github_runner ? local.runner_app_vcpu_capped : {}
  alarm_name          = "too-many-app-runner-vcpus-${try(local.runner_app_repos[each.key].alarm, each.value.label)}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 3 # 15 minutes
  threshold           = each.value.peak_max_vcpus
  alarm_description   = "More ${each.key} app runner vCPUs than its cap of ${each.value.peak_max_vcpus}, for 15+ minutes - the controller is over-launching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  namespace           = "GitHubAppRunner"
  metric_name         = "LiveVcpus"
  dimensions          = { Repo = each.key }
  statistic           = "Maximum"
  period              = 300
  treat_missing_data  = "notBreaching"
}

# Dedicated backstop for dolphin-labs-hq/dolphin-labs' opt-in bare-metal arm64 KVM lane (ejc3/aws#1380):
# capped independently of the x86 VM pool so metal bursts cannot starve ejc3/fcvm or regional Spot quotas.
resource "aws_cloudwatch_metric_alarm" "too_many_app_kvm_runners" {
  count               = var.enable_github_runner && var.dolphin_fcvm_kvm_max_runners > 0 ? 1 : 0
  alarm_name          = "too-many-app-kvm-runners-dolphin"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 3 # 15 minutes
  threshold           = var.dolphin_fcvm_kvm_max_runners
  alarm_description   = "More dolphin-labs-hq/dolphin-labs bare-metal KVM runners than its cap of ${var.dolphin_fcvm_kvm_max_runners}, for 15+ minutes - the controller is over-launching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  namespace           = "GitHubAppRunner"
  metric_name         = "LiveKvmRunners"
  dimensions          = { Repo = "dolphin-labs-hq/dolphin-labs" }
  statistic           = "Maximum"
  period              = 300
  treat_missing_data  = "notBreaching"
}

# Per runner label: a queued job of ours has waited more than 30 minutes with no host (issue #991: a dolphin `l` job
# waited from 16:04 to 19:59 and nothing said so). The controller publishes OldestQueuedSeconds per label on every
# reconcile, from its own queue scan, so this needs nothing in GitHub Actions to run. The repos sharing a label (the
# dolphin repos) share one series. A scan can take a few rounds to come back to a job deep in a long queue
# (app_runner.py queued_jobs), so one breaching 5-minute period in the last 30 minutes raises it, and it clears only
# after 30 minutes without one. Missing data is the reconcile-silent alarm's to report.
# Each Mac runner down for 30 minutes (#1318, #1363): offline, or gone from the organization's runner list. The Macs are
# the organization's own runners and nothing here launches them, but the reconcile publishes MacRunnerOnline {Runner}
# (1 or 0) every round for each Mac runner in that list (GITHUB-RUNNERS.md "Mac pool metrics"). Nothing read it until
# #1362: on 2026-12-10 every Mac dropped off and macbook-kidsports-1 stayed offline 3.7 days, found only when a job sat
# queued (#1361). One alarm per runner the pool expects, so the alert names the Mac, and missing data breaches: a runner
# deregistered or re-registered under another name publishes nothing, which the count of offline runners (#1362's alarm,
# which this replaces) could not see. Maximum below 1 in every five minutes of half an hour, so a runner restarting or a
# VM rebooting does not fire it. A round that cannot read the list publishes nothing either, so a long read failure fires
# every runner's alarm (reconcile-silent covers a reconcile that stopped). local.mac_runners is the runners
# scripts/simulator-listeners.sh manages labels for (scripts/test-app-runner.py keeps them equal).
locals {
  mac_runners = ["mini-4", "mini-3", "macbook-kidsports-1", "macrun-unit-06", "macrun-unit-17", "air-1"]
}

resource "aws_cloudwatch_metric_alarm" "mac_runner_down" {
  for_each            = var.enable_github_runner ? toset(local.mac_runners) : toset([])
  alarm_name          = "github-mac-runner-down-${each.key}"
  comparison_operator = "LessThanThreshold"
  evaluation_periods  = 6
  datapoints_to_alarm = 6
  threshold           = 1
  alarm_description   = "Mac runner ${each.key} has been offline, or missing from dolphin-labs-hq's runner list, for 30 minutes (GitHubAppRunner MacRunnerOnline). Check its host: the tunnel, the Tart VM, the runner service, a full disk, or a re-registration under another name."
  alarm_actions       = local.runner_stall_actions
  ok_actions          = local.runner_stall_actions
  namespace           = "GitHubAppRunner"
  metric_name         = "MacRunnerOnline"
  dimensions          = { Runner = each.key }
  statistic           = "Maximum"
  period              = 300
  treat_missing_data  = "breaching"
}

# Hardware-fault / flapping detection for Mac runners (#1768): mac_runner_down only fires after 30 continuous
# minutes offline, so a power-cycling Mac that reboots in under a minute (as macrun-unit-17 did 8 times across
# 4 days on AppleSPMIPMU vddmain_uvlo under-voltage faults) never trips it. app_runner.py records each
# online -> offline transition as MacRunnerOfflineDrop (and MacRunnerBusyDrop when the runner was busy running
# a job). GitHub Actions runner self-updates wait until idle, so 2+ mid-job drops or 3+ offline drops in 24h
# strongly indicate broken hardware/power rather than routine maintenance.
resource "aws_cloudwatch_metric_alarm" "mac_runner_flapping" {
  for_each            = var.enable_github_runner ? toset(local.mac_runners) : toset([])
  alarm_name          = "github-mac-runner-flapping-${each.key}"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 96
  datapoints_to_alarm = 3
  threshold           = 1
  alarm_description   = "Mac runner ${each.key} dropped from online to offline in at least 3 distinct 15-minute windows over the last 24 hours (GitHubAppRunner MacRunnerOfflineDrop, #1768). Suspect abrupt reboots or hardware/power failure: run scripts/macrun-setup.sh ${each.key} <ssh-dest> --hw-check (check last reboot, AppleSPMIPMU vddmain_uvlo/por_warn, and kernel panics) and drain pool labels if faulting."
  alarm_actions       = local.runner_stall_actions
  ok_actions          = local.runner_stall_actions
  namespace           = "GitHubAppRunner"
  metric_name         = "MacRunnerOfflineDrop"
  dimensions          = { Runner = each.key }
  statistic           = "Sum"
  period              = 900
  treat_missing_data  = "notBreaching"
}

resource "aws_cloudwatch_metric_alarm" "mac_runner_busy_drop" {
  for_each            = var.enable_github_runner ? toset(local.mac_runners) : toset([])
  alarm_name          = "github-mac-runner-busy-drop-${each.key}"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 96
  datapoints_to_alarm = 2
  threshold           = 1
  alarm_description   = "Mac runner ${each.key} dropped offline mid-job (online+busy -> offline) in at least 2 distinct 15-minute windows over the last 24 hours (GitHubAppRunner MacRunnerBusyDrop, #1768). Runner self-updates wait for jobs to finish, so repeated mid-job drops indicate power-cycling or hardware faults under load: inspect with --hw-check and drain pool labels."
  alarm_actions       = local.runner_stall_actions
  ok_actions          = local.runner_stall_actions
  namespace           = "GitHubAppRunner"
  metric_name         = "MacRunnerBusyDrop"
  dimensions          = { Runner = each.key }
  statistic           = "Sum"
  period              = 900
  treat_missing_data  = "notBreaching"
}

resource "aws_cloudwatch_metric_alarm" "app_runner_queued_too_long" {
  for_each            = var.enable_github_runner ? toset([for c in values(local.runner_app_config) : c.label]) : toset([])
  alarm_name          = "github-app-runner-queued-too-long-${each.key}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 6
  datapoints_to_alarm = 1
  threshold           = 30 * 60
  alarm_description   = "A queued [self-hosted, ${each.key}, ...] job has waited more than 30 minutes with no app runner host. Read the github-app-runner log for that job: a cap, the budget bucket, capacity refusals or a scan stopping short."
  alarm_actions       = each.key == "dolphin" ? local.runner_stall_actions : [aws_sns_topic.cost_alerts.arn]
  ok_actions          = each.key == "dolphin" ? local.runner_stall_actions : [aws_sns_topic.cost_alerts.arn]
  namespace           = "GitHubAppRunner"
  metric_name         = "OldestQueuedSeconds"
  dimensions          = { Label = each.key }
  statistic           = "Maximum"
  period              = 300
  treat_missing_data  = "notBreaching"
}

# An `lq` (landing/merge-queue priority) job waited more than 5 minutes while the dolphin pool was under its cap
# (#1435, #1438). Unlike queued-too-long (30 m, fires under sustained caps too), this pages only when capacity is
# available and an `lq` job is still uncovered.
resource "aws_cloudwatch_metric_alarm" "app_runner_lq_starved" {
  count               = var.enable_github_runner ? 1 : 0
  alarm_name          = "github-app-runner-lq-starved-dolphin"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  threshold           = 5 * 60
  alarm_description   = "A queued [self-hosted, dolphin, lq] job has waited more than 5 minutes while the dolphin pool is under its cap (#1435)."
  alarm_actions       = local.runner_stall_actions
  ok_actions          = local.runner_stall_actions
  namespace           = "GitHubAppRunner"
  metric_name         = "OldestUncappedLqQueuedSeconds"
  dimensions          = { Label = "dolphin" }
  statistic           = "Maximum"
  period              = 300
  treat_missing_data  = "notBreaching"
}

# Any job of the Dolphin pool, not only `lq`, that has waited more than 5 minutes, counted from when it was queued or, if
# later, the pool was last full. The sweep measures it (WaitingWithRoomSeconds) every minute from the list of open jobs, for
# jobs that GitHub said are queued within the last 5 minutes, and not for those that wait for the production or KVM lane. A
# job with a machine on its way counts too: another job may take that machine.
resource "aws_cloudwatch_metric_alarm" "app_runner_waiting_with_room" {
  count               = var.enable_github_runner ? 1 : 0
  alarm_name          = "github-app-runner-waiting-with-room-dolphin"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  threshold           = 5 * 60
  alarm_description   = "A [self-hosted, dolphin, ...] job has been queued for more than 5 minutes with room in the pool. Read the github-app-runner log for 'with room in the pool', which names the job."
  alarm_actions       = local.runner_stall_actions
  ok_actions          = local.runner_stall_actions
  namespace           = "GitHubAppRunner"
  metric_name         = "WaitingWithRoomSeconds"
  dimensions          = { Label = "dolphin" }
  statistic           = "Maximum"
  period              = 300
  treat_missing_data  = "notBreaching"
}

# A label whose queue no reconcile read for 15 minutes: no OldestQueuedSeconds at all. publish_counts leaves a label out
# when one of its repos failed before its queue scan (#1257: from 00:28 to 01:26 on 2026-12-04 dolphin-labs' scan timed
# out every round while its siblings' 0 stood for the label, so queued-too-long could not see the stall). Missing data is
# the signal; a reconcile that stopped altogether fires reconcile-silent as well.
resource "aws_cloudwatch_metric_alarm" "app_runner_queue_unread" {
  for_each            = var.enable_github_runner ? toset([for c in values(local.runner_app_config) : c.label]) : toset([])
  alarm_name          = "github-app-runner-queue-unread-${each.key}"
  comparison_operator = "LessThanThreshold"
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  threshold           = 1
  alarm_description   = "No reconcile read the [self-hosted, ${each.key}, ...] queue for 15 minutes: a repo's scan is failing (read the github-app-runner log for 'reconcile failed'), so queued-too-long cannot see its jobs"
  alarm_actions       = each.key == "dolphin" ? local.runner_stall_actions : [aws_sns_topic.cost_alerts.arn]
  ok_actions          = each.key == "dolphin" ? local.runner_stall_actions : [aws_sns_topic.cost_alerts.arn]
  namespace           = "GitHubAppRunner"
  metric_name         = "OldestQueuedSeconds"
  dimensions          = { Label = each.key }
  statistic           = "SampleCount"
  period              = 300
  treat_missing_data  = "breaching"
}

# The Dolphin pool's own backstop (DOLPHIN_GROUP_MAX_HOSTS and _VCPUS) refusing launches while a dolphin job has waited
# more than 15 minutes, in two five-minute periods of three. A refusal alone is the cap working in a burst (#1257: four
# on 2026-12-04, with the oldest job at most 266 s); refusals that go on while jobs wait are a pool that is too small.
resource "aws_cloudwatch_metric_alarm" "app_runner_backstop_waiting" {
  count               = var.enable_github_runner ? 1 : 0
  alarm_name          = "github-app-runner-backstop-waiting"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 3
  datapoints_to_alarm = 2
  threshold           = 1
  alarm_description   = "The Dolphin pool's backstop (pool-hosts or pool-vcpus) refused launches while a dolphin job waited more than 15 minutes (issue #1257)"
  alarm_actions       = local.runner_stall_actions
  ok_actions          = local.runner_stall_actions
  treat_missing_data  = "notBreaching"

  metric_query {
    id          = "hosts"
    return_data = false
    metric {
      namespace   = "GitHubAppRunner"
      metric_name = "LaunchRefusals"
      dimensions  = { Reason = "pool-hosts" }
      stat        = "Sum"
      period      = 300
    }
  }

  metric_query {
    id          = "vcpus"
    return_data = false
    metric {
      namespace   = "GitHubAppRunner"
      metric_name = "LaunchRefusals"
      dimensions  = { Reason = "pool-vcpus" }
      stat        = "Sum"
      period      = 300
    }
  }

  metric_query {
    id          = "waited"
    return_data = false
    metric {
      namespace   = "GitHubAppRunner"
      metric_name = "OldestQueuedSeconds"
      dimensions  = { Label = "dolphin" }
      stat        = "Maximum"
      period      = 300
    }
  }

  metric_query {
    id          = "refusedwhilewaiting"
    expression  = "IF(FILL(hosts, 0) + FILL(vcpus, 0) > 0 AND FILL(waited, 0) > 900, 1, 0)"
    label       = "Backstop refusals while a dolphin job waited over 15 minutes"
    return_data = true
  }
}

# The tick publishes PollerQueuedUnlaunched for every label on every run, 0 when nothing waits: the queued jobs it found
# and could not launch for (refused pools, a launch that raised, out of time), not those waiting at a cap or the budget's
# group wait, which is the cap working. Every tick of 15 minutes finding one is a pool that is not keeping up, half the
# time queued-too-long waits for. Missing data is not breaching: a tick that did not read a label's queues to the end
# publishes no 0 for it (an unread queue is unknown, not empty), and a busy dolphin-labs queue (18 queued runs on
# 2026-12-04) is more than its share of the tick's find reads, so missing as breaching paged on every busy hour. Jobs
# that really wait are queued-too-long's (the reconcile's own OldestQueuedSeconds); a tick that stopped is tick-silent's.
resource "aws_cloudwatch_metric_alarm" "app_runner_poller_unlaunched" {
  for_each            = var.enable_github_runner ? toset([for c in values(local.runner_app_config) : c.label]) : toset([])
  alarm_name          = "github-app-runner-poller-unlaunched-${each.key}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  threshold           = 0
  alarm_description   = "Every one-minute tick for 15 minutes found queued [self-hosted, ${each.key}, ...] jobs it could not launch for, or the tick stopped running. Read the github-app-runner log ('tick'), LaunchRefusals and Throttled."
  alarm_actions       = each.key == "dolphin" ? local.runner_stall_actions : [aws_sns_topic.cost_alerts.arn]
  ok_actions          = each.key == "dolphin" ? local.runner_stall_actions : [aws_sns_topic.cost_alerts.arn]
  namespace           = "GitHubAppRunner"
  metric_name         = "PollerQueuedUnlaunched"
  dimensions          = { Label = each.key }
  statistic           = "Minimum"
  period              = 300
  treat_missing_data  = "notBreaching"
}

# The tick's heartbeat (PollerTicks, one a tick): none in 15 minutes is a tick that stopped running (its rule, its
# permission, or every invocation failing before it publishes). Missing data is the signal here.
resource "aws_cloudwatch_metric_alarm" "app_runner_tick_silent" {
  count               = var.enable_github_runner ? 1 : 0
  alarm_name          = "github-app-runner-tick-silent"
  comparison_operator = "LessThanThreshold"
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  threshold           = 1
  alarm_description   = "github-app-runner's one-minute tick published no heartbeat for 15 minutes: nothing launches for queued jobs between webhooks and reconciles"
  alarm_actions       = local.runner_stall_actions
  ok_actions          = local.runner_stall_actions
  namespace           = "GitHubAppRunner"
  metric_name         = "PollerTicks"
  statistic           = "SampleCount"
  period              = 300
  treat_missing_data  = "breaching"
}

# ejc3/imagine's spend, measured apart from the bucket: LiveVcpus is the controller's own host count, not the bucket's
# arithmetic, so this is the backstop that catches the bucket draining too little. While bursting, the bucket lets a
# group spend at most its full capacity plus a day's refill in any day ($150: 285 vCPUs held all day at the cheapest
# region's price in runner_cost, Ohio's), and the hosts still running when it throttles come on top (no host outlives 3
# hours: 3 h of 512 vCPUs is 64 averaged over the day). Throttled, Imagine holds at most its group's 72 vCPUs. So a day in which every hour averages more than
# 285 + 64 = 349 vCPUs is more than the bucket can allow. Until the bucket this fired at 128 vCPUs in 6 of 24 hours,
# which bursting now reaches on an ordinary busy day; the bucket enforces the spend, and this is retuned to a backstop.
# Missing data is the reconcile-silent alarm's to report.
locals {
  imagine_runner_alarm_vcpus = (
    ceil(local.runner_budget.imagine.daily_usd * (1 + local.runner_budget.imagine.capacity_days) / 24 / min(local.runner_cost.vcpu_hour_usd, [for c in values(local.runner_cost.regions) : c[0]]...))
    + ceil(local.runner_budget.imagine.burst_max_vcpus * 3 / 24)
  )
}

resource "aws_cloudwatch_metric_alarm" "imagine_runner_hours_daily" {
  count               = var.enable_github_runner && var.imagine_token_ready ? 1 : 0
  alarm_name          = "imagine-runner-hours-daily"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 24
  # 20 of 24, not all 24: one quiet hour (missing data is not breaching) would clear an every-hour alarm. 20 hours above
  # the threshold is more vCPU-hours than a full bucket plus a day's refill can pay for, so it never fires on real use.
  datapoints_to_alarm = 20
  threshold           = local.imagine_runner_alarm_vcpus
  alarm_description   = "ejc3/imagine kept more than ${local.imagine_runner_alarm_vcpus} app runner vCPUs up on average in 20 of the last 24 hours: more than its budget bucket can allow in a day. The bucket's arithmetic or its cost constants (runner-app.tf runner_cost) are wrong."
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  namespace           = "GitHubAppRunner"
  metric_name         = "LiveVcpus"
  dimensions          = { Repo = "ejc3/imagine" }
  statistic           = "Average"
  period              = 3600
  treat_missing_data  = "notBreaching"
}

# Per budget group: throttled in more than throttled_alarm_hours of the last 24 (an hour counts when the group was
# throttled for at least half of it). Throttling is the bucket working, so a short spell is normal; a third of a day
# means the work no longer fits the budget, and the owner decides whether to raise daily_usd.
resource "aws_cloudwatch_metric_alarm" "runner_budget_throttled" {
  for_each            = local.runner_budget_served
  alarm_name          = "github-app-runner-budget-throttled-${each.key}"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 24
  datapoints_to_alarm = each.value.throttled_alarm_hours + 1
  threshold           = 0.5
  alarm_description   = "The ${each.key} runner budget (${each.value.daily_usd} USD a day${each.value.launch_week == null ? "" : " standing budget; launch week has a temporary increase"}) was throttled in more than ${each.value.throttled_alarm_hours} of the last 24 hours: its repos ran at their throttled caps. Raise daily_usd in runner-app.tf if the work has grown."
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  namespace           = "GitHubAppRunner"
  metric_name         = "Throttled"
  dimensions          = { Group = each.key }
  statistic           = "Average"
  period              = 3600
  treat_missing_data  = "notBreaching"
}

# Per budget group: the last 7 days of the bucket's drain (SpendUsd7d) above 7 days of budget, a backstop to the
# bucket's arithmetic. The bucket bounds the long-run average to daily_usd, but a week that starts with a full bucket
# may spend its whole capacity on top ($350 + $100), and hosts launched in burst run on after a throttle (up to 3 hours)
# while the level is already at zero. So this can fire on legitimate use: it says a week cost more than its budget, and
# is informational.
resource "aws_cloudwatch_metric_alarm" "runner_budget_weekly" {
  for_each            = local.runner_budget_served
  alarm_name          = "github-app-runner-budget-weekly-${each.key}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  threshold           = 7 * each.value.daily_usd
  alarm_description   = "The ${each.key} runners cost more than ${7 * each.value.daily_usd} USD over the last 7 days (the budget bucket's drain at runner-app.tf runner_cost).${each.value.launch_week == null ? "" : " This standing threshold includes launch-week spend and remains informational."}"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  namespace           = "GitHubAppRunner"
  metric_name         = "SpendUsd7d"
  dimensions          = { Group = each.key }
  statistic           = "Maximum"
  period              = 3600
  treat_missing_data  = "notBreaching"
}

# A refused runners-app installation (app_runner.py check_installation_scope) only falls back to the repo's own PAT and logs
# "... refusing it": the installation itself is too broad and stays so until someone narrows it, so it alarms.
# The controller's log group, managed so the metric filter below never races Lambda's implicit creation of it (a fresh
# deployment has the function before it has ever logged). Adopted, not recreated; retention stays as it was (never expire).
resource "aws_cloudwatch_log_group" "runner_app" {
  count = var.enable_github_runner ? 1 : 0
  name  = "/aws/lambda/github-app-runner"
}

# Adopt the group only where it already exists and the runners are on: a fresh deployment creates it, and the one-flip
# teardown (enable_github_runner = false) leaves nothing for the import to target.
data "aws_cloudwatch_log_groups" "runner_app" {
  log_group_name_prefix = "/aws/lambda/github-app-runner"
}

import {
  # A map, so the index is each.value (a number): an import's `to` may not call functions.
  for_each = var.enable_github_runner && contains(data.aws_cloudwatch_log_groups.runner_app.log_group_names, "/aws/lambda/github-app-runner") ? { only = 0 } : {}
  to       = aws_cloudwatch_log_group.runner_app[each.value]
  id       = "/aws/lambda/github-app-runner"
}

resource "aws_cloudwatch_log_metric_filter" "runner_app_installation_refused" {
  count          = var.enable_github_runner ? 1 : 0
  name           = "github-app-runner-installation-refused"
  log_group_name = aws_cloudwatch_log_group.runner_app[0].name
  pattern        = "\"refusing it\""
  metric_transformation {
    name          = "InstallationRefused"
    namespace     = "GitHubAppRunner"
    value         = "1"
    default_value = "0"
  }
}

resource "aws_cloudwatch_metric_alarm" "runner_app_installation_refused" {
  count               = var.enable_github_runner ? 1 : 0
  alarm_name          = "github-app-runner-installation-refused"
  alarm_description   = "The runners GitHub App's installation was refused as too broad (another account, all repositories, or a repository it does not serve); the controller is using the repos' own PATs. Narrow the installation (GITHUB-RUNNERS.md)."
  namespace           = "GitHubAppRunner"
  metric_name         = "InstallationRefused"
  statistic           = "Sum"
  period              = 600
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  depends_on          = [aws_cloudwatch_log_metric_filter.runner_app_installation_refused]
}

resource "aws_cloudwatch_log_group" "runner_app_reconcile" {
  count             = var.enable_github_runner ? 1 : 0
  name              = "/aws/lambda/github-app-runner-reconcile"
  retention_in_days = 30
}

resource "aws_cloudwatch_log_metric_filter" "runner_app_reconcile_installation_refused" {
  count          = var.enable_github_runner ? 1 : 0
  name           = "github-app-runner-reconcile-installation-refused"
  log_group_name = aws_cloudwatch_log_group.runner_app_reconcile[0].name
  pattern        = "\"refusing it\""
  metric_transformation {
    name          = "InstallationRefused"
    namespace     = "GitHubAppRunner"
    value         = "1"
    default_value = "0"
  }
}

resource "aws_cloudwatch_metric_alarm" "runner_app_errors" {
  count               = var.enable_github_runner ? 1 : 0
  alarm_name          = "github-app-runner-errors"
  alarm_description   = "github-app-runner raised or timed out; app-repo jobs may be waiting for runners"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.runner_app[0].function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "runner_app_reconcile_errors" {
  count               = var.enable_github_runner ? 1 : 0
  alarm_name          = "github-app-runner-reconcile-errors"
  alarm_description   = "github-app-runner-reconcile raised or timed out; scheduled app-runner reconcile or tick failed"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.runner_app_reconcile[0].function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
}

# Webhook deliveries dropped past the 300s event age (#1258): with reconcile and tick off this
# function's slot, an ordinary day drops 0, so above 0 for 15 minutes means a real delivery stall.
resource "aws_cloudwatch_metric_alarm" "runner_app_delivery_drops" {
  count               = var.enable_github_runner ? 1 : 0
  alarm_name          = "github-app-runner-delivery-drops"
  alarm_description   = "github-app-runner dropped async GitHub webhook deliveries for 15+ minutes (issue #1258)"
  namespace           = "AWS/Lambda"
  metric_name         = "AsyncEventsDropped"
  dimensions          = { FunctionName = aws_lambda_function.runner_app[0].function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
}

# ============================================ GitHub side
# One workflow_job hook per repo, through the same API Gateway URL and with the same HMAC secret
# as fcvm's hook; the front tells them apart by repository.full_name. Each hook is created with
# that repo's own controller token (Webhooks RW, runner-repos.tf), read ephemerally so it never
# enters state. A provider cannot for_each, hence one alias per repo (one per token).
#
# Gated separately because the tokens are put into their secrets by hand: until then there is
# no secret version to read. A cold start creates the containers with this set false (README,
# Prerequisites), populates them, then runs the full apply with the default.
variable "enable_runner_app_webhooks" {
  description = "Create the workflow_job webhooks on the served repos (needs their controller tokens in Secrets Manager)"
  type        = bool
  default     = true
}

variable "enable_dolphin_runner_pool" {
  description = "Switch the initial Dolphin Linux repositories to organization registration after approving the runners App's organization permission"
  type        = bool
  default     = true
}

variable "dolphin_nested_kvm_max_runners" {
  description = "Maximum concurrent x86 nested-virtualization runners for dolphin-labs-hq/dolphin-labs, [self-hosted, dolphin, nested] (0, the default, disables the lane)"
  type        = number
  default     = 0

  validation {
    condition     = var.dolphin_nested_kvm_max_runners >= 0 && var.dolphin_nested_kvm_max_runners <= 4 && floor(var.dolphin_nested_kvm_max_runners) == var.dolphin_nested_kvm_max_runners
    error_message = "dolphin_nested_kvm_max_runners must be an integer between 0 and 4."
  }
}

variable "dolphin_packing_max_hosts" {
  description = "Maximum packing hosts for dolphin-labs-hq/dolphin-labs: one large Spot machine that runs many CI jobs, each in a VM of its own (dolphin-labs#14508). 0, the default, is off"
  type        = number
  default     = 0

  validation {
    condition     = var.dolphin_packing_max_hosts >= 0 && var.dolphin_packing_max_hosts <= 4 && floor(var.dolphin_packing_max_hosts) == var.dolphin_packing_max_hosts
    error_message = "dolphin_packing_max_hosts must be an integer between 0 and 4."
  }
}

variable "dolphin_fcvm_kvm_max_runners" {
  description = "Maximum concurrent bare-metal arm64 KVM runners for dolphin-labs-hq/dolphin-labs (0 disables the KVM lane)"
  type        = number
  default     = 2

  validation {
    condition     = var.dolphin_fcvm_kvm_max_runners >= 0 && var.dolphin_fcvm_kvm_max_runners <= 4 && floor(var.dolphin_fcvm_kvm_max_runners) == var.dolphin_fcvm_kvm_max_runners
    error_message = "dolphin_fcvm_kvm_max_runners must be an integer between 0 and 4 so it cannot starve ejc3/fcvm or breach regional Spot vCPU quotas."
  }
}

variable "enable_dolphin_runner_pool_expansion" {
  description = "Add Dolphin Business and Cloud to the organization Linux runner pool after selecting both in the runners App installation"
  type        = bool
  default     = false

  validation {
    condition     = !var.enable_dolphin_runner_pool_expansion || (var.enable_dolphin_runner_pool && var.enable_github_runner && var.enable_runner_app_webhooks)
    error_message = "Enable the Dolphin Linux runner pool and runner webhooks before expanding its membership."
  }
}

# A per-repo gate for dolphin-films, whose controller token has to be minted by the org owner (a fine-grained token cannot be
# created by API) and put by hand. Reading a secret that has no value fails EVERY plan of this repository, so until the value
# exists this stays false and the repo's webhook is neither planned nor its token read. Set the default to true in a commit
# once the token is stored, never with -var: a later plan without it would propose deleting the webhook.
variable "dolphin_films_token_ready" {
  description = "dolphin-labs-hq/dolphin-films' controller token has a value in Secrets Manager, so its webhook can be created"
  type        = bool
  default     = true
}

# The same gate for dolphin-maps: true once the org owner has minted and stored its token.
variable "dolphin_maps_token_ready" {
  description = "dolphin-labs-hq/dolphin-maps' controller token has a value in Secrets Manager, so its webhook can be created"
  type        = bool
  default     = true
}

# The same gate for dolphin-family: false until the org owner has minted and stored its token, then true in a commit.
variable "dolphin_family_token_ready" {
  description = "dolphin-labs-hq/dolphin-family's controller token has a value in Secrets Manager, so its webhook can be created"
  type        = bool
  default     = false
}

# The same gate for ejc3/imagine: true once its controller token is stored (runner-repos.tf). Its hook is made by the
# administration GitHub App, but the gate still keeps the token read and the controller entry out until the token exists.
variable "imagine_token_ready" {
  description = "ejc3/imagine's controller token has a value in Secrets Manager, so its webhook can be created"
  type        = bool
  default     = true
}

# The same gate for ejc3/constellation: false until ejc3 has minted and stored its token, then true in a commit.
variable "constellation_token_ready" {
  description = "ejc3/constellation's controller token has a value in Secrets Manager, so its webhook can be created"
  type        = bool
  default     = false
}

locals {
  runner_app_webhooks = var.enable_github_runner && var.enable_runner_app_webhooks

  # Share the existing admin App provider only for group management. The controller keeps the separate runners App.
  dolphin_runner_group       = local.runner_app_webhooks
  dolphin_runner_pool_active = local.dolphin_runner_group && var.enable_dolphin_runner_pool
  dolphin_runner_pool_repos = concat([
    "dolphin-labs-hq/dolphin-films",
    "dolphin-labs-hq/dolphin-labs",
    "dolphin-labs-hq/dolphin-maps",
  ], keys(local.dolphin_runner_pool_expansion_active))
  # These repos already select the shared `dolphin` label and do not need their own images or PATs.
  dolphin_runner_pool_expansion = {
    "dolphin-labs-hq/dolphin-business" = { label = "dolphin", max = 64, throttled_max = 2, alarm = "dolphin-business" }
    "dolphin-labs-hq/dolphin-cloud"    = { label = "dolphin", max = 64, throttled_max = 2, alarm = "dolphin-cloud" }
  }
  dolphin_runner_pool_expansion_active = var.enable_dolphin_runner_pool_expansion ? local.dolphin_runner_pool_expansion : {}

  # A repo with a hand-minted token: its webhook and token read need its gate as well as the global one. A repo not
  # listed here needs only the global gate.
  runner_app_token_gates = {
    "dolphin-labs-hq/dolphin-films" = var.dolphin_films_token_ready
    "dolphin-labs-hq/dolphin-maps"  = var.dolphin_maps_token_ready
    "ejc3/imagine"                  = var.imagine_token_ready

    "dolphin-labs-hq/dolphin-family" = var.dolphin_family_token_ready

    "ejc3/constellation" = var.constellation_token_ready
  }
  dolphin_films_webhook = local.runner_app_webhooks && var.dolphin_films_token_ready
  dolphin_maps_webhook  = local.runner_app_webhooks && var.dolphin_maps_token_ready
  imagine_webhook       = local.runner_app_webhooks && var.imagine_token_ready

  dolphin_family_webhook = local.runner_app_webhooks && var.dolphin_family_token_ready

  constellation_webhook = local.runner_app_webhooks && var.constellation_token_ready

  runner_app_webhook_repos = [
    for r in local.runner_extra_repos : r
    if lookup(local.runner_app_token_gates, r, true)
  ]

  # Only the hooks made with a repo's own controller PAT read it. The dolphin-labs-hq and ejc3 hooks are made as the
  # administration GitHub App, so their PATs are never read here and can be retired without breaking a plan.
  runner_app_pat_hook_repos = [
    for r in local.runner_app_webhook_repos : r
    if !contains(["dolphin-labs-hq", "ejc3"], split("/", r)[0])
  ]
}

ephemeral "aws_secretsmanager_secret_version" "runner_repo_pat" {
  for_each  = local.runner_app_webhooks ? toset(local.runner_app_pat_hook_repos) : toset([])
  secret_id = aws_secretsmanager_secret.github_runner_repo_pat[each.value].id
}

provider "github" {
  alias = "colton_games"
  owner = "CoderColton"
  token = local.runner_app_webhooks ? ephemeral.aws_secretsmanager_secret_version.runner_repo_pat["CoderColton/colton-games"].secret_string : null
}

# The dolphin-labs-hq repos' hooks are managed as the administration agent's GitHub App (github-admin-tokens.tf: installed on
# the organization with repository_hooks write), not with the repos' controller PATs, so those PATs can be retired: the
# controller itself takes installation tokens from the runners app (app_runner.py). colton-games keeps its PAT: the app
# would have to be installed from Colton's own account. Read only while the hooks are managed.
ephemeral "aws_secretsmanager_secret_version" "github_app_admin" {
  count     = local.runner_app_webhooks ? 1 : 0
  secret_id = aws_secretsmanager_secret.github_app_admin.id
}

locals {
  github_app_admin = local.runner_app_webhooks ? jsondecode(ephemeral.aws_secretsmanager_secret_version.github_app_admin[0].secret_string) : null
}

provider "github" {
  alias = "dolphin_labs"
  owner = "dolphin-labs-hq"
  dynamic "app_auth" {
    for_each = local.runner_app_webhooks ? [1] : []
    content {
      id              = tostring(local.github_app_admin.app_id)
      installation_id = tostring(local.github_app_admin.installations["dolphin-labs-hq"])
      pem_file        = local.github_app_admin.private_key
    }
  }
}

data "github_repository" "dolphin_runner_pool" {
  for_each  = local.dolphin_runner_group ? toset(local.dolphin_runner_pool_repos) : toset([])
  provider  = github.dolphin_labs
  full_name = each.key
}

resource "github_actions_runner_group" "dolphin_linux" {
  count                      = local.dolphin_runner_group ? 1 : 0
  provider                   = github.dolphin_labs
  name                       = "dolphin-linux"
  visibility                 = "selected"
  allows_public_repositories = false
  selected_repository_ids    = [for repo in local.dolphin_runner_pool_repos : data.github_repository.dolphin_runner_pool[repo].repo_id]

  lifecycle {
    precondition {
      condition     = alltrue([for repo in values(data.github_repository.dolphin_runner_pool) : repo.visibility == "private" && !repo.archived])
      error_message = "Only selected private, unarchived repositories may use the Dolphin Linux runner group."
    }
  }
}


# A production host cannot take PR jobs or another repo's work, even if they ask for its label.
resource "github_actions_runner_group" "dolphin_production" {
  count                      = local.dolphin_runner_pool_active ? 1 : 0
  provider                   = github.dolphin_labs
  name                       = "dolphin-production"
  visibility                 = "selected"
  allows_public_repositories = false
  selected_repository_ids    = [data.github_repository.dolphin_runner_pool["dolphin-labs-hq/dolphin-labs"].repo_id]
  restricted_to_workflows    = true
  selected_workflows         = ["dolphin-labs-hq/dolphin-labs/.github/workflows/cloudflare-stage.yml@refs/heads/main"]

  lifecycle {
    precondition {
      condition     = data.github_repository.dolphin_runner_pool["dolphin-labs-hq/dolphin-labs"].visibility == "private" && !data.github_repository.dolphin_runner_pool["dolphin-labs-hq/dolphin-labs"].archived
      error_message = "The production group requires the active private Dolphin Labs repository."
    }
  }
}

# The Mac signing runner's group (dolphin-labs#1891): the one runner whose VM would keep the build keychain. Empty since
# 2026-12-14, when the Air's air-sign-1 was retired for the light-jobs pool (scripts/mac-vm-setup.sh air-ci); kept for a
# signing VM cloned fresh later (ejc3/aws#1349). Only dolphin-labs' TestFlight uploads on main reach it, so a pull request's job, or a branch's copy
# of a workflow that names its label, gets no runner. A new signing workflow is added here and to dolphin-labs'
# web/__tests__/ciSigningRunners.test.ts in step.
resource "github_actions_runner_group" "dolphin_mac_signing" {
  count                      = local.dolphin_runner_group ? 1 : 0
  provider                   = github.dolphin_labs
  name                       = "dolphin-mac-signing"
  visibility                 = "selected"
  allows_public_repositories = false
  selected_repository_ids    = [data.github_repository.dolphin_runner_pool["dolphin-labs-hq/dolphin-labs"].repo_id]
  restricted_to_workflows    = true
  selected_workflows = [
    for workflow in ["testflight.yml", "testflight-costume.yml", "testflight-family.yml"] :
    "dolphin-labs-hq/dolphin-labs/.github/workflows/${workflow}@refs/heads/main"
  ]

  lifecycle {
    precondition {
      condition     = data.github_repository.dolphin_runner_pool["dolphin-labs-hq/dolphin-labs"].visibility == "private" && !data.github_repository.dolphin_runner_pool["dolphin-labs-hq/dolphin-labs"].archived
      error_message = "The Mac signing group requires the active private Dolphin Labs repository."
    }
  }
}

resource "github_repository_webhook" "runner_app_colton_games" {
  count      = local.runner_app_webhooks ? 1 : 0
  provider   = github.colton_games
  repository = "colton-games"
  events     = ["workflow_job"]
  active     = true

  configuration {
    url          = "${aws_apigatewayv2_api.runner_webhook[0].api_endpoint}/webhook"
    content_type = "json"
    insecure_ssl = false
    secret       = random_password.github_webhook[0].result
  }

  depends_on = [aws_lambda_function.runner_app, aws_lambda_function.runner_webhook_front]
}


resource "github_repository_webhook" "runner_app_dolphin_labs" {
  count      = local.runner_app_webhooks ? 1 : 0
  provider   = github.dolphin_labs
  repository = "dolphin-labs"
  events     = ["workflow_job"]
  active     = true

  configuration {
    url          = "${aws_apigatewayv2_api.runner_webhook[0].api_endpoint}/webhook"
    content_type = "json"
    insecure_ssl = false
    secret       = random_password.github_webhook[0].result
  }

  depends_on = [aws_lambda_function.runner_app, aws_lambda_function.runner_webhook_front]
}

resource "github_repository_webhook" "runner_app_dolphin_films" {
  count      = local.dolphin_films_webhook ? 1 : 0
  provider   = github.dolphin_labs
  repository = "dolphin-films"
  events     = ["workflow_job"]
  active     = true

  configuration {
    url          = "${aws_apigatewayv2_api.runner_webhook[0].api_endpoint}/webhook"
    content_type = "json"
    insecure_ssl = false
    secret       = random_password.github_webhook[0].result
  }

  depends_on = [aws_lambda_function.runner_app, aws_lambda_function.runner_webhook_front]
}


# ejc3/imagine's hook, made as the administration GitHub App's ejc3 installation through agents-md.tf's provider (the same
# app, installation and owner). Not the default provider: that one holds github-webhook-admin-pat, limited to ejc3/fcvm.
resource "github_repository_webhook" "runner_app_imagine" {
  count      = local.imagine_webhook ? 1 : 0
  provider   = github.agents_md
  repository = "imagine"
  events     = ["workflow_job"]
  active     = true

  configuration {
    url          = "${aws_apigatewayv2_api.runner_webhook[0].api_endpoint}/webhook"
    content_type = "json"
    insecure_ssl = false
    secret       = random_password.github_webhook[0].result
  }

  depends_on = [aws_lambda_function.runner_app, aws_lambda_function.runner_webhook_front]
}

# ejc3/constellation's hook, made the same way as imagine's: the administration GitHub App's ejc3 installation (all of
# ejc3's repositories, repository_hooks write), never the default provider.
resource "github_repository_webhook" "runner_app_constellation" {
  count      = local.constellation_webhook ? 1 : 0
  provider   = github.agents_md
  repository = "constellation"
  events     = ["workflow_job"]
  active     = true

  configuration {
    url          = "${aws_apigatewayv2_api.runner_webhook[0].api_endpoint}/webhook"
    content_type = "json"
    insecure_ssl = false
    secret       = random_password.github_webhook[0].result
  }

  depends_on = [aws_lambda_function.runner_app, aws_lambda_function.runner_webhook_front]
}

resource "github_repository_webhook" "runner_app_dolphin_maps" {
  count      = local.dolphin_maps_webhook ? 1 : 0
  provider   = github.dolphin_labs
  repository = "dolphin-maps"
  events     = ["workflow_job"]
  active     = true

  configuration {
    url          = "${aws_apigatewayv2_api.runner_webhook[0].api_endpoint}/webhook"
    content_type = "json"
    insecure_ssl = false
    secret       = random_password.github_webhook[0].result
  }

  depends_on = [aws_lambda_function.runner_app, aws_lambda_function.runner_webhook_front]
}

resource "github_repository_webhook" "runner_app_dolphin_family" {
  count      = local.dolphin_family_webhook ? 1 : 0
  provider   = github.dolphin_labs
  repository = "dolphin-family"
  events     = ["workflow_job"]
  active     = true

  configuration {
    url          = "${aws_apigatewayv2_api.runner_webhook[0].api_endpoint}/webhook"
    content_type = "json"
    insecure_ssl = false
    secret       = random_password.github_webhook[0].result
  }

  depends_on = [aws_lambda_function.runner_app, aws_lambda_function.runner_webhook_front]
}

resource "github_repository_webhook" "runner_app_dolphin_pool_expansion" {
  for_each   = local.runner_app_webhooks ? toset(keys(local.dolphin_runner_pool_expansion_active)) : toset([])
  provider   = github.dolphin_labs
  repository = split("/", each.key)[1]
  events     = ["workflow_job"]
  active     = true

  configuration {
    url          = "${aws_apigatewayv2_api.runner_webhook[0].api_endpoint}/webhook"
    content_type = "json"
    insecure_ssl = false
    secret       = random_password.github_webhook[0].result
  }

  depends_on = [aws_lambda_function.runner_app, aws_lambda_function.runner_webhook_front]
}

# The runners GitHub App (dolphin-labs-runners, owned by dolphin-labs-hq): installation tokens for the controller, narrowed per call to one repository and
# to administration:write + actions:read, expiring within the hour (app_runner.py, app_token). JSON: app_id, slug,
# private_key, installations {owner: id}. Terraform owns only the container; the value is stored from GitHub's
# app-manifest conversion without being printed. Readers: the controller and the jumpboxes' role, nothing else. This
# replaces the controller's year-long per-repo PATs for the repos in local.runner_app_github_app_repos.
resource "aws_secretsmanager_secret" "github_app_runners" {
  count                   = var.enable_github_runner ? 1 : 0
  name                    = "github-app/runners"
  description             = "The runners GitHub App's credentials (JSON: app id, private key, installations) for the github-app-runner controller. See runner-app.tf."
  recovery_window_in_days = 7
  tags                    = { Name = "github-app/runners", Project = "github-runners" }
}

resource "aws_secretsmanager_secret_policy" "github_app_runners" {
  count      = var.enable_github_runner ? 1 : 0
  secret_arn = aws_secretsmanager_secret.github_app_runners[0].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyTheControllerAndTheJumpboxRoleCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.github_app_runners[0].arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = concat([aws_iam_role.runner_app_lambda[0].arn, aws_iam_role.runner_warm_tiny[0].arn], local.github_admin_token_readers) } }
    }]
  })
}
