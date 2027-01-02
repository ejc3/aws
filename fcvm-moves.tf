# fcvm-moves.tf
#
# The moves demo of fcvm.dev (design: ejc3/fcvm docs/fleet/moves.md): one VM that keeps moving between two machines while
# its connections stay open. In the fcvm-fleet account (fcvm-fleet-account.tf), each stack in a VPC of its own that nothing
# else shares:
#
#   host-a, host-b   c8i.large with nested virtualization: fcvm, and the VM on one of them
#   proxy1, proxy2   t3a.micro: fcvm proxy
#   router           t3a.micro, two public addresses: the director's name, and the VM's
#   echo             t3a.nano, one public address: what the VM's own connection leads to
#
# - Hosts and proxies have no public address and no way out but the S3 endpoint, whose policy names this demo's bucket.
#   The router passes the VM's packets to the echo server and nowhere else. Nobody can log in: no key pair, no SSM.
# - Cost: about 12 cents an hour, $90 a month when it never stops. It stops: scripts/fcvm-moves-power.py stops a stack's
#   machines after two days without a visitor, and the next visitor's page starts them (owner, 2027-01-02: "Shut down
#   after two days of no use after deploy"). The disks and public addresses remain, about $25 a month. Each for one
#   stack: staging and production (owner, 2027-01-02: "Yes go public").
# - A machine is replaced when its bundle, its files or its boot script change. The bundle is everything that it runs,
#   made by ejc3/fcvm fleet/moves/machine/bundle on a machine with the hosts' CPU and uploaded from fcvm-arm to bundles/
#   under its own SHA-256. A stack has no machines until its bundle is named here.

locals {
  fcvm_moves_region = local.fcvm_fleet_home_region
  fcvm_moves_bucket = "fcvm-moves-${local.fcvm_fleet_account_id}"
  fcvm_moves_stacks = {
    stage = {
      cidr   = "10.90.0.0/24"
      host   = "moves-stage.fcvm.dev"
      site   = "https://${local.fcvm_dev_site_stage_host}"
      bundle = "a8cddbb99b2ac25ead48e55c293aa31f53661be75e9d5a97591cd3456ec1063d" # the SHA-256 of bundles/<it>.tar.zst
    }
    # The bundle that staging ran first.
    prod = {
      cidr   = "10.91.0.0/24"
      host   = "moves.fcvm.dev"
      site   = "https://fcvm.dev"
      bundle = "a8cddbb99b2ac25ead48e55c293aa31f53661be75e9d5a97591cd3456ec1063d"
    }
  }
  fcvm_moves_up = { for name, stack in local.fcvm_moves_stacks : name => stack if stack.bundle != "" }

  # The last part of each machine's private address. Nothing else is in the VPC, so a machine that answers is the only
  # one of its role: EC2 gives the address to the next only when the one before has ended.
  fcvm_moves_roles = {
    router = { type = "t3a.micro", at = 10, disk = 12, public = true, groups = ["inside", "router"] }
    echo   = { type = "t3a.nano", at = 12, disk = 12, public = true, groups = ["echo"] }
    host-a = { type = "c8i.large", at = 74, disk = 30, public = false, groups = ["inside"] }
    host-b = { type = "c8i.large", at = 75, disk = 30, public = false, groups = ["inside"] }
    proxy1 = { type = "t3a.micro", at = 76, disk = 12, public = false, groups = ["inside"] }
    proxy2 = { type = "t3a.micro", at = 77, disk = 12, public = false, groups = ["inside"] }
  }
  fcvm_moves_vm_at = 11 # the router's second address, which is the VM's to the outside
  fcvm_moves_machines = merge([for stack in keys(local.fcvm_moves_up) : {
    for role, machine in local.fcvm_moves_roles : "${stack}-${role}" => merge(machine, {
      stack = stack
      role  = role
      ip    = cidrhost(local.fcvm_moves_up[stack].cidr, machine.at)
    })
  }]...)
  fcvm_moves_addresses = merge([for stack in keys(local.fcvm_moves_up) : {
    "${stack}-events" = { stack = stack, machine = "${stack}-router", at = local.fcvm_moves_roles.router.at }
    "${stack}-vm"     = { stack = stack, machine = "${stack}-router", at = local.fcvm_moves_vm_at }
    "${stack}-echo"   = { stack = stack, machine = "${stack}-echo", at = local.fcvm_moves_roles.echo.at }
  }]...)

  # /etc/moves/env of every machine (fleet/moves/machine/setup reads it).
  fcvm_moves_env = { for name, machine in local.fcvm_moves_machines : name => join("", [for key, value in {
    NAME        = machine.stack
    ROLE        = machine.role
    AWS_REGION  = local.fcvm_moves_region
    ROUTER      = local.fcvm_moves_machines["${machine.stack}-router"].ip
    PROXY1      = local.fcvm_moves_machines["${machine.stack}-proxy1"].ip
    PROXY2      = local.fcvm_moves_machines["${machine.stack}-proxy2"].ip
    HOST_A      = local.fcvm_moves_machines["${machine.stack}-host-a"].ip
    HOST_B      = local.fcvm_moves_machines["${machine.stack}-host-b"].ip
    STORE       = "s3://${local.fcvm_moves_bucket}/${machine.stack}/vms/"
    EVENTS      = local.fcvm_moves_machines["${machine.stack}-router"].ip
    PUBLIC      = cidrhost(local.fcvm_moves_up[machine.stack].cidr, local.fcvm_moves_vm_at)
    EVENTS_NAME = local.fcvm_moves_up[machine.stack].host
    PUBLIC_NAME = "vm.${local.fcvm_moves_up[machine.stack].host}"
    ECHO        = "${aws_eip.fcvm_moves["${machine.stack}-echo"].public_ip}:7007"
  } : "${key}=${value}\n"]) }
  # Who a machine is to fcvm's proxies. Only their name is checked, and a host's is for the log.
  fcvm_moves_tls = { for name, machine in local.fcvm_moves_machines : name => machine if !contains(["router", "echo"], machine.role) }
  fcvm_moves_files = { for name, machine in local.fcvm_moves_machines : name => merge(
    { "env" = local.fcvm_moves_env[name], "ssh/server" = tls_private_key.fcvm_moves_server[name].private_key_openssh },
    machine.role == "echo" ? {} : { "ssh/director.pub" = tls_private_key.fcvm_moves_director[machine.stack].public_key_openssh },
    contains(["router", "host-a", "host-b"], machine.role) ? {
      "ssh/known_hosts" = join("", [for peer, at in local.fcvm_moves_machines :
      "${at.ip} ${tls_private_key.fcvm_moves_server[peer].public_key_openssh}" if at.stack == machine.stack])
    } : {},
    machine.role == "router" ? { "ssh/director" = tls_private_key.fcvm_moves_director[machine.stack].private_key_openssh } : {},
    startswith(machine.role, "host-") ? {
      "ssh/host"     = tls_private_key.fcvm_moves_host[machine.stack].private_key_openssh
      "ssh/host.pub" = tls_private_key.fcvm_moves_host[machine.stack].public_key_openssh
    } : {},
    contains(keys(local.fcvm_moves_tls), name) ? {
      "tls/ca.pem"   = tls_self_signed_cert.fcvm_moves[machine.stack].cert_pem
      "tls/cert.pem" = tls_locally_signed_cert.fcvm_moves[name].cert_pem
      "tls/key.pem"  = tls_private_key.fcvm_moves_tls[name].private_key_pem_pkcs8
    } : {},
  ) }
}

# ------------------------------------------------------------------------------------------------ bucket
# bundles/<sha256>.tar.zst   what the machines run; fcvm-arm writes them
# <stack>/files/<machine>    that machine's keys, certificate and settings; it alone reads them
# <stack>/vms/               where each VM is: the proxies' documents
resource "aws_s3_bucket" "fcvm_moves" {
  provider = aws.fcvm_fleet
  bucket   = local.fcvm_moves_bucket
  tags     = { Name = "fcvm-moves", Managed = "terraform" }
}

resource "aws_s3_bucket_public_access_block" "fcvm_moves" {
  provider                = aws.fcvm_fleet
  bucket                  = aws_s3_bucket.fcvm_moves.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_policy" "fcvm_moves" {
  provider = aws.fcvm_fleet
  bucket   = aws_s3_bucket.fcvm_moves.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "DenyInsecureTransport"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.fcvm_moves.arn, "${aws_s3_bucket.fcvm_moves.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
  depends_on = [aws_s3_bucket_public_access_block.fcvm_moves]
}

resource "aws_s3_bucket_lifecycle_configuration" "fcvm_moves" {
  provider = aws.fcvm_fleet
  bucket   = aws_s3_bucket.fcvm_moves.id
  rule {
    id     = "unfinished-uploads"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload {
      days_after_initiation = 2
    }
  }
}

# fcvm-arm uploads a bundle as the fleet's project role, and sees and restarts the demo's machines to prove what follows
# when one is lost. It reads no machine's files.
resource "aws_iam_policy" "fcvm_moves_project" {
  provider = aws.fcvm_fleet
  name     = "fcvm-moves-project"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "Bundles"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"]
        Resource = "${aws_s3_bucket.fcvm_moves.arn}/bundles/*"
      },
      {
        Sid       = "ListBundles"
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = aws_s3_bucket.fcvm_moves.arn
        Condition = { StringLike = { "s3:prefix" = "bundles/*" } }
      },
      {
        Sid       = "RestartTheMachinesAndReadTheirConsoles"
        Effect    = "Allow"
        Action    = ["ec2:StartInstances", "ec2:StopInstances", "ec2:RebootInstances", "ec2:GetConsoleOutput"]
        Resource  = "arn:aws:ec2:${local.fcvm_moves_region}:${local.fcvm_fleet_account_id}:instance/*"
        Condition = { StringEquals = { "aws:ResourceTag/Moves" = "stage" } }
      },
      {
        Sid       = "SeeTheMachines"
        Effect    = "Allow"
        Action    = ["ec2:DescribeInstances", "cloudwatch:GetMetricStatistics"]
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = local.fcvm_moves_region } }
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "fcvm_moves_project" {
  provider   = aws.fcvm_fleet
  role       = aws_iam_role.fcvm_fleet_terraform.name
  policy_arn = aws_iam_policy.fcvm_moves_project.arn
}

# ------------------------------------------------------------------------------------------------ network
data "aws_availability_zones" "fcvm_moves" {
  provider = aws.fcvm_fleet
  state    = "available"
}

resource "aws_vpc" "fcvm_moves" {
  for_each             = local.fcvm_moves_up
  provider             = aws.fcvm_fleet
  cidr_block           = each.value.cidr
  enable_dns_support   = true
  enable_dns_hostnames = true
  tags                 = { Name = "fcvm-moves-${each.key}", Managed = "terraform" }
}

resource "aws_internet_gateway" "fcvm_moves" {
  for_each = local.fcvm_moves_up
  provider = aws.fcvm_fleet
  vpc_id   = aws_vpc.fcvm_moves[each.key].id
  tags     = { Name = "fcvm-moves-${each.key}" }
}

resource "aws_subnet" "fcvm_moves_public" {
  for_each          = local.fcvm_moves_up
  provider          = aws.fcvm_fleet
  vpc_id            = aws_vpc.fcvm_moves[each.key].id
  availability_zone = data.aws_availability_zones.fcvm_moves.names[0]
  cidr_block        = cidrsubnet(each.value.cidr, 2, 0)
  tags              = { Name = "fcvm-moves-${each.key}-public" }
}

resource "aws_subnet" "fcvm_moves_private" {
  for_each          = local.fcvm_moves_up
  provider          = aws.fcvm_fleet
  vpc_id            = aws_vpc.fcvm_moves[each.key].id
  availability_zone = data.aws_availability_zones.fcvm_moves.names[0]
  cidr_block        = cidrsubnet(each.value.cidr, 2, 1)
  tags              = { Name = "fcvm-moves-${each.key}-private" }
}

resource "aws_route_table" "fcvm_moves_public" {
  for_each = local.fcvm_moves_up
  provider = aws.fcvm_fleet
  vpc_id   = aws_vpc.fcvm_moves[each.key].id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.fcvm_moves[each.key].id
  }
  tags = { Name = "fcvm-moves-${each.key}-public" }
}

resource "aws_route_table" "fcvm_moves_private" {
  for_each = local.fcvm_moves_up
  provider = aws.fcvm_fleet
  vpc_id   = aws_vpc.fcvm_moves[each.key].id
  tags     = { Name = "fcvm-moves-${each.key}-private" }
}

resource "aws_route_table_association" "fcvm_moves_public" {
  for_each       = local.fcvm_moves_up
  provider       = aws.fcvm_fleet
  subnet_id      = aws_subnet.fcvm_moves_public[each.key].id
  route_table_id = aws_route_table.fcvm_moves_public[each.key].id
}

resource "aws_route_table_association" "fcvm_moves_private" {
  for_each       = local.fcvm_moves_up
  provider       = aws.fcvm_fleet
  subnet_id      = aws_subnet.fcvm_moves_private[each.key].id
  route_table_id = aws_route_table.fcvm_moves_private[each.key].id
}

resource "aws_vpc_endpoint" "fcvm_moves_s3" {
  for_each          = local.fcvm_moves_up
  provider          = aws.fcvm_fleet
  vpc_id            = aws_vpc.fcvm_moves[each.key].id
  service_name      = "com.amazonaws.${local.fcvm_moves_region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.fcvm_moves_public[each.key].id, aws_route_table.fcvm_moves_private[each.key].id]
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "ThisDemosBucket"
      Effect    = "Allow"
      Principal = "*"
      Action    = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket"]
      Resource  = [aws_s3_bucket.fcvm_moves.arn, "${aws_s3_bucket.fcvm_moves.arn}/*"]
    }]
  })
  tags = { Name = "fcvm-moves-${each.key}-s3" }
}

# inside: the router, the proxies and the hosts, to each other (SSH, the tunnels, fcvm's proxy) and to S3.
# router: HTTPS from anybody, for both its names; HTTP from anybody, for the certificates; anything out.
# echo:   the router's VM address only.
resource "aws_security_group" "fcvm_moves" {
  for_each = merge([for stack in keys(local.fcvm_moves_up) : {
    for group in ["inside", "router", "echo"] : "${stack}-${group}" => { stack = stack, group = group }
  }]...)
  provider    = aws.fcvm_fleet
  name        = "fcvm-moves-${each.key}"
  description = "fcvm moves demo security group"
  vpc_id      = aws_vpc.fcvm_moves[each.value.stack].id
  tags        = { Name = "fcvm-moves-${each.key}" }
}

resource "aws_vpc_security_group_ingress_rule" "fcvm_moves_inside" {
  for_each                     = local.fcvm_moves_up
  provider                     = aws.fcvm_fleet
  security_group_id            = aws_security_group.fcvm_moves["${each.key}-inside"].id
  referenced_security_group_id = aws_security_group.fcvm_moves["${each.key}-inside"].id
  ip_protocol                  = "-1"
  description                  = "each other"
}

resource "aws_vpc_security_group_egress_rule" "fcvm_moves_inside" {
  for_each                     = local.fcvm_moves_up
  provider                     = aws.fcvm_fleet
  security_group_id            = aws_security_group.fcvm_moves["${each.key}-inside"].id
  referenced_security_group_id = aws_security_group.fcvm_moves["${each.key}-inside"].id
  ip_protocol                  = "-1"
  description                  = "each other"
}

resource "aws_vpc_security_group_egress_rule" "fcvm_moves_s3" {
  for_each          = local.fcvm_moves_up
  provider          = aws.fcvm_fleet
  security_group_id = aws_security_group.fcvm_moves["${each.key}-inside"].id
  prefix_list_id    = aws_vpc_endpoint.fcvm_moves_s3[each.key].prefix_list_id
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  description       = "S3"
}

resource "aws_vpc_security_group_ingress_rule" "fcvm_moves_public_http" {
  for_each          = local.fcvm_moves_up
  provider          = aws.fcvm_fleet
  security_group_id = aws_security_group.fcvm_moves["${each.key}-router"].id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 80
  to_port           = 80
  description       = "certificates, by HTTP-01"
}

resource "aws_vpc_security_group_ingress_rule" "fcvm_moves_public_https" {
  for_each          = local.fcvm_moves_up
  provider          = aws.fcvm_fleet
  security_group_id = aws_security_group.fcvm_moves["${each.key}-router"].id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  description       = "the director and the VM"
}

resource "aws_vpc_security_group_ingress_rule" "fcvm_moves_echo" {
  for_each          = local.fcvm_moves_up
  provider          = aws.fcvm_fleet
  security_group_id = aws_security_group.fcvm_moves["${each.key}-echo"].id
  cidr_ipv4         = "${aws_eip.fcvm_moves["${each.key}-vm"].public_ip}/32"
  ip_protocol       = "tcp"
  from_port         = 7007
  to_port           = 7007
  description       = "the VM, as the router shows it"
}

resource "aws_vpc_security_group_egress_rule" "fcvm_moves_router_out" {
  for_each          = local.fcvm_moves_up
  provider          = aws.fcvm_fleet
  security_group_id = aws_security_group.fcvm_moves["${each.key}-router"].id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
  description       = "ACME, CloudWatch and the echo server"
}

resource "aws_vpc_security_group_egress_rule" "fcvm_moves_echo_s3" {
  for_each          = local.fcvm_moves_up
  provider          = aws.fcvm_fleet
  security_group_id = aws_security_group.fcvm_moves["${each.key}-echo"].id
  prefix_list_id    = aws_vpc_endpoint.fcvm_moves_s3[each.key].prefix_list_id
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  description       = "S3, for its first boot"
}

# fcvm-fleet us-east-2 already uses 4 of its 5 default Elastic IPs for staging and production DNS;
# each fcvm-moves stack allocates 3 (events, vm, echo), so the region's quota is 10 (stage + prod).
resource "aws_servicequotas_service_quota" "fcvm_moves_eips" {
  provider     = aws.fcvm_fleet
  service_code = "ec2"
  quota_code   = "L-0263D0A3"
  value        = 10
}

resource "aws_eip" "fcvm_moves" {
  for_each = local.fcvm_moves_addresses
  provider = aws.fcvm_fleet
  domain   = "vpc"
  tags     = { Name = "fcvm-moves-${each.key}" }
}

resource "aws_eip_association" "fcvm_moves" {
  for_each             = local.fcvm_moves_addresses
  provider             = aws.fcvm_fleet
  allocation_id        = aws_eip.fcvm_moves[each.key].id
  network_interface_id = aws_instance.fcvm_moves[each.value.machine].primary_network_interface_id
  private_ip_address   = cidrhost(local.fcvm_moves_up[each.value.stack].cidr, each.value.at)
}

# Not through Cloudflare's proxy: the demo is about TCP connections that stay open, so they end in the VM.
resource "cloudflare_dns_record" "fcvm_moves" {
  for_each = { for name, address in local.fcvm_moves_addresses : name => address if !endswith(name, "-echo") }
  zone_id  = var.fcvm_dev_zone_id
  name     = "${endswith(each.key, "-vm") ? "vm." : ""}${local.fcvm_moves_up[each.value.stack].host}"
  type     = "A"
  content  = aws_eip.fcvm_moves[each.key].public_ip
  proxied  = false
  ttl      = 300
  comment  = "fcvm moves demo, ${each.value.stack} (fcvm-moves.tf)"
}

# ------------------------------------------------------------------------------------------------ keys
# Made once and kept in the state, as fcvm's other keys are. fcvm's proxies and hosts know each other by a CA that is
# used for nothing else (the same shape as `fcvm proxy certs` makes).
resource "tls_private_key" "fcvm_moves_server" {
  for_each  = local.fcvm_moves_machines
  algorithm = "ED25519"
}

resource "tls_private_key" "fcvm_moves_director" {
  for_each  = local.fcvm_moves_up
  algorithm = "ED25519"
}

resource "tls_private_key" "fcvm_moves_host" {
  for_each  = local.fcvm_moves_up
  algorithm = "ED25519"
}

resource "tls_private_key" "fcvm_moves_ca" {
  for_each    = local.fcvm_moves_up
  algorithm   = "ECDSA"
  ecdsa_curve = "P256"
}

resource "tls_self_signed_cert" "fcvm_moves" {
  for_each              = local.fcvm_moves_up
  private_key_pem       = tls_private_key.fcvm_moves_ca[each.key].private_key_pem
  is_ca_certificate     = true
  validity_period_hours = 24 * 3650
  allowed_uses          = ["cert_signing", "crl_signing"]
  subject {
    common_name = "fcvm-moves-${each.key}"
  }
}

resource "tls_private_key" "fcvm_moves_tls" {
  for_each    = local.fcvm_moves_tls
  algorithm   = "ECDSA"
  ecdsa_curve = "P256"
}

resource "tls_cert_request" "fcvm_moves" {
  for_each        = local.fcvm_moves_tls
  private_key_pem = tls_private_key.fcvm_moves_tls[each.key].private_key_pem
  dns_names       = [startswith(each.value.role, "proxy") ? "fcvm-proxy" : each.value.role]
  subject {
    common_name = startswith(each.value.role, "proxy") ? "fcvm-proxy" : each.value.role
  }
}

resource "tls_locally_signed_cert" "fcvm_moves" {
  for_each              = local.fcvm_moves_tls
  cert_request_pem      = tls_cert_request.fcvm_moves[each.key].cert_request_pem
  ca_private_key_pem    = tls_private_key.fcvm_moves_ca[each.value.stack].private_key_pem
  ca_cert_pem           = tls_self_signed_cert.fcvm_moves[each.value.stack].cert_pem
  validity_period_hours = 24 * 3650
  allowed_uses          = ["digital_signature", startswith(each.value.role, "proxy") ? "server_auth" : "client_auth"]
}

resource "aws_s3_object" "fcvm_moves_files" {
  for_each               = local.fcvm_moves_machines
  provider               = aws.fcvm_fleet
  bucket                 = aws_s3_bucket.fcvm_moves.id
  key                    = "${each.value.stack}/files/${each.value.role}"
  content                = jsonencode(local.fcvm_moves_files[each.key])
  content_type           = "application/json"
  server_side_encryption = "AES256"
}

# ------------------------------------------------------------------------------------------------ machines
resource "aws_iam_role" "fcvm_moves" {
  for_each = local.fcvm_moves_machines
  provider = aws.fcvm_fleet
  name     = "fcvm-moves-${each.key}"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
  tags = { Name = "fcvm-moves-${each.key}", Managed = "terraform" }
}

resource "aws_iam_role_policy" "fcvm_moves" {
  for_each = local.fcvm_moves_machines
  provider = aws.fcvm_fleet
  name     = "moves"
  role     = aws_iam_role.fcvm_moves[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [for statement in [
      {
        roles  = keys(local.fcvm_moves_roles)
        Sid    = "ItsBundleAndFiles"
        Action = ["s3:GetObject"]
        Resource = [
          "${aws_s3_bucket.fcvm_moves.arn}/bundles/${local.fcvm_moves_up[each.value.stack].bundle}.tar.zst",
          "${aws_s3_bucket.fcvm_moves.arn}/${each.value.stack}/files/${each.value.role}",
        ]
        Condition = {}
      },
      {
        roles     = ["proxy1", "proxy2"]
        Sid       = "WhereEachVmIs"
        Action    = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
        Resource  = ["${aws_s3_bucket.fcvm_moves.arn}/${each.value.stack}/vms/*"]
        Condition = {}
      },
      {
        roles     = ["proxy1", "proxy2"]
        Sid       = "ListThem"
        Action    = ["s3:ListBucket"]
        Resource  = [aws_s3_bucket.fcvm_moves.arn]
        Condition = { StringLike = { "s3:prefix" = "${each.value.stack}/vms/*" } }
      },
      {
        roles     = ["router"]
        Sid       = "SayWhetherAPageWasHere"
        Action    = ["cloudwatch:PutMetricData"]
        Resource  = ["*"]
        Condition = { StringEquals = { "cloudwatch:namespace" = "FCVM/Moves" } }
      },
      ] : merge(
      { Sid = statement.Sid, Effect = "Allow", Action = statement.Action, Resource = statement.Resource },
      length(statement.Condition) > 0 ? { Condition = statement.Condition } : {},
    ) if contains(statement.roles, each.value.role)]
  })
}

resource "aws_iam_instance_profile" "fcvm_moves" {
  for_each = local.fcvm_moves_machines
  provider = aws.fcvm_fleet
  name     = "fcvm-moves-${each.key}"
  role     = aws_iam_role.fcvm_moves[each.key].name
}

data "aws_ami" "fcvm_moves" {
  provider    = aws.fcvm_fleet
  most_recent = true
  owners      = ["099720109477"]
  filter {
    name   = "name"
    values = ["ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*"]
  }
}

resource "aws_instance" "fcvm_moves" {
  for_each               = local.fcvm_moves_machines
  provider               = aws.fcvm_fleet
  ami                    = data.aws_ami.fcvm_moves.id
  instance_type          = each.value.type
  subnet_id              = each.value.public ? aws_subnet.fcvm_moves_public[each.value.stack].id : aws_subnet.fcvm_moves_private[each.value.stack].id
  private_ip             = each.value.ip
  secondary_private_ips  = each.value.role == "router" ? [cidrhost(local.fcvm_moves_up[each.value.stack].cidr, local.fcvm_moves_vm_at)] : null
  vpc_security_group_ids = [for group in each.value.groups : aws_security_group.fcvm_moves["${each.value.stack}-${group}"].id]
  iam_instance_profile   = aws_iam_instance_profile.fcvm_moves[each.key].name

  dynamic "cpu_options" {
    for_each = startswith(each.value.role, "host-") ? [1] : []
    content {
      nested_virtualization = "enabled"
    }
  }
  dynamic "credit_specification" {
    for_each = startswith(each.value.type, "t3a.") ? [1] : []
    content {
      cpu_credits = "standard"
    }
  }
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }
  root_block_device {
    volume_type = "gp3"
    volume_size = each.value.disk
    encrypted   = true
  }

  # A change of its files replaces it, as one of its bundle does.
  user_data_replace_on_change = true
  user_data = join("\n", [
    templatefile("${path.module}/scripts/fcvm-moves-boot.sh.tftpl", {
      ROLE       = each.value.role
      REGION     = local.fcvm_moves_region
      BUCKET     = aws_s3_bucket.fcvm_moves.id
      FILES      = aws_s3_object.fcvm_moves_files[each.key].key
      BUNDLE     = local.fcvm_moves_up[each.value.stack].bundle
      IP_OPTIONS = each.value.role == "router" ? local.linux_ip_options_bootstrap : ""
    }),
    "# files ${nonsensitive(sha256(jsonencode(local.fcvm_moves_files[each.key])))}",
  ])

  # A new Ubuntu image comes with the next bundle, not by itself.
  lifecycle {
    ignore_changes = [ami]
  }

  tags       = { Name = "fcvm-moves-${each.key}", Moves = each.value.stack, Managed = "terraform" }
  depends_on = [aws_iam_role_policy.fcvm_moves, aws_vpc_endpoint.fcvm_moves_s3, aws_route_table_association.fcvm_moves_private, aws_route_table_association.fcvm_moves_public]
}

# ------------------------------------------------------------------------------------------------ stop and start
data "archive_file" "fcvm_moves_power" {
  type        = "zip"
  output_path = "${path.module}/.terraform/fcvm-moves-power.zip"
  source {
    content  = file("${path.module}/scripts/fcvm-moves-power.py")
    filename = "index.py"
  }
}

resource "aws_cloudwatch_log_group" "fcvm_moves_power" {
  for_each          = local.fcvm_moves_up
  provider          = aws.fcvm_fleet
  name              = "/aws/lambda/fcvm-moves-${each.key}-power"
  retention_in_days = 14
}

resource "aws_iam_role" "fcvm_moves_power" {
  for_each = local.fcvm_moves_up
  provider = aws.fcvm_fleet
  name     = "fcvm-moves-${each.key}-power"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy" "fcvm_moves_power" {
  for_each = local.fcvm_moves_up
  provider = aws.fcvm_fleet
  name     = "power"
  role     = aws_iam_role.fcvm_moves_power[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "StartAndStopThisStack"
        Effect    = "Allow"
        Action    = ["ec2:StartInstances", "ec2:StopInstances"]
        Resource  = "arn:aws:ec2:${local.fcvm_moves_region}:${local.fcvm_fleet_account_id}:instance/*"
        Condition = { StringEquals = { "aws:ResourceTag/Moves" = each.key } }
      },
      {
        Sid      = "SeeIt"
        Effect   = "Allow"
        Action   = ["ec2:DescribeInstances", "cloudwatch:GetMetricStatistics"]
        Resource = "*"
      },
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.fcvm_moves_power[each.key].arn}:*"
      },
    ]
  })
}

resource "aws_lambda_function" "fcvm_moves_power" {
  for_each         = local.fcvm_moves_up
  provider         = aws.fcvm_fleet
  function_name    = "fcvm-moves-${each.key}-power"
  description      = "Stops the fcvm moves demo after two days without a visitor, and starts it for the next one"
  role             = aws_iam_role.fcvm_moves_power[each.key].arn
  handler          = "index.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  timeout          = 30
  filename         = data.archive_file.fcvm_moves_power.output_path
  source_code_hash = data.archive_file.fcvm_moves_power.output_base64sha256
  # Anybody may call it, so it cannot take the account's concurrency or cost much.
  reserved_concurrent_executions = 2
  environment {
    variables = { DEMO = each.key }
  }
  depends_on = [aws_cloudwatch_log_group.fcvm_moves_power, aws_iam_role_policy.fcvm_moves_power]
}

# Public: the page calls it from the visitor's browser when the director does not answer. All it does then is start this
# stack's machines, which is what a visit is for.
resource "aws_lambda_function_url" "fcvm_moves_power" {
  for_each           = local.fcvm_moves_up
  provider           = aws.fcvm_fleet
  function_name      = aws_lambda_function.fcvm_moves_power[each.key].function_name
  authorization_type = "NONE"
  cors {
    allow_origins = [each.value.site]
    allow_methods = ["POST"]
    allow_headers = ["content-type"]
    max_age       = 86400
  }
}

# The site's deploy (ejc3/fcvm fleet-web-deploy.yml) gives the address to the page. Production's is with its environment's
# other variables (fcvm-fleet-prod-ci.tf).
resource "github_actions_environment_variable" "fcvm_moves_wake" {
  for_each      = { for name, url in aws_lambda_function_url.fcvm_moves_power : name => url.function_url if name == "stage" }
  provider      = github.agents_md
  repository    = "fcvm"
  environment   = github_repository_environment.workers_deploy_ejc3["fcvm"].environment
  variable_name = "MOVES_WAKE_URL"
  value         = each.value
}

resource "aws_lambda_permission" "fcvm_moves_power_url" {
  for_each               = local.fcvm_moves_up
  provider               = aws.fcvm_fleet
  statement_id           = "url"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.fcvm_moves_power[each.key].function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "fcvm_moves_power_through_url" {
  for_each                 = local.fcvm_moves_up
  provider                 = aws.fcvm_fleet
  statement_id             = "through-url"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.fcvm_moves_power[each.key].function_name
  principal                = "*"
  invoked_via_function_url = true
}

resource "aws_cloudwatch_event_rule" "fcvm_moves_quiet" {
  for_each            = local.fcvm_moves_up
  provider            = aws.fcvm_fleet
  name                = "fcvm-moves-${each.key}-quiet"
  description         = "Stop the fcvm moves demo once two days have passed without a visitor"
  schedule_expression = "rate(1 hour)"
}

resource "aws_cloudwatch_event_target" "fcvm_moves_quiet" {
  for_each = local.fcvm_moves_up
  provider = aws.fcvm_fleet
  rule     = aws_cloudwatch_event_rule.fcvm_moves_quiet[each.key].name
  arn      = aws_lambda_function.fcvm_moves_power[each.key].arn
  input    = jsonencode({ check = "quiet" })
}

resource "aws_lambda_permission" "fcvm_moves_quiet" {
  for_each      = local.fcvm_moves_up
  provider      = aws.fcvm_fleet
  statement_id  = "quiet"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.fcvm_moves_power[each.key].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.fcvm_moves_quiet[each.key].arn
}
