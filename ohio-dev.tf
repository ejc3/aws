# ohio-dev.tf -- Moving fcvm-metal-arm from us-west-1 to us-east-2 (Ohio).
#
# Reuses aws_vpc.ohio_pbox and aws_subnet.ohio_pbox (us-east-2c), which already has IPv6,
# VPC flow logs to security_audit, and VPC peering + NFSv4 export access to io-box (/srv/io).
# Adds inter-region VPC peering to aws_vpc.main (us-west-1) so fcvm-metal-arm reaches
# claw-master-server (10.0.1.50:8443) and the jumpboxes privately over the AWS backbone.
#
# Phase 1 created the cross-region AMI copy of the stopped us-west-1 box and launched the
# Ohio instance beside it without touching the us-west-1 instance (prevent_destroy stays on).
# Phase 2 cuts over IAM/allowlists, browser-run, SSM associations, backups, cert renewal,
# status alarms, and auto-stop to Ohio. Phase 3 clears firecracker_ohio_move_from_instance_id
# (deleting the move AMIs) and retires the stopped us-west-1 box after Ohio's first backup completes.

locals {
  # True whenever an fcvm-metal-arm instance is active in either region.
  fcvm_arm_enabled = var.enable_firecracker_ohio_instance || var.enable_firecracker_instance

  # Canonical active fcvm-metal-arm pointers. While enable_firecracker_ohio_instance is true,
  # all single-instance IAM pins and operator allowlists follow the live Ohio box without
  # widening trust to both regions at once.
  fcvm_arm_active_instance_arn = var.enable_firecracker_ohio_instance ? aws_instance.firecracker_dev_ohio[0].arn : try(
    aws_instance.firecracker_dev[0].arn,
    "arn:aws:ec2:${var.aws_region}:${data.aws_caller_identity.current.account_id}:instance/fcvm-arm-not-running",
  )
  fcvm_arm_active_instance_arns = var.enable_firecracker_ohio_instance ? aws_instance.firecracker_dev_ohio[*].arn : aws_instance.firecracker_dev[*].arn
  fcvm_arm_active_public_ip     = var.enable_firecracker_ohio_instance ? aws_eip.firecracker_dev_ohio[0].public_ip : (var.enable_firecracker_instance ? aws_eip.firecracker_dev_next[0].public_ip : "")
  fcvm_arm_active_public_ips    = var.enable_firecracker_ohio_instance ? aws_eip.firecracker_dev_ohio[*].public_ip : aws_eip.firecracker_dev_next[*].public_ip
}

variable "enable_firecracker_ohio_instance" {
  description = "Enable fcvm-metal-arm in us-east-2 (Ohio)"
  type        = bool
  default     = true
}

variable "firecracker_ohio_instance_type" {
  description = "Instance type for fcvm-metal-arm in us-east-2"
  type        = string
  default     = "m8gd.metal-24xl"
}

variable "firecracker_ohio_move_from_instance_id" {
  description = "Stopped us-west-1 fcvm-metal-arm instance to clone into us-east-2; set to \"\" after Ohio checks out and is backed up"
  type        = string
  default     = ""
}

# ============================================================ inter-region peering to us-west-1 main VPC
resource "aws_vpc_peering_connection" "ohio_pbox_main" {
  provider    = aws.ohio
  vpc_id      = aws_vpc.ohio_pbox.id
  peer_vpc_id = local.vpc_id
  peer_region = var.aws_region
  auto_accept = false

  tags = { Name = "ohio-pbox-to-main" }
}

resource "aws_vpc_peering_connection_accepter" "ohio_pbox_main" {
  vpc_peering_connection_id = aws_vpc_peering_connection.ohio_pbox_main.id
  auto_accept               = true

  tags = { Name = "ohio-pbox-to-main" }
}

resource "aws_route" "ohio_pbox_to_main" {
  provider                  = aws.ohio
  route_table_id            = aws_route_table.ohio_pbox.id
  destination_cidr_block    = data.aws_vpc.selected.cidr_block
  vpc_peering_connection_id = aws_vpc_peering_connection.ohio_pbox_main.id

  depends_on = [aws_vpc_peering_connection_accepter.ohio_pbox_main]
}

# ============================================================ cross-region AMI copy of stopped us-west-1 root
resource "aws_ami_from_instance" "firecracker_dev_ohio_source" {
  count              = var.enable_firecracker_ohio_instance && var.firecracker_ohio_move_from_instance_id != "" ? 1 : 0
  name               = "fcvm-metal-arm-ohio-src-${var.firecracker_ohio_move_from_instance_id}"
  source_instance_id = var.firecracker_ohio_move_from_instance_id

  timeouts {
    create = "3h"
  }

  tags = {
    Name = "fcvm-metal-arm-ohio-src-${var.firecracker_ohio_move_from_instance_id}"
  }
}

resource "aws_ami_copy" "firecracker_dev_ohio" {
  provider          = aws.ohio
  count             = length(aws_ami_from_instance.firecracker_dev_ohio_source)
  name              = "fcvm-metal-arm-ohio-${var.firecracker_ohio_move_from_instance_id}"
  source_ami_id     = aws_ami_from_instance.firecracker_dev_ohio_source[0].id
  source_ami_region = var.aws_region
  encrypted         = true

  timeouts {
    create = "3h"
  }

  tags = {
    Name = "fcvm-metal-arm-ohio-${var.firecracker_ohio_move_from_instance_id}"
  }
}

# ============================================================ Ohio security group, ENI, IPv6, instance, EIP
resource "aws_security_group" "firecracker_dev_ohio" {
  provider    = aws.ohio
  count       = var.enable_firecracker_ohio_instance ? 1 : 0
  name_prefix = "${var.project_name}-firecracker-dev-ohio-sg-"
  description = "Security group for Firecracker development instance in us-east-2"
  vpc_id      = aws_vpc.ohio_pbox.id

  lifecycle {
    create_before_destroy = true
  }

  # Closed to the public internet: reached from the owner's devices through jumpbox's
  # cloudflared-admin tunnel (per-app-admin-vpn.tf), from the jumpboxes directly, and from
  # the other dev boxes via dev-hop (dev-hop-key.tf). SSM Session Manager remains break-glass.
  dynamic "ingress" {
    for_each = length(concat(
      aws_eip.jumpbox[*].public_ip,
      aws_eip.jumpbox_2[*].public_ip,
      aws_eip.nextjs_dev[*].public_ip,
      aws_eip.x86_dev[*].public_ip,
    )) > 0 ? [1] : []
    content {
      from_port = 22
      to_port   = 22
      protocol  = "tcp"
      cidr_blocks = [for ip in concat(
        aws_eip.jumpbox[*].public_ip,
        aws_eip.jumpbox_2[*].public_ip,
        aws_eip.nextjs_dev[*].public_ip,
        aws_eip.x86_dev[*].public_ip,
      ) : "${ip}/32"]
      description = "SSH from jumpboxes (including Cloudflare tunnel) and dev-hop peers"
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

  egress {
    from_port        = 0
    to_port          = 0
    protocol         = "-1"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
  }

  tags = {
    Name = "${var.project_name}-firecracker-dev-ohio-sg"
  }
}

resource "aws_network_interface" "firecracker_dev_ohio" {
  provider          = aws.ohio
  count             = var.enable_firecracker_ohio_instance ? 1 : 0
  subnet_id         = aws_subnet.ohio_pbox.id
  security_groups   = [aws_security_group.firecracker_dev_ohio[0].id]
  ipv6_prefix_count = 1
  private_ips_count = 1

  tags = {
    Name = "fcvm-metal-arm-ohio-eni"
  }

  lifecycle {
    create_before_destroy = true
    # Protect the live Ohio primary interface and its IPv6 prefix after Phase 3 retires us-west-1.
    prevent_destroy = true
  }
}

resource "terraform_data" "firecracker_dev_ohio_host_ipv6" {
  count            = var.enable_firecracker_ohio_instance ? 1 : 0
  triggers_replace = aws_network_interface.firecracker_dev_ohio[0].id

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    command     = <<-EOT
      set -euo pipefail
      ENI="${aws_network_interface.firecracker_dev_ohio[0].id}"
      N=$(aws ec2 describe-network-interfaces --region us-east-2 --network-interface-ids "$ENI" --query 'length(NetworkInterfaces[0].Ipv6Addresses)' --output text)
      if [ "$N" = "0" ]; then
        aws ec2 assign-ipv6-addresses --region us-east-2 --network-interface-id "$ENI" --ipv6-address-count 1 > /dev/null
      fi
    EOT
  }
}

resource "aws_instance" "firecracker_dev_ohio" {
  provider             = aws.ohio
  count                = var.enable_firecracker_ohio_instance ? 1 : 0
  ami                  = length(aws_ami_copy.firecracker_dev_ohio) > 0 ? aws_ami_copy.firecracker_dev_ohio[0].id : var.parallel_box_ami_ohio
  instance_type        = var.firecracker_ohio_instance_type
  key_name             = aws_key_pair.ohio_pbox.key_name
  iam_instance_profile = aws_iam_instance_profile.dev_server.name
  monitoring           = true

  network_interface {
    network_interface_id = aws_network_interface.firecracker_dev_ohio[0].id
    device_index         = 0
  }

  instance_market_options {
    market_type = "spot"
    spot_options {
      instance_interruption_behavior = "stop"
      spot_instance_type             = "persistent"
    }
  }

  metadata_options {
    http_endpoint               = "enabled"
    http_put_response_hop_limit = 2
    http_tokens                 = "required"
  }

  root_block_device {
    volume_size           = var.firecracker_volume_size
    volume_type           = "gp3"
    encrypted             = true
    delete_on_termination = false
    iops                  = 3000
    throughput            = 125
    tags = {
      Name   = "firecracker-dev-ohio-root"
      Backup = "daily"
    }
  }

  # Keep the cloned root disk's SSH host keys and do not re-run bootstrap on a moved disk.
  user_data = base64encode(<<-CLOUD
    #cloud-config
    ssh_deletekeys: false
  CLOUD
  )

  tags = {
    Name   = "fcvm-metal-arm"
    DevEBS = "true"
  }

  depends_on = [terraform_data.firecracker_dev_ohio_host_ipv6]

  lifecycle {
    create_before_destroy = true
    # Sole live copy of fcvm-metal-arm's root volume after Phase 3 retires us-west-1.
    prevent_destroy = true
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

resource "aws_eip" "firecracker_dev_ohio" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance ? 1 : 0
  domain   = "vpc"

  tags = {
    Name = "fcvm-metal-arm-ohio-eip"
  }
}

resource "aws_eip_association" "firecracker_dev_ohio" {
  provider             = aws.ohio
  count                = var.enable_firecracker_ohio_instance ? 1 : 0
  allocation_id        = aws_eip.firecracker_dev_ohio[0].id
  network_interface_id = aws_network_interface.firecracker_dev_ohio[0].id
  private_ip_address   = aws_network_interface.firecracker_dev_ohio[0].private_ip
  allow_reassociation  = true
}

output "firecracker_dev_ohio_instance_id" {
  description = "Instance ID of fcvm-metal-arm in us-east-2"
  value       = var.enable_firecracker_ohio_instance ? aws_instance.firecracker_dev_ohio[0].id : null
}

output "firecracker_dev_ohio_availability_zone" {
  description = "AZ of fcvm-metal-arm in us-east-2"
  value       = var.enable_firecracker_ohio_instance ? aws_instance.firecracker_dev_ohio[0].availability_zone : null
}

output "firecracker_dev_ohio_public_ip" {
  description = "Public Elastic IP of fcvm-metal-arm in us-east-2"
  value       = var.enable_firecracker_ohio_instance ? aws_eip.firecracker_dev_ohio[0].public_ip : null
}

output "firecracker_dev_ohio_private_ip" {
  description = "Private IP of fcvm-metal-arm in us-east-2"
  value       = var.enable_firecracker_ohio_instance ? aws_instance.firecracker_dev_ohio[0].private_ip : null
}

output "firecracker_dev_ohio_ssh_command" {
  description = "SSH command for fcvm-metal-arm in us-east-2"
  value       = var.enable_firecracker_ohio_instance ? "ssh -i ~/.ssh/${var.firecracker_key_name} ubuntu@${aws_eip.firecracker_dev_ohio[0].public_ip}" : null
}

# ============================================================ Ohio auto-stop (12h idle, mirrors dev-auto-stop)
resource "aws_lambda_function" "dev_auto_stop_ohio" {
  provider      = aws.ohio
  count         = var.enable_firecracker_ohio_instance ? 1 : 0
  function_name = "dev-auto-stop-ohio"
  role          = aws_iam_role.dev_auto_stop.arn
  handler       = "index.lambda_handler"
  runtime       = "python3.12"
  timeout       = 60
  memory_size   = 128

  filename         = data.archive_file.dev_auto_stop.output_path
  source_code_hash = data.archive_file.dev_auto_stop.output_base64sha256

  environment {
    variables = {
      INSTANCE_IDS  = aws_instance.firecracker_dev_ohio[0].id
      SNS_TOPIC_ARN = aws_sns_topic.cost_alerts.arn
      SNS_REGION    = var.aws_region
      IDLE_HOURS    = "12"
    }
  }

  tags = { Name = "dev-auto-stop-ohio" }
}

resource "aws_cloudwatch_event_rule" "dev_auto_stop_ohio" {
  provider            = aws.ohio
  count               = var.enable_firecracker_ohio_instance ? 1 : 0
  name                = "dev-auto-stop-ohio-hourly"
  description         = "Check Ohio dev server for idle and auto-stop"
  schedule_expression = "rate(1 hour)"

  tags = { Name = "dev-auto-stop-ohio-hourly" }
}

resource "aws_cloudwatch_event_target" "dev_auto_stop_ohio" {
  provider  = aws.ohio
  count     = var.enable_firecracker_ohio_instance ? 1 : 0
  rule      = aws_cloudwatch_event_rule.dev_auto_stop_ohio[0].name
  target_id = "dev-auto-stop-ohio-lambda"
  arn       = aws_lambda_function.dev_auto_stop_ohio[0].arn
}

resource "aws_lambda_permission" "dev_auto_stop_ohio" {
  provider      = aws.ohio
  count         = var.enable_firecracker_ohio_instance ? 1 : 0
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.dev_auto_stop_ohio[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.dev_auto_stop_ohio[0].arn
}

# ============================================================ Ohio AWS Backup (daily + weekly/monthly DR to us-east-1)
resource "aws_backup_vault" "ohio_dev" {
  provider = aws.ohio
  name     = "ejc3-backup-ohio-dev"
  tags     = { Name = "ejc3-backup-ohio-dev", Managed = "terraform" }
}

resource "aws_backup_vault_lock_configuration" "ohio_dev" {
  provider           = aws.ohio
  backup_vault_name  = aws_backup_vault.ohio_dev.name
  min_retention_days = 1
  max_retention_days = 366
}

resource "aws_backup_plan" "ohio_dev" {
  provider = aws.ohio
  name     = "ohio-dev-servers-backup"

  rule {
    rule_name         = "daily"
    target_vault_name = aws_backup_vault.ohio_dev.name
    schedule          = "cron(0 6 * * ? *)"
    start_window      = 60
    completion_window = 480
    lifecycle {
      delete_after = 7
    }
  }

  rule {
    rule_name         = "weekly"
    target_vault_name = aws_backup_vault.ohio_dev.name
    schedule          = "cron(0 6 ? * SUN *)"
    start_window      = 60
    completion_window = 480
    lifecycle {
      delete_after = 30
    }
    copy_action {
      destination_vault_arn = aws_backup_vault.ejc3_backup_dr.arn
      lifecycle {
        delete_after = 30
      }
    }
  }

  rule {
    rule_name         = "monthly"
    target_vault_name = aws_backup_vault.ohio_dev.name
    schedule          = "cron(0 6 1 * ? *)"
    start_window      = 60
    completion_window = 720
    lifecycle {
      cold_storage_after = 30
      delete_after       = 365
    }
    copy_action {
      destination_vault_arn = aws_backup_vault.ejc3_backup_dr.arn
      lifecycle {
        cold_storage_after = 30
        delete_after       = 365
      }
    }
  }

  tags = { Name = "ohio-dev-servers-backup" }
}

resource "aws_backup_selection" "ohio_dev" {
  provider     = aws.ohio
  count        = var.enable_firecracker_ohio_instance ? 1 : 0
  name         = "ohio-dev-server-persistent-volumes"
  plan_id      = aws_backup_plan.ohio_dev.id
  iam_role_arn = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/AWSBackupDefaultServiceRole"
  resources = [
    "arn:aws:ec2:us-east-2:${data.aws_caller_identity.current.account_id}:volume/${aws_instance.firecracker_dev_ohio[0].root_block_device[0].volume_id}",
  ]

  lifecycle {
    create_before_destroy = true
  }
}

# ============================================================ Ohio EC2 status check alarm (relayed via watchdog-alarms.tf)
resource "aws_cloudwatch_metric_alarm" "dev_server_status_ohio" {
  provider            = aws.ohio
  count               = var.enable_firecracker_ohio_instance ? 1 : 0
  alarm_name          = "dev-server-status-check-ohio"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 2
  metric_name         = "StatusCheckFailed"
  namespace           = "AWS/EC2"
  period              = 300
  statistic           = "Maximum"
  threshold           = 0
  alarm_description   = "Ohio fcvm-metal-arm instance status check failed (relayed via watchdog-alarms.tf)"
  treat_missing_data  = "notBreaching"

  dimensions = {
    InstanceId = aws_instance.firecracker_dev_ohio[0].id
  }
}

# ============================================================ Ohio SSM associations for fcvm-metal-arm
resource "aws_ssm_association" "firecracker_dev_ohio_secondary_ipv4" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance ? 1 : 0

  name                             = "AWS-RunShellScript"
  association_name                 = "fcvm-arm-secondary-ipv4"
  schedule_expression              = "rate(1 day)"
  wait_for_success_timeout_seconds = 300

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev_ohio[0].id]
  }

  parameters = {
    commands = templatefile("${path.module}/scripts/fcvm-secondary-ipv4-command.tftpl", {
      address = one(setsubtract(aws_network_interface.firecracker_dev_ohio[0].private_ips, [aws_network_interface.firecracker_dev_ohio[0].private_ip]))
      script  = chomp(file("${path.module}/scripts/fcvm-secondary-ipv4.py"))
    })
    executionTimeout = "120"
  }
}

resource "aws_ssm_association" "firecracker_dev_ohio_host_kernel" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance ? 1 : 0

  name                             = "AWS-RunShellScript"
  association_name                 = "fcvm-arm-host-kernel"
  wait_for_success_timeout_seconds = 7200

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev_ohio[0].id]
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

resource "aws_ssm_association" "agents_md_ohio" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance ? 1 : 0

  name                = "AWS-RunShellScript"
  association_name    = "agents-md-fcvm-metal-arm-ubuntu"
  schedule_expression = "rate(1 day)"
  max_concurrency     = "1"
  max_errors          = "1"

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev_ohio[0].id]
  }

  parameters = {
    executionTimeout = "120"
    commands         = <<-EOT
      set -eu
      user='ubuntu'
      sum='${sha256(data.github_repository_file.agents_md["fcvm-metal-arm/ubuntu"].content)}'
      src='s3://${aws_s3_bucket.dev_scripts.id}/${aws_s3_object.agents_md["fcvm-metal-arm/ubuntu"].key}'
      export PATH="$PATH:/usr/local/bin:/snap/bin"
      tmp=$(mktemp)
      trap 'rm -f "$tmp"' EXIT
      aws s3 cp "$src" "$tmp" --region ${var.aws_region} --only-show-errors
      echo "$sum  $tmp" | sha256sum -c --quiet
      chmod 0644 "$tmp"
      home=$(getent passwd "$user" | cut -d: -f6)
      [ -n "$home" ] && [ -d "$home" ]
      link="$home/.claude/CLAUDE.md"
      if [ -L "$link" ]; then target=$(readlink -f "$link"); else target="$link"; fi
      case "$target" in "$home"/*) ;; *) echo "agents-md: $target is outside $home; not writing" >&2; exit 1 ;; esac
      runuser -u "$user" -- sh -c 'set -eu; mkdir -p "$(dirname "$1")"; cp "$2" "$1.agents-md.tmp"; mv "$1.agents-md.tmp" "$1"' sh "$target" "$tmp"
      echo "agents-md: installed fcvm-metal-arm/ubuntu ($sum) at $target"
      ${local.agents_md_codex_copy}
    EOT
  }
}

resource "aws_ssm_association" "agent_local_md_ohio" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance && local.agent_local_md_ready["fcvm-metal-arm/ubuntu"] ? 1 : 0

  name                = "AWS-RunShellScript"
  association_name    = "agent-local-md-fcvm-metal-arm-ubuntu"
  schedule_expression = "rate(1 day)"
  max_concurrency     = "1"
  max_errors          = "1"

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev_ohio[0].id]
  }

  parameters = {
    executionTimeout = "120"
    commands         = <<-EOT
      set -eu
      user='ubuntu'
      sum='${nonsensitive(sha256(data.aws_secretsmanager_secret_version.agent_local_md["fcvm-metal-arm/ubuntu"].secret_string))}'
      src='s3://${aws_s3_bucket.dev_scripts.id}/${aws_s3_object.agent_local_md["fcvm-metal-arm/ubuntu"].key}'
      export PATH="$PATH:/usr/local/bin:/snap/bin"
      tmp=$(mktemp)
      trap 'rm -f "$tmp"' EXIT
      aws s3 cp "$src" "$tmp" --region ${var.aws_region} --only-show-errors
      echo "$sum  $tmp" | sha256sum -c --quiet
      chown "$user" "$tmp"
      chmod 0600 "$tmp"
      home=$(getent passwd "$user" | cut -d: -f6)
      [ -n "$home" ] && [ -d "$home" ]
      link="$home/.claude/local.md"
      if [ -L "$link" ]; then target=$(readlink -f "$link"); else target="$link"; fi
      case "$target" in "$home"/*) ;; *) echo "agent-local-md: $target is outside $home; not writing" >&2; exit 1 ;; esac
      runuser -u "$user" -- sh -c 'set -eu; mkdir -p "$(dirname "$1")"; cp "$2" "$1.agent-local-md.tmp"; chmod 600 "$1.agent-local-md.tmp"; mv "$1.agent-local-md.tmp" "$1"' sh "$target" "$tmp"
      echo "agent-local-md: installed fcvm-metal-arm/ubuntu ($sum) at $target"
      ${local.agents_md_codex_copy}
    EOT
  }
}

resource "aws_ssm_association" "claude_update_ohio" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance ? 1 : 0

  name                = "AWS-RunShellScript"
  association_name    = "claude-update"
  schedule_expression = "cron(0 8 * * ? *)"
  max_concurrency     = "1"
  max_errors          = "1"

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev_ohio[0].id]
  }

  parameters = {
    commands         = local.claude_update_commands
    executionTimeout = "600"
  }
}

resource "aws_ssm_association" "codex_update_ohio" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance ? 1 : 0

  name                = "AWS-RunShellScript"
  association_name    = "codex-update-fcvm-metal-arm"
  schedule_expression = "cron(0 9 * * ? *)"
  max_concurrency     = "1"
  max_errors          = "1"

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev_ohio[0].id]
  }

  parameters = {
    commands         = local.codex_update_commands
    executionTimeout = "900"
  }
}

resource "aws_ssm_association" "antigravity_install_ohio" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance ? 1 : 0

  name                = "AWS-RunShellScript"
  association_name    = "antigravity-install-fcvm-metal-arm"
  schedule_expression = "cron(0 10 ? * MON *)"

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev_ohio[0].id]
  }

  parameters = {
    commands         = <<-CMD
      cd /home/ubuntu || exit 1
      exec runuser -u ubuntu -- env HOME=/home/ubuntu PATH=/usr/local/bin:/usr/bin:/bin /bin/bash -s -- <<'AGY_INSTALL'
      ${local.antigravity_setup}
      AGY_INSTALL
    CMD
    executionTimeout = "600"
  }
}

resource "aws_ssm_association" "metal_update_guards_ohio" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance ? 1 : 0

  name                = "AWS-RunShellScript"
  association_name    = "metal-update-guards"
  schedule_expression = "rate(1 day)"
  max_concurrency     = "1"
  max_errors          = "1"

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev_ohio[0].id]
  }

  parameters = {
    commands         = "set -eu\n${local.metal_update_guards}echo 'metal update guards written'"
    executionTimeout = "120"
  }
}

resource "aws_ssm_association" "metal_box_tools_ohio" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance && length(aws_s3_object.metal_box_tools) > 0 ? 1 : 0

  name                = "AWS-RunShellScript"
  association_name    = "metal-box-tools"
  schedule_expression = "rate(1 day)"
  max_concurrency     = "1"
  max_errors          = "1"

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev_ohio[0].id]
  }

  parameters = {
    executionTimeout = "120"
    commands = join("\n", concat(
      ["set -eu", "export PATH=\"$PATH:/usr/local/bin:/snap/bin\"", "dir=$(mktemp -d)", "trap 'rm -rf \"$dir\"' EXIT"],
      [for name, script in local.metal_box_tools : join("\n", [
        "aws s3 cp 's3://${aws_s3_bucket.dev_scripts.id}/${aws_s3_object.metal_box_tools[name].key}' \"$dir/${name}\" --region ${var.aws_region} --only-show-errors",
        "echo '${filesha256("${path.module}/scripts/${script}")}  '\"$dir/${name}\" | sha256sum -c --quiet",
      ])],
      [for name, script in local.metal_box_tools : join("\n", [
        "install -m 755 \"$dir/${name}\" /usr/local/bin/${name}.new",
        "mv -f /usr/local/bin/${name}.new /usr/local/bin/${name}",
        "echo 'metal-box-tools: ${name} ${substr(filesha256("${path.module}/scripts/${script}"), 0, 12)}'",
      ])],
    ))
  }
}

resource "aws_ssm_association" "macpbox_tools_ohio" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance ? 1 : 0

  name                = "AWS-RunShellScript"
  association_name    = "macpbox-tools"
  schedule_expression = "rate(1 day)"
  max_concurrency     = "1"
  max_errors          = "1"

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev_ohio[0].id]
  }

  parameters = {
    commands         = local.macpbox_tool_install
    executionTimeout = "120"
  }
}

resource "aws_ssm_association" "claw_master_client_ohio" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance ? 1 : 0

  name                = "AWS-RunShellScript"
  association_name    = "claude-master-client"
  schedule_expression = "rate(1 day)"
  max_concurrency     = "1"
  max_errors          = "1"

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev_ohio[0].id]
  }

  parameters = {
    commands         = local.claw_master_client_commands
    executionTimeout = "300"
  }
}

resource "aws_ssm_association" "fcvm_mac_ssh_clients_ohio" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance ? 1 : 0

  name                = "AWS-RunShellScript"
  association_name    = "fcvm-mac-ssh-clients"
  schedule_expression = "rate(1 day)"
  max_concurrency     = "1"
  max_errors          = "1"

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev_ohio[0].id]
  }

  parameters = {
    commands         = "f=$(mktemp)\ncat > \"$f\" <<'FCVMMACSSH'\nset -eu\n${local.fcvm_mac_ssh_clients}FCVMMACSSH\nbash \"$f\" </dev/null\nrc=$?\nrm -f \"$f\"\nexit $rc\n"
    executionTimeout = "300"
  }
}

resource "aws_ssm_association" "antigravity_macs_ohio" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance ? 1 : 0

  name                = "AWS-RunShellScript"
  association_name    = "antigravity-macs"
  schedule_expression = "rate(1 hour)"

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev_ohio[0].id]
  }

  parameters = {
    commands         = <<-CMD
      cd /home/ubuntu || exit 1
      exec runuser -u ubuntu -- env HOME=/home/ubuntu PATH=/usr/local/bin:/usr/bin:/bin /bin/bash -s <<'MACS'
      ${file("${path.module}/scripts/antigravity-tunnel-status.sh")}
      errors=$(mktemp) || exit 1
      trap 'rm -f -- "$errors"' EXIT
      failed=0
      for mac in mac air mini colton-mac colin-mac; do
        rc=0
        timeout 180 ssh -T -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=yes -o ForwardAgent=no "$mac" '/bin/bash -s || exit 42' 2>"$errors" <<'AGY_INSTALL' || rc=$?
      ${local.antigravity_setup}
      ${local.antigravity_owner_models}
      device=$HOME/.local/bin/mac-device
      if [[ -x $device ]]; then
        update=$(mktemp "$HOME/.local/bin/.mac-device.XXXXXXXX")
        cat > "$update" <<'DEVICE'
      ${chomp(file("${path.module}/scripts/mac/bin/mac-device"))}
      DEVICE
        if cmp -s "$update" "$device"; then
          rm -f "$update"
        else
          chmod 755 "$update" && mv -f "$update" "$device"
        fi
      fi
      renderer=$HOME/.local/bin/mac-agents-md
      if [[ -x $renderer && -f $HOME/.local/share/mac-setup/AGENTS.template.md ]]; then
        update=$(mktemp "$HOME/.local/bin/.mac-agents-md.XXXXXXXX")
        cat > "$update" <<'RENDERER'
      ${chomp(file("${path.module}/scripts/mac/bin/mac-agents-md"))}
      RENDERER
        if cmp -s "$update" "$renderer"; then
          rm -f "$update"
        else
          chmod 755 "$update" && mv -f "$update" "$renderer" && "$renderer"
        fi
      fi
      AGY_INSTALL
        if [[ $rc == 0 ]]; then
          echo "$mac: installed"
        elif [[ $rc == 255 ]] && grep -Fxq 'websocket: bad handshake' "$errors" && antigravity_tunnel_down "$mac"; then
          echo "$mac: deferred (Cloudflare 1033, tunnel down)"
        else
          cat "$errors" >&2
          echo "$mac: install failed (exit $rc)" >&2
          failed=1
        fi
      done
      exit "$failed"
      MACS
    CMD
    executionTimeout = "1000"
  }

  depends_on = [aws_ssm_association.fcvm_mac_ssh_clients_ohio]
}

resource "aws_ssm_association" "antigravity_colin_pc_ohio" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance ? 1 : 0

  name                = "AWS-RunShellScript"
  association_name    = "antigravity-colin-pc"
  schedule_expression = "rate(1 hour)"

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev_ohio[0].id]
  }

  parameters = {
    executionTimeout = "600"
    commands         = <<-CMD
      cd /home/ubuntu || exit 1
      exec runuser -u ubuntu -- env HOME=/home/ubuntu PATH=/usr/local/bin:/usr/bin:/bin /bin/bash -s -- \
        '${textencodebase64(file("${path.module}/scripts/windows/antigravity-stdin.ps1"), "UTF-16LE")}' \
        '${filebase64("${path.module}/scripts/windows/antigravity-install.ps1")}' \
        '${filebase64("${path.module}/scripts/antigravity-models.md")}' <<'RECONCILE'
      ${chomp(file("${path.module}/scripts/antigravity-tunnel-status.sh"))}
      ${chomp(file("${path.module}/scripts/windows/antigravity-reconcile.sh"))}
      RECONCILE
    CMD
  }

  depends_on = [aws_ssm_association.fcvm_mac_ssh_clients_ohio]
}

resource "aws_ssm_association" "fcvm_arm_worktree_prune_ohio" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance ? 1 : 0

  name                             = "AWS-RunShellScript"
  association_name                 = "fcvm-arm-worktree-prune-install"
  schedule_expression              = "rate(1 day)"
  max_concurrency                  = "1"
  max_errors                       = "1"
  wait_for_success_timeout_seconds = 300

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev_ohio[0].id]
  }

  parameters = {
    commands         = local.worktree_prune_install["fcvm"]
    executionTimeout = "120"
  }
}
