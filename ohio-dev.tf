# ohio-dev.tf -- Phase 1 of moving fcvm-metal-arm from us-west-1 to us-east-2 (Ohio).
#
# Reuses aws_vpc.ohio_pbox and aws_subnet.ohio_pbox (us-east-2c), which already has IPv6,
# VPC flow logs to security_audit, and VPC peering + NFSv4 export access to io-box (/srv/io).
# Adds inter-region VPC peering to aws_vpc.main (us-west-1) so fcvm-metal-arm reaches
# claw-master-server (10.0.1.50:8443) and the jumpboxes privately over the AWS backbone.
#
# Phase 1 creates the cross-region AMI copy of the stopped us-west-1 box and launches the
# Ohio instance beside it without touching the us-west-1 instance (prevent_destroy stays on).
# Phase 2 cuts over SSM associations, IAM/allowlists, backups, and auto-stop once Ohio boots
# and checks out; Phase 3 clears firecracker_ohio_move_from_instance_id (deleting the move AMIs)
# and retires the stopped us-west-1 box after Ohio's first backup completes.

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
  default     = "i-0c9f4f4869c2d9357"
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

  ingress {
    from_port        = 22
    to_port          = 22
    protocol         = "tcp"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
    description      = "SSH access"
  }

  ingress {
    from_port        = 2022
    to_port          = 2022
    protocol         = "tcp"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
    description      = "Eternal Terminal"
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
