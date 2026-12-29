# fcvm-fleet-account.tf
#
# A member account of its own for fcvm's GPU VM wall (ejc3/aws#604; design: ejc3/fcvm#1136, docs/fleet/ARCHITECTURE.md),
# built from here as the constellation account is (constellation-account.tf). The fleet runs always-on spot GPU hosts that
# serve the public internet (TCP 443) with workloads viewers can steer, so it is contained by an account boundary: nothing
# in this (management) account or any other member account trusts anything in fcvm-fleet; no VPC peering, no shared
# subnets, no resource policy names it. Owner, 2026-10-22: "its good make it so".
#
# - Regions: us-east-2, us-west-2 and us-east-1 (local.fcvm_fleet_regions), each a provider alias below. A service control
#   policy on the OU denies every regional action elsewhere, denies leaving the organization, and denies IAM users and
#   access keys (roles only).
# - Applied two ways: the fleet's infrastructure from here (fcvm-fleet.tf, a jumpbox through OrganizationAccountAccessRole),
#   and the fcvm project from fcvm-metal-arm through `fcvm-fleet-terraform` (gpubox, coordinator diagnostics, guarded
#   drills and the project's operations Terraform; one-hour sessions pinned to fcvm-arm's instance).
# - CI cannot assume a role in this account. Its management-account role may publish to the coordinator's ECR repository
#   and invoke the image-only release function (fcvm-fleet-ci.tf). Only that function assumes the scoped release role;
#   neither has Terraform-state or reusable-credential access.
# - Quotas (ejc3/aws#605, #913): 960 vCPU of G spot in us-east-1 (production's two hosts and replacements, staging's
#   host and replacement, persistent tile spot requests and image-factory/draining overlap; bumped from 480 after
#   MaxSpotInstanceCountExceeded pushed wakes to on-demand g4dn.metal on 2026-12-28); one region is enough. 384 vCPU of
#   Standard spot and of Standard on demand there for the renders host class (fcvm-fleet.tf), a CPU-only type outside
#   the G quotas, and 768 more of Standard spot for the Starts host class.
#   96 vCPU of Standard on demand in us-west-2 for the image factory's renders builder (fcvm-fleet-ami-pipeline.tf).
#
# First apply: the provider aliases need the account id, so apply the account first
# (-target=aws_organizations_account.fcvm_fleet), then everything.

locals {
  fcvm_fleet_regions         = ["us-east-2", "us-west-2", "us-east-1"]
  fcvm_fleet_home_region     = "us-east-2"
  fcvm_fleet_account_id      = aws_organizations_account.fcvm_fleet.id
  fcvm_fleet_terraform_role  = "arn:aws:iam::${aws_organizations_account.fcvm_fleet.id}:role/fcvm-fleet-terraform"
  fcvm_fleet_access_role_arn = "arn:aws:iam::${aws_organizations_account.fcvm_fleet.id}:role/OrganizationAccountAccessRole"
  # G and VT spot vCPUs in us-east-1 (#605, #913): production's two awake g4dn.metal hosts (192), replacements while
  # reclaimed or rolling hosts drain (192+), staging's host and replacement (192), persistent g4dn.xlarge tile spot
  # requests (64-96) and headroom so wakes do not hit MaxSpotInstanceCountExceeded and fall back to $7.82/hr on-demand
  # g4dn.metal (observed 2026-12-28 at 480 vCPUs).
  fcvm_fleet_spot_g_vcpus = 960
  # On-demand G vCPUs in us-east-1 (ejc3/fcvm#1257): the wall's host (96) and its replacement while the old one shuts
  # down (96), the EC2 tiles started on demand (8 x 4), and the gpubox test hosts and AMI builders that share the
  # region (96 each, four at once). At 384 the wall's host was refused with VcpuLimitExceeded for 13 minutes on two
  # wakes of 2026-11-05 while two gpuboxes, an AMI builder and the tiles held the quota. Plus each stack's Lambda tiles,
  # whose Managed Instances are on-demand g4dn.xlarge in this account (fcvm-fleet-lambda.tf, 48 vCPUs a stack).
  fcvm_fleet_on_demand_g_base_vcpus = 768
  fcvm_fleet_on_demand_g_vcpus      = local.fcvm_fleet_on_demand_g_base_vcpus + 2 * local.fcvm_lambda_max_vcpus
  # Standard (A, C, D, H, I, M, R, T, Z) vCPUs in us-east-1 for the renders host class (fcvm-fleet.tf, m8gd.metal-24xl,
  # 96 vCPUs): one host per stack while its fleet is awake (staging and production, 2 x 96 = 192), and per stack the
  # replacement that overlaps a host while a spot interruption drains it (2 x 96 = 192). 384, for each market: the
  # coordinator tries spot first and takes the host or its replacement on demand when spot is refused, so either quota
  # can hold all four. Nothing for the image factory: its builders and verifiers launch on demand in us-west-2
  # (fcvm-fleet-ami-pipeline.tf, local.fcvm_ami_build_region), on that region's quotas. Nothing else in this account
  # launches a Standard type in us-east-1 from this repository.
  fcvm_fleet_standard_vcpus = 384
  # Standard spot also holds the Starts host class (c9gd.metal-48xl, 192 vCPUs), which runs only while someone watches
  # Starts and on spot only: the GPU host serves Starts when spot is refused, so nothing is added on demand. Per stack
  # one host (2 x 192) and one that is still shutting down when the next viewer asks for a host (2 x 192): 1,152.
  fcvm_fleet_spot_standard_vcpus = local.fcvm_fleet_standard_vcpus + 4 * 192
  # Standard on-demand vCPUs in us-west-2 for the image factory's renders track (fcvm-fleet-ami-pipeline.tf): one
  # m8gd.metal-24xl (96 vCPUs) at a time, since the renders validator launches only after the renders builder has
  # terminated, and the renders project runs one build at a time. The pair's builders are G and do not draw on it.
  fcvm_fleet_factory_standard_vcpus = 96
}

resource "aws_organizations_organizational_unit" "fcvm_fleet" {
  name      = "FcvmFleet"
  parent_id = data.aws_organizations_organization.current.roots[0].id
  tags      = { Purpose = "fcvm-fleet", Managed = "terraform" }
}

resource "aws_organizations_account" "fcvm_fleet" {
  name                       = "fcvm-fleet"
  email                      = local.fcvm_fleet_account_email
  parent_id                  = aws_organizations_organizational_unit.fcvm_fleet.id
  role_name                  = "OrganizationAccountAccessRole"
  iam_user_access_to_billing = "DENY"
  close_on_deletion          = false

  lifecycle {
    # A change of name or email replaces the account; guard against an accidental replace or destroy.
    prevent_destroy = true
    ignore_changes  = [role_name, iam_user_access_to_billing]
  }

  tags = { Purpose = "fcvm-fleet", Managed = "terraform" }
}

provider "aws" {
  alias  = "fcvm_fleet"
  region = "us-east-2"
  assume_role {
    role_arn = "arn:aws:iam::${aws_organizations_account.fcvm_fleet.id}:role/OrganizationAccountAccessRole"
  }
}

provider "aws" {
  alias  = "fcvm_fleet_west2"
  region = "us-west-2"
  assume_role {
    role_arn = "arn:aws:iam::${aws_organizations_account.fcvm_fleet.id}:role/OrganizationAccountAccessRole"
  }
}

provider "aws" {
  alias  = "fcvm_fleet_east1"
  region = "us-east-1"
  assume_role {
    role_arn = "arn:aws:iam::${aws_organizations_account.fcvm_fleet.id}:role/OrganizationAccountAccessRole"
  }
}

# ------------------------------------------------------------------------------------------------ the OU's guardrails
locals {
  fcvm_fleet_scp = {
    Version = "2012-10-17"
    Statement = [
      {
        # The global services stay usable from any console region (the same list as the Dolphin OU's policy).
        Sid       = "DenyOutsideTheFleetRegions"
        Effect    = "Deny"
        NotAction = local.dolphin_region_scp_global_actions
        Resource  = "*"
        Condition = { StringNotEquals = { "aws:RequestedRegion" = local.fcvm_fleet_regions } }
      },
      {
        Sid      = "DenyLeavingTheOrganization"
        Effect   = "Deny"
        Action   = "organizations:LeaveOrganization"
        Resource = "*"
      },
      {
        # Roles only: no IAM user, no long-lived access key, no console password, in this account.
        Sid      = "DenyIamUsersAndKeys"
        Effect   = "Deny"
        Action   = ["iam:CreateUser", "iam:CreateAccessKey", "iam:CreateLoginProfile", "iam:UpdateLoginProfile"]
        Resource = "*"
      },
      {
        # aws:RequestedRegion is the endpoint, not where a bucket goes.
        Sid      = "DenyBucketsOutsideTheFleetRegions"
        Effect   = "Deny"
        Action   = "s3:CreateBucket"
        Resource = "*"
        Condition = {
          StringNotEquals = { "s3:LocationConstraint" = local.fcvm_fleet_regions }
          Null            = { "s3:LocationConstraint" = "false" }
        }
      },
    ]
  }
}

resource "aws_organizations_policy" "fcvm_fleet_guardrails" {
  name        = "fcvm-fleet-guardrails"
  description = "fcvm-fleet OU: the fleet's three regions only, no leaving the organization, no IAM users or access keys (fcvm-fleet-account.tf)"
  type        = "SERVICE_CONTROL_POLICY"
  content     = jsonencode(local.fcvm_fleet_scp)
  depends_on  = [aws_organizations_organization.security]
}

resource "aws_organizations_policy_attachment" "fcvm_fleet_guardrails" {
  policy_id = aws_organizations_policy.fcvm_fleet_guardrails.id
  target_id = aws_organizations_organizational_unit.fcvm_fleet.id
}

resource "aws_s3_account_public_access_block" "fcvm_fleet" {
  provider                = aws.fcvm_fleet
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# ------------------------------------------------------------------------------------------------ state bucket
resource "aws_s3_bucket" "fcvm_fleet_terraform_state" {
  provider = aws.fcvm_fleet
  bucket   = "fcvm-fleet-terraform-state-${local.fcvm_fleet_account_id}"
  tags     = { Name = "fcvm-fleet-terraform-state", Managed = "terraform" }
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_versioning" "fcvm_fleet_terraform_state" {
  provider = aws.fcvm_fleet
  bucket   = aws_s3_bucket.fcvm_fleet_terraform_state.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_public_access_block" "fcvm_fleet_terraform_state" {
  provider                = aws.fcvm_fleet
  bucket                  = aws_s3_bucket.fcvm_fleet_terraform_state.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "fcvm_fleet_terraform_state" {
  provider = aws.fcvm_fleet
  bucket   = aws_s3_bucket.fcvm_fleet_terraform_state.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_ownership_controls" "fcvm_fleet_terraform_state" {
  provider = aws.fcvm_fleet
  bucket   = aws_s3_bucket.fcvm_fleet_terraform_state.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

# State can hold secret values: its objects are for the apply role and the management account's access role only.
resource "aws_s3_bucket_policy" "fcvm_fleet_terraform_state" {
  provider = aws.fcvm_fleet
  bucket   = aws_s3_bucket.fcvm_fleet_terraform_state.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.fcvm_fleet_terraform_state.arn, "${aws_s3_bucket.fcvm_fleet_terraform_state.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        Sid       = "StateObjectsForAppliersOnly"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource  = "${aws_s3_bucket.fcvm_fleet_terraform_state.arn}/*"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = [local.fcvm_fleet_terraform_role, local.fcvm_fleet_access_role_arn] } }
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.fcvm_fleet_terraform_state]
}

# ------------------------------------------------------------------------------------------------ apply role
resource "aws_iam_role" "fcvm_fleet_terraform" {
  provider             = aws.fcvm_fleet
  name                 = "fcvm-fleet-terraform"
  description          = "Applies fcvm's fleet Terraform. Assumable only from fcvm-metal-arm's instance (see ejc3/aws fcvm-fleet-account.tf)."
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "FcvmArmOnly"
      Effect    = "Allow"
      Principal = { AWS = aws_iam_role.dev_server.arn }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "ec2:SourceInstanceARN" = local.constellation_applier_instance_arn } }
    }]
  })
  tags = { Name = "fcvm-fleet-terraform", Managed = "terraform" }
}

# What fcvm-arm does in this account: fcvm's fleet/tools/gpubox.sh (and g-admission.sh) launch, drive and end
# short-lived GPU boxes. Separate policies below cover project operations. The account also holds certificates and tokens, staging's and
# production's, so the role is an allow list for exactly those calls (ejc3/aws#922), not AdministratorAccess: an
# administrator can reach any secret by reading it, by passing a role that can, or by changing what a role-holding
# workload runs (a launch template, an AMI pointer, a host through Run Command).
locals {
  fcvm_fleet_gpubox_purpose = "fcvm-fleet-gpubox" # gpubox.sh PURPOSE
  fcvm_fleet_gpubox_regions = ["us-west-2", "us-east-1"]
}

resource "aws_iam_role_policy" "fcvm_fleet_terraform_gpubox" {
  provider = aws.fcvm_fleet
  name     = "gpubox-only"
  role     = aws_iam_role.fcvm_fleet_terraform.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "Look"
        Effect = "Allow"
        Action = ["ec2:DescribeImages", "ec2:DescribeInstances", "ec2:DescribeInstanceTypeOfferings", "ec2:DescribeInstanceTypes",
        "ec2:DescribeSecurityGroups", "ec2:DescribeSubnets", "ssm:DescribeInstanceInformation", "ssm:GetCommandInvocation", "servicequotas:GetServiceQuota"]
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = local.fcvm_fleet_gpubox_regions } }
      },
      {
        Sid       = "ReadTheImageRelease"
        Effect    = "Allow"
        Action    = "ssm:GetParameter"
        Resource  = [for name in ["ami-release", "ami-release-copies"] : "arn:aws:ssm:*:${local.fcvm_fleet_account_id}:parameter/fcvm-fleet/${name}"]
        Condition = { StringEquals = { "aws:RequestedRegion" = local.fcvm_fleet_gpubox_regions } }
      },
      {
        Sid       = "LaunchOnlyGpuboxes"
        Effect    = "Allow"
        Action    = "ec2:RunInstances"
        Resource  = "arn:aws:ec2:*:${local.fcvm_fleet_account_id}:instance/*"
        Condition = { StringEquals = { "aws:RequestedRegion" = local.fcvm_fleet_gpubox_regions, "aws:RequestTag/Purpose" = local.fcvm_fleet_gpubox_purpose } }
      },
      {
        Sid    = "WhatALaunchUses"
        Effect = "Allow"
        Action = "ec2:RunInstances"
        Resource = ["arn:aws:ec2:*::image/*", "arn:aws:ec2:*:${local.fcvm_fleet_account_id}:subnet/*",
          "arn:aws:ec2:*:${local.fcvm_fleet_account_id}:security-group/*", "arn:aws:ec2:*:${local.fcvm_fleet_account_id}:network-interface/*",
        "arn:aws:ec2:*:${local.fcvm_fleet_account_id}:volume/*", "arn:aws:ec2:*:${local.fcvm_fleet_account_id}:spot-instances-request/*"]
        Condition = { StringEquals = { "aws:RequestedRegion" = local.fcvm_fleet_gpubox_regions } }
      },
      {
        Sid      = "TagAtLaunch"
        Effect   = "Allow"
        Action   = "ec2:CreateTags"
        Resource = "arn:aws:ec2:*:${local.fcvm_fleet_account_id}:instance/*"
        Condition = {
          StringEquals                = { "ec2:CreateAction" = "RunInstances", "aws:RequestedRegion" = local.fcvm_fleet_gpubox_regions }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["Name", "Purpose", "Owner", "LeaseUntil", "Market", "fcvm-admission"] }
        }
      },
      {
        Sid      = "ExtendOnlyGpuboxLeases"
        Effect   = "Allow"
        Action   = "ec2:CreateTags"
        Resource = "arn:aws:ec2:*:${local.fcvm_fleet_account_id}:instance/*"
        Condition = {
          StringEquals                = { "ec2:ResourceTag/Purpose" = local.fcvm_fleet_gpubox_purpose, "aws:RequestedRegion" = local.fcvm_fleet_gpubox_regions }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["LeaseUntil"] }
        }
      },
      {
        Sid       = "EndOnlyGpuboxes"
        Effect    = "Allow"
        Action    = "ec2:TerminateInstances"
        Resource  = "arn:aws:ec2:*:${local.fcvm_fleet_account_id}:instance/*"
        Condition = { StringEquals = { "ec2:ResourceTag/Purpose" = local.fcvm_fleet_gpubox_purpose, "aws:RequestedRegion" = local.fcvm_fleet_gpubox_regions } }
      },
      {
        Sid       = "RunCommandsOnlyOnGpuboxes"
        Effect    = "Allow"
        Action    = "ssm:SendCommand"
        Resource  = "arn:aws:ec2:*:${local.fcvm_fleet_account_id}:instance/*"
        Condition = { StringEquals = { "ssm:resourceTag/Purpose" = local.fcvm_fleet_gpubox_purpose, "aws:RequestedRegion" = local.fcvm_fleet_gpubox_regions } }
      },
      {
        Sid       = "TheShellDocument"
        Effect    = "Allow"
        Action    = "ssm:SendCommand"
        Resource  = "arn:aws:ssm:*::document/AWS-RunShellScript"
        Condition = { StringEquals = { "aws:RequestedRegion" = local.fcvm_fleet_gpubox_regions } }
      },
      {
        Sid       = "PassOnlyTheGpuboxRole"
        Effect    = "Allow"
        Action    = "iam:PassRole"
        Resource  = aws_iam_role.fcvm_fleet_gpubox.arn
        Condition = { StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" } }
      },
      {
        # copy's staging objects (signed URLs carry this role's permissions) and the admission lock (g-admission.sh).
        Sid      = "TheGpuboxPrefix"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
        Resource = "${aws_s3_bucket.fcvm_fleet_assets.arn}/gpubox/*"
      },
      {
        Sid         = "NeverWriteOtherParameters"
        Effect      = "Deny"
        Action      = "ssm:PutParameter"
        NotResource = local.fcvm_fleet_ops_parameters
      },
      {
        # Keep StartSession denied everywhere except staging GPU hosts and the interactive shell document
        # (fcvm_fleet_terraform_stage_host_sessions below). Split across three Deny statements because
        # StartSession authorizes both the target instance and the document, and IAM ANDs keys inside one
        # StringNotEquals block.
        Sid    = "NeverStartSessionsOnOtherResources"
        Effect = "Deny"
        Action = "ssm:StartSession"
        NotResource = [
          "arn:aws:ec2:*:${local.fcvm_fleet_account_id}:instance/*",
          "arn:aws:ssm:*:*:document/SSM-SessionManagerRunShell",
        ]
      },
      {
        Sid       = "NeverStartSessionsOffFleetHosts"
        Effect    = "Deny"
        Action    = "ssm:StartSession"
        Resource  = "arn:aws:ec2:*:*:instance/*"
        Condition = { StringNotEquals = { "ssm:resourceTag/Purpose" = "fcvm-fleet-host" } }
      },
      {
        Sid       = "NeverStartSessionsOffStagingFleet"
        Effect    = "Deny"
        Action    = "ssm:StartSession"
        Resource  = "arn:aws:ec2:*:*:instance/*"
        Condition = { StringNotEquals = { "ssm:resourceTag/Fleet" = local.fcvm_fleet_stage.fleet } }
      },
      {
        # Already outside the allow list above; denied by name so a later broad grant cannot reopen them.
        Sid    = "NeverSecretsIamOrWhatWorkloadsRun"
        Effect = "Deny"
        Action = ["secretsmanager:*", "kms:Decrypt", "iam:Create*", "iam:Put*", "iam:Attach*", "iam:Update*", "iam:Delete*", "iam:Detach*",
        "iam:AddRoleToInstanceProfile", "ec2:CreateLaunchTemplateVersion", "ec2:ModifyLaunchTemplate", "ec2:ModifyInstanceAttribute"]
        Resource = "*"
      },
    ]
  })
}

# The instance role of a gpubox: Session Manager and the release artifacts a host image fetches at boot, and no secret
# (the fleet's host role reads the certificate and the agents' Access token; a gpubox needs neither).
resource "aws_iam_role" "fcvm_fleet_gpubox" {
  provider = aws.fcvm_fleet
  name     = "fcvm-fleet-gpubox"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
  tags = { Name = "fcvm-fleet-gpubox", Managed = "terraform" }
}

resource "aws_iam_role_policy" "fcvm_fleet_gpubox" {
  provider = aws.fcvm_fleet
  name     = "gpubox"
  role     = aws_iam_role.fcvm_fleet_gpubox.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      # ManagedInstanceCore grants GetParameter and GetParameters on "*". Keep SSM command delivery
      # and AWS's public AMI parameters while excluding other account parameters from the effective grant.
      {
        Sid    = "DenyUnrelatedParameters"
        Effect = "Deny"
        Action = "ssm:GetParameter*"
        NotResource = [
          "arn:aws:ssm:*::parameter/aws/service/*",
          "arn:aws:ssm:us-east-1:${local.fcvm_fleet_account_id}:parameter/fcvm-fleet/ami-release",
          "arn:aws:ssm:us-east-1:${local.fcvm_fleet_account_id}:parameter/fcvm-fleet/ami-release-copies",
        ]
      },
      { Sid = "ReadReleaseArtifacts", Effect = "Allow", Action = "s3:GetObject", Resource = "${aws_s3_bucket.fcvm_fleet_assets.arn}/*" },
      { Sid = "ListReleaseArtifacts", Effect = "Allow", Action = "s3:ListBucket", Resource = aws_s3_bucket.fcvm_fleet_assets.arn },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "fcvm_fleet_gpubox_ssm" {
  provider   = aws.fcvm_fleet
  role       = aws_iam_role.fcvm_fleet_gpubox.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "fcvm_fleet_gpubox" {
  provider = aws.fcvm_fleet
  name     = "fcvm-fleet-gpubox"
  role     = aws_iam_role.fcvm_fleet_gpubox.name
}

# What fcvm-arm reads to verify the fleet (owner, 2026-11-21: "If you can't read something ask for perms"): the
# coordinators' ECS services and tasks and their logs, the image factory's failure codes, and the guarded Spot reclaim
# drill (fcvm-fleet-prod-drills.tf), which it may invoke locally in the fleet account. No task definition (it names the
# secrets), no secret, no write besides the drill.
locals {
  fcvm_fleet_observed_clusters     = [local.fcvm_fleet_stacks.stage.prefix, local.fcvm_fleet_stacks.prod.prefix]
  fcvm_fleet_observed_ecs          = "arn:aws:ecs:${local.fcvm_fleet_home_region}:${local.fcvm_fleet_account_id}"
  fcvm_fleet_observed_cluster_arns = [for c in local.fcvm_fleet_observed_clusters : "${local.fcvm_fleet_observed_ecs}:cluster/${c}"]
}

resource "aws_iam_role_policy" "fcvm_fleet_terraform_observe" {
  provider = aws.fcvm_fleet
  name     = "observe-the-coordinators-and-run-the-spot-drill"
  role     = aws_iam_role.fcvm_fleet_terraform.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid      = "TheCoordinatorClusters"
        Effect   = "Allow"
        Action   = "ecs:DescribeClusters"
        Resource = local.fcvm_fleet_observed_cluster_arns
      },
      {
        # ListServices has no resource type. ECS supplies the cluster ARN as a condition key.
        Sid       = "ListTheCoordinatorServices"
        Effect    = "Allow"
        Action    = "ecs:ListServices"
        Resource  = "*"
        Condition = { ArnEquals = { "ecs:cluster" = local.fcvm_fleet_observed_cluster_arns } }
      },
      {
        Sid      = "TheCoordinatorServices"
        Effect   = "Allow"
        Action   = "ecs:DescribeServices"
        Resource = [for c in local.fcvm_fleet_observed_clusters : "${local.fcvm_fleet_observed_ecs}:service/${c}/${c}-coordinator"]
      },
      {
        # ECS authorizes ListTasks against container-instance resources, including for a Fargate service.
        Sid       = "ListTheCoordinatorTasks"
        Effect    = "Allow"
        Action    = "ecs:ListTasks"
        Resource  = [for c in local.fcvm_fleet_observed_clusters : "${local.fcvm_fleet_observed_ecs}:container-instance/${c}/*"]
        Condition = { ArnEquals = { "ecs:cluster" = local.fcvm_fleet_observed_cluster_arns } }
      },
      {
        Sid      = "TheCoordinatorTasks"
        Effect   = "Allow"
        Action   = "ecs:DescribeTasks"
        Resource = [for c in local.fcvm_fleet_observed_clusters : "${local.fcvm_fleet_observed_ecs}:task/${c}/*"]
      },
      {
        Sid    = "TheCoordinatorLogs"
        Effect = "Allow"
        Action = ["logs:FilterLogEvents", "logs:GetLogEvents", "logs:DescribeLogStreams"]
        Resource = [for c in local.fcvm_fleet_observed_clusters :
        "arn:aws:logs:${local.fcvm_fleet_home_region}:${local.fcvm_fleet_account_id}:log-group:/ecs/${c}-coordinator:*"]
      },
      {
        # The GPU hosts' own boot and agent logs (fcvm-fleet.tf fcvm_fleet_host, fcvm-fleet-prod.tf).
        Sid      = "TheHostLogs"
        Effect   = "Allow"
        Action   = ["logs:FilterLogEvents", "logs:GetLogEvents", "logs:DescribeLogStreams"]
        Resource = "arn:aws:logs:${local.fcvm_fleet_home_region}:${local.fcvm_fleet_account_id}:log-group:/fcvm/fleet-hosts/*:*"
      },
      {
        # A live GPU host's serial console, for a host whose agent has not reached the coordinator.
        Sid       = "TheHostConsoles"
        Effect    = "Allow"
        Action    = "ec2:GetConsoleOutput"
        Resource  = "arn:aws:ec2:*:${local.fcvm_fleet_account_id}:instance/*"
        Condition = { StringEquals = { "ec2:ResourceTag/Purpose" = "fcvm-fleet-host" } }
      },
      {
        # Why the latest image factory request failed (pair and renders tracks): fixed codes and build metadata only (fcvm-fleet-ami-pipeline.tf, #1396, #1406).
        Sid    = "TheImageFactoryFailure"
        Effect = "Allow"
        Action = "ssm:GetParameter"
        Resource = [
          aws_ssm_parameter.fcvm_ami_failure.arn,
          aws_ssm_parameter.fcvm_ami_renders_failure.arn,
        ]
      },
      ], [for broker in aws_lambda_function.fcvm_fleet_prod_spot_drill : {
        Sid      = "InvokeTheProdSpotDrill"
        Effect   = "Allow"
        Action   = "lambda:InvokeFunction"
        Resource = broker.arn
    }])
  })
}

# The member role owns one Terraform state object. Bootstrap an empty v4 state
# because S3 hides missing keys with HTTP 403 from prefix-limited bucket readers.
# Thereafter only fleet-ops writes the state. Version history stays with recovery admins.
locals {
  fcvm_fleet_ops_parameters = "arn:aws:ssm:${local.fcvm_fleet_home_region}:${local.fcvm_fleet_account_id}:parameter/fcvm/ops/*"
  fcvm_fleet_ops_key        = "fleet-ops/terraform.tfstate"
  fcvm_fleet_ops_state      = "${aws_s3_bucket.fcvm_fleet_terraform_state.arn}/${local.fcvm_fleet_ops_key}"
  fcvm_fleet_ops_logs       = "arn:aws:logs:${local.fcvm_fleet_home_region}:${local.fcvm_fleet_account_id}:log-group:/fcvm/ops/*"
}

resource "aws_s3_object" "fcvm_fleet_ops_initial_state" {
  provider = aws.fcvm_fleet
  bucket   = aws_s3_bucket.fcvm_fleet_terraform_state.bucket
  key      = local.fcvm_fleet_ops_key
  content = jsonencode({
    version           = 4
    terraform_version = "1.10.3"
    serial            = 0
    lineage           = uuidv5("url", local.fcvm_fleet_ops_state)
    outputs           = {}
    resources         = []
  })
  content_type = "application/json"
  depends_on   = [aws_s3_bucket_versioning.fcvm_fleet_terraform_state]
  lifecycle {
    prevent_destroy = true
    # The project backend owns the object and its metadata after bootstrap.
    ignore_changes = all
  }
}

# A shell on a staging GPU host through Session Manager, for a host that is running but whose agent has not
# reached the coordinator (ejc3/fcvm#2418). Staging hosts only: production hosts stay out of reach. The hosts
# already carry AmazonSSMManagedInstanceCore (fcvm-fleet.tf fcvm_fleet_ssm); sessions are logged by CloudTrail.
resource "aws_iam_role_policy" "fcvm_fleet_terraform_stage_host_sessions" {
  provider = aws.fcvm_fleet
  name     = "sessions-on-staging-gpu-hosts"
  role     = aws_iam_role.fcvm_fleet_terraform.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "StartSessionsOnStagingHosts"
        Effect   = "Allow"
        Action   = "ssm:StartSession"
        Resource = "arn:aws:ec2:*:${local.fcvm_fleet_account_id}:instance/*"
        Condition = { StringEquals = {
          "ssm:resourceTag/Purpose" = "fcvm-fleet-host"
          "ssm:resourceTag/Fleet"   = local.fcvm_fleet_stage.fleet
        } }
      },
      {
        Sid      = "TheShellDocument"
        Effect   = "Allow"
        Action   = "ssm:StartSession"
        Resource = "arn:aws:ssm:*:*:document/SSM-SessionManagerRunShell"
      },
      {
        Sid      = "OwnSessionsOnly"
        Effect   = "Allow"
        Action   = ["ssm:TerminateSession", "ssm:ResumeSession"]
        Resource = "arn:aws:ssm:*:*:session/$${aws:userid}-*"
      },
    ]
  })
}

resource "aws_iam_role_policy" "fcvm_fleet_terraform_ops" {
  provider = aws.fcvm_fleet
  role     = aws_iam_role.fcvm_fleet_terraform.name
  name     = "manage-project-operations"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ListOperationsState"
        Effect   = "Allow"
        Action   = "s3:ListBucket"
        Resource = aws_s3_bucket.fcvm_fleet_terraform_state.arn
        Condition = { StringEquals = {
          "s3:prefix" = [local.fcvm_fleet_ops_key, "fleet-ops/workspaces/"]
        } }
      },
      {
        Sid      = "ReadWriteCurrentState"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject"]
        Resource = local.fcvm_fleet_ops_state
      },
      {
        Sid      = "LockCurrentState"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
        Resource = "${local.fcvm_fleet_ops_state}.tflock"
      },
      {
        # Terraform queries the names and metadata with filter-by-name. These two
        # Describe APIs require Resource="*" and return no parameter or log values.
        Sid       = "DiscoverOperationsMetadata"
        Effect    = "Allow"
        Action    = ["ssm:DescribeParameters", "logs:DescribeLogGroups"]
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = local.fcvm_fleet_home_region } }
      },
      {
        Sid    = "ManageOperationsParameters"
        Effect = "Allow"
        Action = ["ssm:GetParameter", "ssm:PutParameter", "ssm:DeleteParameter",
        "ssm:AddTagsToResource", "ssm:RemoveTagsFromResource", "ssm:ListTagsForResource"]
        Resource = local.fcvm_fleet_ops_parameters
      },
      {
        Sid    = "ManageOperationsLogs"
        Effect = "Allow"
        Action = ["logs:CreateLogGroup", "logs:DeleteLogGroup", "logs:PutRetentionPolicy", "logs:DeleteRetentionPolicy",
          "logs:TagResource", "logs:UntagResource", "logs:ListTagsForResource",
        "logs:CreateLogStream", "logs:DescribeLogStreams", "logs:PutLogEvents", "logs:GetLogEvents", "logs:FilterLogEvents"]
        Resource = local.fcvm_fleet_ops_logs
      },
      {
        # The quota-scoped listing includes pending requests and their current status.
        Sid      = "ReadPendingRegionalGSpotQuota"
        Effect   = "Allow"
        Action   = "servicequotas:ListRequestedServiceQuotaChangeHistoryByQuota"
        Resource = "arn:aws:servicequotas:us-east-1:${local.fcvm_fleet_account_id}:ec2/L-3819A6DF"
      },
    ]
  })
  depends_on = [aws_s3_object.fcvm_fleet_ops_initial_state]
}

# Every G launch in us-east-1 by this role goes through fcvm's admission (fleet/tools/g-admission.sh), which
# leaves the wall's GPU host its room in the account's G vCPU quotas and tags the launch
# fcvm-admission=wall-reserve. A launch without the tag is a copy of gpubox.sh or build-ami.sh
# that predates the admission: on 2026-11-07 one took the on-demand quota the wall's host
# needed, in the second the wall woke, and the staging smoke got no fcvm tile. Only the wall's
# host region: the reserve is for the quota the wall's host shares there. The coordinator and
# the image factory launch with their own roles and are not affected.
resource "aws_iam_role_policy" "fcvm_fleet_terraform_g_admission" {
  provider = aws.fcvm_fleet
  name     = "g-launches-through-the-wall-reserve"
  role     = aws_iam_role.fcvm_fleet_terraform.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "DenyUnadmittedGLaunch"
      Effect   = "Deny"
      Action   = "ec2:RunInstances"
      Resource = "arn:aws:ec2:*:*:instance/*"
      Condition = {
        StringEquals    = { "aws:RequestedRegion" = "us-east-1" }
        StringLike      = { "ec2:InstanceType" = ["g*", "vt*"] }
        StringNotEquals = { "aws:RequestTag/fcvm-admission" = "wall-reserve" }
      }
    }]
  })
}

# What fcvm-arm reads to find the account (no credentials): /infra/fcvm-fleet, granted in assume-constellation-terraform
# (constellation-account.tf) with the same instance pin, as dev-server-role has no room for another policy.
resource "aws_ssm_parameter" "fcvm_fleet" {
  name        = "/infra/fcvm-fleet"
  description = "fcvm-fleet member account: id, regions, state bucket, apply role (fcvm-fleet-account.tf); no credentials"
  type        = "String"
  value = jsonencode({
    account_id     = local.fcvm_fleet_account_id
    regions        = local.fcvm_fleet_regions
    gpu_lambda     = local.fcvm_fleet_gpu_lambda
    home_region    = local.fcvm_fleet_home_region
    state_bucket   = aws_s3_bucket.fcvm_fleet_terraform_state.bucket
    terraform_role = aws_iam_role.fcvm_fleet_terraform.arn
  })
}

# ------------------------------------------------------------------------------------------------ quotas (#605)
# us-east-1 only (owner, 2026-10-22: "I am good as long as there is one"). The new account started at 0 in every region;
# us-east-1 granted 192, us-west-2's case closed at 0 and us-east-2's was still open. The other two requests are dropped from
# Terraform without touching AWS (a quota cannot be lowered or a request withdrawn here), so plans stop re-filing them.
removed {
  from = aws_servicequotas_service_quota.fcvm_fleet_spot_g_east2
  lifecycle {
    destroy = false
  }
}

removed {
  from = aws_servicequotas_service_quota.fcvm_fleet_spot_g_west2
  lifecycle {
    destroy = false
  }
}

data "aws_servicequotas_service_quota" "fcvm_fleet_spot_g_east1" {
  provider     = aws.fcvm_fleet_east1
  service_code = "ec2"
  quota_code   = "L-3819A6DF"
}

resource "aws_servicequotas_service_quota" "fcvm_fleet_spot_g_east1" {
  provider     = aws.fcvm_fleet_east1
  service_code = "ec2"
  quota_code   = "L-3819A6DF"
  value        = max(local.fcvm_fleet_spot_g_vcpus, data.aws_servicequotas_service_quota.fcvm_fleet_spot_g_east1.value)
}

data "aws_servicequotas_service_quota" "fcvm_fleet_on_demand_g_east1" {
  provider     = aws.fcvm_fleet_east1
  service_code = "ec2"
  quota_code   = "L-DB2E81BA"
}

locals {
  fcvm_fleet_on_demand_g_granted = data.aws_servicequotas_service_quota.fcvm_fleet_on_demand_g_east1.value
  # Held (owner, 2026-11-26): AWS closed both 768 requests (filed 2026-11-06 and 2026-11-15, the second closed
  # 2026-11-26) without raising the quota from 384. While false, the quota follows what AWS has granted and no
  # increase is filed; set it true to ask again with the logic below.
  fcvm_fleet_on_demand_g_request = false
}

# AWS accepts one open increase per quota. Keep the existing 768 request until AWS grants
# it. The next apply can then request the full target, preserving any larger grant. AWS
# can deny or partially grant either request; the data source is the effective quota.
resource "aws_servicequotas_service_quota" "fcvm_fleet_on_demand_g_east1" {
  provider     = aws.fcvm_fleet_east1
  service_code = "ec2"
  quota_code   = "L-DB2E81BA"
  value = (
    !local.fcvm_fleet_on_demand_g_request
    ? local.fcvm_fleet_on_demand_g_granted
    : local.fcvm_fleet_on_demand_g_granted < local.fcvm_fleet_on_demand_g_base_vcpus
    ? local.fcvm_fleet_on_demand_g_base_vcpus
    : max(local.fcvm_fleet_on_demand_g_vcpus, local.fcvm_fleet_on_demand_g_granted)
  )
}

# The renders host class's quotas (local.fcvm_fleet_standard_vcpus), with the Starts host class's in the spot one
# (local.fcvm_fleet_spot_standard_vcpus): "All Standard (A, C, D, H, I, M, R, T, Z) Spot Instance Requests" (L-34B43A08)
# and "Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances" (L-1216C47A).
# The account's current values are not recorded in this repository: read both before the first apply
# (aws service-quotas get-service-quota --service-code ec2 --quota-code L-1216C47A --region us-east-1, and L-34B43A08).
# Where the value is below the target the apply files an increase request, which AWS grants, partly grants or denies in its
# own time; the data source is the effective quota, and a larger grant is never lowered. AWS accepts one open
# increase per quota, so an apply fails on a quota that already has one open.
data "aws_servicequotas_service_quota" "fcvm_fleet_spot_standard_east1" {
  provider     = aws.fcvm_fleet_east1
  service_code = "ec2"
  quota_code   = "L-34B43A08"
}

resource "aws_servicequotas_service_quota" "fcvm_fleet_spot_standard_east1" {
  provider     = aws.fcvm_fleet_east1
  service_code = "ec2"
  quota_code   = "L-34B43A08"
  value        = max(local.fcvm_fleet_spot_standard_vcpus, data.aws_servicequotas_service_quota.fcvm_fleet_spot_standard_east1.value)
}

data "aws_servicequotas_service_quota" "fcvm_fleet_on_demand_standard_east1" {
  provider     = aws.fcvm_fleet_east1
  service_code = "ec2"
  quota_code   = "L-1216C47A"
}

resource "aws_servicequotas_service_quota" "fcvm_fleet_on_demand_standard_east1" {
  provider     = aws.fcvm_fleet_east1
  service_code = "ec2"
  quota_code   = "L-1216C47A"
  value        = max(local.fcvm_fleet_standard_vcpus, data.aws_servicequotas_service_quota.fcvm_fleet_on_demand_standard_east1.value)
}

# The renders track's builder quota (local.fcvm_fleet_factory_standard_vcpus): "Running On-Demand Standard (A, C, D, H, I,
# M, R, T, Z) instances" (L-1216C47A) in the build region. Where the account's value is below 96 the apply files an
# increase request, which AWS grants, partly grants or denies in its own time; the data source is the effective quota,
# and a larger value is never lowered.
data "aws_servicequotas_service_quota" "fcvm_fleet_on_demand_standard_west2" {
  provider     = aws.fcvm_fleet_west2
  service_code = "ec2"
  quota_code   = "L-1216C47A"
}

resource "aws_servicequotas_service_quota" "fcvm_fleet_on_demand_standard_west2" {
  provider     = aws.fcvm_fleet_west2
  service_code = "ec2"
  quota_code   = "L-1216C47A"
  value        = max(local.fcvm_fleet_factory_standard_vcpus, data.aws_servicequotas_service_quota.fcvm_fleet_on_demand_standard_west2.value)
}

output "fcvm_fleet" {
  description = "The fcvm-fleet member account (no credentials); also in /infra/fcvm-fleet"
  value = {
    account_id     = local.fcvm_fleet_account_id
    regions        = local.fcvm_fleet_regions
    state_bucket   = aws_s3_bucket.fcvm_fleet_terraform_state.bucket
    terraform_role = aws_iam_role.fcvm_fleet_terraform.arn
  }
}
