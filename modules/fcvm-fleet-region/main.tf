# modules/fcvm-fleet-region
#
# One region of fcvm's GPU VM wall (fcvm-fleet.tf; design ejc3/fcvm#1136, docs/fleet/ARCHITECTURE.md), inside the fcvm-fleet
# member account (fcvm-fleet-account.tf): the network and the GPU host and EC2 comparison tile launch templates.
#
# - Network: a VPC with an Amazon-provided IPv6 /56, one public subnet per AZ (IPv4 /20 and IPv6 /64), an internet gateway,
#   and one security group that admits TCP 443 from anywhere and nothing else. No SSH: hosts are reached with SSM Session
#   Manager.
# - GPU hosts: a launch template per architecture (x86_64 for g4dn.metal, arm64 for g5g.metal). No group: the coordinator
#   launches and terminates the hosts itself from these templates (fcvm fleet coord --host-template, --host-subnet,
#   ejc3/fcvm#1257): spot first with EC2 Fleet (CreateFleet, type instant, over every template and host subnet, price-capacity-
#   optimized), and on demand in the same pass when spot is refused for capacity, at most local.fcvm_fleet_on_demand_max
#   on-demand hosts across the fleet; every host is terminated while the fleet sleeps. This replaced a spot auto scaling
#   group and an on-demand one whose desired capacity the coordinator set: Auto Scaling took 6 to 14 s to start a launch
#   after a raise and about 10 s more to record a refused spot launch. The primary interface asks for a delegated IPv6 /80
#   (Ipv6PrefixCount = 1) for the host's VMs and no single address: EC2 creates an interface with one of an address count
#   or a prefix count, never both (checked 2026-10-22). IMDSv2 with hop limit 1, so no VM or container on the host reaches
#   the metadata service.
# - GATE: the coordinator is given this region's host templates (output host_template_names) only while var.hosts_enabled
#   and at least one architecture has an AMI; only types whose architecture has an AMI get a template.
# - Host AZs: hosts launch only in the subnets of AZs that offer a host type (output host_subnet_ids). us-east-1e has no
#   g4dn.metal, and a spot launch there failed with InvalidFleetConfiguration (2026-10-24).
# - EC2 tiles: a launch template per architecture (g4dn.xlarge, g5g.xlarge) with one IPv6 address; no group, since the
#   coordinator launches and terminates tiles itself (its task role is limited to these templates).
# - Renders hosts (optional, off by default): a second host class for the "One VM per page" mode, a CPU-only arm64 metal
#   host (var.renders_instance_type) of its own, so the mode's VMs have a whole host's cores and its vCPUs count against
#   the Standard quotas (fcvm-fleet-account.tf), not the G quota the GPU hosts share. It exists only where var.renders_amis
#   names an arm64 image (the renders image's own pointer, /fcvm-fleet/ami-release-renders): a launch template
#   <prefix>-renders-arm64 with an instance profile (var.renders_profile_name) and a security group (443 only, both
#   families) of its own, the GPU host's public IPv4 address, delegated IPv6 /80 and IMDSv2 hop limit, its own user data
#   (the image's fcvm-fleet-renders-agent.service, started with var.renders_agent_args in agent.env), and
#   Purpose = fcvm-fleet-renders on its instances, so the coordinator finds, counts, meters and terminates this class
#   apart from the GPU hosts. The coordinator launches it as it launches a GPU host (outputs renders_template_names,
#   renders_subnet_ids). Its template is not in output image_templates, the pair's: the image publisher's renders
#   track moves it onto each renders release (output renders_image_templates), and Terraform reads the same pointer.
# - Starts host (optional, off by default): a third host class, one 192-vCPU arm64 metal host (var.starts_instance_type)
#   that runs only the Starts demo, while someone watches it. It boots the renders image in its Starts role, so it exists
#   only where the renders class does and var.starts_enabled says that image has the role. A launch template
#   <prefix>-starts-arm64-<family> like the renders one, with the same image, profile and agent arguments, and a security
#   group of its own (443 only, both families). Its user data writes starts-agent.env and starts the image's fcvm-fleet-starts-agent.service, and its instances are tagged
#   Purpose = fcvm-fleet-starts. The coordinator launches it on spot only (outputs starts_template_names,
#   starts_subnet_ids), and the renders track moves it onto each release with the renders template.
# - Stack: every template, and every instance and spot request one launches, is tagged Fleet = var.fleet. A stack's
#   coordinator may act only on instances and spot requests that carry its own Fleet tag (fcvm-fleet.tf,
#   aws_iam_policy.fcvm_fleet_stack_scope). The network's names and security groups carry var.name_prefix too, so a second
#   stack's instance of this module (fcvm-fleet-prod.tf) gets its own VPC beside staging's in the same region. For the
#   staging prefix, fcvm-fleet, every name renders as it did before the prefix existed.

terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

variable "fleet" {
  description = "The fleet stack these templates launch for: the Fleet tag on every instance, spot request and template, which scopes the stack's coordinator (fcvm-fleet.tf, local.fcvm_fleet_stacks)"
  type        = string
}

variable "name_prefix" {
  description = "The stack's name prefix: its launch templates are <prefix>-host-<arch>, <prefix>-tile-<arch>, <prefix>-tile-on-demand-<arch> and <prefix>-tile-pool-<arch>"
  type        = string
}

variable "cidr_block" {
  description = "The region's VPC /16; one /20 per AZ is carved from it in AZ order"
  type        = string
}

variable "gpu_amis" {
  description = "The fleet host AMI per architecture in this region (x86_64, arm64); an empty value leaves that type out"
  type        = map(string)
}

variable "ip_options_bootstrap" {
  description = "Reviewed IPv4 TCP-options guard installer; no credentials"
  type        = string
}

variable "ip_options_guard_sha256" {
  description = "The canonical reviewed guard helper digest required on every admitted fleet AMI"
  type        = string
}

variable "ami_release_parameter_version" {
  description = "Ephemeral version from the stack's release guard; only launch templates await it"
  type        = number
  ephemeral   = true
  default     = null
}

variable "ami_release_guarded" {
  description = "Require published images to have passed fleet validation"
  type        = bool
  default     = false
}

variable "alert_topic" {
  description = "Create the fcvm-fleet-alerts topic and its email subscription here; only staging's regions have one"
  type        = bool
  default     = true
}

variable "tile_tls_secret" {
  description = "The certificate secret tiles read (FLEET_TLS_SECRET of fcvm-fleet-tls.service); empty keeps the tile AMI's default, fcvm-fleet/tls-wildcard"
  type        = string
  default     = ""

  validation {
    condition     = can(regex("^[A-Za-z0-9/_+=.@-]*$", var.tile_tls_secret))
    error_message = "tile_tls_secret must be a plain Secrets Manager secret name."
  }
}

variable "tile_amis" {
  description = "The EC2 tile AMI per architecture in this region (x86_64, arm64); an empty value skips that template"
  type        = map(string)
}

variable "hosts_enabled" {
  description = "Give the coordinator this region's host templates (fcvm-fleet.tf's local.fcvm_fleet_hosts_enabled)"
  type        = bool
}

variable "alert_email" {
  description = "The existing fleet-alerts subscriber; preserve the topic and confirmed subscription when groups go away"
  type        = string
}

variable "host_log_group" {
  description = "The CloudWatch log group a host ships its boot journal and cloud-init output to (fcvm fleet/ami/host/log-ship.py, FLEET_LOG_GROUP in /etc/fcvm-fleet/log.env); empty ships nothing"
  type        = string
  default     = ""
}

variable "host_log_region" {
  description = "The region of host_log_group (FLEET_LOG_REGION)"
  type        = string
  default     = ""
}

variable "host_agent_args" {
  description = "The host agent's arguments (fcvm fleet agent, FLEET_AGENT_ARGS in /etc/fcvm-fleet/agent.env); empty leaves the agent off"
  type        = string
  default     = ""
}

variable "renders_amis" {
  description = "The renders host AMI per architecture in this region (arm64 only); empty leaves the class out: no template, no outputs"
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for arch, ami in var.renders_amis : arch == "arm64" && (ami == "" || can(regex("^ami-[0-9a-f]{17}$", ami)))])
    error_message = "renders_amis takes an arm64 key only, holding an exact EC2 AMI ID or an empty string."
  }
}

variable "renders_agent_args" {
  description = "The renders host agent's arguments (fcvm fleet agent, FLEET_AGENT_ARGS in /etc/fcvm-fleet/agent.env); empty leaves the agent off"
  type        = string
  default     = ""

  # The boot script writes the value inside single quotes.
  validation {
    condition     = can(regex("^[A-Za-z0-9 ._:/=,@+-]*$", var.renders_agent_args))
    error_message = "renders_agent_args must be plain space-separated arguments (letters, digits and . _ : / = , @ + -)."
  }
}

variable "renders_ingress_open" {
  description = "Admit TCP 443 from anywhere to the renders hosts; false leaves their security group with no inbound rule"
  type        = bool
  default     = false
}

variable "renders_profile_name" {
  description = "The renders host's instance profile; only its template uses it"
  type        = string
  default     = null
}

variable "renders_release_parameter_version" {
  description = "Ephemeral version from the renders pointer's guard; only the renders template awaits it"
  type        = number
  ephemeral   = true
  default     = null
}

variable "renders_instance_type" {
  description = "The renders host's instance type: arm64 metal without a GPU"
  type        = string
  default     = "m8gd.metal-24xl"
}

variable "starts_enabled" {
  description = "Create the Starts host class: true only when the renders image in renders_amis has the Starts role"
  type        = bool
  default     = false
}

variable "starts_instance_type" {
  description = "The Starts host's instance type: arm64 metal without a GPU"
  type        = string
  default     = "c9gd.metal-48xl"
}

variable "potato_host_amis" {
  description = "Exact reviewed host AMIs that include the potato player image; empty disables potato mode."
  type        = set(string)
  default     = []

  validation {
    condition     = alltrue([for ami in var.potato_host_amis : can(regex("^ami-[0-9a-f]{17}$", ami))])
    error_message = "Each potato_host_amis entry must be an exact EC2 AMI ID."
  }
}

variable "windows_host_amis" {
  description = "Exact reviewed host AMIs that include Windows mode's image and bridge; their hosts run four Windows sandboxes."
  type        = set(string)
  default     = []

  validation {
    condition     = alltrue([for ami in var.windows_host_amis : can(regex("^ami-[0-9a-f]{17}$", ami))])
    error_message = "Each windows_host_amis entry must be an exact EC2 AMI ID."
  }
}

variable "minecraft_host_amis" {
  description = "Exact reviewed host AMIs whose fcvm has Minecraft mode and the tile image; their hosts run minecraft_count servers, or fewer when the image's minecraft.env says its agent runs fewer (4 without the line)."
  type        = set(string)
  default     = []

  validation {
    condition     = alltrue([for ami in var.minecraft_host_amis : can(regex("^ami-[0-9a-f]{17}$", ami))])
    error_message = "Each minecraft_host_amis entry must be an exact EC2 AMI ID."
  }
}

# Only Virginia opts in. The configured /128 is for the external proof.
variable "minecraft_java_access" {
  description = "Exact reviewed IPv6 Java host AMI and permitted IPv6 source; null leaves the region closed."
  type = object({
    host_amis   = list(string)
    source_cidr = string
    gpu_slots   = number
  })
  default = null

  validation {
    condition = var.minecraft_java_access == null ? true : (
      length(var.minecraft_java_access.host_amis) > 0 &&
      alltrue([for ami in var.minecraft_java_access.host_amis : can(regex("^ami-[a-f0-9]{17}$", ami))]) &&
      (var.minecraft_java_access.source_cidr == "::/0" ||
        (strcontains(var.minecraft_java_access.source_cidr, ":") &&
          endswith(var.minecraft_java_access.source_cidr, "/128") &&
      can(cidrhost(var.minecraft_java_access.source_cidr, 0))))
    )
    error_message = "Minecraft Java needs exact AMI IDs and only IPv6 /128 proof sources or ::/0."
  }
}

variable "slot_tls_ports" {
  description = "The GPU host ports the security group admits for IPv4 viewers beside 443: the published ranges of ejc3/fcvm fleet/published-ports.json (GPU slots, then Windows sandboxes) and its retired ones (fcvm fleet agent --tls-publish-base)"
  type        = object({ from = number, to = number })
}

variable "windows_count" {
  description = "Windows sandboxes on a host booted from one of windows_host_amis (--windows); their TLS ports follow the GPU slots'."
  type        = number
}

variable "minecraft_count" {
  description = "The most Minecraft servers a host runs (--minecraft); a host runs fewer when its image's minecraft.env says its agent runs fewer (MINECRAFT_SERVERS_MAX, 4 without the line). Their IPv4 listeners are host-local, behind the host's front on 443 (ejc3/fcvm#2119)."
  type        = number
}

variable "host_profile_name" {
  type = string
}

variable "tile_profile_name" {
  type = string
}

variable "flow_log_destination" {
  description = "S3 ARN (bucket/prefix) the VPC flow log is delivered to"
  type        = string
}

# The bucket policy that lets VPC flow logs write there: the flow log waits for it through this value, not through a
# module-level depends_on, which would defer the module's data sources (the AZ list) to apply time.
variable "flow_log_bucket_policy_id" {
  description = "Id of the flow-log bucket's policy; the flow log is created after it"
  type        = string
}

data "aws_region" "current" {}

# A public listener may resume before cloud-init. Admit only images with the
# persistent reviewed guard, including every nonempty caller-supplied override.
data "aws_ami" "guarded" {
  for_each = toset(compact(concat(values(var.gpu_amis), values(var.tile_amis), values(var.renders_amis))))
  owners   = ["self"]
  filter {
    name   = "image-id"
    values = [each.value]
  }
  filter {
    name   = "is-public"
    values = ["false"]
  }
  filter {
    name   = "state"
    values = ["available"]
  }
  filter {
    name   = "tag:GuardHelperSHA256"
    values = [var.ip_options_guard_sha256]
  }
  dynamic "filter" {
    for_each = var.ami_release_guarded ? [true] : []
    content {
      name   = "tag:FleetImageValidated"
      values = ["true"]
    }
  }
}

data "aws_availability_zones" "available" {
  state = "available"
  filter {
    name   = "opt-in-status"
    values = ["opt-in-not-required"]
  }
}

data "aws_ec2_instance_type_offerings" "host" {
  for_each      = toset(local.host_archs)
  location_type = "availability-zone"
  filter {
    name   = "instance-type"
    values = [local.host_types[each.key]]
  }
}

data "aws_ec2_instance_type_offerings" "renders" {
  for_each      = toset(local.renders_archs)
  location_type = "availability-zone"
  filter {
    name   = "instance-type"
    values = [local.renders_types[each.key]]
  }
}

data "aws_ec2_instance_type_offerings" "starts" {
  for_each      = toset(local.starts_archs)
  location_type = "availability-zone"
  filter {
    name   = "instance-type"
    values = [var.starts_instance_type]
  }
}

locals {
  region = data.aws_region.current.region
  azs    = sort(data.aws_availability_zones.available.names)
  # Architecture => the metal GPU type and the one-GPU tile type of that architecture.
  host_types = { x86_64 = "g4dn.metal", arm64 = "g5g.metal" }
  tile_types = { x86_64 = "g4dn.xlarge", arm64 = "g5g.xlarge" }
  host_archs = [for a in sort(keys(local.host_types)) : a if try(var.gpu_amis[a], "") != ""]
  tile_archs = [for a in sort(keys(local.tile_types)) : a if try(var.tile_amis[a], "") != ""]
  # The AZs that offer a host type of an architecture with an AMI, and their subnets: hosts launch there only.
  host_azs     = sort(distinct(flatten([for o in data.aws_ec2_instance_type_offerings.host : o.locations])))
  host_subnets = [for az in local.host_azs : aws_subnet.public[az].id if contains(local.azs, az)]
  # Whether the coordinator launches hosts here: enabled and an AMI exists.
  hosts_on = var.hosts_enabled && length(local.host_archs) > 0
  # The renders class: one arm64 type, a template only where its AMI exists, launched only in the subnets of the AZs
  # that offer the type, and handed to the coordinator behind the same gate as the GPU hosts.
  renders_types   = { arm64 = var.renders_instance_type }
  renders_archs   = [for a in sort(keys(local.renders_types)) : a if try(var.renders_amis[a], "") != ""]
  renders_azs     = sort(distinct(flatten([for o in data.aws_ec2_instance_type_offerings.renders : o.locations])))
  renders_subnets = [for az in local.renders_azs : aws_subnet.public[az].id if contains(local.azs, az)]
  renders_on      = var.hosts_enabled && length(local.renders_archs) > 0
  # The Starts class: the renders image again, in the subnets of the AZs that offer its own type, behind the same gate.
  starts_archs   = var.starts_enabled ? local.renders_archs : []
  starts_azs     = sort(distinct(flatten([for o in data.aws_ec2_instance_type_offerings.starts : o.locations])))
  starts_subnets = [for az in local.starts_azs : aws_subnet.public[az].id if contains(local.azs, az)]
  starts_on      = var.hosts_enabled && length(local.starts_archs) > 0
  # The subnet a tile launches in when the launch names none. The coordinator names each fleet subnet in turn
  # (FLEET_EC2_SUBNETS, fcvm-fleet.tf); an image older than that launches from the template alone, and an interface
  # without a subnet lands in the default VPC, where the fleet's security group does not exist and the task role may
  # not launch (an EC2 tile's RunInstances was refused on the default subnet, 2026-10-24). The first AZ, in name order.
  tile_az = local.azs[0]
  # The tile's root volume, gp3 at 1000 MiB/s and 4000 IOPS instead of the default 125 MiB/s and 3000. A first boot reads
  # about 500 MiB of it (every block of a volume made from an AMI is fetched from S3 on first read). The size stays the
  # AMI's 32 GiB.
  tile_root_volume = { type = "gp3", throughput = 1000, iops = 4000 }
  # The AMI carries the agent as a systemd unit, installed disabled and conditional on /etc/fcvm-fleet/agent.env (fcvm
  # fleet/ami/host/fcvm-fleet-agent.service; its arguments are fcvm fleet/PROTOCOL.md, "Agent", "Running it"). Boot writes
  # that file and starts the unit without waiting for it: the unit itself waits for the GPUs on vfio-pci and the store.
  user_data = base64encode(<<-EOT
    #!/bin/bash
    set -eu
    ${var.ip_options_bootstrap}
    echo "fcvm-fleet host booted $(date -u +%FT%TZ)" > /var/log/fcvm-fleet-boot.log
    %{if var.host_log_group != ""~}
    # First, so a boot that fails later still ships its journal and this script's output (ejc3/fcvm
    # fleet/ami/host/fcvm-fleet-log-ship.service). An image from before that unit has none to start.
    install -d -m 0755 /etc/fcvm-fleet
    printf 'FLEET_LOG_GROUP=%s\nFLEET_LOG_REGION=%s\n' '${var.host_log_group}' '${var.host_log_region}' > /etc/fcvm-fleet/log.env
    if [ -e /etc/systemd/system/fcvm-fleet-log-ship.service ]; then systemctl start --no-block fcvm-fleet-log-ship.service; fi
    %{endif~}
    %{if var.host_agent_args != ""~}
    install -d -m 0755 /etc/fcvm-fleet
    %{if var.minecraft_java_access != null~}
    install -d -m 0755 /usr/local/libexec /etc/systemd/system/fcvm-fleet-agent.service.d
    install -m 0755 /dev/null /usr/local/libexec/fcvm-minecraft-java-guard
    # Compress only the embedded helper to leave room under EC2's 16 KiB
    # user-data cap while keeping the outer bash bootstrap unchanged.
    (set -o pipefail
      printf '%s' '${base64gzip(file("${path.module}/minecraft-java-guard.sh"))}' | /usr/bin/base64 -d | /usr/bin/gzip -d
    ) > /usr/local/libexec/fcvm-minecraft-java-guard
    # Closed before every agent start. Opened by its own unit once the agent (the one owner of
    # the FCVM-MC-JOIN rules) has installed them and the guard has read them back live.
    cat > /etc/systemd/system/fcvm-fleet-agent.service.d/30-minecraft-java-guard.conf <<'MINECRAFT_UNIT'
    [Service]
    ExecStartPre=/usr/local/libexec/fcvm-minecraft-java-guard close
    ExecStartPost=/bin/systemctl --no-block restart fcvm-minecraft-java-open.service
    MINECRAFT_UNIT
    cat > /etc/systemd/system/fcvm-minecraft-java-open.service <<'MINECRAFT_OPEN'
    [Unit]
    Description=Open Minecraft Java joins once the agent's join limits are live
    After=fcvm-fleet-agent.service
    PartOf=fcvm-fleet-agent.service
    [Service]
    Type=oneshot
    EnvironmentFile=/etc/fcvm-fleet/agent.env
    EnvironmentFile=-/etc/fcvm-fleet/windows.env
    TimeoutStartSec=420
    ExecStart=/usr/local/libexec/fcvm-minecraft-java-guard open ${join(",", var.minecraft_java_access.host_amis)} ${var.minecraft_java_access.gpu_slots} ${var.windows_count} ${var.minecraft_count}
    MINECRAFT_OPEN
    systemctl daemon-reload
    %{endif~}
    agent_args='${var.host_agent_args}'
    mc=$( { /usr/bin/sed -n 's/^MINECRAFT_SERVERS_MAX=\([1-9][0-9]\{0,3\}\)$/\1/p' /etc/fcvm-fleet/minecraft.env 2>/dev/null || :; } | /usr/bin/tail -n 1)
    mc=$${mc:-4}; [ "$mc" -le ${var.minecraft_count} ] || mc=${var.minecraft_count}
    %{if length(var.potato_host_amis) > 0~}
    # The publisher changes ImageId without changing user data. Check the
    # actual boot image so publishing or rolling back cannot break older agents.
    set +x
    imds=http://169.254.169.254/latest
    if token=$(/usr/bin/curl --noproxy '*' -fs --max-time 2 -X PUT \
        -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' "$imds/api/token") && [ -n "$token" ] &&
      boot_ami=$(printf 'X-aws-ec2-metadata-token: %s\n' "$token" |
        /usr/bin/curl --noproxy '*' -fs --max-time 2 -H @- "$imds/meta-data/ami-id"); then
      case "$boot_ami" in
        ${join("|", sort(tolist(var.potato_host_amis)))}) agent_args="$agent_args --potato-players 96" ;;
      esac
      %{if length(var.windows_host_amis) > 0~}
      # An agent from an older image has no --windows and would refuse it.
      case "$boot_ami" in
        ${join("|", sort(tolist(var.windows_host_amis)))}) agent_args="$agent_args --windows ${var.windows_count}" ;;
      esac
      %{endif~}
      %{if length(var.minecraft_host_amis) > 0~}
      # An agent from an older image has no --minecraft and would refuse it.
      case "$boot_ami" in
        ${join("|", sort(tolist(var.minecraft_host_amis)))}) agent_args="$agent_args --minecraft $mc" ;;
      esac
      %{endif~}
    fi
    unset token boot_ami
    %{endif~}
    %{~if var.ami_release_guarded~}
    # The factory publisher can change ImageId while retaining this bootstrap.
    # An unlisted image can run a mode only if it has both that mode's image in
    # root's Podman store and the flag in its installed agent. Windows needs more
    # than its assets, whose presence does not prove /still is safe: the line the
    # image's build writes into windows.env only when its bridge refuses /still on
    # the public ports (ejc3/fcvm#1839, fleet/ami/host/build.sh). An image from
    # before that cannot carry it.
    have_mode_artifact() {
      case " $agent_args " in *" $1 "*|*" $1="*) return 1 ;; esac
      /usr/bin/timeout -k 1 10 /usr/bin/podman image exists "$2" 2>/dev/null
    }
    potato_present=false
    minecraft_present=false
    windows_present=false
    if have_mode_artifact --potato-players localhost/fcvm-potato:fleet; then potato_present=true; fi
    if have_mode_artifact --minecraft localhost/fcvm-minecraft:fleet; then minecraft_present=true; fi
    case " $agent_args " in
      *" --windows "*|*" --windows="*) ;;
      *) if /usr/bin/grep -qx 'WINDOWS_BRIDGE_STILL=refused' /etc/fcvm-fleet/windows.env 2>/dev/null; then windows_present=true; fi ;;
    esac
    if { "$potato_present" || "$minecraft_present" || "$windows_present"; } &&
      mode_help=$(/usr/bin/timeout -k 1 10 /usr/local/bin/fcvm fleet agent --help 2>/dev/null); then
      if "$potato_present" && grep -Eq -- '^[[:space:]]+--potato-players([[:space:]=]|$)' <<< "$mode_help"; then
        agent_args="$agent_args --potato-players 96"
      fi
      if "$minecraft_present" && grep -Eq -- '^[[:space:]]+--minecraft([[:space:]=]|$)' <<< "$mode_help"; then
        agent_args="$agent_args --minecraft $mc"
      fi
      if "$windows_present" && grep -Eq -- '^[[:space:]]+--windows([[:space:]=]|$)' <<< "$mode_help"; then
        agent_args="$agent_args --windows ${var.windows_count}"
      fi
    fi
    %{endif~}
    printf 'FLEET_AGENT_ARGS=%s\n' "$agent_args" > /etc/fcvm-fleet/agent.env
    systemctl enable fcvm-fleet-agent.service
    systemctl start --no-block fcvm-fleet-agent.service
    %{endif~}
  EOT
  )
  # A stack with its own certificate (fcvm-fleet-prod.tf) points the tile's certificate fetcher at it (ejc3/fcvm
  # fleet/ami/tile/fetch-cert.py reads FLEET_TLS_SECRET). The fetcher starts before cloud-init and retries every 5 s, and
  # the tile's role may read only its own stack's secret, so a fetch of the AMI's default fails until this drop-in
  # restarts it. Empty (staging) renders the user data byte for byte as before.
  tile_user_data = base64encode(<<-EOT
    #!/bin/bash
    set -eu
    ${var.ip_options_bootstrap}
    %{if var.tile_tls_secret != ""~}
    install -d -m 0755 /etc/systemd/system/fcvm-fleet-tls.service.d
    printf '[Service]\nEnvironment=FLEET_TLS_SECRET=%s\nExecStartPost=/usr/bin/systemctl --no-block start fcvm-fleet-nginx.service\n' '${var.tile_tls_secret}' > /etc/systemd/system/fcvm-fleet-tls.service.d/10-fleet-stack.conf
    systemctl daemon-reload
    systemctl restart --no-block fcvm-fleet-tls.service
    %{endif~}
  EOT
  )
  # The renders host boots with the GPU host's guard and none of its modes. The image's own unit,
  # fcvm-fleet-renders-agent.service (ejc3/fcvm fleet/ami/renders), runs `fcvm fleet agent $FLEET_AGENT_ARGS
  # $RENDERS_AGENT_ARGS $RENDERS_FRAME_ARGS` as ubuntu once /etc/fcvm-fleet/agent.env exists; the image writes the
  # other two into /etc/fcvm-fleet/renders.env at build, and that file, read after agent.env, sets RENDERS_FRAME_ARGS
  # itself. So the boot writes FLEET_AGENT_ARGS, the host's own arguments, and nothing else. The unit is enabled in the
  # image but skipped at a first boot whose user data has not run yet, so the boot starts it. A local of its own, so
  # local.user_data, whose digest the image publisher pins (output host_user_data_sha256), is not touched.
  renders_user_data = base64encode(<<-EOT
    #!/bin/bash
    set -eu
    ${var.ip_options_bootstrap}
    echo "fcvm-fleet renders host booted $(date -u +%FT%TZ)" > /var/log/fcvm-fleet-boot.log
    %{if var.renders_agent_args != ""~}
    install -d -m 0755 /etc/fcvm-fleet
    agent_args='${var.renders_agent_args}'
    printf 'FLEET_AGENT_ARGS=%s\n' "$agent_args" > /etc/fcvm-fleet/agent.env
    systemctl start --no-block fcvm-fleet-renders-agent.service
    %{endif~}
  EOT
  )
  # The Starts host boots the same image in its other role (ejc3/fcvm fleet/ami/README.md, "The Starts role"): the file
  # the boot writes chooses it. fcvm-fleet-starts-agent.service runs `fcvm fleet agent $FLEET_AGENT_ARGS
  # $STARTS_AGENT_ARGS` as root once starts-agent.env exists and agent.env does not. The image's starts.env gives the
  # second (--starts-only, the rate, the addresses), and the unit takes from the boot only the options that name the
  # stack, which are the renders host's.
  starts_user_data = base64encode(<<-EOT
    #!/bin/bash
    set -eu
    ${var.ip_options_bootstrap}
    echo "fcvm-fleet Starts host booted $(date -u +%FT%TZ)" > /var/log/fcvm-fleet-boot.log
    %{if var.renders_agent_args != ""~}
    install -d -m 0755 /etc/fcvm-fleet
    agent_args='${var.renders_agent_args}'
    printf 'FLEET_AGENT_ARGS=%s\n' "$agent_args" > /etc/fcvm-fleet/starts-agent.env
    systemctl start --no-block fcvm-fleet-starts-agent.service
    %{endif~}
  EOT
  )
}

# ------------------------------------------------------------------------------------------------ network
resource "aws_vpc" "this" {
  cidr_block                       = var.cidr_block
  assign_generated_ipv6_cidr_block = true
  enable_dns_support               = true
  enable_dns_hostnames             = true
  tags                             = { Name = "${var.name_prefix}-${local.region}" }
}

resource "aws_internet_gateway" "this" {
  vpc_id = aws_vpc.this.id
  tags   = { Name = "${var.name_prefix}-${local.region}" }
}

resource "aws_subnet" "public" {
  for_each                                       = { for i, az in local.azs : az => i }
  vpc_id                                         = aws_vpc.this.id
  availability_zone                              = each.key
  cidr_block                                     = cidrsubnet(var.cidr_block, 4, each.value)
  ipv6_cidr_block                                = cidrsubnet(aws_vpc.this.ipv6_cidr_block, 8, each.value)
  assign_ipv6_address_on_creation                = true
  map_public_ip_on_launch                        = true
  enable_resource_name_dns_aaaa_record_on_launch = true
  tags                                           = { Name = "${var.name_prefix}-${each.key}" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.this.id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.this.id
  }
  route {
    ipv6_cidr_block = "::/0"
    gateway_id      = aws_internet_gateway.this.id
  }
  tags = { Name = "${var.name_prefix}-${local.region}" }
}

resource "aws_route_table_association" "public" {
  for_each       = aws_subnet.public
  subnet_id      = each.value.id
  route_table_id = aws_route_table.public.id
}

# CVE-2026-98432: guarded AMIs must exist before public IPv4 can be restored.
# User data alone is too late for the first listener or a stopped-pool resume.
resource "aws_security_group" "fleet" {
  depends_on  = [data.aws_ami.guarded]
  name        = var.name_prefix
  description = "fcvm fleet hosts and tiles: TCP 443 in from anywhere, nothing else in"
  vpc_id      = aws_vpc.this.id

  ingress {
    description      = "HTTPS"
    from_port        = 443
    to_port          = 443
    protocol         = "tcp"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
  }

  ingress {
    description = "GPU slot renderer TLS over IPv4"
    from_port   = var.slot_tls_ports.from
    to_port     = var.slot_tls_ports.to
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  egress {
    description      = "All outbound"
    from_port        = 0
    to_port          = 0
    protocol         = "-1"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
  }

  tags = { Name = var.name_prefix }
}

# Host-only, never the shared HTTPS security group. The main Fleet group
# already supplies egress; there is no need for this extra group to grant it.
resource "aws_security_group" "minecraft_java" {
  count       = var.minecraft_java_access == null ? 0 : 1
  name        = "${var.name_prefix}-minecraft-java"
  description = "Fleet host IPv6 Minecraft Java joins"
  vpc_id      = aws_vpc.this.id
  tags        = { Name = "${var.name_prefix}-minecraft-java" }
}

resource "aws_vpc_security_group_ingress_rule" "minecraft_java" {
  count             = var.minecraft_java_access == null ? 0 : 1
  security_group_id = aws_security_group.minecraft_java[0].id
  description       = "IPv6 Minecraft Java joins"
  cidr_ipv6         = var.minecraft_java_access.source_cidr
  from_port         = 25565
  to_port           = 25565
  ip_protocol       = "tcp"
}

resource "aws_flow_log" "this" {
  vpc_id                   = aws_vpc.this.id
  traffic_type             = "ALL"
  log_destination_type     = "s3"
  log_destination          = var.flow_log_destination
  max_aggregation_interval = 600
  tags                     = { Name = "${var.name_prefix}-${local.region}-flow-log", BucketPolicy = var.flow_log_bucket_policy_id }
}

# ------------------------------------------------------------------------------------------------ GPU hosts
resource "aws_launch_template" "host" {
  depends_on             = [var.ami_release_parameter_version]
  update_default_version = true
  for_each               = toset(local.host_archs)
  name                   = "${var.name_prefix}-host-${each.key}"
  description            = "fcvm fleet GPU host, ${each.key} (${local.host_types[each.key]}): the fleet AMI, a delegated IPv6 /80, IMDSv2 hop 1"
  image_id               = var.gpu_amis[each.key]
  instance_type          = local.host_types[each.key]
  user_data              = local.user_data

  iam_instance_profile {
    name = var.host_profile_name
  }

  # The root volume is filled from the AMI's snapshot at 300 MiB/s (provisioned rate for volume
  # initialization, the most EBS offers) instead of block by block on first read. A host's first boot
  # reads its root volume throughout: on g4dn.metal from one AMI (ejc3/fcvm#1257, one boot each) the
  # store unit started 21.8 s after kernel start lazily loaded (7.6 ms per read) and 17.2 s at 300 MiB/s
  # (3.7 ms per read); the same first boot on a volume already read took 11.1 s. Fast Snapshot Restore
  # would reach that, at 0.75 USD per AZ-hour for each AZ a host can launch in. This is billed once per
  # launch per GiB of snapshot data: 0.0036 USD in the 201 to 300 MiB/s tier in us-east-1, about 0.12 USD
  # for the 32 GiB host AMI. The device is the Ubuntu AMI's root device.
  block_device_mappings {
    device_name = "/dev/sda1"
    ebs {
      volume_initialization_rate = 300
    }
  }

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  network_interfaces {
    device_index = 0
    # Every Virginia host gets the Java group; the boot guard opens 25565 only
    # on a listed image or one whose build says it carries the join limits.
    security_groups = concat([aws_security_group.fleet.id],
      each.key == "x86_64" && var.minecraft_java_access != null
      ? aws_security_group.minecraft_java[*].id : []
    )
    associate_public_ip_address = true
    ipv6_prefix_count           = 1
    delete_on_termination       = true
  }

  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "fcvm-fleet-host", Purpose = "fcvm-fleet-host", Fleet = var.fleet }
  }

  tags = { Name = "${var.name_prefix}-host-${each.key}", Fleet = var.fleet }

  lifecycle {
    ignore_changes = [description]

    # EC2 counts decoded bytes, not the base64 length or Unicode characters.
    precondition {
      condition     = length(local.user_data) * 3 / 4 - length(regex("=*$", local.user_data)) <= 16384
      error_message = "The Fleet host startup script exceeds EC2's 16 KiB user-data limit."
    }
  }
}

# ------------------------------------------------------------------------------------------------ renders hosts
# The renders host's own group: viewers reach its frame socket on 443 over both families (IPv4 through the agent's front
# on the host's own address, IPv6 at <prefix>::1, ejc3/fcvm fleet/PROTOCOL.md, "The frame socket"). Nothing else in:
# not the GPU slots' per-place IPv4 ports the fleet group admits, and not the renders frame socket's own IPv4 port
# behind the front. Only where the class exists.
#
# 443 is open only while var.renders_ingress_open, which the caller derives from the released image; else no rule in. One
# argument for both states: its empty list is what removes a rule, where a group with no ingress leaves the rules a live
# group has. As an argument it takes every attribute of a rule. The description stays: changing it replaces the group.
resource "aws_security_group" "renders" {
  depends_on  = [data.aws_ami.guarded, var.renders_release_parameter_version]
  count       = length(local.renders_archs) > 0 ? 1 : 0
  name        = "${var.name_prefix}-renders"
  description = "fcvm fleet renders hosts: TCP 443 in from anywhere, nothing else in"
  vpc_id      = aws_vpc.this.id

  ingress = [for port in(var.renders_ingress_open ? [443] : []) : {
    description      = "HTTPS"
    from_port        = port
    to_port          = port
    protocol         = "tcp"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
    prefix_list_ids  = []
    security_groups  = []
    self             = false
  }]

  egress {
    description      = "All outbound"
    from_port        = 0
    to_port          = 0
    protocol         = "-1"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
  }

  tags = { Name = "${var.name_prefix}-renders", Fleet = var.fleet }
}

# The GPU host's template without a GPU: its public IPv4 address, delegated IPv6 /80 and IMDSv2 hop limit, with the
# class's own profile and group. No Minecraft group. The root volume is the AMI's as it is (128 GiB at build): no
# initialization rate has been measured for this class. Its image is the renders pointer's, rechecked at apply time.
resource "aws_launch_template" "renders" {
  depends_on             = [var.renders_release_parameter_version]
  update_default_version = true
  for_each               = toset(local.renders_archs)
  name                   = "${var.name_prefix}-renders-${each.key}"
  description            = "fcvm fleet renders host, ${each.key} (${local.renders_types[each.key]}): CPU only, a delegated IPv6 /80, IMDSv2 hop 1"
  image_id               = var.renders_amis[each.key]
  instance_type          = local.renders_types[each.key]
  user_data              = local.renders_user_data

  iam_instance_profile {
    name = var.renders_profile_name
  }

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  network_interfaces {
    device_index                = 0
    security_groups             = [aws_security_group.renders[0].id]
    associate_public_ip_address = true
    ipv6_prefix_count           = 1
    delete_on_termination       = true
  }

  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "fcvm-fleet-renders", Purpose = "fcvm-fleet-renders", Fleet = var.fleet }
  }

  tags = { Name = "${var.name_prefix}-renders-${each.key}", Fleet = var.fleet }

  lifecycle {
    ignore_changes = [description]

    # EC2 counts decoded bytes, not the base64 length or Unicode characters.
    precondition {
      condition     = length(local.renders_user_data) * 3 / 4 - length(regex("=*$", local.renders_user_data)) <= 16384
      error_message = "The Fleet renders host startup script exceeds EC2's 16 KiB user-data limit."
    }
  }
}

# The Starts host's own group: viewers reach its board on 443 over both families (IPv6 at <prefix>::2000, IPv4 through the
# agent's front on the host's own address), and nothing else comes in: not the board's own IPv4 port behind the front.
# Every path there that gives content requires the coordinator's admission (ejc3/fcvm#2894), in every image this class can
# boot (fcvm-fleet-ami-release.tf, fcvm_active_renders_image_has_starts). Apart from the renders group, which is closed
# until its frame socket does the same.
resource "aws_security_group" "starts" {
  depends_on  = [data.aws_ami.guarded]
  count       = length(local.starts_archs) > 0 ? 1 : 0
  name        = "${var.name_prefix}-starts"
  description = "fcvm fleet Starts hosts: TCP 443 in from anywhere, nothing else in"
  vpc_id      = aws_vpc.this.id

  ingress {
    description      = "HTTPS"
    from_port        = 443
    to_port          = 443
    protocol         = "tcp"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
  }

  egress {
    description      = "All outbound"
    from_port        = 0
    to_port          = 0
    protocol         = "-1"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
  }

  tags = { Name = "${var.name_prefix}-starts", Fleet = var.fleet }
}

# The Starts host's template: the renders template with the class's own type, user data, group and Purpose. No market here: EC2
# Fleet takes it from the coordinator's request, and the coordinator's role refuses this template on demand
# (fcvm-fleet.tf, StartsTemplatesLaunchTaggedSpotOnly).
resource "aws_launch_template" "starts" {
  depends_on             = [var.renders_release_parameter_version]
  update_default_version = true
  for_each               = toset(local.starts_archs)
  name                   = "${var.name_prefix}-starts-${each.key}-${split(".", var.starts_instance_type)[0]}"
  description            = "fcvm fleet Starts host, ${each.key} (${var.starts_instance_type}): CPU only, a delegated IPv6 /80, IMDSv2 hop 1"
  image_id               = var.renders_amis[each.key]
  instance_type          = var.starts_instance_type
  user_data              = local.starts_user_data

  iam_instance_profile {
    name = var.renders_profile_name
  }

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  network_interfaces {
    device_index                = 0
    security_groups             = [aws_security_group.starts[0].id]
    associate_public_ip_address = true
    ipv6_prefix_count           = 1
    delete_on_termination       = true
  }

  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "fcvm-fleet-starts", Purpose = "fcvm-fleet-starts", Fleet = var.fleet }
  }

  tags = { Name = "${var.name_prefix}-starts-${each.key}-${split(".", var.starts_instance_type)[0]}", Fleet = var.fleet }

  lifecycle {
    ignore_changes = [description]

    # EC2 counts decoded bytes, not the base64 length or Unicode characters.
    precondition {
      condition     = length(local.starts_user_data) * 3 / 4 - length(regex("=*$", local.starts_user_data)) <= 16384
      error_message = "The Fleet Starts host startup script exceeds EC2's 16 KiB user-data limit."
    }
  }
}

# Preserve the existing topic and confirmed email subscription at their original Terraform addresses. The coordinator's
# accepted-launch alarm replaces the obsolete Auto Scaling metric; a narrowly scoped Lambda publishes here through SNS.
resource "aws_sns_topic" "alerts" {
  count = var.alert_topic && length(local.host_archs) > 0 ? 1 : 0
  name  = "fcvm-fleet-alerts"
}

data "aws_caller_identity" "current" {}

# The account's own principals (the default policy's grant) and AWS Budgets for this account's budgets: the fleet's
# daily budget and its spend backstop notify here (fcvm-fleet-budget.tf). Replacing the default policy needs both.
resource "aws_sns_topic_policy" "alerts" {
  count = length(aws_sns_topic.alerts)
  arn   = aws_sns_topic.alerts[0].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "AccountOwner"
        Effect    = "Allow"
        Principal = { AWS = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:root" }
        Action = [
          "SNS:GetTopicAttributes",
          "SNS:SetTopicAttributes",
          "SNS:AddPermission",
          "SNS:RemovePermission",
          "SNS:DeleteTopic",
          "SNS:Subscribe",
          "SNS:ListSubscriptionsByTopic",
          "SNS:Publish",
        ]
        Resource = aws_sns_topic.alerts[0].arn
      },
      {
        Sid       = "ThisAccountsBudgets"
        Effect    = "Allow"
        Principal = { Service = "budgets.amazonaws.com" }
        Action    = "SNS:Publish"
        Resource  = aws_sns_topic.alerts[0].arn
        Condition = {
          StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id }
          ArnLike      = { "aws:SourceArn" = "arn:aws:budgets::${data.aws_caller_identity.current.account_id}:*" }
        }
      },
    ]
  })
}

resource "aws_sns_topic_subscription" "alerts_email" {
  count     = length(aws_sns_topic.alerts)
  topic_arn = aws_sns_topic.alerts[0].arn
  protocol  = "email"
  endpoint  = var.alert_email
}

# ------------------------------------------------------------------------------------------------ EC2 tiles
resource "aws_launch_template" "tile" {
  depends_on             = [var.ami_release_parameter_version]
  update_default_version = true
  for_each               = toset(local.tile_archs)
  name                   = "${var.name_prefix}-tile-${each.key}"
  description            = "fcvm fleet EC2 comparison tile, ${each.key} (${local.tile_types[each.key]}): launched by the coordinator"
  image_id               = var.tile_amis[each.key]
  instance_type          = local.tile_types[each.key]
  user_data              = local.tile_user_data

  iam_instance_profile {
    name = var.tile_profile_name
  }

  instance_market_options {
    market_type = "spot"
    spot_options {
      spot_instance_type             = "one-time"
      instance_interruption_behavior = "terminate"
    }
  }

  block_device_mappings {
    device_name = "/dev/sda1"
    ebs {
      volume_type = local.tile_root_volume.type
      throughput  = local.tile_root_volume.throughput
      iops        = local.tile_root_volume.iops
    }
  }

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  network_interfaces {
    device_index                = 0
    security_groups             = [aws_security_group.fleet.id]
    associate_public_ip_address = true
    ipv6_address_count          = 1
    delete_on_termination       = true
    subnet_id                   = aws_subnet.public[local.tile_az].id
  }

  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "fcvm-fleet-tile", Purpose = "fcvm-fleet-tile", Fleet = var.fleet }
  }

  tags = { Name = "${var.name_prefix}-tile-${each.key}", Fleet = var.fleet }

  lifecycle {
    ignore_changes = [description]
  }
}

# The same tile on demand: the coordinator's fallback when EC2 has no spot capacity for a tile in any fleet region
# (fcvm fleet coord --ec2-on-demand-template fcvm-fleet-tile-on-demand-<arch>). Everything but the market is the spot
# template's.
resource "aws_launch_template" "tile_on_demand" {
  depends_on             = [var.ami_release_parameter_version]
  update_default_version = true
  for_each               = toset(local.tile_archs)
  name                   = "${var.name_prefix}-tile-on-demand-${each.key}"
  description            = "fcvm fleet EC2 comparison tile on demand, ${each.key} (${local.tile_types[each.key]}): the coordinator's fallback"
  image_id               = var.tile_amis[each.key]
  instance_type          = local.tile_types[each.key]
  user_data              = local.tile_user_data

  iam_instance_profile {
    name = var.tile_profile_name
  }

  block_device_mappings {
    device_name = "/dev/sda1"
    ebs {
      volume_type = local.tile_root_volume.type
      throughput  = local.tile_root_volume.throughput
      iops        = local.tile_root_volume.iops
    }
  }

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  network_interfaces {
    device_index                = 0
    security_groups             = [aws_security_group.fleet.id]
    associate_public_ip_address = true
    ipv6_address_count          = 1
    delete_on_termination       = true
    subnet_id                   = aws_subnet.public[local.tile_az].id
  }

  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "fcvm-fleet-tile", Purpose = "fcvm-fleet-tile", Fleet = var.fleet }
  }

  tags = { Name = "${var.name_prefix}-tile-on-demand-${each.key}", Fleet = var.fleet }

  lifecycle {
    ignore_changes = [description]
  }
}

# The tile the coordinator keeps a pool of (fcvm fleet coord --ec2-pool <n> --ec2-pool-template
# fcvm-fleet-tile-pool-<arch>, ejc3/fcvm#1273): persistent spot that stops on interruption, so the coordinator can stop a
# tile when the fleet sleeps and start it at the next wake (15.5 s to a first frame, against 81 to 84 s for a launch,
# g4dn.xlarge, 2026-10-25). The spot request is tagged too, so the coordinator's CancelSpotInstanceRequests (it cancels a
# persistent request before terminating its instance, or the request launches a replacement) is limited to tiles'.
# Everything else is the spot template's.
resource "aws_launch_template" "tile_pool" {
  depends_on             = [var.ami_release_parameter_version]
  update_default_version = true
  for_each               = toset(local.tile_archs)
  name                   = "${var.name_prefix}-tile-pool-${each.key}"
  description            = "fcvm fleet EC2 comparison tile, ${each.key} (${local.tile_types[each.key]}): persistent spot, stopped between wakes"
  image_id               = var.tile_amis[each.key]
  instance_type          = local.tile_types[each.key]
  user_data              = local.tile_user_data

  iam_instance_profile {
    name = var.tile_profile_name
  }

  instance_market_options {
    market_type = "spot"
    spot_options {
      spot_instance_type             = "persistent"
      instance_interruption_behavior = "stop"
    }
  }

  block_device_mappings {
    device_name = "/dev/sda1"
    ebs {
      volume_type = local.tile_root_volume.type
      throughput  = local.tile_root_volume.throughput
      iops        = local.tile_root_volume.iops
    }
  }

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  network_interfaces {
    device_index                = 0
    security_groups             = [aws_security_group.fleet.id]
    associate_public_ip_address = true
    ipv6_address_count          = 1
    delete_on_termination       = true
    subnet_id                   = aws_subnet.public[local.tile_az].id
  }

  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "fcvm-fleet-tile", Purpose = "fcvm-fleet-tile", Fleet = var.fleet }
  }

  tag_specifications {
    resource_type = "spot-instances-request"
    tags          = { Name = "fcvm-fleet-tile", Purpose = "fcvm-fleet-tile", Fleet = var.fleet }
  }

  tags = { Name = "${var.name_prefix}-tile-pool-${each.key}", Fleet = var.fleet }

  lifecycle {
    ignore_changes = [description]
  }
}

output "vpc_id" {
  value = aws_vpc.this.id
}

output "image_templates" {
  description = "Only these templates may receive validated software image releases"
  value = concat(
    [for arch, template in aws_launch_template.host : { region = local.region, id = template.id, kind = "host", arch = arch }],
    [for templates in [aws_launch_template.tile, aws_launch_template.tile_on_demand, aws_launch_template.tile_pool] :
      [for arch, template in templates : { region = local.region, id = template.id, kind = "tile", arch = arch }]
    ]...
  )
}

output "subnet_ids" {
  value = [for s in aws_subnet.public : s.id]
}

# The fleet subnet in each AZ (the image factory picks its builders' AZ by name).
output "subnet_ids_by_az" {
  value = { for az, s in aws_subnet.public : az => s.id }
}

output "security_group_id" {
  value = aws_security_group.fleet.id
}

# Both markets and the pool: the coordinator's RunInstances is limited to these templates.
output "tile_template_arns" {
  value = concat([for t in aws_launch_template.tile : t.arn], [for t in aws_launch_template.tile_on_demand : t.arn], [for t in aws_launch_template.tile_pool : t.arn])
}

# The coordinator's host launches (fcvm fleet coord --host-template <region>:<name>, --host-subnet <region>:<subnet>): the
# templates only while the gate is on, the subnets of the AZs that offer a host type.
output "host_template_names" {
  value = local.hosts_on ? [for a in local.host_archs : aws_launch_template.host[a].name] : []
}

output "host_user_data_sha256" {
  description = "SHA-256 of the exact base64-encoded launch template user data."
  value       = sha256(local.user_data)
}

output "host_minecraft_java_security_group_arns" {
  description = "Java ingress group ARN for the dedicated x86_64 host-template policy."
  value       = local.hosts_on && contains(local.host_archs, "x86_64") ? aws_security_group.minecraft_java[*].arn : []
}

output "host_minecraft_java_template_arn" {
  description = "Exact x86_64 host launch template used by the dedicated Java ingress policy."
  value       = var.minecraft_java_access != null ? try(aws_launch_template.host["x86_64"].arn, null) : null
}

output "host_subnet_ids" {
  value = local.host_subnets
}

# The coordinator's RunInstances (through CreateFleet) is limited to these templates and the host AMIs.
output "host_template_arns" {
  value = local.hosts_on ? [for t in aws_launch_template.host : t.arn] : []
}

output "alert_topic_arns" {
  description = "Existing fleet alert destinations, with their confirmed subscriptions retained"
  value       = aws_sns_topic.alerts[*].arn
  # A budget that names the topic must find the policy that lets it publish (fcvm-fleet-budget.tf).
  depends_on = [aws_sns_topic_policy.alerts]
}

output "host_types" {
  value = [for a in local.host_archs : local.host_types[a]]
}

# The renders class, as the coordinator is given it (FLEET_RENDERS_TEMPLATES, FLEET_RENDERS_SUBNETS) and as its task
# role is limited to it: empty unless the gate is on and the class has an AMI here.
output "renders_template_names" {
  value = local.renders_on ? [for a in local.renders_archs : aws_launch_template.renders[a].name] : []
}

output "renders_template_arns" {
  value = local.renders_on ? [for t in aws_launch_template.renders : t.arn] : []
}

output "renders_subnet_ids" {
  value = local.renders_subnets
}

# The renders class's own group, which a launch from its template references (the coordinator's role names it).
output "renders_security_group_ids" {
  value = [for g in aws_security_group.renders : g.id]
}

# The renders image's templates, the renders host's and the Starts host's, which the image publisher's renders track moves
# onto each renders release together (fcvm-fleet-ami-pipeline.tf, local.fcvm_ami_renders_templates), whether or not the
# coordinator is given them.
output "renders_image_templates" {
  value = concat(
    [for arch, template in aws_launch_template.renders : { region = local.region, id = template.id, kind = "renders", arch = arch }],
    [for arch, template in aws_launch_template.starts : { region = local.region, id = template.id, kind = "starts", arch = arch }],
  )
}

# The types those templates launch: what the coordinator's task role admits for this class.
output "renders_types" {
  value = local.renders_on ? [for a in local.renders_archs : local.renders_types[a]] : []
}

# The Starts class, as the coordinator is given it (FLEET_STARTS_TEMPLATES, FLEET_STARTS_SUBNETS) and as its task role is
# limited to it.
output "starts_template_names" {
  value = local.starts_on ? [for a in local.starts_archs : aws_launch_template.starts[a].name] : []
}

output "starts_template_arns" {
  value = local.starts_on ? [for t in aws_launch_template.starts : t.arn] : []
}

output "starts_subnet_ids" {
  value = local.starts_subnets
}

# The class's own group, which a launch from its template references (the coordinator's role names it).
output "starts_security_group_ids" {
  value = [for g in aws_security_group.starts : g.id]
}

output "starts_types" {
  value = local.starts_on ? [for a in local.starts_archs : var.starts_instance_type] : []
}
