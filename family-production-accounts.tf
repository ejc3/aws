# A1 of the Family production plan. The jumpbox supplies the root addresses through people/addresses.
# The caller-side bootstrap pin precedes the Organizations accounts. Extend the audit key policy,
# then import and restrict the AWS-created roles before granting workload or release access.

locals {
  family_primary_region  = "us-west-1"
  family_recovery_region = "us-west-2"
  # The jumpboxes share a role. Only credentials issued to an enabled jumpbox instance can assume
  # these roles: the primary for routine applies, jumpbox-2 for break-glass. No dev box. Either
  # jumpbox may be disabled (jumpbox.tf keeps the role while one is enabled), so plans still work.
  family_admin_instances = concat(
    var.enable_jumpbox ? [aws_instance.jumpbox[0].arn] : [],
    var.enable_jumpbox_2 ? [aws_instance.jumpbox_2[0].arn] : [],
  )
  family_production_appliers = {
    pinned_role_arn           = aws_iam_role.jumpbox_admin[0].arn
    applier_instance_arn      = local.family_admin_instances[0]
    break_glass_instance_arns = slice(local.family_admin_instances, 1, length(local.family_admin_instances))
    restrict_bootstrap        = true
    bootstrap_role_name       = "FamilyAccountBootstrapRole"
  }

  # Regional ceilings. The workloads still need identity and resource policies. RDS storage keys,
  # backup-account S3 keys and the broker's keys have separate policies in their own changes.
  family_recovery_kms_actions = [
    "kms:CreateAlias",
    "kms:CreateGrant",
    "kms:CreateKey",
    "kms:Decrypt",
    "kms:DescribeKey",
    "kms:Encrypt",
    "kms:GenerateDataKey*",
    "kms:GetKeyPolicy",
    "kms:GetKeyRotationStatus",
    "kms:ListAliases",
    "kms:ListGrants",
    "kms:ListResourceTags",
    "kms:PutKeyPolicy",
    "kms:ReEncrypt*",
    "kms:RetireGrant",
    "kms:RevokeGrant",
    "kms:TagResource",
    "kms:UntagResource",
    "kms:UpdateAlias",
    "kms:UpdateKeyDescription",
  ]

  # The primary jumpbox can reach private scratch databases through a recovery-only peer.
  family_recovery_postgres_actions = [
    "ec2:AcceptVpcPeeringConnection",
    "ec2:AuthorizeSecurityGroupEgress",
    "ec2:AuthorizeSecurityGroupIngress",
    "ec2:CreateRoute",
    "ec2:CreateSecurityGroup",
    "ec2:CreateSubnet",
    "ec2:CreateTags",
    "ec2:CreateVpc",
    "ec2:DeleteRoute",
    "ec2:DeleteSecurityGroup",
    "ec2:DeleteSubnet",
    "ec2:DeleteTags",
    "ec2:DeleteVpc",
    "ec2:DeleteVpcPeeringConnection",
    "ec2:DescribeAvailabilityZones",
    "ec2:DescribeNetworkInterfaces",
    "ec2:DescribeRouteTables",
    "ec2:DescribeSecurityGroupRules",
    "ec2:DescribeSecurityGroups",
    "ec2:DescribeSubnets",
    "ec2:DescribeTags",
    "ec2:DescribeVpcAttribute",
    "ec2:DescribeVpcPeeringConnections",
    "ec2:DescribeVpcs",
    "ec2:ModifyVpcAttribute",
    "ec2:ModifyVpcPeeringConnectionOptions",
    "ec2:RevokeSecurityGroupEgress",
    "ec2:RevokeSecurityGroupIngress",
    "rds:AddTagsToResource",
    "rds:CreateDBParameterGroup",
    "rds:CreateDBSubnetGroup",
    "rds:DeleteDBInstance",
    "rds:DeleteDBParameterGroup",
    "rds:DeleteDBSubnetGroup",
    "rds:DescribeDBEngineVersions",
    "rds:DescribeDBInstances",
    "rds:DescribeDBParameterGroups",
    "rds:DescribeDBParameters",
    "rds:DescribeDBSubnetGroups",
    "rds:DescribeOrderableDBInstanceOptions",
    "rds:ListTagsForResource",
    "rds:ModifyDBInstance",
    "rds:ModifyDBParameterGroup",
    "rds:RebootDBInstance",
  ]

  # RDS starts automated backup replication in the destination. The AWS regional support table
  # includes Multi-AZ PostgreSQL DB instances from N. California to Oregon.
  family_recovery_instance_backup_actions = [
    "rds:DeleteDBInstanceAutomatedBackup",
    "rds:DescribeDBInstanceAutomatedBackups",
    "rds:DescribeSourceRegions",
    "rds:RestoreDBInstanceToPointInTime",
    "rds:StartDBInstanceAutomatedBackupsReplication",
    "rds:StopDBInstanceAutomatedBackupsReplication",
  ]

  # The backup account owns both dump buckets and the replication role. Production writes to the
  # primary-region inbox. The backup account copies from there to the recovery region.
  family_recovery_dump_actions = [
    "s3:CreateBucket",
    "s3:DeleteObjectVersion", # the dump purge's alone, by each bucket's own policy
    "s3:GetBucketLocation",
    "s3:GetBucketObjectLockConfiguration",
    "s3:GetBucketOwnershipControls",
    "s3:GetBucketPolicy",
    "s3:GetBucketPublicAccessBlock",
    "s3:GetBucketTagging",
    "s3:GetBucketVersioning",
    "s3:GetEncryptionConfiguration",
    "s3:GetLifecycleConfiguration",
    "s3:GetObject",
    "s3:GetObjectLegalHold",
    "s3:GetObjectRetention",
    "s3:GetObjectVersion",
    "s3:ListBucket",
    "s3:ListBucketMultipartUploads",
    "s3:ListBucketVersions",
    "s3:PutBucketObjectLockConfiguration",
    "s3:PutBucketOwnershipControls",
    "s3:PutBucketPolicy",
    "s3:PutBucketPublicAccessBlock",
    "s3:PutBucketTagging",
    "s3:PutBucketVersioning",
    "s3:PutEncryptionConfiguration",
    "s3:PutLifecycleConfiguration",
    "s3:ReplicateObject",
    "s3:ReplicateTags",
  ]
}

# Organizations sets the initial role's trust to the management account. Before those roles exist,
# allow the shared administrator role to assume this dedicated role name only from the two jumpboxes.
resource "aws_iam_role_policy" "family_bootstrap_pin" {
  name = "family-production-bootstrap-instance"
  role = aws_iam_role.jumpbox_admin[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Deny"
      Action   = "sts:AssumeRole"
      Resource = "arn:aws:iam::*:role/${local.family_production_appliers.bootstrap_role_name}"
      Condition = { ArnNotEqualsIfExists = {
        "ec2:SourceInstanceARN" = concat([local.family_production_appliers.applier_instance_arn], local.family_production_appliers.break_glass_instance_arns)
      } }
    }]
  })
}

provider "aws" {
  alias  = "family_prod"
  region = local.family_primary_region
  assume_role {
    role_arn = "arn:aws:iam::${module.family_prod_account.account_id}:role/${local.family_production_appliers.bootstrap_role_name}"
  }
}

provider "aws" {
  alias  = "family_backup"
  region = local.family_primary_region
  assume_role {
    role_arn = "arn:aws:iam::${module.family_backup_account.account_id}:role/${local.family_production_appliers.bootstrap_role_name}"
  }
}

module "family_prod_account" {
  source = "./modules/app-account"
  providers = {
    aws     = aws
    aws.app = aws.family_prod
  }
  app                     = "family-prod"
  ou_name                 = "Family Production"
  email                   = try(local.people.family_prod_account, null)
  organization_root_id    = aws_organizations_organization.security.roots[0].id
  region                  = local.family_primary_region
  global_actions          = local.dolphin_region_scp_global_actions
  appliers                = local.family_production_appliers
  bootstrap_audit_key_arn = aws_kms_key.security_cloudtrail.arn
  production_tunnel = local.family_production_tunnel_enabled ? {
    cloudflare_account_id = var.cloudflare_account_id
    hostname              = local.family_production_api_host
    api_port              = 8081
    api_path_regex        = "^/(family/v1/|healthz$)"
    denied_path_regex     = "^/family/(native|zero)/"
    sync_port             = 4848
    sync_hostname         = local.family_production_sync_host
  } : null
  recovery = {
    region       = local.family_recovery_region
    peer_vpc_arn = data.aws_vpc.selected.arn
    actions = concat(local.family_recovery_kms_actions, local.family_recovery_postgres_actions, local.family_recovery_instance_backup_actions,
    local.family_key_broker_prod_on ? local.family_key_broker_recovery_actions : [])
    # The identity service's second lock table (family-key-locks.tf), with the calls that make and guard it.
    dynamodb_replica_table = local.family_key_broker_prod_on ? "family-prod-key-locks" : null
    dynamodb_table_actions = local.family_key_broker_prod_on ? [
      "dynamodb:DeleteResourcePolicy", "dynamodb:DescribeTimeToLive", "dynamodb:GetResourcePolicy",
      "dynamodb:PutResourcePolicy", "dynamodb:TagResource", "dynamodb:UntagResource",
    ] : []
  }
  email_sender = var.family_production_email_enabled ? merge(local.family_email_sender, {
    manage_mail_from_dns     = false
    configuration_set        = module.family_production_email[0].configuration_set
    email_forwarding_enabled = false
  }) : null
  monthly_budget_usd = 150
  budget_email       = local.browser_manager_owner
  depends_on         = [terraform_data.family_production_addresses, aws_iam_role_policy.family_bootstrap_pin]
}

module "family_backup_account" {
  source = "./modules/app-account"
  providers = {
    aws     = aws
    aws.app = aws.family_backup
  }
  app                  = "family-backup"
  ou_name              = "Family Backup"
  email                = try(local.people.family_backup_account, null)
  organization_root_id = aws_organizations_organization.security.roots[0].id
  region               = local.family_primary_region
  global_actions       = local.dolphin_region_scp_global_actions
  appliers             = local.family_production_appliers
  # The owner's own sign-in for a restore (family-owner-sign-in.tf), while it's enabled.
  person_users                   = local.family_owner_sign_in.prod.enabled ? [for who in keys(local.family_owner_sign_in.prod.keys) : who == "everyday" ? "family-prod-owner" : "family-prod-owner-${who}"] : []
  person_keys_of_any_level_until = local.family_owner_sign_in.prod.any_level_until
  bootstrap_audit_key_arn        = aws_kms_key.security_cloudtrail.arn
  recovery = {
    region                 = local.family_recovery_region
    peer_vpc_arn           = data.aws_vpc.selected.arn
    actions                = concat(local.family_recovery_kms_actions, local.family_recovery_dump_actions, local.family_recovery_postgres_actions, ["rds:CreateDBInstance", "rds:DeleteDBInstanceAutomatedBackup", "rds:DescribeDBInstanceAutomatedBackups"])
    allow_buckets          = true
    dynamodb_replica_table = local.family_backup_storage_enabled && local.family_backup_ledger_enabled ? local.family_erasure_ledger_name : null
  }
  # Comes with the account's alerts (family-production-backup.tf): from then on something runs there. A small number, so that a store that
  # grows is noticed; dolphin-labs docs/family/PRODUCTION.md has what each part should cost.
  monthly_budget_usd = var.family_backup_alerts_enabled ? 10 + (local.family_production_restores.copies ? 20 : 0) : null
  budget_email       = local.browser_manager_owner
  depends_on         = [terraform_data.family_production_addresses, aws_iam_role_policy.family_bootstrap_pin]
}

import {
  to = module.family_prod_account.aws_iam_role.organization_access[0]
  id = local.family_production_appliers.bootstrap_role_name
}

import {
  to = module.family_backup_account.aws_iam_role.organization_access[0]
  id = local.family_production_appliers.bootstrap_role_name
}

# The root addresses stay sensitive even in the first plan. Fail before provisioning an account if
# either private input is absent, invalid, or reused.
resource "terraform_data" "family_production_addresses" {
  lifecycle {
    precondition {
      condition = alltrue([
        for key in ["family_prod_account", "family_backup_account"] :
        can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", local.people[key]))
      ])
      error_message = "people/addresses must contain an email for each of family_prod_account and family_backup_account."
    }
    precondition {
      condition = length(distinct([
        for key in ["family_account", "family_prod_account", "family_backup_account"] :
        try(lower(local.people[key]), "")
      ])) == 3
      error_message = "The staging, production and backup Family accounts each require a different root address."
    }
  }
}
