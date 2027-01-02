# fcvm-fleet.tf
#
# The infrastructure of fcvm's GPU VM wall (ejc3/aws#606; design ejc3/fcvm#1136, docs/fleet/ARCHITECTURE.md), all inside the
# fcvm-fleet member account (fcvm-fleet-account.tf) through its three provider aliases, applied from a jumpbox.
#
# - modules/fcvm-fleet-region, once per region (us-east-2, us-west-2, us-east-1): the network (TCP 443 in, and the GPU
#   hosts' slot ports over IPv4), the GPU host and EC2 tile launch templates.
# - The coordinator, in us-east-2: a dedicated ECS cluster and one Fargate service (the coordinator and a cloudflared
#   container), its S3 state object, and the task role that may launch and terminate GPU hosts and EC2 tiles from their
#   templates only.
# - Instance roles for the hosts and the tiles, the asset bucket for fcvm release artifacts, the flow-log bucket, and the
#   wildcard TLS certificate's secret container. The Cloudflare-fed secrets (the DNS token, the coordinator's tunnel token,
#   the agents' Access service token) are fcvm-dev.tf's, written there with their values; here they are named by ARN.
#
# TWO GATES, both ON since ejc3/fcvm's fleet AMIs exist (built by fcvm's fleet/ami/build-ami.sh from fcvm-arm):
# - local.fcvm_fleet_hosts_enabled: one spot GPU metal host in the first region of local.fcvm_fleet_host_regions.stage
#   (us-east-1), which the coordinator launches while the fleet is awake and terminates while it sleeps: one g4dn.metal,
#   $4.76-5.44 an hour spot there on 2026-10-22. The other listed regions keep a host template on the current release, which
#   the coordinator is not given yet (local.fcvm_fleet_coordinator_host_regions). A region and architecture without an AMI
#   gets no template.
#   ON-DEMAND FALLBACK: when spot is refused for capacity the coordinator launches the host on demand in the same pass
#   (modules/fcvm-fleet-region, "GPU hosts"), at most local.fcvm_fleet_on_demand_max = 2 on-demand hosts per stack
#   (owner, 2026-11-18: two awake GPU hosts cover a spot shortage; FLEET_HOST_ON_DEMAND_MAX). A g4dn.metal on demand is
#   $7.824 an hour in us-east-1, so 2 is $15.65 an hour. The account's on-demand G and VT quota there (L-DB2E81BA) is
#   local.fcvm_fleet_on_demand_g_vcpus (fcvm-fleet-account.tf), shared with the on-demand EC2 tiles (4 vCPU each), the
#   gpubox test hosts and the AMI builders; other workloads can exhaust the regional quota before a coordinator reaches its cap.
# - The renders host class ("One VM per page", working id renders) is behind neither switch but behind its image: a
#   CPU-only arm64 host of its own per stack (local.fcvm_fleet_renders_type), woken and put to sleep with the fleet, spot
#   first and on demand when spot is refused, in us-east-1. Staging's here; production's, from a pointer of its own, are
#   in fcvm-fleet-prod-renders.tf. Nothing of it exists until the renders pointer
#   (/fcvm-fleet/ami-release-renders, the image factory's renders track) names a renders image in us-east-1
#   (local.fcvm_active_renders_amis, fcvm-fleet-ami-release.tf): no launch template, security group, role or instance
#   profile, no fcvm-fleet-coordinator-renders policy, no FLEET_RENDERS_* variables, and the task role's type and
#   Purpose lists as they were. An m8gd.metal-24xl is $5.53536 an hour on demand in us-east-1 (AWS Price List,
#   2026-11-25).
# - The Starts host class (?mode=starts at 1,000 verified VM starts a second): one local.fcvm_fleet_starts_type host that
#   boots the renders image in its Starts role, in us-east-1. The coordinator runs it only while a viewer
#   watches Starts and for 120 s after the last one, and on SPOT ONLY: when spot is refused the GPU host's own Starts
#   board serves, so the coordinator never asks on demand and its role refuses this template there. Nothing of it exists
#   until the renders pointer names an image with the role (local.fcvm_active_renders_image_has_starts). Spot was $2.19 to
#   $3.24 an hour by zone on 2026-12-22, and the class is inside the $750 a day ceiling.
# - local.fcvm_fleet_coordinator_enabled: the coordinator service (one Fargate task, 0.5 vCPU and 1 GB ARM64, about $15 a
#   month; 4 vCPU and 8 GB, about $115, with the broadcast, fcvm-fleet-broadcast.tf). Its initial image is fcvm-fleet/coordinator:<local.fcvm_fleet_coordinator_tag>;
#   main-only CI releases immutable digests through fcvm-fleet-ci.tf.

variable "fcvm_fleet_host_amis" {
  description = "fcvm fleet host AMI per region and architecture, e.g. { \"us-east-2\" = { x86_64 = \"ami-...\", arm64 = \"\" } }"
  type        = map(map(string))
  # Ubuntu 24.04, IOMMU on, every NVIDIA GPU on vfio-pci at boot, fcvm with the gpu profile set up and the renderer warmed;
  # the store is restored onto the instance store at boot (fcvm fleet/ami/host). Built in us-east-1 with recipe and fcvm
  # executable from main 343b2287, revised from the 92a26793 image (ami-09ac99f69700ec306): everything in it, plus a
  # browser's first show after a phone retake in about 0.3 s instead of 2.7 s (ejc3/fcvm#1619: gfxstream restores the
  # retake's share groups in the background after the guest's first frame), `gpu release` refused while QEMU dumps guest
  # memory, Robot Park built with the AOSP build's tools, an activity start judged by the activity in front
  # (ejc3/fcvm#1696), the guest image without Ubuntu's maintenance timers (ejc3/fcvm#1668), potato coordinator logging
  # (ejc3/fcvm#1667), snapshot memory files stored uncompressed (ejc3/fcvm#1537) and the host kernel's bridge
  # rcu_barrier removal (ejc3/fcvm#1685). The renderer is unchanged, so the tile AMI stays. The IP-options guard is
  # installed by prep and its publication proof passed.
  default = { "us-east-1" = { x86_64 = "ami-05923927f810a2ce9" } }
}

variable "fcvm_fleet_tile_amis" {
  description = "EC2 tile AMI per region and architecture, same shape as fcvm_fleet_host_amis"
  type        = map(map(string))
  # Ubuntu 24.04, the NVIDIA driver and container toolkit, the renderer image loaded, TLS on 443 from fcvm-fleet/tls-wildcard
  # (fcvm fleet/ami/tile). Revised from the 3b597cf9 image (ami-058b6cec0b53ddf4d) with the renderer image the 92a26793
  # host AMI built (ejc3/fcvm#1565). Its boot prefetch list was traced again on a boot that read on its own.
  default = { "us-east-1" = { x86_64 = "ami-094ca9c62a284a389" } }
}

# The reviewed us-east-1 host bootstrap starts Windows only on an image without
# the bridge's /still route (ejc3/fcvm#1839). The other regions keep their old ingress;
# in us-west-2 the shared security group also serves independently launched lab hosts.
variable "fcvm_fleet_extra_ipv4_viewer_ports_enabled" {
  description = "Open the reviewed us-east-1 IPv4 viewer TLS ports for Windows and Minecraft."
  type        = bool
  default     = true
}

locals {
  # The fleet's stacks in this account, keyed by the Fleet tag that scopes each one (ejc3/fcvm fleet production plan,
  # invariant I2): staging, and production (fcvm.dev, fcvm-fleet-prod.tf), whose resources exist only while
  # var.fcvm_fleet_prod_enabled. Staging's values are the names its resources already have, so routing them through
  # this map renames nothing.
  # - fleet: the Fleet tag on every instance, spot request and launch template the stack owns, on its roles, task and
  #   secrets, and the coordinator's --fleet-name (it tags its launches with it and lists only instances that carry it).
  # - prefix: its launch templates' names (modules/fcvm-fleet-region, name_prefix).
  # - tls_secret, state_key: its certificate secret and its state object in the shared state bucket. Each stack's
  #   certificate covers its launch names' subzone only (--tls-scope subzone, ejc3/fcvm#1973).
  # - untagged_spot_requests: the stack has persistent spot requests from before the pool template tagged them Fleet
  #   (staging's stopped pool tiles), which aws_iam_policy.fcvm_fleet_stack_scope lets it cancel. A new stack has none.
  fcvm_fleet_stacks = {
    stage = {
      fleet                  = "stage"
      prefix                 = "fcvm-fleet"
      tls_secret             = local.fcvm_fleet_stage_tls_name
      state_key              = "state.json"
      untagged_spot_requests = true
    }
    prod = {
      fleet                  = "prod"
      prefix                 = "fcvm-fleet-prod"
      tls_secret             = "fcvm-fleet/prod/tls"
      state_key              = "prod/state.json"
      untagged_spot_requests = false
    }
  }
  fcvm_fleet_stage = local.fcvm_fleet_stacks.stage
  # Where each stack's GPU hosts run, in order of preference: the one list to change to move them (owner, 2026-11-24:
  # "our build should go to both naturally"). Every name must be a fleet region (local.fcvm_fleet_regions); the
  # coordinators' task definitions refuse anything else. Tiles stay in us-east-1 whatever this says.
  # - The image publisher's compute region (local.fcvm_ami_region, us-east-1) always keeps its host template, listed or
  #   not: every release is published into it (fcvm-fleet-ami-pipeline.tf).
  # - Another listed region gets a host template booting the publisher's copy of the live host image there
  #   (fcvm-fleet-ami-release.tf: every listed region is a copy region, and its host AMI comes from the copy record),
  #   and the publisher moves that template onto each new release's copy, and back on a rollback (publish.py,
  #   follow_copies). A region listed for the first time gets its template at the apply after the publisher's next
  #   replication (the next publication, or `replicate-active-release`) has recorded a copy there.
  # - Production names only regions it has a region module in: us-east-1 (fcvm-fleet-prod.tf refuses others).
  fcvm_fleet_host_regions = {
    stage = ["us-east-1", "us-west-2"]
    prod  = ["us-east-1"]
  }
  # The regions whose host templates and subnets each stack's coordinator is given (FLEET_HOST_TEMPLATES,
  # FLEET_HOST_SUBNETS, and through the modules' hosts_enabled its host-launch IAM): the FIRST listed only. The
  # coordinator runs its --awake-hosts count of hosts in every region it is given, taking the regions in name order
  # with no fallback between them (ejc3/fcvm src/fleet/coord/hosts.rs, ejc3/fcvm#2114), so a second region would be a
  # second awake host, not a fallback. Reordering local.fcvm_fleet_host_regions therefore moves a stack's hosts; the
  # other listed regions' templates stay built and on the current release. Once ejc3/fcvm#2114 lets the coordinator
  # fall back in list order, this becomes the whole list. Staging's coordinator task definition keeps this region
  # us-east-1 while the release gate's placement and a critical release's retirement of old-image hosts cover only
  # us-east-1 (publish.py fleet_placement, retire).
  fcvm_fleet_coordinator_host_regions = { for stack, regions in local.fcvm_fleet_host_regions : stack => [for i, r in regions : r if i == 0] }
  # The stacks that exist: production only while its switch is on.
  fcvm_fleet_stacks_enabled = { for k, s in local.fcvm_fleet_stacks : k => s if k != "prod" || var.fcvm_fleet_prod_enabled }
  # Each stack's coordinator task role, which its scope policy is attached to.
  fcvm_fleet_stack_coordinator_roles = merge(
    { stage = aws_iam_role.fcvm_fleet_coordinator_task.name },
    { for r in aws_iam_role.fcvm_fleet_prod_coordinator_task : "prod" => r.name },
  )

  # The two switches (see the header).
  fcvm_fleet_hosts_enabled       = true
  fcvm_fleet_coordinator_enabled = true
  # The bootstrap image, before main-only CI's first release. Active releases are
  # digest-pinned in /fcvm-fleet/stage/coordinator-image (fcvm-fleet-ci.tf).
  fcvm_fleet_coordinator_tag = "bdaa0003"
  # The most the fleet may spend in one UTC day (owner, 2026-11-18: $750 a day, metered at the Spot price, with forced
  # sleep). The coordinator's meter (--daily-spend-usd, ejc3/fcvm#1960) puts the fleet to sleep at the ceiling. The AWS
  # budget action from #905 (fcvm-fleet-budget.tf) stays as the backstop. The meter needs no new IAM: it calls
  # ec2:DescribeInstances and ec2:DescribeSpotPriceHistory, both under the task role's ec2:Describe*.
  fcvm_fleet_daily_spend_ceiling_usd = 750
  # Maximum on-demand GPU hosts per coordinator, across all its regions (two awake hosts for Spot fallback).
  fcvm_fleet_on_demand_max       = 2
  fcvm_fleet_on_demand_alarm_arn = "arn:aws:cloudwatch:${local.fcvm_fleet_home_region}:${local.fcvm_fleet_account_id}:alarm:fcvm-fleet-on-demand-host-launches"
  fcvm_fleet_alert_topic_arns    = concat(module.fcvm_fleet_east2.alert_topic_arns, module.fcvm_fleet_west2.alert_topic_arns, module.fcvm_fleet_east1.alert_topic_arns)
  # The coordinator's host launches (fcvm fleet coord, FLEET_HOST_TEMPLATES and FLEET_HOST_SUBNETS, ejc3/fcvm#1257): the
  # host templates of the regions it is given (local.fcvm_fleet_coordinator_host_regions, in list order) while the gate
  # is on, and the subnets of the AZs there that offer a host type. Environment, not arguments: an image from before
  # ejc3/fcvm#1257 ignores them, where it would refuse an unknown argument and not start.
  # A name that is not a fleet region is skipped here and refused by the task definition's precondition.
  fcvm_fleet_host_templates = flatten([for r in local.fcvm_fleet_coordinator_host_regions.stage :
  [for t in local.fcvm_fleet_regional[r].host_template_names : "${r}:${t}"] if contains(keys(local.fcvm_fleet_regional), r)])
  fcvm_fleet_host_subnets = flatten([for r in local.fcvm_fleet_coordinator_host_regions.stage :
    [for s in local.fcvm_fleet_regional[r].host_subnet_ids : "${r}:${s}"]
  if contains(keys(local.fcvm_fleet_regional), r) && length(try(local.fcvm_fleet_regional[r].host_template_names, [])) > 0])
  # The same for the renders host class (FLEET_RENDERS_TEMPLATES, FLEET_RENDERS_SUBNETS, in the same <region>:<name>
  # form): its templates, and the subnets of the AZs that offer its type. Both empty until a renders image exists.
  fcvm_fleet_renders_templates = flatten([for r, m in local.fcvm_fleet_regional : [for t in m.renders_template_names : "${r}:${t}"]])
  fcvm_fleet_renders_subnets = flatten([for r, m in local.fcvm_fleet_regional : [for s in m.renders_subnet_ids : "${r}:${s}"]
  if length(m.renders_template_names) > 0])
  # And for the Starts host class (FLEET_STARTS_TEMPLATES, FLEET_STARTS_SUBNETS).
  fcvm_fleet_starts_templates = flatten([for r, m in local.fcvm_fleet_regional : [for t in m.starts_template_names : "${r}:${t}"]])
  fcvm_fleet_starts_subnets = flatten([for r, m in local.fcvm_fleet_regional : [for s in m.starts_subnet_ids : "${r}:${s}"]
  if length(m.starts_template_names) > 0])

  # Whether the coordinator keeps its 8 EC2 tiles stopped between wakes and starts them at the next one (--ec2-pool,
  # ejc3/fcvm#1273) instead of launching them: a tile then reaches its first frame in about 16 s instead of 81 to 84 s.
  # Needs a coordinator image with --ec2-pool (an unknown flag stops the task). Standing cost: 8 stopped 32 GB gp3 root
  # volumes, $20.48 a month.
  fcvm_fleet_tile_pool = true

  # Whether the wall also shows GPUs started on AWS the usual way, beside the fcvm ones and racing them. Off: the
  # coordinator is given no EC2 tiles and no pool, and the wall is fcvm alone. It keeps --ec2 aws, because that driver's
  # sweep at start is what terminates the tiles and stopped pool instances an earlier task left (ejc3/fcvm
  # src/fleet/coord/ec2.rs, run; ec2_aws.rs, sweep). To turn it on, the page's flag moves too (ejc3/fcvm fleet/web).
  fcvm_fleet_ec2_comparison = false
  fcvm_fleet_ec2_tiles      = local.fcvm_fleet_ec2_comparison ? 8 : 0

  fcvm_fleet_cidrs = { "us-east-2" = "10.20.0.0/16", "us-west-2" = "10.21.0.0/16", "us-east-1" = "10.22.0.0/16" }

  # Secrets of the fleet, all in us-east-2: the certificate is created here, the Cloudflare-fed two by fcvm-dev.tf.
  fcvm_fleet_secret_arn = {
    "tls"                      = data.aws_secretsmanager_secret_versions.fcvm_fleet_stage_tls.secret_arn
    "agent-access-token"       = aws_secretsmanager_secret.fcvm_fleet_agent_access.arn
    "coordinator-tunnel-token" = aws_secretsmanager_secret.fcvm_fleet_coordinator_tunnel.arn
  }
  # ECS takes a secret's full ARN with a JSON key: arn:key:version-stage:version-id.
  fcvm_fleet_tunnel_token_ref = "${aws_secretsmanager_secret.fcvm_fleet_coordinator_tunnel.arn}:TUNNEL_TOKEN::"

  # The host agent's arguments (fcvm fleet/PROTOCOL.md, "Agent", "Running it"): it dials the coordinator through Access with
  # the agents' service token, names the host by its instance id, runs each slot's renderer VM routed at an address of the
  # host's delegated /80, reports it as slot-<n>.tiles-stage.fcvm.dev, and hands the renderers the subzone certificate. The secrets
  # are in the home region, not the host's.
  # The IPv4 path to a GPU host's tiles: its one public IPv4 address, each place's TLS forwarded on its own port. Every port
  # a viewer connects to is declared once, in ejc3/fcvm fleet/published-ports.json, copied here byte for byte as
  # fcvm-fleet-published-ports.json (scripts/test-fcvm-fleet.py fails when the copy differs from ejc3/fcvm main). The agent
  # allocates each mode's ports inside that mode's range and refuses a place outside it, so the agent's --tls-publish-base,
  # its --windows count and the fleet security group's port range all come from the same file. A range the file marks
  # not published (Minecraft's, ejc3/fcvm#2119) is host-local: IPv4 viewers reach those places only through the host's
  # front on 443, so the group does not admit it and its count is not the agent's --minecraft.
  fcvm_fleet_published_ports    = jsondecode(file("${path.module}/fcvm-fleet-published-ports.json"))
  fcvm_fleet_tls_port_ranges    = { for r in local.fcvm_fleet_published_ports.gpu_host_ipv4.ranges : r.mode => r }
  fcvm_fleet_slot_tls_port_base = local.fcvm_fleet_published_ports.gpu_host_ipv4.base
  fcvm_fleet_host_gpu_slots     = local.fcvm_fleet_tls_port_ranges.slot.count # a g4dn.metal's T4s
  fcvm_fleet_host_windows       = local.fcvm_fleet_tls_port_ranges.windows.count
  # How many Minecraft servers a host runs, by environment. A host's bootstrap gives its image no more than the image's
  # /etc/fcvm-fleet/minecraft.env says its agent runs (MINECRAFT_SERVERS_MAX), and 4 to an image without that line:
  # an agent from before ejc3/fcvm#2119 refuses a fifth server. Both staging and prod run 128 per host (256 live
  # servers across prod's two awake g4dn.metal hosts); staging verified 128/host on Gen 35 with 41–49% CPU idle,
  # 307 GiB RAM free, 4% btrfs used, and 30.0 fps on all co-resident GPU wall tiles.
  fcvm_fleet_host_minecraft      = 128
  fcvm_fleet_prod_host_minecraft = 128

  # Aggregated streaming (ejc3/fcvm#1232): each GPU host's aggregator, and the EC2 half's beside the coordinator, serve
  # browsers with TLS under per-launch names (agg-<host>-<token>, agg-ec2-<token>). Off: the page runs direct (one stream
  # per tile). On needs a host AMI and a coordinator image with --aggregate-tls-port and --ec2-aggregate-tls (fcvm #1232's
  # stack); an image without them refuses the argument and does not start, so the switch moves with the images.
  fcvm_fleet_aggregated = false
  # A host aggregator's IPv4 path: its declared port, after every place's, on the host's public IPv4 address (one address
  # per host, a port per stream). Over IPv6 it has its own address, <host prefix>::1, on 443. Its private listener (layout,
  # stats) is on fcvm_fleet_aggregate_port, which the security group does not admit.
  fcvm_fleet_aggregate_tls_port = local.fcvm_fleet_slot_tls_port_base + local.fcvm_fleet_tls_port_ranges.aggregate.offset
  fcvm_fleet_aggregate_port     = 20300
  # The declared modes each region's security group admits over IPv4. us-east-1 admits every place (and the aggregator
  # when aggregated streaming is on): its host bootstrap is the one reviewed for starting Windows (ejc3/fcvm#1839) and
  # Minecraft. us-east-2 and us-west-2 admit the GPU slots only: their host bootstrap starts no Windows, Minecraft or potato
  # mode (no mode image lists, ami_release_guarded off), so a host there serves the GPU slots and phones, and in us-west-2
  # the shared group also serves independently launched lab hosts. Opening a mode there is its own reviewed change: the
  # bootstrap and these ports together. Only these mode lists differ by region: every range is computed
  # from fcvm-fleet-published-ports.json by the one expression in fcvm_fleet_ipv4_viewer_ports, so a mode, count or base
  # fcvm changes reaches every region's group together. Only published ranges are admitted, and in us-east-1 the
  # declaration's retired ranges too: ports an agent from before a range moved still listens on (Minecraft's view sockets
  # at offsets 12 to 15, before ejc3/fcvm#2119), while a host can boot such an image (minecraft_host_amis below).
  fcvm_fleet_ipv4_viewer_modes = {
    "us-east-1" = var.fcvm_fleet_extra_ipv4_viewer_ports_enabled ? [
      for m, r in local.fcvm_fleet_tls_port_ranges : m if r.published && (m != "aggregate" || local.fcvm_fleet_aggregated) && m != "renders"
    ] : ["slot"]
    "us-east-2" = ["slot"]
    "us-west-2" = ["slot"]
  }
  fcvm_fleet_ipv4_retired_ports = {
    "us-east-1" = var.fcvm_fleet_extra_ipv4_viewer_ports_enabled ? local.fcvm_fleet_published_ports.gpu_host_ipv4.retired : []
    "us-east-2" = []
    "us-west-2" = []
  }
  fcvm_fleet_ipv4_viewer_ports = { for region, modes in local.fcvm_fleet_ipv4_viewer_modes : region => {
    from = local.fcvm_fleet_slot_tls_port_base + min(concat([for m in modes : local.fcvm_fleet_tls_port_ranges[m].offset], [for r in local.fcvm_fleet_ipv4_retired_ports[region] : r.offset])...)
    to   = local.fcvm_fleet_slot_tls_port_base + max(concat([for m in modes : local.fcvm_fleet_tls_port_ranges[m].offset + local.fcvm_fleet_tls_port_ranges[m].count], [for r in local.fcvm_fleet_ipv4_retired_ports[region] : r.offset + r.count])...) - 1
  } }
  fcvm_fleet_host_agent_args = join(" ", concat([
    "--dial wss://${local.fcvm_dev_agent_path}",
    "--access-secret ${aws_secretsmanager_secret.fcvm_fleet_agent_access.name}",
    "--tls-secret ${data.aws_secretsmanager_secret_versions.fcvm_fleet_stage_tls.secret_name}",
    "--secret-region ${local.fcvm_fleet_home_region}",
    "--host-from-imds",
    "--image localhost/fcvm-renderer:fleet",
    "--base-port 20100",
    "--publish-ip 0.0.0.0",
    "--ipv6-prefix-from-imds",
    "--frame-zone ${local.fcvm_fleet_names_zone}",
    "--tls-publish-base ${local.fcvm_fleet_slot_tls_port_base}",
    "--public-ipv4-from-imds",
    "--spot-notice-url http://169.254.169.254",
    "--store-ready-file /var/lib/fcvm-fleet/store-ready",
    # Phones mode (?mode=phones, ejc3/fcvm docs/fleet/ARCHITECTURE.md "Phones mode"): the last two GPUs of each host
    # run a phone each, restored from the AMI's warm phone snapshot; the wall keeps the other six. The phone's
    # assets come from /etc/fcvm-fleet/phone.env, which the AMI's build writes.
    "--phones 2",
    ], local.fcvm_fleet_aggregated ? [
    "--aggregate-port ${local.fcvm_fleet_aggregate_port}",
    "--aggregate-tls-port ${local.fcvm_fleet_aggregate_tls_port}",
  ] : []))

  # The renders host class: its instance type, and the host's own agent arguments (FLEET_AGENT_ARGS in agent.env). The
  # image's fcvm-fleet-renders-agent.service runs the agent as ubuntu with these, then the image's RENDERS_AGENT_ARGS
  # (--renders, the placeholder --image and --base-port a host without GPU slots needs, --host-from-imds and the
  # module's options) and RENDERS_FRAME_ARGS (ejc3/fcvm fleet/ami/renders/host-check.py agent-env; read after
  # agent.env, so the boot cannot set it). The image owns every option that is the same on every renders host: the
  # frame socket's listen ports, --publish-ip, --tls-publish-base, the certificate directory, --public-ipv4-from-imds and
  # the IPv6 prefix (taken by a root oneshot unit in the image). The boot owns only what names the stack, each one
  # spelled as in fcvm_fleet_host_agent_args (scripts/test-fcvm-fleet.py compares them). The agent refuses an option
  # given twice, so none of the image's is here.
  fcvm_fleet_renders_type = "m8gd.metal-24xl"
  # The first renders release (the pointer's generation) with which the renders group admits 443 from anywhere: one built
  # from an ejc3/fcvm commit that has #2903, whose admission checks the open group relies on. A release's source never
  # precedes the one before it (publish.py, renders_source_fence), so every later generation has them too. 3 is the
  # release built from ejc3/fcvm 3cf74b665, and 2 came from a commit without it. Never lower it; null means closed.
  # Before the group opens, no renders host on an older image may be running: the rule reaches every host at once.
  fcvm_fleet_renders_first_open_generation = 3
  fcvm_fleet_renders_agent_args = join(" ", [
    "--dial wss://${local.fcvm_dev_agent_path}",
    "--access-secret ${aws_secretsmanager_secret.fcvm_fleet_agent_access.name}",
    "--tls-secret ${data.aws_secretsmanager_secret_versions.fcvm_fleet_stage_tls.secret_name}",
    "--secret-region ${local.fcvm_fleet_home_region}",
    "--spot-notice-url http://169.254.169.254",
    "--store-ready-file /var/lib/fcvm-fleet/store-ready",
  ])
  # The Starts host class's one instance type (192 vCPUs). Measured on the fleet's host kernel, 2026-12-22: 1,050 verified
  # starts a second for 300 s with no second under 1,039. c8gd.metal-48xl fell under 1,000 in 11 to 16 of 60 seconds, so it
  # is not offered. The host takes the renders host's agent arguments: both roles of the image accept only what names the
  # stack, and the image's starts.env has the rest, the rate included.
  fcvm_fleet_starts_type = "c9gd.metal-48xl"
  # The first renders release (the pointer's generation) this class may boot: one built from an ejc3/fcvm commit that has
  # #2894 and #2903, whose admission checks the class's group, open on 443 to everyone, relies on. A release's source never
  # precedes the one before it (publish.py, renders_source_fence), so every later generation has them too. 3 is the
  # release built from ejc3/fcvm 3cf74b665, and 2 came from a commit without them. Never lower it; null means no Starts class, whatever the pointer names.
  fcvm_fleet_starts_first_generation = 3

  # How staging's coordinator keeps the lease in its state object (ejc3/fcvm#3279, docs/fleet/ARCHITECTURE.md, "Two
  # coordinators and the lease"). "hold" takes an object that has no lease yet: the first start with one, alone, so ECS
  # still stops the old task first. "standby" refuses such an object and waits beside the holder, so ECS starts the new
  # task first and a release no longer leaves staging without a coordinator for a minute (ejc3/fcvm#3170).
  # Go "" -> "hold" -> "standby", each its own apply with the new task running before the next. An image from before
  # ejc3/fcvm#3279 refuses to start with the argument, so never set this while such an image can be rolled back to.
  # Going back: "standby" -> "hold" -> "".
  fcvm_fleet_coordinator_lease = "hold"

  # The coordinator's arguments (fcvm fleet/PROTOCOL.md, "Coordinator", "Running it"); its state bucket and key and its
  # host templates come from the task's environment. The fleet sleeps after 10 minutes with no viewer (every GPU host
  # terminated) and wakes for the next one (one host per region with a template, spot first, on demand at once when spot
  # is refused). The EC2 side runs its tiles in us-east-1, the one region with a tile AMI, and only while the fleet is awake.
  # --access-viewer-address: the stage.fcvm.dev Worker forwards every viewer's /live with one Access service token, so
  # all of them arrive with the Worker's CF-Connecting-IP; the coordinator then keys such a request by the viewer address
  # the Worker sends (x-fleet-viewer-ip). Safe only because the tunnel's connector requires and verifies Access on every
  # request (fcvm-dev.tf, access.required); scripts/test-fcvm-fleet.py pins the two together.
  # --access-team-domain and the audiences (ejc3/fcvm c74ee76): the coordinator verifies each Access JWT itself, not only
  # the connector. /live takes the API application's tokens (the owner, CI, the Worker, the metal agents' staging token)
  # and the page application's (fleet-api-direct-stage); the viewer address then counts only for a verified service token,
  # so in staging the agents' token may also name its own viewer address (#1032: the owner's agents, staging only). /agent answers 403
  # without the agents' service token. No Turnstile here: every staging viewer passes Access and so counts as verified.
  fcvm_fleet_coordinator_command = concat(
    ["--listen", "0.0.0.0:${local.fcvm_fleet_coordinator_port}", "--trust-cf-connecting-ip", "--access-viewer-address", "--allowed-origin", "https://${local.fcvm_dev_site_stage_host}"],
    local.fcvm_fleet_coordinator_lease != "" ? ["--lease", local.fcvm_fleet_coordinator_lease] : [],
    ["--access-team-domain", trimprefix(local.browser_manager_issuer, "https://"),
      "--access-aud", cloudflare_zero_trust_access_application.fcvm_dev_api_stage.aud,
      "--access-aud", cloudflare_zero_trust_access_application.fcvm_dev_site_stage.aud,
    "--agent-access-aud", cloudflare_zero_trust_access_application.fcvm_dev_agent.aud],
    # Sleeping is implied by the host templates; the flag keeps an image from before ejc3/fcvm#1257 sleeping too.
    ["--sleep-when-idle"],
    ["--daily-spend-usd", tostring(local.fcvm_fleet_daily_spend_ceiling_usd)],
    # The stack's Fleet tag: on every tile and host it launches, and the only instances it lists, sweeps, admits an agent
    # from and meters (ejc3/fcvm src/cli/args.rs, --fleet-name). The task role's scope policy holds it to the same tag.
    ["--fleet-name", local.fcvm_fleet_stage.fleet],
    ["--ec2", "aws", "--ec2-tiles", tostring(local.fcvm_fleet_ec2_tiles), "--ec2-regions", "us-east-1", "--ec2-template", "${local.fcvm_fleet_stage.prefix}-tile-x86_64", "--ec2-on-demand-template", "${local.fcvm_fleet_stage.prefix}-tile-on-demand-x86_64"],
    local.fcvm_fleet_tile_pool && local.fcvm_fleet_ec2_comparison ? ["--ec2-pool", "8", "--ec2-pool-template", "${local.fcvm_fleet_stage.prefix}-tile-pool-x86_64"] : [],
    # The certificate covers *.tiles-stage.fcvm.dev alone (--tls-scope subzone, ejc3/fcvm#1973, src/fleet/coord/cert.rs):
    # its DNS-01 record is answered by the coordinator's own subzone server, so it holds no Cloudflare token (the flag
    # refuses --dns-token-secret), and the EC2 tiles' health names are ec2-<n>.tiles-stage.fcvm.dev.
    ["--dns-zone", "fcvm.dev", "--tls-secret", data.aws_secretsmanager_secret_versions.fcvm_fleet_stage_tls.secret_name, "--tls-scope", "subzone", "--secrets-region", local.fcvm_fleet_home_region],
    # Launch names are served by the coordinator itself, from the subzone fcvm-fleet-dns.tf delegates to it.
    ["--dns-subzone", local.fcvm_fleet_names_zone, "--dns-subzone-ns", join(",", local.fcvm_fleet_names_ns), "--dns-listen", "0.0.0.0:${local.fcvm_fleet_dns_port}"],
    # The EC2 half's aggregator beside the coordinator: its layout on loopback, browsers on 443 of the task's own addresses.
    local.fcvm_fleet_aggregated ? ["--ec2-aggregate-listen", "127.0.0.1:${local.fcvm_fleet_aggregate_port}", "--ec2-aggregate-tls", "--ec2-aggregate-tls-dir", "/run/fcvm-fleet/tls"] : [],
    # The staging Lambda lane (fcvm-fleet-lambda.tf, local.fcvm_fleet_lambda_lane): its tiles, execution role and capacity
    # provider. The lane image is FLEET_LAMBDA_IMAGE in the task's environment, which the release function moves.
    local.fcvm_fleet_lambda_lane ? ["--lambda", "aws", "--lambda-tiles", tostring(local.fcvm_lambda_max_tiles),
      "--lambda-role", aws_iam_role.fcvm_lambda_tile["stage"].arn,
    "--lambda-capacity-provider", aws_cloudformation_stack.fcvm_lambda["stage"].outputs["CapacityProviderArn"]] : [],
    # The broadcast (fcvm-fleet-broadcast.tf): its aggregator's private listener, the secret it pushes with and signs
    # playback tokens from, and the seats for direct streams.
    local.fcvm_fleet_broadcast ? ["--broadcast-listen", "127.0.0.1:${local.fcvm_fleet_broadcast_port}", "--broadcast-secret", aws_secretsmanager_secret.fcvm_fleet_broadcast[0].name, "--direct-capacity", tostring(local.fcvm_fleet_direct_capacity)] : [],
    # Every viewer word is checked by Claude Haiku 5.5 on Bedrock before it enters the scene (the task role's
    # CheckViewerWordsWithClaudeHaiku55). Without a checker the coordinator refuses every word.
    ["--text-check", "bedrock", "--text-check-model", local.bedrock_haiku_profile, "--text-check-region", local.bedrock_haiku_region],
  )

  fcvm_fleet_coordinator_running = local.fcvm_fleet_coordinator_enabled && local.fcvm_fleet_coordinator_tag != ""
}

# ------------------------------------------------------------------------------------------------ buckets
resource "aws_s3_bucket" "fcvm_fleet_flow_logs" {
  provider = aws.fcvm_fleet
  bucket   = "fcvm-fleet-flow-logs-${local.fcvm_fleet_account_id}"
  tags     = { Name = "fcvm-fleet-flow-logs", Managed = "terraform" }
}

resource "aws_s3_bucket_public_access_block" "fcvm_fleet_flow_logs" {
  provider                = aws.fcvm_fleet
  bucket                  = aws_s3_bucket.fcvm_fleet_flow_logs.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "fcvm_fleet_flow_logs" {
  provider = aws.fcvm_fleet
  bucket   = aws_s3_bucket.fcvm_fleet_flow_logs.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "fcvm_fleet_flow_logs" {
  provider = aws.fcvm_fleet
  bucket   = aws_s3_bucket.fcvm_fleet_flow_logs.id
  rule {
    id     = "expire-flow-logs"
    status = "Enabled"
    filter {}
    expiration {
      days = 90
    }
  }
}

# Every region's VPC delivers here (flow logs to S3 cross region, as the pbox fallback sites do to the audit bucket).
resource "aws_s3_bucket_policy" "fcvm_fleet_flow_logs" {
  provider = aws.fcvm_fleet
  bucket   = aws_s3_bucket.fcvm_fleet_flow_logs.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "VPCFlowBucketCheck"
        Effect    = "Allow"
        Principal = { Service = "delivery.logs.amazonaws.com" }
        Action    = "s3:GetBucketAcl"
        Resource  = aws_s3_bucket.fcvm_fleet_flow_logs.arn
        Condition = {
          StringEquals = { "aws:SourceAccount" = local.fcvm_fleet_account_id }
          ArnLike      = { "aws:SourceArn" = "arn:aws:logs:*:${local.fcvm_fleet_account_id}:*" }
        }
      },
      {
        Sid       = "VPCFlowDelivery"
        Effect    = "Allow"
        Principal = { Service = "delivery.logs.amazonaws.com" }
        Action    = "s3:PutObject"
        Resource  = "${aws_s3_bucket.fcvm_fleet_flow_logs.arn}/vpc-flow/AWSLogs/${local.fcvm_fleet_account_id}/*"
        Condition = {
          StringEquals = { "aws:SourceAccount" = local.fcvm_fleet_account_id, "s3:x-amz-acl" = "bucket-owner-full-control" }
          ArnLike      = { "aws:SourceArn" = "arn:aws:logs:*:${local.fcvm_fleet_account_id}:*" }
        }
      },
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.fcvm_fleet_flow_logs.arn, "${aws_s3_bucket.fcvm_fleet_flow_logs.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.fcvm_fleet_flow_logs]
}

# fcvm release artifacts per architecture (fcvm, the gpu kernel, the Firecracker fork, the NVIDIA driver image), read by
# the hosts and by the image build.
resource "aws_s3_bucket" "fcvm_fleet_assets" {
  provider = aws.fcvm_fleet
  bucket   = "fcvm-fleet-assets-${local.fcvm_fleet_account_id}"
  tags     = { Name = "fcvm-fleet-assets", Managed = "terraform" }
}

# The coordinator's state: one JSON object, rewritten whole on every change and read once at start.
resource "aws_s3_bucket" "fcvm_fleet_coordinator_state" {
  provider = aws.fcvm_fleet
  bucket   = "fcvm-fleet-coordinator-state-${local.fcvm_fleet_account_id}"
  tags     = { Name = "fcvm-fleet-coordinator-state", Managed = "terraform" }
}

resource "aws_s3_bucket_versioning" "fcvm_fleet_private" {
  for_each = { assets = aws_s3_bucket.fcvm_fleet_assets.id, state = aws_s3_bucket.fcvm_fleet_coordinator_state.id }
  provider = aws.fcvm_fleet
  bucket   = each.value
  versioning_configuration {
    status = "Enabled"
  }
}

# The coordinator rewrites state.json on every change, up to about once a second, so versioning adds up to ~86,000
# noncurrent versions a day. Keep every version younger than 7 days and, past that, the newest 100, for recovering an
# earlier state when the current one will not parse; S3 expires a noncurrent version only when both limits are passed.
# S3 filters by prefix. Other keys (including the spending guard) keep their independent version history.
resource "aws_s3_bucket_lifecycle_configuration" "fcvm_fleet_coordinator_state" {
  provider = aws.fcvm_fleet
  bucket   = aws_s3_bucket.fcvm_fleet_coordinator_state.id
  rule {
    id     = "expire-old-state-versions"
    status = "Enabled"
    filter {
      prefix = "state.json"
    }
    noncurrent_version_expiration {
      noncurrent_days           = 7
      newer_noncurrent_versions = 100
    }
  }
  rule {
    id     = "abort-incomplete-multipart-uploads"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
  depends_on = [aws_s3_bucket_versioning.fcvm_fleet_private]
}

# What fleet/tools/gpubox.sh puts under gpubox/ is a file on its way to a test box, deleted once it is there (and a
# ledger it rewrites). Versioning kept every deleted one for good: 17 GB for one store on 2027-01-01. Only old versions under
# that prefix expire: every other key, image releases included, keeps its history.
resource "aws_s3_bucket_lifecycle_configuration" "fcvm_fleet_assets" {
  provider = aws.fcvm_fleet
  bucket   = aws_s3_bucket.fcvm_fleet_assets.id
  rule {
    id     = "expire-old-gpubox-versions"
    status = "Enabled"
    filter {
      prefix = "gpubox/"
    }
    noncurrent_version_expiration {
      noncurrent_days = 1
    }
    expiration {
      expired_object_delete_marker = true
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
  depends_on = [aws_s3_bucket_versioning.fcvm_fleet_private]
}

resource "aws_s3_bucket_public_access_block" "fcvm_fleet_private" {
  for_each                = { assets = aws_s3_bucket.fcvm_fleet_assets.id, state = aws_s3_bucket.fcvm_fleet_coordinator_state.id }
  provider                = aws.fcvm_fleet
  bucket                  = each.value
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "fcvm_fleet_private" {
  for_each = { assets = aws_s3_bucket.fcvm_fleet_assets.id, state = aws_s3_bucket.fcvm_fleet_coordinator_state.id }
  provider = aws.fcvm_fleet
  bucket   = each.value
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_ownership_controls" "fcvm_fleet_private" {
  for_each = { assets = aws_s3_bucket.fcvm_fleet_assets.id, state = aws_s3_bucket.fcvm_fleet_coordinator_state.id }
  provider = aws.fcvm_fleet
  bucket   = each.value
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

# ------------------------------------------------------------------------------------------------ the TLS certificate
# Staging runtime roles no longer read or renew this legacy zone certificate. A rollback can reuse it while valid.
# Removing the read grants leaves previously issued keys usable. Production cutover tracks their retirement in #922.
resource "aws_secretsmanager_secret" "fcvm_fleet_tls" {
  provider                = aws.fcvm_fleet
  name                    = "fcvm-fleet/tls-wildcard"
  description             = "Wildcard TLS certificate for the fleet zone (JSON: cert, key). Value set out of band; see fcvm-fleet.tf."
  recovery_window_in_days = 7
  tags                    = { Name = "fcvm-fleet/tls-wildcard", Project = "fcvm-fleet", Fleet = local.fcvm_fleet_stage.fleet }
}

# ------------------------------------------------------------------------------------------------ instance roles
resource "aws_iam_role" "fcvm_fleet_host" {
  provider = aws.fcvm_fleet
  name     = "fcvm-fleet-host"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
  tags = { Name = "fcvm-fleet-host", Fleet = local.fcvm_fleet_stage.fleet }
}

# The certificate, the agents' Access service token, the release artifacts and its own log streams; nothing else
# (no EC2, no other S3).
# A GPU host's boot and agent logs (cloud-init and the agent's journal), shipped by the host itself: the only
# record of why a host's agent never reached the coordinator (ejc3/fcvm#2418).
# Both stacks' host log groups are made by the fleet provider, and every region's hosts write to them there.
locals {
  fcvm_fleet_host_log_region = split(":", aws_cloudwatch_log_group.fcvm_fleet_host.arn)[3]
}

resource "aws_cloudwatch_log_group" "fcvm_fleet_host" {
  provider          = aws.fcvm_fleet
  name              = "/fcvm/fleet-hosts/${local.fcvm_fleet_stage.fleet}"
  retention_in_days = 30
}

resource "aws_iam_role_policy" "fcvm_fleet_host" {
  provider = aws.fcvm_fleet
  name     = "fleet-host"
  role     = aws_iam_role.fcvm_fleet_host.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ShipTheHostLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"]
        Resource = "${aws_cloudwatch_log_group.fcvm_fleet_host.arn}:*"
      },
      {
        Sid      = "ReadTheCertificateAndTheAgentToken"
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = [local.fcvm_fleet_secret_arn["tls"], local.fcvm_fleet_secret_arn["agent-access-token"]]
      },
      {
        Sid      = "ReadReleaseArtifacts"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${aws_s3_bucket.fcvm_fleet_assets.arn}/*"
      },
      {
        Sid      = "ListReleaseArtifacts"
        Effect   = "Allow"
        Action   = "s3:ListBucket"
        Resource = aws_s3_bucket.fcvm_fleet_assets.arn
      },
    ]
  })
}

resource "aws_iam_role" "fcvm_fleet_tile" {
  provider = aws.fcvm_fleet
  name     = "fcvm-fleet-tile"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
  tags = { Name = "fcvm-fleet-tile", Fleet = local.fcvm_fleet_stage.fleet }
}

resource "aws_iam_role_policy" "fcvm_fleet_tile" {
  provider = aws.fcvm_fleet
  name     = "fleet-tile"
  role     = aws_iam_role.fcvm_fleet_tile.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "ReadTheCertificate"
      Effect   = "Allow"
      Action   = "secretsmanager:GetSecretValue"
      Resource = local.fcvm_fleet_secret_arn["tls"]
    }]
  })
}

# Session Manager is the only way onto a host or a tile (no SSH anywhere in the fleet).
resource "aws_iam_role_policy_attachment" "fcvm_fleet_ssm" {
  for_each   = { host = aws_iam_role.fcvm_fleet_host.name, tile = aws_iam_role.fcvm_fleet_tile.name }
  provider   = aws.fcvm_fleet
  role       = each.value
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

# The renders host's own role (modules/fcvm-fleet-region, "Renders hosts"), only once the class exists: the agents' Access
# service token, the fleet certificate its frame socket serves with (fcvm_fleet_renders_agent_args), its store's parts
# (ejc3/fcvm fleet/ami/host/s3-cat.py reads factory/<input>/renders/store/<part> with GetObject alone) and Session
# Manager. The Starts host runs with the same role: it boots the same image, store and secrets.
locals {
  fcvm_fleet_renders_east1_amis = try(local.fcvm_active_renders_amis["us-east-1"], {})
  fcvm_fleet_renders_enabled    = length(local.fcvm_fleet_renders_east1_amis) > 0
}

resource "aws_iam_role" "fcvm_fleet_renders" {
  provider = aws.fcvm_fleet
  count    = local.fcvm_fleet_renders_enabled ? 1 : 0
  name     = "fcvm-fleet-renders"
  lifecycle {
    # The class is built in us-east-1 only (module.fcvm_fleet_east1), and that module hands the coordinator its
    # templates only while us-east-1 is one of staging's coordinator host regions: elsewhere the template would exist
    # and never launch.
    precondition {
      condition     = contains(local.fcvm_fleet_coordinator_host_regions.stage, "us-east-1")
      error_message = "The renders host class runs in us-east-1 and needs us-east-1 among staging's coordinator host regions (local.fcvm_fleet_host_regions.stage)."
    }
  }
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
  tags = { Name = "fcvm-fleet-renders", Fleet = local.fcvm_fleet_stage.fleet }
}

resource "aws_iam_role_policy" "fcvm_fleet_renders" {
  provider = aws.fcvm_fleet
  count    = length(aws_iam_role.fcvm_fleet_renders)
  name     = "fleet-renders"
  role     = aws_iam_role.fcvm_fleet_renders[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadTheCertificateAndTheAgentToken"
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = [local.fcvm_fleet_secret_arn["tls"], local.fcvm_fleet_secret_arn["agent-access-token"]]
      },
      {
        Sid      = "ReadTheRendersStore"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${aws_s3_bucket.fcvm_fleet_assets.arn}/factory/*/renders/store/*"
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "fcvm_fleet_renders_ssm" {
  provider   = aws.fcvm_fleet
  count      = length(aws_iam_role.fcvm_fleet_renders)
  role       = aws_iam_role.fcvm_fleet_renders[0].name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "fcvm_fleet_renders" {
  provider = aws.fcvm_fleet
  count    = length(aws_iam_role.fcvm_fleet_renders)
  name     = "fcvm-fleet-renders"
  role     = aws_iam_role.fcvm_fleet_renders[0].name
}

resource "aws_iam_instance_profile" "fcvm_fleet_host" {
  provider = aws.fcvm_fleet
  name     = "fcvm-fleet-host"
  role     = aws_iam_role.fcvm_fleet_host.name
}

resource "aws_iam_instance_profile" "fcvm_fleet_tile" {
  provider = aws.fcvm_fleet
  name     = "fcvm-fleet-tile"
  role     = aws_iam_role.fcvm_fleet_tile.name
}

# ------------------------------------------------------------------------------------------------ the three regions
module "fcvm_fleet_east2" {
  fleet                   = local.fcvm_fleet_stage.fleet
  name_prefix             = local.fcvm_fleet_stage.prefix
  ip_options_bootstrap    = local.linux_ip_options_bootstrap
  ip_options_guard_sha256 = filesha256("${path.module}/scripts/cve-2026-98432-mitigation.py")
  source                  = "./modules/fcvm-fleet-region"
  providers               = { aws = aws.fcvm_fleet }
  cidr_block              = local.fcvm_fleet_cidrs["us-east-2"]
  # While local.fcvm_fleet_host_regions.stage lists this region, the publisher's copy of the live host image here
  # (fcvm-fleet-ami-release.tf), which the publisher moves this host template onto after each release; no host template
  # otherwise. A plan made before the copy record last changed is refused at apply.
  gpu_amis                      = local.fcvm_fleet_host_amis["us-east-2"]
  ami_release_parameter_version = one(ephemeral.aws_ssm_parameter.fcvm_ami_copies_guard[*].version)
  tile_amis                     = lookup(local.fcvm_active_tile_amis, "us-east-2", {})
  hosts_enabled                 = local.fcvm_fleet_hosts_enabled && contains(local.fcvm_fleet_coordinator_host_regions.stage, "us-east-2")
  # The fleet's one alert topic stays in us-east-1 (module.fcvm_fleet_east1), beside the host template the publisher always
  # releases into; a host template here must not add a second topic and email subscription.
  alert_topic               = false
  alert_email               = local.browser_manager_owner
  host_agent_args           = local.fcvm_fleet_host_agent_args
  host_log_group            = aws_cloudwatch_log_group.fcvm_fleet_host.name
  host_log_region           = local.fcvm_fleet_host_log_region
  tile_tls_secret           = data.aws_secretsmanager_secret_versions.fcvm_fleet_stage_tls.secret_name
  slot_tls_ports            = local.fcvm_fleet_ipv4_viewer_ports["us-east-2"]
  windows_count             = local.fcvm_fleet_host_windows
  minecraft_count           = local.fcvm_fleet_host_minecraft
  host_profile_name         = aws_iam_instance_profile.fcvm_fleet_host.name
  tile_profile_name         = aws_iam_instance_profile.fcvm_fleet_tile.name
  flow_log_destination      = "${aws_s3_bucket.fcvm_fleet_flow_logs.arn}/vpc-flow"
  flow_log_bucket_policy_id = aws_s3_bucket_policy.fcvm_fleet_flow_logs.id
}

module "fcvm_fleet_west2" {
  fleet                   = local.fcvm_fleet_stage.fleet
  name_prefix             = local.fcvm_fleet_stage.prefix
  ip_options_bootstrap    = local.linux_ip_options_bootstrap
  ip_options_guard_sha256 = filesha256("${path.module}/scripts/cve-2026-98432-mitigation.py")
  source                  = "./modules/fcvm-fleet-region"
  providers               = { aws = aws.fcvm_fleet_west2 }
  cidr_block              = local.fcvm_fleet_cidrs["us-west-2"]
  # While local.fcvm_fleet_host_regions.stage lists this region, the publisher's copy of the live host image here
  # (fcvm-fleet-ami-release.tf), which the publisher moves this host template onto after each release; no host template
  # otherwise. A plan made before the copy record last changed is refused at apply.
  gpu_amis                      = local.fcvm_fleet_host_amis["us-west-2"]
  ami_release_parameter_version = one(ephemeral.aws_ssm_parameter.fcvm_ami_copies_guard[*].version)
  tile_amis                     = lookup(local.fcvm_active_tile_amis, "us-west-2", {})
  hosts_enabled                 = local.fcvm_fleet_hosts_enabled && contains(local.fcvm_fleet_coordinator_host_regions.stage, "us-west-2")
  # The fleet's one alert topic stays in us-east-1 (module.fcvm_fleet_east1), beside the host template the publisher always
  # releases into; a host template here must not add a second topic and email subscription.
  alert_topic               = false
  alert_email               = local.browser_manager_owner
  host_agent_args           = local.fcvm_fleet_host_agent_args
  host_log_group            = aws_cloudwatch_log_group.fcvm_fleet_host.name
  host_log_region           = local.fcvm_fleet_host_log_region
  tile_tls_secret           = data.aws_secretsmanager_secret_versions.fcvm_fleet_stage_tls.secret_name
  slot_tls_ports            = local.fcvm_fleet_ipv4_viewer_ports["us-west-2"]
  windows_count             = local.fcvm_fleet_host_windows
  minecraft_count           = local.fcvm_fleet_host_minecraft
  host_profile_name         = aws_iam_instance_profile.fcvm_fleet_host.name
  tile_profile_name         = aws_iam_instance_profile.fcvm_fleet_tile.name
  flow_log_destination      = "${aws_s3_bucket.fcvm_fleet_flow_logs.arn}/vpc-flow"
  flow_log_bucket_policy_id = aws_s3_bucket_policy.fcvm_fleet_flow_logs.id
}

module "fcvm_fleet_east1" {
  fleet                         = local.fcvm_fleet_stage.fleet
  name_prefix                   = local.fcvm_fleet_stage.prefix
  ip_options_bootstrap          = local.linux_ip_options_bootstrap
  ip_options_guard_sha256       = filesha256("${path.module}/scripts/cve-2026-98432-mitigation.py")
  source                        = "./modules/fcvm-fleet-region"
  providers                     = { aws = aws.fcvm_fleet_east1 }
  cidr_block                    = local.fcvm_fleet_cidrs["us-east-1"]
  gpu_amis                      = local.fcvm_fleet_host_amis["us-east-1"]
  tile_amis                     = lookup(local.fcvm_active_tile_amis, "us-east-1", {})
  ami_release_guarded           = var.fcvm_ami_pipeline_enabled
  ami_release_parameter_version = one(ephemeral.aws_ssm_parameter.fcvm_ami_release_guard[*].version)
  hosts_enabled                 = local.fcvm_fleet_hosts_enabled && contains(local.fcvm_fleet_coordinator_host_regions.stage, "us-east-1")
  alert_email                   = local.browser_manager_owner
  host_agent_args               = local.fcvm_fleet_host_agent_args
  host_log_group                = aws_cloudwatch_log_group.fcvm_fleet_host.name
  host_log_region               = local.fcvm_fleet_host_log_region
  tile_tls_secret               = data.aws_secretsmanager_secret_versions.fcvm_fleet_stage_tls.secret_name
  # Keep potato mode for the current host, the retained rollback images and the publisher's us-east-1 copy of each
  # reviewed build-region host (fcvm-fleet-ami-release.tf), once it exists.
  potato_host_amis = concat([
    local.fcvm_ami_bootstrap["host/x86_64/95217caa"].image,
    local.fcvm_ami_bootstrap["host/x86_64/a4a0bd3e"].image,
    local.fcvm_ami_bootstrap["host/x86_64/92a26793"].image,
    local.fcvm_ami_bootstrap["host/x86_64/343b2287"].image,
  ], flatten([for copies in data.aws_ami_ids.fcvm_ami_build_region_copies : copies.ids]))
  # Only images that remove the unauthenticated Windows bridge /still route (ejc3/fcvm#1839)
  # may start Windows on the shared public viewer ports. A rollback to the 853eb034 or
  # 0e910245 host images keeps the other modes but must not start a Windows bridge.
  # ami-089b83ada9f380d5e: the image factory's host from ejc3/fcvm c5e8fc89 (release generation 15),
  # which contains #1839 (merge 594dbbaa); its bridge answers /still with 404 in fleet mode.
  windows_host_amis = concat(data.aws_ami_ids.fcvm_ami_build_region_copies["host/x86_64/cad0ddad"].ids, data.aws_ami_ids.fcvm_ami_build_region_copies["host/x86_64/c12ad070"].ids, ["ami-089b83ada9f380d5e"])
  # Minecraft mode (?mode=minecraft, ejc3/fcvm docs/fleet/minecraft.md): a host booted from the publisher's copy of the
  # 853eb034 host, the first with fcvm's --minecraft and the tile image (ejc3/fcvm#1757 to #1762), runs four Pumpkin
  # servers (--minecraft 4, the most its agent runs), CPU-only fcvm VMs restored from a gold snapshot the agent makes of the tile image, each at
  # its own IPv6 address. Older images' agents have no --minecraft, so the argument follows the boot image. The
  # 0e910245 host (generation ten) carries ejc3/fcvm#1824, with which a restored server keeps its bots connected.
  minecraft_host_amis = concat(data.aws_ami_ids.fcvm_ami_build_region_copies["host/x86_64/853eb034"].ids, data.aws_ami_ids.fcvm_ami_build_region_copies["host/x86_64/0e910245"].ids, data.aws_ami_ids.fcvm_ami_build_region_copies["host/x86_64/cad0ddad"].ids)
  # Gen14 carries #1844's host limits and the reviewed Pumpkin login timeout. So does the image
  # factory's generation fifteen (ami-089b83ada9f380d5e, ejc3/fcvm c5e8fc89: #1844, #1866 and
  # PUMPKIN_COMMIT 1aa35ecc are in its ancestry; its live host installs FCVM-MC-JOIN at connlimit 4
  # and 12/min burst 6 per /64). The verified public join is IPv6-only; the host independently
  # checks the AMI and game slots.
  minecraft_java_access = {
    host_amis   = ["ami-0c3ea14848ddbeb93", "ami-089b83ada9f380d5e"]
    gpu_slots   = local.fcvm_fleet_host_gpu_slots
    source_cidr = "::/0"
  }
  slot_tls_ports            = local.fcvm_fleet_ipv4_viewer_ports["us-east-1"]
  windows_count             = local.fcvm_fleet_host_windows
  minecraft_count           = local.fcvm_fleet_host_minecraft
  host_profile_name         = aws_iam_instance_profile.fcvm_fleet_host.name
  tile_profile_name         = aws_iam_instance_profile.fcvm_fleet_tile.name
  flow_log_destination      = "${aws_s3_bucket.fcvm_fleet_flow_logs.arn}/vpc-flow"
  flow_log_bucket_policy_id = aws_s3_bucket_policy.fcvm_fleet_flow_logs.id
  # The renders host class, in this region only: nothing until the renders pointer names its image here.
  renders_amis                      = local.fcvm_fleet_renders_east1_amis
  renders_release_parameter_version = one(ephemeral.aws_ssm_parameter.fcvm_ami_renders_release_guard[*].version)
  renders_agent_args                = local.fcvm_fleet_renders_agent_args
  renders_ingress_open              = local.fcvm_fleet_renders_ingress_open
  renders_instance_type             = local.fcvm_fleet_renders_type
  renders_profile_name              = one(aws_iam_instance_profile.fcvm_fleet_renders[*].name)
  # The Starts host class, once that image has the role.
  starts_enabled       = local.fcvm_active_renders_image_has_starts
  starts_instance_type = local.fcvm_fleet_starts_type
}

locals {
  fcvm_fleet_tile_template_arns = concat(module.fcvm_fleet_east2.tile_template_arns, module.fcvm_fleet_west2.tile_template_arns, module.fcvm_fleet_east1.tile_template_arns)

  # What a tile launch may reference, by exact ARN (the split of parallel-box-launch.tf): the tile AMIs, the fleet's
  # subnets and security group in each region, and the tile templates. A launch that names any other image, subnet or
  # group is refused even through a tile template. A placeholder keeps the list non-empty before any tile AMI exists.
  fcvm_fleet_regional = {
    "us-east-2" = module.fcvm_fleet_east2
    "us-west-2" = module.fcvm_fleet_west2
    "us-east-1" = module.fcvm_fleet_east1
  }
  fcvm_fleet_tile_referenced_arns = concat(
    var.fcvm_ami_pipeline_enabled ? [] : flatten([for r, amis in var.fcvm_fleet_tile_amis : [for ami in values(amis) : "arn:aws:ec2:${r}::image/${ami}"]]),
    flatten([for r, m in local.fcvm_fleet_regional : [for s in m.subnet_ids : "arn:aws:ec2:${r}:${local.fcvm_fleet_account_id}:subnet/${s}"]]),
    [for r, m in local.fcvm_fleet_regional : "arn:aws:ec2:${r}:${local.fcvm_fleet_account_id}:security-group/${m.security_group_id}"],
    local.fcvm_fleet_tile_template_arns,
    ["arn:aws:ec2:us-east-1::image/ami-none"],
  )
  # Created resources with launch-template context. A tagged spot request has no ec2:LaunchTemplate context and gets
  # its own region/Purpose-scoped authorization below; putting that condition on its ARN rejects persistent tile pools.
  fcvm_fleet_tile_created_arns = flatten([for r in local.fcvm_fleet_regions : [
    for kind in ["instance", "volume", "network-interface"] :
    "arn:aws:ec2:${r}:${local.fcvm_fleet_account_id}:${kind}/*"
  ]])
  fcvm_fleet_tile_spot_request_arns  = [for r in local.fcvm_fleet_regions : "arn:aws:ec2:${r}:${local.fcvm_fleet_account_id}:spot-instances-request/*"]
  fcvm_fleet_tile_template_condition = length(local.fcvm_fleet_tile_template_arns) > 0 ? local.fcvm_fleet_tile_template_arns : ["arn:aws:ec2:*:*:launch-template/none"]
  fcvm_fleet_tile_types              = ["g4dn.xlarge", "g5g.xlarge"]

  # The same for GPU hosts: their AMIs, host-eligible fleet subnets and groups, and enabled host templates.
  fcvm_fleet_host_template_arns = concat(module.fcvm_fleet_east2.host_template_arns, module.fcvm_fleet_west2.host_template_arns, module.fcvm_fleet_east1.host_template_arns)
  fcvm_fleet_host_referenced_arns = concat(
    var.fcvm_ami_pipeline_enabled ? [] : flatten([for r, amis in var.fcvm_fleet_host_amis : [for ami in values(amis) : "arn:aws:ec2:${r}::image/${ami}" if ami != ""]]),
    flatten([for r, m in local.fcvm_fleet_regional : [for s in m.host_subnet_ids : "arn:aws:ec2:${r}:${local.fcvm_fleet_account_id}:subnet/${s}"] if length(m.host_template_names) > 0]),
    [for r, m in local.fcvm_fleet_regional : "arn:aws:ec2:${r}:${local.fcvm_fleet_account_id}:security-group/${m.security_group_id}" if length(m.host_template_names) > 0],
    local.fcvm_fleet_host_template_arns,
    ["arn:aws:ec2:us-east-1::image/ami-none"],
  )
  fcvm_fleet_host_template_condition = length(local.fcvm_fleet_host_template_arns) > 0 ? local.fcvm_fleet_host_template_arns : ["arn:aws:ec2:*:*:launch-template/none"]
  fcvm_fleet_host_types              = ["g4dn.metal", "g5g.metal"]
  # CreateFleet authorizes the fleet and its newly created instances/volumes separately from the resources in the
  # launch template (those still need RunInstances). Keep instance-only conditions off fleet and volume resources.
  # The renders host class: what its templates launch and what a launch of one may reference (the subnets that offer
  # its type, the fleet's group, the templates; its image is authorized by kind in the class's own policy). Every list
  # is empty until a renders template exists, so until then the task role's inline policy renders as it did.
  fcvm_fleet_renders_template_arns = flatten([for m in values(local.fcvm_fleet_regional) : m.renders_template_arns])
  fcvm_fleet_renders_referenced_arns = concat(
    flatten([for r, m in local.fcvm_fleet_regional : [for s in m.renders_subnet_ids : "arn:aws:ec2:${r}:${local.fcvm_fleet_account_id}:subnet/${s}"] if length(m.renders_template_names) > 0]),
    flatten([for r, m in local.fcvm_fleet_regional : [for g in m.renders_security_group_ids : "arn:aws:ec2:${r}:${local.fcvm_fleet_account_id}:security-group/${g}"] if length(m.renders_template_names) > 0]),
    local.fcvm_fleet_renders_template_arns,
  )
  fcvm_fleet_renders_types      = distinct(flatten([for m in values(local.fcvm_fleet_regional) : m.renders_types]))
  fcvm_fleet_renders_purposes   = length(local.fcvm_fleet_renders_templates) > 0 ? ["fcvm-fleet-renders"] : []
  fcvm_fleet_host_fleet_arns    = [for r in local.fcvm_fleet_regions : "arn:aws:ec2:${r}:${local.fcvm_fleet_account_id}:fleet/*"]
  fcvm_fleet_host_instance_arns = [for r in local.fcvm_fleet_regions : "arn:aws:ec2:${r}:${local.fcvm_fleet_account_id}:instance/*"]
  fcvm_fleet_host_volume_arns   = [for r in local.fcvm_fleet_regions : "arn:aws:ec2:${r}:${local.fcvm_fleet_account_id}:volume/*"]
  # The Starts host class, the same way: empty until its template exists.
  fcvm_fleet_starts_template_arns = flatten([for m in values(local.fcvm_fleet_regional) : m.starts_template_arns])
  fcvm_fleet_starts_referenced_arns = concat(
    flatten([for r, m in local.fcvm_fleet_regional : [for s in m.starts_subnet_ids : "arn:aws:ec2:${r}:${local.fcvm_fleet_account_id}:subnet/${s}"] if length(m.starts_template_names) > 0]),
    flatten([for r, m in local.fcvm_fleet_regional : [for g in m.starts_security_group_ids : "arn:aws:ec2:${r}:${local.fcvm_fleet_account_id}:security-group/${g}"] if length(m.starts_template_names) > 0]),
    local.fcvm_fleet_starts_template_arns,
  )
  fcvm_fleet_starts_types    = distinct(flatten([for m in values(local.fcvm_fleet_regional) : m.starts_types]))
  fcvm_fleet_starts_purposes = length(local.fcvm_fleet_starts_templates) > 0 ? ["fcvm-fleet-starts"] : []
  # The templates that launch the renders image, in either role.
  fcvm_fleet_renders_image_template_arns = concat(local.fcvm_fleet_renders_template_arns, local.fcvm_fleet_starts_template_arns)
}

# Spot launches (the tile templates are one-time spot, the hosts spot first) need EC2's spot service-linked role, which a
# fresh account lacks and the coordinator may not create.
resource "aws_iam_service_linked_role" "fcvm_fleet_spot" {
  provider         = aws.fcvm_fleet
  aws_service_name = "spot.amazonaws.com"
}

# Instant EC2 Fleets use the caller's permissions and need no EC2 Fleet service-linked role. Do not create the role
# used by persistent request/maintain fleets: the coordinator owns the lifetime of each launched host itself.

# ------------------------------------------------------------------------------------------------ the coordinator's image
# The coordinator's container image (fcvm's fleet/coord, ARM64), pushed from fcvm-arm through fcvm-fleet-terraform; the task's
# execution role pulls it (AmazonECSTaskExecutionRolePolicy). Tags are fcvm commits and immutable, so a running task's image
# cannot change under it. While staging is the only consumer, retain the bootstrap image and 20 newest.
resource "aws_ecr_repository" "fcvm_fleet_coordinator" {
  provider             = aws.fcvm_fleet
  name                 = "fcvm-fleet/coordinator"
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }

  tags = { Name = "fcvm-fleet/coordinator", Project = "fcvm-fleet" }
}

resource "aws_ecr_lifecycle_policy" "fcvm_fleet_coordinator" {
  provider   = aws.fcvm_fleet
  repository = aws_ecr_repository.fcvm_fleet_coordinator.name
  policy = jsonencode({
    rules = concat([{
      # A higher-priority tag match excludes the immutable bootstrap image from
      # the rolling rule, even after many releases. Exactly one image has this tag.
      rulePriority = 1
      description  = "Retain the bootstrap image used by infrastructure initialization"
      selection = {
        tagStatus      = "tagged"
        tagPatternList = [local.fcvm_fleet_coordinator_tag]
        countType      = "imageCountMoreThan"
        countNumber    = 1
      }
      action = { type = "expire" }
      }], var.fcvm_fleet_prod_enabled ? [] : [{
      # Production can still run or roll back to an older staging digest. ECR cannot read its pointers.
      rulePriority = 2
      description  = "Keep the 20 newest images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 20 }
      action       = { type = "expire" }
    }])
  })
}

# ------------------------------------------------------------------------------------------------ the coordinator (us-east-2)
resource "aws_ecs_cluster" "fcvm_fleet" {
  provider = aws.fcvm_fleet
  name     = "fcvm-fleet"
  tags     = { Name = "fcvm-fleet" }
}

resource "aws_cloudwatch_log_group" "fcvm_fleet_coordinator" {
  provider          = aws.fcvm_fleet
  name              = "/ecs/fcvm-fleet-coordinator"
  retention_in_days = 30
}

# Count only accepted on-demand launches, including an accepted response recovered with its idempotency token
# (ejc3/fcvm#1282, src/fleet/coord/hosts.rs). The earlier "launching on demand now" line is only an attempt.
# This is an event notification, not a count of running hosts; a quiet minute does not mean an expensive host stopped.
resource "aws_cloudwatch_log_metric_filter" "fcvm_fleet_on_demand_launches" {
  provider       = aws.fcvm_fleet
  name           = "fcvm-fleet-on-demand-host-launches"
  log_group_name = aws_cloudwatch_log_group.fcvm_fleet_coordinator.name
  pattern        = "\"wake: host launch accepted\" \"on-demand\""

  metric_transformation {
    name          = "OnDemandHostLaunches"
    namespace     = "FCVM/Fleet"
    value         = "1"
    default_value = 0
    unit          = "Count"
  }
}

resource "aws_cloudwatch_metric_alarm" "fcvm_fleet_on_demand_launches" {
  provider            = aws.fcvm_fleet
  alarm_name          = "fcvm-fleet-on-demand-host-launches"
  alarm_description   = "The coordinator accepted an on-demand GPU host launch. A g4dn.metal costs $7.824/hour in us-east-1 and runs until the fleet sleeps; inspect the coordinator hosts and logs. This counts launch events, not running hosts."
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  namespace           = aws_cloudwatch_log_metric_filter.fcvm_fleet_on_demand_launches.metric_transformation[0].namespace
  metric_name         = aws_cloudwatch_log_metric_filter.fcvm_fleet_on_demand_launches.metric_transformation[0].name
  statistic           = "Sum"
  period              = 60
  threshold           = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_lambda_function.fcvm_fleet_on_demand_notify.arn]
  depends_on          = [aws_lambda_permission.fcvm_fleet_on_demand_notify]
}

# Alarm actions stay in the coordinator's region. This small forwarder publishes through each retained topic's SNS
# regional endpoint, preserving the existing confirmed subscriber without relying on cross-region alarm actions. Its
# name is from when it carried this alarm only; it now forwards the health alarms of fcvm-fleet-alarms.tf too.
data "archive_file" "fcvm_fleet_on_demand_notify" {
  type        = "zip"
  output_path = "${path.module}/.terraform/fcvm-fleet-on-demand-notify.zip"
  source {
    content  = file("${path.module}/scripts/fcvm-fleet-on-demand-notify.py")
    filename = "notify.py"
  }
}

resource "aws_cloudwatch_log_group" "fcvm_fleet_on_demand_notify" {
  provider          = aws.fcvm_fleet
  name              = "/aws/lambda/fcvm-fleet-on-demand-notify"
  retention_in_days = 30
}

resource "aws_iam_role" "fcvm_fleet_on_demand_notify" {
  provider = aws.fcvm_fleet
  name     = "fcvm-fleet-on-demand-notify"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy" "fcvm_fleet_on_demand_notify" {
  provider = aws.fcvm_fleet
  name     = "notify-existing-fleet-subscribers"
  role     = aws_iam_role.fcvm_fleet_on_demand_notify.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.fcvm_fleet_on_demand_notify.arn}:*"
      },
      {
        Effect   = "Allow"
        Action   = "sns:Publish"
        Resource = local.fcvm_fleet_alert_topic_arns
      },
    ]
  })
}

resource "aws_lambda_function" "fcvm_fleet_on_demand_notify" {
  provider         = aws.fcvm_fleet
  function_name    = "fcvm-fleet-on-demand-notify"
  filename         = data.archive_file.fcvm_fleet_on_demand_notify.output_path
  source_code_hash = data.archive_file.fcvm_fleet_on_demand_notify.output_base64sha256
  role             = aws_iam_role.fcvm_fleet_on_demand_notify.arn
  runtime          = "python3.12"
  handler          = "notify.handler"
  timeout          = 30
  memory_size      = 128
  environment {
    variables = {
      # This alarm, the coordinator's health alarms (fcvm-fleet-alarms.tf) and prod's (fcvm-fleet-prod-alarms.tf).
      ALARM_ARNS = jsonencode(concat([local.fcvm_fleet_on_demand_alarm_arn], values(local.fcvm_fleet_health_alarm_arns), values(local.fcvm_fleet_prod_alarm_arns)))
      TOPIC_ARNS = jsonencode(local.fcvm_fleet_alert_topic_arns)
    }
  }
  depends_on = [aws_iam_role_policy.fcvm_fleet_on_demand_notify, aws_cloudwatch_log_group.fcvm_fleet_on_demand_notify]
}

resource "aws_lambda_permission" "fcvm_fleet_on_demand_notify" {
  provider       = aws.fcvm_fleet
  statement_id   = "ThisOnDemandLaunchAlarmOnly"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.fcvm_fleet_on_demand_notify.function_name
  principal      = "lambda.alarms.cloudwatch.amazonaws.com"
  source_account = local.fcvm_fleet_account_id
  source_arn     = local.fcvm_fleet_on_demand_alarm_arn
}

resource "aws_iam_role" "fcvm_fleet_coordinator_execution" {
  provider = aws.fcvm_fleet
  name     = "fcvm-fleet-coordinator-execution"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "ecs-tasks.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
  tags = { Fleet = local.fcvm_fleet_stage.fleet }
}

resource "aws_iam_role_policy_attachment" "fcvm_fleet_coordinator_execution" {
  provider   = aws.fcvm_fleet
  role       = aws_iam_role.fcvm_fleet_coordinator_execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

# The execution role injects cloudflared's tunnel token from its secret; nothing else.
resource "aws_iam_role_policy" "fcvm_fleet_coordinator_execution_secret" {
  provider = aws.fcvm_fleet
  name     = "tunnel-token"
  role     = aws_iam_role.fcvm_fleet_coordinator_execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "secretsmanager:GetSecretValue"
      Resource = local.fcvm_fleet_secret_arn["coordinator-tunnel-token"]
    }]
  })
}

resource "aws_iam_role" "fcvm_fleet_coordinator_task" {
  provider = aws.fcvm_fleet
  name     = "fcvm-fleet-coordinator"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "ecs-tasks.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
  tags = { Fleet = local.fcvm_fleet_stage.fleet }
}

# Its state object; the fleet secrets; GPU hosts and EC2 tiles from their templates only, tagged at launch, and terminated
# only when tagged so; and passing exactly the host and tile roles. In the fleet regions only (the account's SCP denies the others anyway).
resource "aws_iam_role_policy" "fcvm_fleet_coordinator_task" {
  provider = aws.fcvm_fleet
  name     = "coordinator"
  role     = aws_iam_role.fcvm_fleet_coordinator_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "StateObject"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject"]
        Resource = "${aws_s3_bucket.fcvm_fleet_coordinator_state.arn}/${local.fcvm_fleet_stage.state_key}" # FLEET_STATE_KEY
      },
      {
        # Without ListBucket, S3 answers a read of a missing object with 403, which the coordinator must treat as an error;
        # with it, a fresh fleet's first read is a 404 and it starts empty. The coordinator can read or write only its own state object.
        Sid      = "StateObjectMissingReadsAs404"
        Effect   = "Allow"
        Action   = "s3:ListBucket"
        Resource = aws_s3_bucket.fcvm_fleet_coordinator_state.arn
      },
      {
        # The certificate it issues and renews. No Cloudflare token (--tls-scope subzone). Not the tunnel token
        # (cloudflared gets it through the execution role) nor the agents' Access token.
        Sid      = "FleetSecrets"
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = [local.fcvm_fleet_secret_arn["tls"]]
      },
      {
        Sid      = "StoreTheIssuedCertificate"
        Effect   = "Allow"
        Action   = "secretsmanager:PutSecretValue"
        Resource = local.fcvm_fleet_secret_arn["tls"]
      },
      {
        # The viewer word check (--text-check bedrock): Claude Haiku 5.5 through the US inference profile, which routes
        # from us-west-2 to us-east-1, us-east-2 and us-west-2 (bedrock-haiku.tf), all of them fleet regions the SCP admits.
        # A routed call needs the profile in this account and the foundation model in the region it lands in.
        Sid    = "CheckViewerWordsWithClaudeHaiku55"
        Effect = "Allow"
        Action = "bedrock:InvokeModel"
        Resource = [
          "arn:aws:bedrock:*:${local.fcvm_fleet_account_id}:inference-profile/${local.bedrock_haiku_profile}",
          "arn:aws:bedrock:*::foundation-model/${local.bedrock_haiku_model}",
        ]
      },
      {
        # The account's first Haiku 5.5 call subscribes it to the model's Marketplace product with the caller's
        # permissions (as for the box roles in bedrock-haiku.tf); limited to that product, no Unsubscribe.
        Sid       = "SubscribeClaudeHaiku55OnFirstUse"
        Effect    = "Allow"
        Action    = "aws-marketplace:Subscribe"
        Resource  = "*"
        Condition = { "ForAnyValue:StringEquals" = { "aws-marketplace:ProductId" = ["prod-6cyn7tgqazjhu"] } }
      },
      {
        Sid      = "ViewMarketplaceSubscriptions"
        Effect   = "Allow"
        Action   = "aws-marketplace:ViewSubscriptions"
        Resource = "*"
      },
      {
        # Created resources: only through a tile template, in the fleet regions.
        Sid       = "LaunchTilesFromTheirTemplates"
        Effect    = "Allow"
        Action    = "ec2:RunInstances"
        Resource  = local.fcvm_fleet_tile_created_arns
        Condition = { ArnLike = { "ec2:LaunchTemplate" = local.fcvm_fleet_tile_template_condition } }
      },
      {
        # Referenced resources: exactly the tile AMIs, the fleet's subnets and group, and the tile templates.
        Sid       = "LaunchTilesWithTheirOwnResources"
        Effect    = "Allow"
        Action    = "ec2:RunInstances"
        Resource  = local.fcvm_fleet_tile_referenced_arns
        Condition = { ArnLike = { "ec2:LaunchTemplate" = local.fcvm_fleet_tile_template_condition } }
      },
      {
        # RunInstances checks a tagged persistent spot request separately and that resource has no LaunchTemplate key.
        # The instance/AMI/subnet/interface still need their template-scoped grants; this cannot authorize a launch alone.
        Sid      = "LaunchTaggedTileSpotRequestsOnly"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = local.fcvm_fleet_tile_spot_request_arns
        Condition = { StringEquals = {
          "aws:RequestedRegion"    = local.fcvm_fleet_regions
          "aws:RequestTag/Purpose" = "fcvm-fleet-tile"
        } }
      },
      {
        # CreateFleet has its own resource authorization, in addition to RunInstances for the resources in a template.
        # Real CreateFleet parent authorization omits type, tags, template and RequestedRegion keys. Its ARNs already
        # pin the account and regions; the separate RunInstances path checks the resources in the launch template.
        Sid      = "LaunchHostsAsInstantFleets"
        Effect   = "Allow"
        Action   = "ec2:CreateFleet"
        Resource = concat(local.fcvm_fleet_host_fleet_arns, local.fcvm_fleet_host_volume_arns)
      },
      {
        Sid      = "LaunchFleetInstancesInFleetRegionsOnly"
        Effect   = "Allow"
        Action   = "ec2:CreateFleet"
        Resource = local.fcvm_fleet_host_instance_arns
      },
      {
        Sid       = "LaunchHostsFromTheirTemplates"
        Effect    = "Allow"
        Action    = "ec2:RunInstances"
        Resource  = local.fcvm_fleet_tile_created_arns
        Condition = { ArnLike = { "ec2:LaunchTemplate" = local.fcvm_fleet_host_template_condition } }
      },
      {
        # Exactly the host AMIs, host-eligible subnets, group and templates for both authorization actions. RunInstances
        # instance creation above still requires a host template. IfExists preserves the template association when
        # RunInstances supplies that key, while CreateFleet authorizes the exact template/resource ARNs without the key.
        Sid       = "LaunchHostsWithTheirOwnResources"
        Effect    = "Allow"
        Action    = ["ec2:RunInstances", "ec2:CreateFleet"]
        Resource  = local.fcvm_fleet_host_referenced_arns
        Condition = { ArnLikeIfExists = { "ec2:LaunchTemplate" = local.fcvm_fleet_host_template_condition } }
      },
      {
        # A launch from a template can still override the instance type: only the fleet's four types, whatever the
        # request says, and each template only its own kind (below). The renders host's and the Starts host's join
        # once their templates exist; fcvm-fleet-coordinator-renders holds each of those templates to its own.
        Sid       = "FleetTypesOnly"
        Effect    = "Deny"
        Action    = "ec2:RunInstances"
        Resource  = "arn:aws:ec2:*:*:instance/*"
        Condition = { StringNotEquals = { "ec2:InstanceType" = concat(local.fcvm_fleet_tile_types, local.fcvm_fleet_host_types, local.fcvm_fleet_renders_types, local.fcvm_fleet_starts_types) } }
      },
      {
        Sid      = "TileTemplatesLaunchTileTypesOnly"
        Effect   = "Deny"
        Action   = "ec2:RunInstances"
        Resource = "arn:aws:ec2:*:*:instance/*"
        Condition = {
          ArnLike         = { "ec2:LaunchTemplate" = local.fcvm_fleet_tile_template_condition }
          StringNotEquals = { "ec2:InstanceType" = local.fcvm_fleet_tile_types }
        }
      },
      {
        Sid      = "HostTemplatesLaunchHostTypesOnly"
        Effect   = "Deny"
        Action   = "ec2:RunInstances"
        Resource = "arn:aws:ec2:*:*:instance/*"
        Condition = {
          ArnLike         = { "ec2:LaunchTemplate" = local.fcvm_fleet_host_template_condition }
          StringNotEquals = { "ec2:InstanceType" = local.fcvm_fleet_host_types }
        }
      },
      {
        # The instance a launch creates must carry Purpose=fcvm-fleet-tile or fcvm-fleet-host, which is what termination
        # is limited to (or fcvm-fleet-renders or fcvm-fleet-starts, once its template exists;
        # fcvm-fleet-coordinator-renders).
        Sid       = "FleetInstancesAreTagged"
        Effect    = "Deny"
        Action    = "ec2:RunInstances"
        Resource  = "arn:aws:ec2:*:*:instance/*"
        Condition = { StringNotEquals = { "aws:RequestTag/Purpose" = concat(["fcvm-fleet-tile", "fcvm-fleet-host"], local.fcvm_fleet_renders_purposes, local.fcvm_fleet_starts_purposes) } }
      },
      {
        # These keys exist on RunInstances instances, not the generic CreateFleet parent or volumes/interfaces.
        Sid      = "HostTemplatesAreTaggedHostsOnly"
        Effect   = "Deny"
        Action   = "ec2:RunInstances"
        Resource = "arn:aws:ec2:*:*:instance/*"
        Condition = {
          ArnLike         = { "ec2:LaunchTemplate" = local.fcvm_fleet_host_template_condition }
          StringNotEquals = { "aws:RequestTag/Purpose" = "fcvm-fleet-host" }
        }
      },
      {
        Sid      = "TileTemplatesAreTaggedTilesOnly"
        Effect   = "Deny"
        Action   = "ec2:RunInstances"
        Resource = "arn:aws:ec2:*:*:instance/*"
        Condition = {
          ArnLike         = { "ec2:LaunchTemplate" = local.fcvm_fleet_tile_template_condition }
          StringNotEquals = { "aws:RequestTag/Purpose" = "fcvm-fleet-tile" }
        }
      },
      {
        Sid       = "TagAtLaunchOnly"
        Effect    = "Allow"
        Action    = "ec2:CreateTags"
        Resource  = "*"
        Condition = { StringEquals = { "ec2:CreateAction" = ["RunInstances", "CreateFleet"] } }
      },
      {
        Sid       = "TerminateFleetInstancesOnly"
        Effect    = "Allow"
        Action    = "ec2:TerminateInstances"
        Resource  = "arn:aws:ec2:*:*:instance/*"
        Condition = { StringEquals = { "ec2:ResourceTag/Purpose" = ["fcvm-fleet-tile", "fcvm-fleet-host"], "aws:RequestedRegion" = local.fcvm_fleet_regions } }
      },
      {
        # The tile pool (ejc3/fcvm#1273): stop a tile into the pool when the fleet sleeps and start it at the next wake.
        Sid       = "StartAndStopTilesOnly"
        Effect    = "Allow"
        Action    = ["ec2:StartInstances", "ec2:StopInstances"]
        Resource  = "arn:aws:ec2:*:*:instance/*"
        Condition = { StringEquals = { "ec2:ResourceTag/Purpose" = "fcvm-fleet-tile", "aws:RequestedRegion" = local.fcvm_fleet_regions } }
      },
      {
        # Moving a tile into and out of the pool retags it (FleetPool, FleetTile) and nothing else.
        Sid      = "RetagTilesForThePool"
        Effect   = "Allow"
        Action   = ["ec2:CreateTags", "ec2:DeleteTags"]
        Resource = "arn:aws:ec2:*:*:instance/*"
        Condition = {
          StringEquals                = { "ec2:ResourceTag/Purpose" = "fcvm-fleet-tile", "aws:RequestedRegion" = local.fcvm_fleet_regions }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["FleetPool", "FleetTile"] }
        }
      },
      {
        # A pool tile's spot request is persistent: it is cancelled before its instance is terminated, or it launches a
        # replacement. The pool template tags its requests Purpose=fcvm-fleet-tile.
        Sid       = "CancelTileSpotRequestsOnly"
        Effect    = "Allow"
        Action    = "ec2:CancelSpotInstanceRequests"
        Resource  = "arn:aws:ec2:*:*:spot-instances-request/*"
        Condition = { StringEquals = { "ec2:ResourceTag/Purpose" = "fcvm-fleet-tile", "aws:RequestedRegion" = local.fcvm_fleet_regions } }
      },
      {
        Sid      = "DescribeEc2"
        Effect   = "Allow"
        Action   = ["ec2:Describe*"]
        Resource = "*"
      },
      {
        Sid       = "PassTheHostAndTileRolesOnly"
        Effect    = "Allow"
        Action    = "iam:PassRole"
        Resource  = [aws_iam_role.fcvm_fleet_host.arn, aws_iam_role.fcvm_fleet_tile.arn]
        Condition = { StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" } }
      },
    ]
  })
}

# Keep version recovery in a managed policy: the task role's inline policies are near IAM's 10,240-character limit.
resource "aws_iam_policy" "fcvm_fleet_state_recovery" {
  provider    = aws.fcvm_fleet
  name        = "fcvm-fleet-coordinator-state-recovery"
  description = "Read earlier versions of the staging coordinator's state object."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # When state.json does not parse, the coordinator reads an earlier version of that one object (GetObject with a versionId).
        Sid      = "StateObjectEarlierVersions"
        Effect   = "Allow"
        Action   = "s3:GetObjectVersion"
        Resource = "${aws_s3_bucket.fcvm_fleet_coordinator_state.arn}/state.json" # FLEET_STATE_KEY
      },
      {
        # ListObjectVersions with prefix=state.json authorizes as s3:ListBucketVersions on the bucket; the condition keeps
        # the listing to the state key.
        Sid       = "StateObjectVersionList"
        Effect    = "Allow"
        Action    = "s3:ListBucketVersions"
        Resource  = aws_s3_bucket.fcvm_fleet_coordinator_state.arn
        Condition = { StringEquals = { "s3:prefix" = "state.json" } } # FLEET_STATE_KEY
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "fcvm_fleet_state_recovery" {
  provider   = aws.fcvm_fleet
  role       = aws_iam_role.fcvm_fleet_coordinator_task.name
  policy_arn = aws_iam_policy.fcvm_fleet_state_recovery.arn
}

# Read a GPU host's console before terminating it because its agent never said hello
# (ejc3/fcvm#2418). A managed policy, because the task role's inline policy is at IAM's
# 10,240-byte aggregate size limit.
resource "aws_iam_policy" "fcvm_fleet_coordinator_host_console" {
  provider    = aws.fcvm_fleet
  name        = "fcvm-fleet-coordinator-host-console"
  description = "Read console output of staging fleet GPU hosts."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "ReadFleetHostConsoles"
      Effect    = "Allow"
      Action    = "ec2:GetConsoleOutput"
      Resource  = "arn:aws:ec2:*:*:instance/*"
      Condition = { StringEquals = { "ec2:ResourceTag/Purpose" = "fcvm-fleet-host", "aws:RequestedRegion" = local.fcvm_fleet_regions } }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "fcvm_fleet_coordinator_host_console" {
  provider   = aws.fcvm_fleet
  role       = aws_iam_role.fcvm_fleet_coordinator_task.name
  policy_arn = aws_iam_policy.fcvm_fleet_coordinator_host_console.arn
}

# The existing coordinator role is near its aggregate inline policy limit.
# Keep the Java grant separate. CreateFleet authorizes template resources via
# RunInstances; the group must come from the Virginia x86 template, not an override.
# BroadcastLive (ejc3/fcvm#1974, src/fleet/coord/metrics.rs): the coordinator asks IVS every pass whether the channel its
# broadcast secret names (channel_arn) is live; without GetStream the metric always reads 0. Staging's channel only. A
# managed policy, because the task role's inline policies are near IAM's size limit.
resource "aws_iam_policy" "fcvm_fleet_coordinator_broadcast_live" {
  count       = length(aws_ivs_channel.fcvm_fleet_broadcast)
  provider    = aws.fcvm_fleet
  name        = "fcvm-fleet-coordinator-broadcast-live"
  description = "The staging coordinator asks IVS whether the staging broadcast channel is live."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "AskWhetherTheStagingBroadcastIsLive"
      Effect   = "Allow"
      Action   = "ivs:GetStream"
      Resource = aws_ivs_channel.fcvm_fleet_broadcast[0].arn
    }]
  })
}

resource "aws_iam_role_policy_attachment" "fcvm_fleet_coordinator_broadcast_live" {
  count      = length(aws_iam_policy.fcvm_fleet_coordinator_broadcast_live)
  provider   = aws.fcvm_fleet
  role       = aws_iam_role.fcvm_fleet_coordinator_task.name
  policy_arn = aws_iam_policy.fcvm_fleet_coordinator_broadcast_live[0].arn
}

resource "aws_iam_policy" "fcvm_fleet_coordinator_java" {
  provider    = aws.fcvm_fleet
  count       = length(module.fcvm_fleet_east1.host_minecraft_java_security_group_arns)
  name        = "fcvm-fleet-coordinator-java"
  description = "Allow the Fleet coordinator to use the Virginia host template's Java ingress group."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "LaunchVirginiaHostWithTemplateJavaGroup"
      Effect   = "Allow"
      Action   = "ec2:RunInstances"
      Resource = module.fcvm_fleet_east1.host_minecraft_java_security_group_arns[count.index]
      Condition = {
        ArnEquals = { "ec2:LaunchTemplate" = module.fcvm_fleet_east1.host_minecraft_java_template_arn }
        Bool      = { "ec2:IsLaunchTemplateResource" = "true" }
      }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "fcvm_fleet_coordinator_java" {
  provider   = aws.fcvm_fleet
  count      = length(aws_iam_policy.fcvm_fleet_coordinator_java)
  role       = aws_iam_role.fcvm_fleet_coordinator_task.name
  policy_arn = aws_iam_policy.fcvm_fleet_coordinator_java[count.index].arn
}

# The renders host class (modules/fcvm-fleet-region, "Renders hosts"), for the staging coordinator, and only once a
# renders template exists. A managed policy, because the task role's inline policy is at its size limit. The shape is
# the GPU hosts': the coordinator launches the class with CreateFleet, whose parent authorization the inline policy
# already gives for every fleet region (LaunchHostsAsInstantFleets, LaunchFleetInstancesInFleetRegionsOnly), and whose
# instances, volumes and interfaces are authorized as RunInstances through the class's templates only. Two inline denies
# admit the class beside these (FleetTypesOnly, FleetInstancesAreTagged, by local.fcvm_fleet_renders_types and
# local.fcvm_fleet_renders_purposes), and the stack's scope policy below adds Fleet = stage to the launch and the
# terminate. It passes the class's own role (fcvm-fleet-renders), whose profile the template uses.
#
# The Starts host class is granted here too: a role holds ten managed policies, this is the role's eighth and the spend
# block (fcvm-fleet-budget.tf) is a ninth when it applies, so a policy of its own would use the last place. Both classes
# launch the same image with the same role, so the grants for created resources and the image name both classes'
# templates. The second list below is the Starts class's alone and empty until its template exists: its subnets and group
# through its template only (its group is open on 443, and a renders host launched into it would be too), its own type
# and Purpose only, and never on demand.
resource "aws_iam_policy" "fcvm_fleet_coordinator_renders" {
  provider    = aws.fcvm_fleet
  count       = length(local.fcvm_fleet_renders_templates) > 0 ? 1 : 0
  name        = "fcvm-fleet-coordinator-renders"
  description = "The staging fleet coordinator launches and terminates renders hosts through their templates only."
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        # Created resources: only through a renders or Starts template, in the fleet regions.
        Sid       = "LaunchRendersFromTheirTemplates"
        Effect    = "Allow"
        Action    = "ec2:RunInstances"
        Resource  = local.fcvm_fleet_tile_created_arns
        Condition = { ArnLike = { "ec2:LaunchTemplate" = local.fcvm_fleet_renders_image_template_arns } }
      },
      {
        # Referenced resources: exactly the subnets that offer the type, the fleet's group and the renders templates,
        # for both authorization actions (IfExists as in LaunchHostsWithTheirOwnResources).
        Sid       = "LaunchRendersWithTheirOwnResources"
        Effect    = "Allow"
        Action    = ["ec2:RunInstances", "ec2:CreateFleet"]
        Resource  = local.fcvm_fleet_renders_referenced_arns
        Condition = { ArnLikeIfExists = { "ec2:LaunchTemplate" = local.fcvm_fleet_renders_template_arns } }
      },
      {
        # Its image by kind, as ValidatedHostImagesOnly admits a host's (fcvm-fleet-ami-release.tf): owned, private,
        # validated, carrying the reviewed guard, and tagged FleetImageKind = renders, so a renders template cannot
        # launch a host or tile image and a host or tile template cannot launch this one.
        Sid      = "ValidatedRendersImagesOnly"
        Effect   = "Allow"
        Action   = ["ec2:RunInstances", "ec2:CreateFleet"]
        Resource = [for region in local.fcvm_fleet_regions : "arn:aws:ec2:${region}::image/*"]
        Condition = {
          StringEquals = {
            "ec2:Owner"                           = local.fcvm_fleet_account_id
            "ec2:ResourceTag/Purpose"             = "fcvm-fleet"
            "ec2:ResourceTag/FleetImageKind"      = "renders"
            "ec2:ResourceTag/FleetImageValidated" = "true"
            "ec2:ResourceTag/GuardHelperSHA256"   = filesha256("${path.module}/scripts/cve-2026-98432-mitigation.py")
          }
          Bool            = { "ec2:Public" = "false" }
          ArnLikeIfExists = { "ec2:LaunchTemplate" = local.fcvm_fleet_renders_image_template_arns }
        }
      },
      {
        # A renders template launches the class's type only. HostTemplatesLaunchHostTypesOnly and
        # TileTemplatesLaunchTileTypesOnly (inline) keep the GPU templates from launching it.
        Sid      = "RendersTemplatesLaunchRendersTypesOnly"
        Effect   = "Deny"
        Action   = "ec2:RunInstances"
        Resource = "arn:aws:ec2:*:*:instance/*"
        Condition = {
          ArnLike         = { "ec2:LaunchTemplate" = local.fcvm_fleet_renders_template_arns }
          StringNotEquals = { "ec2:InstanceType" = local.fcvm_fleet_renders_types }
        }
      },
      {
        Sid      = "RendersTemplatesAreTaggedRendersOnly"
        Effect   = "Deny"
        Action   = "ec2:RunInstances"
        Resource = "arn:aws:ec2:*:*:instance/*"
        Condition = {
          ArnLike         = { "ec2:LaunchTemplate" = local.fcvm_fleet_renders_template_arns }
          StringNotEquals = { "aws:RequestTag/Purpose" = "fcvm-fleet-renders" }
        }
      },
      {
        # The class's own role, for its template's profile, and no other through this policy.
        Sid       = "PassTheRendersRoleOnly"
        Effect    = "Allow"
        Action    = "iam:PassRole"
        Resource  = aws_iam_role.fcvm_fleet_renders[*].arn
        Condition = { StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" } }
      },
      {
        Sid       = "TerminateRendersInstancesOnly"
        Effect    = "Allow"
        Action    = "ec2:TerminateInstances"
        Resource  = "arn:aws:ec2:*:*:instance/*"
        Condition = { StringEquals = { "ec2:ResourceTag/Purpose" = "fcvm-fleet-renders", "aws:RequestedRegion" = local.fcvm_fleet_regions } }
      },
      ], [for s in [
        {
          Sid       = "LaunchStartsWithTheirOwnResources"
          Effect    = "Allow"
          Action    = ["ec2:RunInstances", "ec2:CreateFleet"]
          Resource  = local.fcvm_fleet_starts_referenced_arns
          Condition = { ArnLikeIfExists = { "ec2:LaunchTemplate" = local.fcvm_fleet_starts_template_arns } }
        },
        {
          Sid      = "StartsTemplatesLaunchStartsTypesOnly"
          Effect   = "Deny"
          Action   = "ec2:RunInstances"
          Resource = "arn:aws:ec2:*:*:instance/*"
          Condition = {
            ArnLike         = { "ec2:LaunchTemplate" = local.fcvm_fleet_starts_template_arns }
            StringNotEquals = { "ec2:InstanceType" = local.fcvm_fleet_starts_types }
          }
        },
        {
          Sid      = "StartsTemplatesAreTaggedStartsOnly"
          Effect   = "Deny"
          Action   = "ec2:RunInstances"
          Resource = "arn:aws:ec2:*:*:instance/*"
          Condition = {
            ArnLike         = { "ec2:LaunchTemplate" = local.fcvm_fleet_starts_template_arns }
            StringNotEquals = { "aws:RequestTag/Purpose" = "fcvm-fleet-starts" }
          }
        },
        {
          # Spot only. The coordinator tags every launch with its market (ejc3/fcvm hosts.rs, create_fleet_params), and that
          # tag reaches this check with the Purpose above.
          Sid      = "StartsTemplatesLaunchTaggedSpotOnly"
          Effect   = "Deny"
          Action   = "ec2:RunInstances"
          Resource = "arn:aws:ec2:*:*:instance/*"
          Condition = {
            ArnLike         = { "ec2:LaunchTemplate" = local.fcvm_fleet_starts_template_arns }
            StringNotEquals = { "aws:RequestTag/Market" = "spot" }
          }
        },
        {
          # EC2's own word for the market, whatever the tag says. An equality, not StringNotEquals: it is not recorded whether
          # CreateFleet's launches carry this key, and a negated test on a missing key would refuse spot too.
          Sid      = "StartsTemplatesNeverLaunchOnDemand"
          Effect   = "Deny"
          Action   = "ec2:RunInstances"
          Resource = "arn:aws:ec2:*:*:instance/*"
          Condition = {
            ArnLike      = { "ec2:LaunchTemplate" = local.fcvm_fleet_starts_template_arns }
            StringEquals = { "ec2:InstanceMarketType" = "on-demand" }
          }
        },
        {
          Sid       = "TerminateStartsInstancesOnly"
          Effect    = "Allow"
          Action    = "ec2:TerminateInstances"
          Resource  = "arn:aws:ec2:*:*:instance/*"
          Condition = { StringEquals = { "ec2:ResourceTag/Purpose" = "fcvm-fleet-starts", "aws:RequestedRegion" = local.fcvm_fleet_regions } }
        },
        {
          # The coordinator reads the console of a Starts host whose agent has not said hello (30 s after it runs, and before
          # the 300 s deadline terminates it), as fcvm-fleet-coordinator-host-console lets it for a GPU host.
          Sid       = "ReadStartsHostConsoles"
          Effect    = "Allow"
          Action    = "ec2:GetConsoleOutput"
          Resource  = "arn:aws:ec2:*:*:instance/*"
          Condition = { StringEquals = { "ec2:ResourceTag/Purpose" = "fcvm-fleet-starts", "aws:RequestedRegion" = local.fcvm_fleet_regions } }
        },
    ] : s if length(local.fcvm_fleet_starts_templates) > 0])
  })
  tags = { Fleet = local.fcvm_fleet_stage.fleet }
}

resource "aws_iam_role_policy_attachment" "fcvm_fleet_coordinator_renders" {
  provider   = aws.fcvm_fleet
  count      = length(aws_iam_policy.fcvm_fleet_coordinator_renders)
  role       = aws_iam_role.fcvm_fleet_coordinator_task.name
  policy_arn = aws_iam_policy.fcvm_fleet_coordinator_renders[count.index].arn
}

# Each stack's coordinator acts only on its own stack (ejc3/fcvm fleet production plan, invariant I2): the task role's
# grants above reach any fleet instance by its Purpose tag, and these denies add the stack's Fleet tag, on the instance
# a call acts on and on the instance a launch creates. Every coordinator image since ejc3/fcvm 8c96e28e (tiles) and
# b5c06293 (hosts) tags its launches Fleet=<--fleet-name>, and every instance it acts on it found by that tag. A separate
# managed policy, because the inline policy is at its aggregate size limit.
resource "aws_iam_policy" "fcvm_fleet_stack_scope" {
  for_each    = local.fcvm_fleet_stacks_enabled
  provider    = aws.fcvm_fleet
  name        = "fcvm-fleet-${each.key}-scope"
  description = "The ${each.key} fleet coordinator may launch, start, stop, retag, terminate and cancel only what is tagged Fleet=${each.value.fleet}"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # StringNotEquals also holds for an instance with no Fleet tag, so an untagged instance is out of reach too.
        Sid       = "OnlyThisStacksInstances"
        Effect    = "Deny"
        Action    = ["ec2:TerminateInstances", "ec2:StopInstances", "ec2:StartInstances"]
        Resource  = "arn:aws:ec2:*:*:instance/*"
        Condition = { StringNotEquals = { "ec2:ResourceTag/Fleet" = each.value.fleet } }
      },
      {
        # The pool's retags (FleetPool, FleetTile). Tags a launch writes are the launch's, checked below.
        Sid      = "RetagOnlyThisStacksInstances"
        Effect   = "Deny"
        Action   = ["ec2:CreateTags", "ec2:DeleteTags"]
        Resource = "arn:aws:ec2:*:*:instance/*"
        Condition = {
          StringNotEquals = { "ec2:ResourceTag/Fleet" = each.value.fleet }
          Null            = { "ec2:CreateAction" = "true" }
        }
      },
      {
        # Tiles (RunInstances) and hosts (CreateFleet, whose instances are authorized as RunInstances).
        Sid       = "LaunchOnlyThisStacksInstances"
        Effect    = "Deny"
        Action    = "ec2:RunInstances"
        Resource  = "arn:aws:ec2:*:*:instance/*"
        Condition = { StringNotEquals = { "aws:RequestTag/Fleet" = each.value.fleet } }
      },
      {
        # A pool tile's persistent spot request is cancelled before its instance is terminated. The pool template tags
        # new requests with the stack; a stack with requests from before that (untagged_spot_requests) may still cancel
        # an untagged one, never one tagged for another stack.
        Sid      = "CancelOnlyThisStacksSpotRequests"
        Effect   = "Deny"
        Action   = "ec2:CancelSpotInstanceRequests"
        Resource = "arn:aws:ec2:*:*:spot-instances-request/*"
        Condition = merge(
          { StringNotEquals = { "ec2:ResourceTag/Fleet" = each.value.fleet } },
          [for _ in(each.value.untagged_spot_requests ? [1] : []) : { Null = { "ec2:ResourceTag/Fleet" = "false" } }]...
        )
      },
    ]
  })
  tags = { Fleet = each.value.fleet }
}

resource "aws_iam_role_policy_attachment" "fcvm_fleet_stack_scope" {
  for_each   = local.fcvm_fleet_stack_coordinator_roles
  provider   = aws.fcvm_fleet
  role       = each.value
  policy_arn = aws_iam_policy.fcvm_fleet_stack_scope[each.key].arn
  # The launch deny reads the Fleet tag of the launch request, which includes the template's instance tags: attach it
  # only once every template carries the stack's tag.
  depends_on = [module.fcvm_fleet_east2, module.fcvm_fleet_west2, module.fcvm_fleet_east1, module.fcvm_fleet_prod_east1]
}

resource "aws_security_group" "fcvm_fleet_coordinator" {
  provider = aws.fcvm_fleet
  name     = "fcvm-fleet-coordinator"
  # The description is the group's original one, kept on purpose: it is ForceNew, and replacing the group would try to
  # delete it while the running task's interface still uses it (DependencyViolation). The ingress below is current.
  description = "fcvm fleet coordinator task: nothing in (browsers and agents arrive through its Cloudflare tunnel), all out"
  vpc_id      = module.fcvm_fleet_east2.vpc_id

  # The launch names' subzone (fcvm-fleet-dns.tf): UDP arrives with the resolver's own address, and TCP and the health
  # check from the load balancer. Nothing else comes in.
  ingress {
    description = "DNS over UDP"
    from_port   = local.fcvm_fleet_dns_port
    to_port     = local.fcvm_fleet_dns_port
    protocol    = "udp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  ingress {
    description = "DNS over TCP"
    from_port   = local.fcvm_fleet_dns_port
    to_port     = local.fcvm_fleet_dns_port
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  # A standby passes the connections its tunnel brings it on to the holder's port. Coordinator tasks only.
  dynamic "ingress" {
    for_each = local.fcvm_fleet_coordinator_lease == "standby" ? [1] : []
    content {
      description = "A standby coordinator, to the one that holds the lease"
      from_port   = local.fcvm_fleet_coordinator_port
      to_port     = local.fcvm_fleet_coordinator_port
      protocol    = "tcp"
      self        = true
    }
  }

  # With aggregated streaming, browsers read the EC2 half's aggregator on 443 of the task's own addresses, not through the
  # tunnel (which Access gates and which would put Cloudflare in the media path). The coordinator's own port stays closed to them.
  dynamic "ingress" {
    for_each = local.fcvm_fleet_aggregated ? [1] : []
    content {
      description      = "EC2 half aggregator, TLS"
      from_port        = 443
      to_port          = 443
      protocol         = "tcp"
      cidr_blocks      = ["0.0.0.0/0"]
      ipv6_cidr_blocks = ["::/0"]
    }
  }

  egress {
    description      = "All outbound"
    from_port        = 0
    to_port          = 0
    protocol         = "-1"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
  }

  tags = { Name = "fcvm-fleet-coordinator" }
}

resource "aws_ecs_task_definition" "fcvm_fleet_coordinator" {
  depends_on               = [ephemeral.aws_ssm_parameter.fcvm_coordinator_release_guard]
  provider                 = aws.fcvm_fleet
  family                   = "fcvm-fleet-coordinator"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  # 4 vCPU and 8 GB with the broadcast: from 4 CPUs the coordinator broadcasts 1080 lines (ejc3/fcvm#1498), whose
  # encode and 16 tile decodes take 1.96 times the 720-line set's CPU; the 2 vCPU task ran at 69 to 77% at 720 lines.
  cpu                = local.fcvm_fleet_broadcast ? "4096" : "512"
  memory             = local.fcvm_fleet_broadcast ? "8192" : "1024"
  execution_role_arn = aws_iam_role.fcvm_fleet_coordinator_execution.arn
  task_role_arn      = aws_iam_role.fcvm_fleet_coordinator_task.arn
  # The release function changes only the image and records its digest in the
  # release parameter. Track that revision without ignoring infrastructure drift.
  track_latest = true
  tags         = { Project = "fcvm-fleet", Fleet = local.fcvm_fleet_stage.fleet }

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  dynamic "volume" {
    for_each = local.fcvm_fleet_aggregated ? ["fleet-run"] : []
    content {
      name = volume.value
    }
  }

  container_definitions = jsonencode([
    merge({
      name      = "coordinator"
      image     = local.fcvm_fleet_coordinator_running ? nonsensitive(data.aws_ssm_parameter.fcvm_coordinator_release.value) : "public.ecr.aws/docker/library/busybox:stable"
      essential = true
      command   = local.fcvm_fleet_coordinator_running ? local.fcvm_fleet_coordinator_command : null
      # Its state is an S3 object, not a file (ECS.5: no writable root; a task volume where something must write).
      readonlyRootFilesystem = true
      # The subzone's DNS server (fcvm-fleet-dns.tf). One protocol per port mapping; TCP reaches the same port.
      portMappings = [{ containerPort = local.fcvm_fleet_dns_port, protocol = "udp" }]
      environment = concat([
        { name = "FLEET_STATE_BUCKET", value = aws_s3_bucket.fcvm_fleet_coordinator_state.bucket },
        { name = "FLEET_STATE_KEY", value = local.fcvm_fleet_stage.state_key },
        { name = "FLEET_REGIONS", value = join(",", local.fcvm_fleet_regions) },
        { name = "FLEET_HOST_TEMPLATES", value = join(",", local.fcvm_fleet_host_templates) },
        { name = "FLEET_HOST_SUBNETS", value = join(",", local.fcvm_fleet_host_subnets) },
        { name = "FLEET_HOST_ON_DEMAND_MAX", value = tostring(local.fcvm_fleet_on_demand_max) },
        # Each region's fleet subnets (one per AZ) and security group: a tile launch tries every AZ of a region, in this
        # order, before the next region (ejc3/fcvm#1284), instead of only the template's subnet. An image without it
        # ignores both variables and launches in the template's subnet.
        { name = "FLEET_EC2_SUBNETS", value = join(" ", [for r, m in local.fcvm_fleet_regional : "${r}:${join(",", m.subnet_ids)}"]) },
        { name = "FLEET_EC2_SECURITY_GROUPS", value = join(" ", [for r, m in local.fcvm_fleet_regional : "${r}:${m.security_group_id}"]) },
        # The coordinator logs its launches, scaling and agent connections at info; without this only warnings reach the log.
        { name = "RUST_LOG", value = "info" },
        # The Lambda lane a release set (fcvm-fleet-ci.tf, /fcvm-fleet/stage/lambda-image); absent while it is none.
        ], [for lane in [nonsensitive(aws_ssm_parameter.fcvm_coordinator_lane.value)] :
        { name = "FLEET_LAMBDA_IMAGE", value = lane } if lane != "none"
        # The renders and Starts host classes' templates and subnets, in the host variables' form. Environment, not
        # arguments, for the same reason. Absent while a class has no template, so until then the task definition is as it
        # was and an apply of this file does not replace the running coordinator.
        ], [for v in [
          { name = "FLEET_RENDERS_TEMPLATES", value = join(",", local.fcvm_fleet_renders_templates) },
          { name = "FLEET_RENDERS_SUBNETS", value = join(",", local.fcvm_fleet_renders_subnets) },
          { name = "FLEET_STARTS_TEMPLATES", value = join(",", local.fcvm_fleet_starts_templates) },
          { name = "FLEET_STARTS_SUBNETS", value = join(",", local.fcvm_fleet_starts_subnets) },
        ] : v if v.value != ""
      ])
      logConfiguration = {
        logDriver = "awslogs"
        options   = { awslogs-group = aws_cloudwatch_log_group.fcvm_fleet_coordinator.name, awslogs-region = local.fcvm_fleet_home_region, awslogs-stream-prefix = "coordinator" }
      }
      },
      # The EC2 half's aggregator: the image runs as 65534 and binds 443 (ip_unprivileged_port_start covers IPv6 too),
      # and its certificate file goes on a task volume (the root file system is read-only). Absent when off, so the
      # task definition is the same as before.
      [for _ in(local.fcvm_fleet_aggregated ? [1] : []) : {
        systemControls = [{ namespace = "net.ipv4.ip_unprivileged_port_start", value = "443" }]
        mountPoints    = [{ sourceVolume = "fleet-run", containerPath = "/run/fcvm-fleet", readOnly = false }]
    }]...),
    {
      name                   = "cloudflared"
      image                  = "cloudflare/cloudflared:${local.cloudflared_version}" # the pin claw-master-tunnel.tf keeps
      essential              = true
      command                = ["tunnel", "--no-autoupdate", "run"]
      readonlyRootFilesystem = true
      secrets                = [{ name = "TUNNEL_TOKEN", valueFrom = local.fcvm_fleet_tunnel_token_ref }]
      logConfiguration = {
        logDriver = "awslogs"
        options   = { awslogs-group = aws_cloudwatch_log_group.fcvm_fleet_coordinator.name, awslogs-region = local.fcvm_fleet_home_region, awslogs-stream-prefix = "cloudflared" }
      }
    },
  ])
  lifecycle {
    precondition {
      condition = can(regex(
        "^${replace(aws_ecr_repository.fcvm_fleet_coordinator.repository_url, ".", "\\.")}@sha256:[0-9a-f]{64}$",
        nonsensitive(data.aws_ssm_parameter.fcvm_coordinator_release.value),
      ))
      error_message = "The coordinator release must be an immutable digest in its own ECR repository."
    }
    precondition {
      condition = can(regex(
        "^(none|${replace(aws_ecr_repository.fcvm_fleet_lambda_tile.repository_url, ".", "\\.")}@sha256:[0-9a-f]{64})$",
        nonsensitive(aws_ssm_parameter.fcvm_coordinator_lane.value),
      ))
      error_message = "The coordinator's lane must be none or an immutable digest in staging's own lane repository."
    }
    precondition {
      condition = (
        length(local.fcvm_fleet_host_regions.stage) > 0
        && length(distinct(local.fcvm_fleet_host_regions.stage)) == length(local.fcvm_fleet_host_regions.stage)
        && alltrue([for r in local.fcvm_fleet_host_regions.stage : contains(local.fcvm_fleet_regions, r)])
      )
      error_message = "local.fcvm_fleet_host_regions.stage must name fleet regions (local.fcvm_fleet_regions), each once."
    }
    # A coordinator given no host template runs no GPU host at all. A newly listed region gets its template once the
    # publisher has recorded its copy of the live host image there, so it goes first only after that apply.
    precondition {
      condition     = !local.fcvm_fleet_hosts_enabled || length(local.fcvm_fleet_host_templates) > 0
      error_message = "The first region in local.fcvm_fleet_host_regions.stage has no host template yet: list it second, let the publisher record its copy (the next publication or replicate-active-release), apply, then move it first."
    }
    # The release gate reads the hosts of the publisher's compute region only, and a critical release retires old-image
    # hosts there only (publish.py fleet_placement, retire): a host elsewhere would be neither verified nor reclaimed.
    precondition {
      condition     = alltrue([for r in local.fcvm_fleet_coordinator_host_regions.stage : r == local.fcvm_ami_region])
      error_message = "Staging's GPU hosts stay in us-east-1 (first in local.fcvm_fleet_host_regions.stage) until the release gate's placement and a critical release's retirement of old-image hosts cover another region."
    }
  }
}

# A Fargate task gets an IPv6 address in a dual-stack subnet only with this account setting; the EC2 half's aggregator is
# named at it (agg-ec2-<token> AAAA), and the broadcast reads every tile at its IPv6 name. Without it the aggregator has
# its A record only.
resource "aws_ecs_account_setting_default" "fcvm_fleet_dual_stack" {
  count    = local.fcvm_fleet_aggregated || local.fcvm_fleet_broadcast ? 1 : 0
  provider = aws.fcvm_fleet
  name     = "dualStackIPv6"
  value    = "enabled"
}

resource "aws_ecs_service" "fcvm_fleet_coordinator" {
  # The listener too: ECS refuses a target group that no load balancer uses yet, and the listener is what attaches it.
  # First enablement must publish the broadcast credentials and read grant before
  # starting a coordinator with --broadcast-secret. Empty gated collections are valid.
  depends_on = [
    ephemeral.aws_ssm_parameter.fcvm_coordinator_release_guard,
    aws_lb_listener.fcvm_fleet_dns,
    aws_secretsmanager_secret_version.fcvm_fleet_broadcast,
    aws_iam_role_policy_attachment.fcvm_fleet_coordinator_broadcast,
  ]
  provider        = aws.fcvm_fleet
  name            = "fcvm-fleet-coordinator"
  cluster         = aws_ecs_cluster.fcvm_fleet.id
  task_definition = aws_ecs_task_definition.fcvm_fleet_coordinator.arn
  launch_type     = "FARGATE"
  # One task: the coordinator is the single authority for fleet state (fcvm#1136, "Coordinator"). Only with a standby
  # may a second one run beside it, for the length of a release: the lease lets one of them act.
  desired_count                      = local.fcvm_fleet_coordinator_running ? 1 : 0
  deployment_minimum_healthy_percent = local.fcvm_fleet_coordinator_lease == "standby" ? 100 : 0
  deployment_maximum_percent         = local.fcvm_fleet_coordinator_lease == "standby" ? 200 : 100

  network_configuration {
    # Only the DNS load balancer's two AZs (fcvm-fleet-dns.tf): a target in an AZ the load balancer does not enable is
    # unused even with cross-zone load balancing, which would leave the subzone without its server.
    subnets          = local.fcvm_fleet_dns_subnets
    security_groups  = [aws_security_group.fcvm_fleet_coordinator.id]
    assign_public_ip = true
  }

  # The DNS load balancer (fcvm-fleet-dns.tf) registers the task's address; its TCP health check replaces a task whose
  # server stops answering.
  load_balancer {
    target_group_arn = aws_lb_target_group.fcvm_fleet_dns.arn
    container_name   = "coordinator"
    container_port   = local.fcvm_fleet_dns_port
  }
  health_check_grace_period_seconds = 60

  tags = { Fleet = local.fcvm_fleet_stage.fleet }
}

output "fcvm_fleet_infra" {
  description = "The fcvm fleet's buckets, cluster and whether hosts and the coordinator are on (fcvm-fleet.tf)"
  value = {
    asset_bucket       = aws_s3_bucket.fcvm_fleet_assets.bucket
    state_bucket       = aws_s3_bucket.fcvm_fleet_coordinator_state.bucket
    cluster            = aws_ecs_cluster.fcvm_fleet.name
    coordinator_repo   = aws_ecr_repository.fcvm_fleet_coordinator.repository_url
    host_templates     = local.fcvm_fleet_host_templates
    renders_templates  = local.fcvm_fleet_renders_templates
    starts_templates   = local.fcvm_fleet_starts_templates
    on_demand_max      = local.fcvm_fleet_on_demand_max
    coordinator_on     = local.fcvm_fleet_coordinator_running
    tile_template_arns = local.fcvm_fleet_tile_template_arns
  }
}
