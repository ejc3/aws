# Firecracker Development Instance
# ARM64 metal instance for Firecracker/KVM testing
# Cost: ~$1.36/hour for c6g.metal (stop when not in use!)
#
# IMPORTANT: NV2 nested virtualization requires a custom kernel with DSB patches.
# See CLAUDE.md for kernel rebuild instructions after adding new patches to fcvm.

variable "enable_firecracker_instance" {
  description = "Enable standalone Firecracker development instance"
  type        = bool
  default     = false # Retired in Phase 3 (#1628); fcvm-metal-arm runs in us-east-2 (ohio-dev.tf)
}

variable "firecracker_instance_type" {
  description = "Instance type for Firecracker dev"
  type        = string
  default     = "m8gd.metal-24xl" # Same-AZ Spot donor adopted with the original 800 GiB root.
}

variable "firecracker_volume_size" {
  description = "Root volume size in GiB; includes /home/ubuntu"
  type        = number
  default     = 1000
}

variable "firecracker_key_name" {
  description = "SSH key pair name"
  type        = string
  default     = "fcvm-ec2"
}

# AMI for ARM64 Ubuntu - hardcoded to match imported instance
variable "firecracker_ami" {
  description = "AMI ID for Firecracker instance"
  type        = string
  default     = "ami-0094253710d975cfa" # Ubuntu 24.04 ARM64 (2025-12-12)
}

# ---------------------------------------------------------------------------------
# Moving the box to another Availability Zone
#
# Spot capacity for c7gd.metal comes and goes per AZ. On 2026-09-13 us-west-1a refused every
# start while us-west-1c had capacity at a third of the price. The root disk is AZ-bound, so a
# move is an image of the stopped box and a new instance built from it in the target AZ:
#
#   1. stop the box
#   2. set firecracker_move_from_instance_id to its instance ID (terraform output
#      firecracker_dev_instance_id) and firecracker_availability_zone to the target
#   3. merge, then apply from a fresh worktree
#   4. once the new box checks out and a completed backup holds the disk as of the move (the new
#      root volume's first daily backup, or the old volume's if it ran after the stop), set
#      firecracker_move_from_instance_id back to "" and apply, which deletes the image
#
# The new instance is created before the old one is destroyed, so a launch refused for lack of
# capacity leaves the old box untouched. The Elastic IP, security group and IAM follow, and the
# SSH host keys come across in the image and are kept (local.firecracker_user_data). The old
# root volume survives termination (delete_on_termination = false) as a rollback copy; delete it
# once the new box checks out. A target AZ needs a subnet in local.subnet_ids_by_az (main.tf).
#
# Step 4 matters: while the variable is set, any later replacement of the instance boots from
# that dated image and quietly rolls the disk back to the day of the move.
# ---------------------------------------------------------------------------------
variable "firecracker_availability_zone" {
  description = "AZ for fcvm-metal-arm; must be a key of local.subnet_ids_by_az"
  type        = string
  default     = "us-west-1a"

  validation {
    condition     = contains(["us-west-1a", "us-west-1c"], var.firecracker_availability_zone)
    error_message = "fcvm-metal-arm can only be placed in an AZ that has a subnet: us-west-1a or us-west-1c."
  }
}

variable "firecracker_move_from_instance_id" {
  description = "Instance whose root disk the box is built from after a move; empty boots var.firecracker_ami"
  type        = string
  default     = ""
}

# Security group for Firecracker dev instance (retained while jumpbox.tf and retired ENIs reference [0])
resource "aws_security_group" "firecracker_dev" {
  count       = 1
  name_prefix = "${var.project_name}-firecracker-dev-sg-"
  description = "Security group for Firecracker development instance"
  vpc_id      = local.vpc_id

  lifecycle {
    create_before_destroy = true
  }

  # Closed to the public internet: currently attached to jumpbox (jumpbox.tf) and retired
  # us-west-1 ENIs only. Reached from the owner's devices through jumpbox's cloudflared-admin
  # tunnel (per-app-admin-vpn.tf, hairpinning via jumpbox's own EIP) or from jumpbox-2 directly.
  # Never from dev boxes. SSM Session Manager remains break-glass.
  dynamic "ingress" {
    for_each = length(concat(aws_eip.jumpbox[*].public_ip, aws_eip.jumpbox_2[*].public_ip)) > 0 ? [1] : []
    content {
      from_port = 22
      to_port   = 22
      protocol  = "tcp"
      cidr_blocks = [for ip in concat(
        aws_eip.jumpbox[*].public_ip,
        aws_eip.jumpbox_2[*].public_ip,
      ) : "${ip}/32"]
      description = "SSH from jumpboxes (including Cloudflare tunnel)"
    }
  }

  dynamic "ingress" {
    for_each = length(concat(aws_eip.jumpbox[*].public_ip, aws_eip.jumpbox_2[*].public_ip)) > 0 ? [1] : []
    content {
      from_port = 2022
      to_port   = 2022
      protocol  = "tcp"
      cidr_blocks = [for ip in concat(
        aws_eip.jumpbox[*].public_ip,
        aws_eip.jumpbox_2[*].public_ip,
      ) : "${ip}/32"]
      description = "Eternal Terminal from jumpboxes (including Cloudflare tunnel)"
    }
  }

  # All outbound traffic for package installs, etc.
  egress {
    from_port        = 0
    to_port          = 0
    protocol         = "-1"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
  }

  tags = {
    Name = "${var.project_name}-firecracker-dev-sg"
  }
}

locals {
  firecracker_retired_primary_eni_ids = {
    first  = "eni-0c56d49bcd6502d3f"
    second = "eni-0fae2a9b8eb55d043"
  }
}

# Network interface with IPv6 /64 prefix for routed mode VMs
resource "aws_network_interface" "firecracker_dev" {
  count             = var.enable_firecracker_instance ? 1 : 0
  subnet_id         = local.subnet_ids_by_az[var.firecracker_availability_zone]
  security_groups   = [aws_security_group.firecracker_dev[0].id]
  ipv6_prefix_count = 1
  # One secondary private IPv4 address, which held the second public address during the switch-over.
  # Nothing public maps to it now; it and its State Manager association are removed in a follow-up.
  private_ips_count = 1

  # The host also gets its own IPv6 address, not just the /80 its VMs route, but CreateNetworkInterface
  # takes only one of the four IPv6 parameters (address count, addresses, prefix count, prefixes), so
  # ipv6_address_count here fails every create (2026-10-06, the move to r8gd). The address is assigned
  # right after the ENI exists by terraform_data.firecracker_dev_host_ipv6 below.

  tags = {
    Name = "fcvm-metal-arm-eni"
  }

  lifecycle {
    create_before_destroy = true
    # prevent_destroy moved to aws_network_interface.firecracker_dev_ohio (ohio-dev.tf) in Phase 3 (#1628).
  }
}

# Retain the former primary interface (including its IPv6 prefix and private
# addresses) through the recovery. Importing the exact ENI also prevents this
# address from creating a look-alike if its state binding is missing.
import {
  to = aws_network_interface.firecracker_dev_retired
  id = local.firecracker_retired_primary_eni_ids.first
}

resource "aws_network_interface" "firecracker_dev_retired" {
  subnet_id         = local.subnet_ids_by_az["us-west-1a"]
  security_groups   = [aws_security_group.firecracker_dev[0].id]
  ipv6_prefix_count = 1
  private_ips_count = 1
  tags              = { Name = "fcvm-metal-arm-retired-eni" }

  lifecycle {
    prevent_destroy = true

    precondition {
      condition     = !var.enable_firecracker_recovery_donor
      error_message = "Move the verified donor into the canonical state addresses before planning adoption with staging disabled."
    }

    postcondition {
      condition     = self.id == local.firecracker_retired_primary_eni_ids.first
      error_message = "The retired FCVM ARM interface must be the original retained ENI."
    }
  }
}

# Keep the primary interface from the previous donor independently of the
# first retained interface. This address can only adopt the existing interface.
import {
  to = aws_network_interface.firecracker_dev_retired_second
  id = local.firecracker_retired_primary_eni_ids.second
}

resource "aws_network_interface" "firecracker_dev_retired_second" {
  subnet_id         = local.subnet_ids_by_az["us-west-1a"]
  security_groups   = [aws_security_group.firecracker_dev[0].id]
  ipv6_prefix_count = 1
  private_ips_count = 1
  tags              = { Name = "fcvm-metal-arm-retired-eni-second" }

  lifecycle {
    prevent_destroy = true

    postcondition {
      condition     = self.id == local.firecracker_retired_primary_eni_ids.second
      error_message = "The second retired FCVM ARM interface must be the previous canonical ENI."
    }
  }
}

# The host's own IPv6 address (see the ENI above). cloud-init only turns on DHCPv6 for an interface that
# had an address at the first boot, so the instance waits for this. Idempotent: it assigns one only when
# the ENI has none, and runs again only for a new ENI.
resource "terraform_data" "firecracker_dev_host_ipv6" {
  count            = var.enable_firecracker_instance ? 1 : 0
  triggers_replace = aws_network_interface.firecracker_dev[0].id

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"] # the default /bin/sh is dash, which has no pipefail
    command     = <<-EOT
      set -euo pipefail
      ENI="${aws_network_interface.firecracker_dev[0].id}"
      N=$(aws ec2 describe-network-interfaces --region us-west-1 --network-interface-ids "$ENI" --query 'length(NetworkInterfaces[0].Ipv6Addresses)' --output text)
      if [ "$N" = "0" ]; then
        aws ec2 assign-ipv6-addresses --region us-west-1 --network-interface-id "$ENI" --ipv6-address-count 1 > /dev/null
      fi
    EOT
  }
}

# Image of the box being moved. Keyed by the source instance ID rather than a reference to
# aws_instance.firecracker_dev, because the new instance is built from this image. If the box
# is still running, AWS reboots it to take a consistent image.
resource "aws_ami_from_instance" "firecracker_dev_move" {
  count              = var.enable_firecracker_instance && var.firecracker_move_from_instance_id != "" ? 1 : 0
  name               = "fcvm-metal-arm-root-${var.firecracker_move_from_instance_id}"
  source_instance_id = var.firecracker_move_from_instance_id

  timeouts {
    create = "3h"
  }

  tags = {
    Name = "fcvm-metal-arm-root-${var.firecracker_move_from_instance_id}"
  }
}

locals {
  # Multipart so cloud-init reads ssh_deletekeys before running the usual bootstrap script. A
  # new instance built from a moved disk otherwise regenerates its SSH host keys, and every
  # known_hosts entry for the box starts refusing it.
  firecracker_user_data = <<-USERDATA
    Content-Type: multipart/mixed; boundary="==FCVM-ARM=="
    MIME-Version: 1.0

    --==FCVM-ARM==
    Content-Type: text/cloud-config; charset="us-ascii"

    #cloud-config
    ssh_deletekeys: false

    --==FCVM-ARM==
    Content-Type: text/x-shellscript; charset="us-ascii"

    #!/bin/bash
    set -euxo pipefail
    # Install AWS CLI via snap (awscli package not available on Ubuntu 24.04)
    snap install aws-cli --classic
    aws s3 cp s3://ejc3-dev-scripts/user-data/arm.sh /tmp/user_data.sh
    chmod +x /tmp/user_data.sh && /tmp/user_data.sh
    --==FCVM-ARM==--
  USERDATA
}

# Firecracker dev instance
resource "aws_instance" "firecracker_dev" {
  count         = var.enable_firecracker_instance ? 1 : 0
  ami           = length(aws_ami_from_instance.firecracker_dev_move) > 0 ? aws_ami_from_instance.firecracker_dev_move[0].id : var.firecracker_ami
  instance_type = var.firecracker_instance_type
  key_name      = var.firecracker_key_name

  # Shutdown behaviour is deliberately not set: AWS refuses to modify it on spot instances
  # (that failed the create in #116), and a spot instance whose interruption behaviour is
  # stop already launches with stop.

  # Network configuration - uses explicit ENI for IPv6 /64 prefix delegation
  network_interface {
    network_interface_id = aws_network_interface.firecracker_dev[0].id
    device_index         = 0
  }

  # IAM role - restricted (SSM to runners only, not admin)
  iam_instance_profile = aws_iam_instance_profile.dev_server.name

  # Spot instance - ~70% cheaper than on-demand
  instance_market_options {
    market_type = "spot"
    spot_options {
      instance_interruption_behavior = "stop"
      spot_instance_type             = "persistent"
    }
  }

  # Root volume
  root_block_device {
    volume_size           = var.firecracker_volume_size
    volume_type           = "gp3"
    delete_on_termination = false
    iops                  = 3000
    throughput            = 125
    tags = {
      Name   = "firecracker-dev-root"
      Backup = "daily"
    }
  }

  # User data - bootstrap fetches full script from S3 (bypasses 16KB limit)
  # Full script defined in dev-user-data.tf -> aws_s3_object.arm_user_data
  user_data = base64encode(local.firecracker_user_data)

  # Monitoring
  monitoring = true # 1-minute detailed monitoring

  tags = {
    Name   = "fcvm-metal-arm"
    DevEBS = "true"
  }

  depends_on = [terraform_data.firecracker_dev_host_ipv6]

  lifecycle {
    # Build the replacement before destroying the old box, so a move refused for spot
    # capacity leaves the old box intact.
    create_before_destroy = true
    # prevent_destroy moved to aws_instance.firecracker_dev_ohio (ohio-dev.tf) in Phase 3 (#1628).
    precondition {
      condition     = !contains(values(local.firecracker_retired_primary_eni_ids), aws_network_interface.firecracker_dev[0].id)
      error_message = "Move the verified donor ENI to the canonical state address before planning the adopted instance."
    }
    # Prevent recreation for imported instance
    ignore_changes = [
      ami,
      user_data,
      user_data_base64,
      metadata_options,
      root_block_device[0].encrypted,
      root_block_device[0].kms_key_id,
    ]
  }
}

# Auto-stop handled by Lambda (dev-auto-stop-lambda.tf)
# CloudWatch alarms removed - they caused drift when instances were recreated

# ============================================
# Elastic IP for static address
# ============================================

# The box's public address (owner, 2026-10-25: "add a second ip to this box and we will switch over").
# It is the second address #666 added, now on the primary private address, so inbound and outbound
# traffic both use it; the address it replaced is released. The resource keeps its `_next` name:
# renaming it in the apply that releases the old address would allocate a new one.
resource "aws_eip" "firecracker_dev_next" {
  count  = var.enable_firecracker_instance ? 1 : 0
  domain = "vpc"

  tags = {
    Name = "fcvm-metal-arm-eip-next"
  }
}

resource "aws_eip_association" "firecracker_dev_next" {
  count                = var.enable_firecracker_instance ? 1 : 0
  allocation_id        = aws_eip.firecracker_dev_next[0].id
  network_interface_id = aws_network_interface.firecracker_dev[0].id
  private_ip_address   = aws_network_interface.firecracker_dev[0].private_ip
  # The address moves from the secondary private address in this apply.
  allow_reassociation = true
}

# Persist the address in netplan for ordinary reboots and add it live without reconfiguring
# the primary interface. State Manager also restores it if the managed file is removed.
resource "aws_ssm_association" "firecracker_dev_secondary_ipv4" {
  count = var.enable_firecracker_instance ? 1 : 0

  name                             = "AWS-RunShellScript"
  association_name                 = "fcvm-arm-secondary-ipv4"
  schedule_expression              = "rate(1 day)"
  wait_for_success_timeout_seconds = 300

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev[0].id]
  }

  parameters = {
    commands = templatefile("${path.module}/scripts/fcvm-secondary-ipv4-command.tftpl", {
      address = one(setsubtract(aws_network_interface.firecracker_dev[0].private_ips, [aws_network_interface.firecracker_dev[0].private_ip]))
      script  = chomp(file("${path.module}/scripts/fcvm-secondary-ipv4.py"))
    })
    executionTimeout = "120"
  }
}

# fcvm's arm64 host kernel (ejc3/fcvm#659). An L1 guest kernel newer than its L0 host wedges L2,
# so the box that runs nested arm64 guests takes the host kernel fcvm pins no later than
# fcvm's guests move to a release. Runs once per change of the pinned commit (no schedule); installs and
# selects the kernel, and leaves the reboot to the owner, since the box is shared.
variable "fcvm_host_kernel_commit" {
  description = "ejc3/fcvm commit whose [kernel_profiles.nested.arm64.host_kernel] the dev box installs"
  type        = string
  default     = "5b748c39c7fcc800cb43e158037d48e8a9af1bfb"

  validation {
    condition     = can(regex("^[0-9a-f]{40}$", var.fcvm_host_kernel_commit))
    error_message = "The FCVM host kernel commit must be a full lowercase Git SHA."
  }
}

resource "aws_ssm_association" "firecracker_dev_host_kernel" {
  count = var.enable_firecracker_instance ? 1 : 0

  name                             = "AWS-RunShellScript"
  association_name                 = "fcvm-arm-host-kernel"
  wait_for_success_timeout_seconds = 7200

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev[0].id]
  }

  parameters = {
    commands = join("\n", [
      "cat > /usr/local/sbin/fcvm-host-kernel-install <<'FCVMHOSTKERNEL'",
      chomp(file("${path.module}/scripts/fcvm-host-kernel-install.sh")),
      "FCVMHOSTKERNEL",
      "chmod 755 /usr/local/sbin/fcvm-host-kernel-install",
      "/usr/local/sbin/fcvm-host-kernel-install ${var.fcvm_host_kernel_commit}",
    ])
    executionTimeout = "7200"
  }
}

locals {
  # fcvm-metal-arm's active public address. Allowlists of the box use this list.
  firecracker_dev_public_ips = local.fcvm_arm_active_public_ips
}

# Output the instance ID and connection command
output "firecracker_dev_instance_id" {
  description = "Instance ID of Firecracker dev instance"
  value       = var.enable_firecracker_instance ? aws_instance.firecracker_dev[0].id : null
}

output "firecracker_dev_availability_zone" {
  description = "AZ the Firecracker dev instance runs in"
  value       = var.enable_firecracker_instance ? aws_instance.firecracker_dev[0].availability_zone : null
}

output "firecracker_dev_public_ip" {
  description = "Public IP of Firecracker dev instance (Elastic IP)"
  value       = var.enable_firecracker_instance ? aws_eip.firecracker_dev_next[0].public_ip : null
}

output "firecracker_dev_ssh_command" {
  description = "Command to connect to Firecracker dev instance via SSH"
  value       = var.enable_firecracker_instance ? "ssh -i ~/.ssh/${var.firecracker_key_name} ubuntu@${aws_eip.firecracker_dev_next[0].public_ip}" : null
}
