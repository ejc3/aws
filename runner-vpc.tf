# Isolated VPC for GitHub Runners
# No connectivity to main VPC - internet only

resource "aws_vpc" "runner" {
  count                            = var.enable_github_runner ? 1 : 0
  cidr_block                       = "10.1.0.0/16"
  enable_dns_hostnames             = true
  enable_dns_support               = true
  assign_generated_ipv6_cidr_block = true

  tags = {
    Name = "github-runner-vpc"
  }
}

resource "aws_internet_gateway" "runner" {
  count  = var.enable_github_runner ? 1 : 0
  vpc_id = aws_vpc.runner[0].id

  tags = {
    Name = "github-runner-igw"
  }
}

resource "aws_subnet" "runner" {
  count                   = var.enable_github_runner ? 1 : 0
  vpc_id                  = aws_vpc.runner[0].id
  cidr_block              = "10.1.1.0/24"
  availability_zone       = "us-west-1a"
  map_public_ip_on_launch = true

  # IPv6 support
  ipv6_cidr_block                 = cidrsubnet(aws_vpc.runner[0].ipv6_cidr_block, 8, 1)
  assign_ipv6_address_on_creation = true

  tags = {
    Name = "github-runner-subnet"
  }
}

resource "aws_route_table" "runner" {
  count  = var.enable_github_runner ? 1 : 0
  vpc_id = aws_vpc.runner[0].id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.runner[0].id
  }

  route {
    ipv6_cidr_block = "::/0"
    gateway_id      = aws_internet_gateway.runner[0].id
  }

  tags = {
    Name = "github-runner-rt"
  }
}

resource "aws_route_table_association" "runner" {
  count          = var.enable_github_runner ? 1 : 0
  subnet_id      = aws_subnet.runner[0].id
  route_table_id = aws_route_table.runner[0].id
}

# Second runner subnet, in us-west-1c. A spot pool is one instance type in one AZ, so
# walking more types in us-west-1a could not get past an AZ-wide shortage: over the 7
# days to 2026-09-13, 78% of ARM launch attempts there got no instance, while us-west-1c
# ARM metal spot was 60-67% cheaper with a better placement score (4 against 2).
#
# Its own Name on purpose: fcvm's scripts/build-ami.sh finds the AMI builder's subnet by
# the exact tag Name=github-runner-subnet and refuses to run unless that matches one
# subnet. The builder stays in us-west-1a (github-ami-builder.tf).
resource "aws_subnet" "runner_us_west_1c" {
  count                   = var.enable_github_runner ? 1 : 0
  vpc_id                  = aws_vpc.runner[0].id
  cidr_block              = "10.1.2.0/24"
  availability_zone       = "us-west-1c"
  map_public_ip_on_launch = true

  # IPv6 support, as in us-west-1a: user data refuses to register without it
  ipv6_cidr_block                 = cidrsubnet(aws_vpc.runner[0].ipv6_cidr_block, 8, 2)
  assign_ipv6_address_on_creation = true

  tags = {
    Name = "github-runner-subnet-us-west-1c"
  }
}

resource "aws_route_table_association" "runner_us_west_1c" {
  count          = var.enable_github_runner ? 1 : 0
  subnet_id      = aws_subnet.runner_us_west_1c[0].id
  route_table_id = aws_route_table.runner[0].id
}

locals {
  # Where the fcvm metal runners may run, in launch order, PRIMARY FIRST. A launch walks every subnet and instance type
  # of the primary, then, once every pool there has refused (any refusal for spot; capacity or quota for on-demand),
  # those of the next region, with that region's own AMI (a region with none is skipped), subnets and security group
  # (local.runner_fcvm_launch_networks, the webhook's LAUNCH_NETWORKS), as far as the invocation's time allows. A
  # capacity or quota refusal is remembered for 10 minutes, so later launches start with the pools that have not just
  # refused, in either region. Every listed region is read on every launch decision, and a read that fails there fails
  # the launch. Every region listed is also counted, reused, reaped and allowed by IAM: exactly the listed regions'
  # subnets, security groups and AMIs. Ohio (ohio.tf) is primary: its metal spot is 15-65% cheaper than us-west-1's,
  # where the runners ran until the 2026-10 move and which is the fallback now (owner, 2026-11-24: "Make sure CI spreads
  # out across regions"). The control plane (SSM, DynamoDB, the Lambdas) stays in us-west-1.
  runner_regions        = ["us-east-2", "us-west-1"]
  runner_primary_region = local.runner_regions[0]
  runner_networks = var.enable_github_runner ? {
    "us-west-1" = { subnets = concat(aws_subnet.runner_us_west_1c, aws_subnet.runner), security_group = aws_security_group.runner[0] }
    "us-east-2" = { subnets = aws_subnet.ohio_runner, security_group = aws_security_group.ohio_runner[0] }
  } : {}
  # Every listed region's launch network, in launch order: the webhook's LAUNCH_NETWORKS.
  runner_fcvm_launch_networks = var.enable_github_runner ? [for r in local.runner_regions : {
    region            = r
    security_group_id = local.runner_networks[r].security_group.id
    subnets           = [for subnet in local.runner_networks[r].subnets : { subnet_id = subnet.id, availability_zone = subnet.availability_zone }]
  }] : []
  # The primary's alone, for the controller code from before region fallback during the apply (LAUNCH_SUBNETS).
  runner_fcvm_launch_subnets = var.enable_github_runner ? local.runner_networks[local.runner_primary_region].subnets : []
  runner_fcvm_security_group = var.enable_github_runner ? local.runner_networks[local.runner_primary_region].security_group : null
  # Every subnet and security group in any listed region, for IAM: a launch may fall back to any of them, and a host
  # there must stay manageable. Built from the same runner_networks entries as runner_fcvm_launch_networks.
  runner_fcvm_subnet_arns = var.enable_github_runner ? flatten([for r in local.runner_regions : local.runner_networks[r].subnets[*].arn]) : []
  runner_fcvm_sg_arns     = var.enable_github_runner ? [for r in local.runner_regions : local.runner_networks[r].security_group.arn] : []
  # Where the control plane lives: SSM bootstrap credentials, the registration table, the Lambdas.
  runner_control_region = var.aws_region
}

locals {
  # The us-west-1 runner subnets, most preferred first: where the app runners
  # (runner-app.tf) and their image builder (runner-app-image.tf) launch. Their
  # controllers try every instance type in one subnet before the next (LAUNCH_SUBNETS),
  # and their launch IAM grants are pinned to exactly this list, so a subnet a launcher
  # tries is always one its runner is allowed to boot in. The fcvm runners' subnets per
  # region are runner_networks above.
  runner_launch_subnets     = concat(aws_subnet.runner_us_west_1c, aws_subnet.runner)
  runner_launch_subnet_arns = local.runner_launch_subnets[*].arn
}

# Security group - SSH only from fcvm's own runners and the operator EIPs, outbound for internet.
#
# Runner-to-runner SSH is limited to THIS group (self), not the whole runner VPC CIDR: the VPC
# also holds Pattern C's app runners (runner-app.tf), which run other repos' code and must not
# reach these metal hosts' sshd. Runners hold no private keys (only dev_to_runner's public half),
# and operator SSH comes from the EIPs below, so nothing legitimate used the wider CIDR.
resource "aws_security_group" "runner" {
  count       = var.enable_github_runner ? 1 : 0
  name        = "github-runner-sg"
  description = "GitHub runner - SSH + outbound internet"
  vpc_id      = aws_vpc.runner[0].id

  ingress {
    from_port = 22
    to_port   = 22
    protocol  = "tcp"
    self      = true # fcvm runner-to-runner only
    cidr_blocks = concat(
      [
        "${aws_eip.jumpbox[0].public_ip}/32", # jumpbox (management host)
        "${aws_eip.x86_dev[0].public_ip}/32", # fcvm-metal-x86 dev server
      ],
      [for ip in local.fcvm_arm_active_public_ips : "${ip}/32"], # active fcvm-metal-arm dev server
    )
    description = "SSH from fcvm runners (self) + operator EIPs (jumpbox, dev servers); SSM elsewhere"
  }

  egress {
    from_port        = 0
    to_port          = 0
    protocol         = "-1"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
    description      = "Internet access"
  }

  tags = {
    Name = "github-runner-sg"
  }
}

# Job-host credentials: SSM agent connectivity and an own-instance bootstrap
# credential, never the reusable runner PAT. Publish only after live job/drain gates.
resource "aws_iam_role" "runner" {
  count = var.enable_github_runner ? 1 : 0
  name  = "github-runner-instance-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "runner_ssm" {
  count      = var.enable_github_runner ? 1 : 0
  role       = aws_iam_role.runner[0].name
  policy_arn = aws_iam_policy.ssm_managed_instance.arn
  lifecycle {
    create_before_destroy = true
  }
  # Establish the explicit payload denies before the old broad Core attachment
  # is replaced; the overlapping attachments must not reopen PAT access.
  depends_on = [aws_iam_role_policy.runner]
}

resource "aws_iam_role_policy" "runner" {
  count = var.enable_github_runner ? 1 : 0
  name  = "github-runner-policy"
  role  = aws_iam_role.runner[0].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid         = "DenyReusableParameterPayloads"
        Effect      = "Deny"
        Action      = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParameterHistory", "ssm:GetParametersByPath"]
        NotResource = "arn:aws:ssm:us-west-1:${data.aws_caller_identity.current.account_id}:parameter/github-runner/bootstrap/*"
      },
      {
        # An ancestor-path request can expose a denied child parameter. Bootstrap
        # needs only a single current value, so deny all batch/history/path reads,
        # including /, /github-runner and the bootstrap parent path, everywhere.
        Sid      = "DenyBulkAndHistoricalParameterPayloads"
        Effect   = "Deny"
        Action   = ["ssm:GetParameters", "ssm:GetParameterHistory", "ssm:GetParametersByPath"]
        Resource = "*"
      },
      {
        Sid      = "DescribeIpv6Interfaces"
        Effect   = "Allow"
        Action   = "ec2:DescribeNetworkInterfaces"
        Resource = "*"
      },
      {
        Sid      = "AssignRunnerIpv6"
        Effect   = "Allow"
        Action   = "ec2:AssignIpv6Addresses"
        Resource = [for r in local.runner_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:network-interface/*"]
        Condition = {
          StringEquals = { "aws:ResourceTag/Role" = "github-runner" }
          ArnEquals    = { "ec2:Subnet" = local.runner_fcvm_subnet_arns }
        }
      },
      {
        # Write-only exit evidence (#1277): when fcvm-runner-job `after` powers off a host after
        # an abnormal runner service exit, it ships the last runner journal lines and /proc/loadavg
        # here before poweroff. No read/describe permissions.
        Sid       = "ReportRunnerExit"
        Effect    = "Allow"
        Action    = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource  = "${aws_cloudwatch_log_group.runner_exit[0].arn}:log-stream:*"
        Condition = { Null = { "ec2:SourceInstanceARN" = "false" } }
      }
    ]
  })
  # Own-bootstrap read/delete and the null-guarded own-ARN DynamoDB claim remain
  # in the unchanged additive runner_bootstrap policy. Do not depend on user data
  # here: that document already depends on this grant; runtime gates are separate.
}

resource "aws_iam_instance_profile" "runner" {
  count = var.enable_github_runner ? 1 : 0
  name  = "github-runner-profile"
  role  = aws_iam_role.runner[0].name
}
