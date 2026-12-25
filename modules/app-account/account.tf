locals {
  account_id         = aws_organizations_account.this.id
  terraform_role_arn = "arn:aws:iam::${aws_organizations_account.this.id}:role/${var.app}-terraform"
  access_role_arn    = "arn:aws:iam::${aws_organizations_account.this.id}:role/${var.appliers.bootstrap_role_name}"
  allowed_regions    = var.recovery == null ? [var.region] : [var.region, var.recovery.region]
  bucket_regions     = try(var.recovery.allow_buckets, false) ? local.allowed_regions : [var.region]

  second_region       = try(var.second_region_tables.region, "none")
  recovery_table_name = try(var.recovery.dynamodb_replica_table, null)
  recovery_table_actions = local.recovery_table_name == null ? [] : concat([
    "dynamodb:BatchWriteItem",
    "dynamodb:CreateTable",
    "dynamodb:CreateTableReplica",
    "dynamodb:DeleteItem",
    "dynamodb:DeleteResourcePolicy",
    "dynamodb:DescribeContinuousBackups",
    "dynamodb:DescribeTable",
    "dynamodb:GetItem",
    "dynamodb:GetResourcePolicy",
    "dynamodb:ListTagsOfResource",
    "dynamodb:PutItem",
    "dynamodb:PutResourcePolicy",
    "dynamodb:Query",
    "dynamodb:Scan",
    "dynamodb:UpdateContinuousBackups",
    "dynamodb:UpdateItem",
    "dynamodb:UpdateTable",
  ], var.recovery.dynamodb_table_actions)
}

resource "aws_organizations_organizational_unit" "this" {
  name      = var.ou_name
  parent_id = var.organization_root_id
  tags      = { Purpose = var.app, Managed = "terraform" }
}

resource "aws_organizations_account" "this" {
  name                       = var.app
  email                      = var.email
  parent_id                  = aws_organizations_organizational_unit.this.id
  role_name                  = var.appliers.bootstrap_role_name
  iam_user_access_to_billing = "DENY"
  close_on_deletion          = false
  lifecycle {
    # A change of name or email replaces the account; guard against an accidental replace or destroy.
    prevent_destroy = true
    ignore_changes  = [role_name, iam_user_access_to_billing]
  }
  tags       = { Purpose = var.app, Managed = "terraform" }
  depends_on = [aws_organizations_policy_attachment.guardrails, aws_organizations_policy_attachment.recovery]
}

# ------------------------------------------------------------------------------------------ guardrails
resource "aws_organizations_policy" "guardrails" {
  name        = "${var.app}-guardrails"
  description = "${var.ou_name} OU: ${join(", ", local.allowed_regions)} only, no leaving the organization, no IAM users or access keys (modules/app-account)"
  type        = "SERVICE_CONTROL_POLICY"
  content = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid       = "DenyOutsideTheAppsRegion"
        Effect    = "Deny"
        NotAction = concat(var.global_actions, var.second_region_tables == null ? [] : ["dynamodb:*"])
        Resource  = "*"
        Condition = { StringNotEquals = { "aws:RequestedRegion" = local.allowed_regions } }
      },
      {
        Sid      = "DenyLeavingTheOrganization"
        Effect   = "Deny"
        Action   = "organizations:LeaveOrganization"
        Resource = "*"
      },
      ], [for s in [
        {
          Sid      = "DenyIamUsersAndKeys"
          Effect   = "Deny"
          Action   = ["iam:CreateUser", "iam:CreateAccessKey", "iam:CreateLoginProfile", "iam:UpdateLoginProfile"]
          Resource = "*"
        },
        ] : s if length(var.person_users) == 0], [for s in [
        # The one exception: users with a password for a person's own sign-in, by their full names. No access key, for them either.
        {
          Sid      = "DenyAccessKeys"
          Effect   = "Deny"
          Action   = "iam:CreateAccessKey"
          Resource = "*"
        },
        {
          Sid         = "DenyIamUsersButThese"
          Effect      = "Deny"
          Action      = ["iam:CreateUser", "iam:CreateLoginProfile", "iam:UpdateLoginProfile"]
          NotResource = [for name in var.person_users : "arn:aws:iam::*:user/${name}"]
        },
        # What is registered for one of them has to be a security key with a FIDO certificate of level 2 at least. "Pure Rich OS software implementations of
        # Authenticators" don't meet level 2, by the Alliance's page on it (fidoalliance.org, "Authenticator Level 2"), and level 1 doesn't say that. AWS asks the
        # Alliance's list once, at the registration. A passkey that a browser keeps has no certificate, nor has a code from an app, and afterwards they
        # couldn't be told from a key. A negated condition is true as well when the request says nothing of it, or AWS knows no level.
        {
          Sid      = "OnlyACertifiedHardwareKey"
          Effect   = "Deny"
          Action   = "iam:EnableMFADevice"
          Resource = "*"
          # With a time given it refuses again from then on by itself, without an apply.
          Condition = merge({ StringEquals = { "iam:RegisterSecurityKey" = "Activate" }, StringNotEquals = { "iam:FIDO-certification" = ["L2", "L2plus", "L3", "L3plus"] } },
          { for operator, time in { DateGreaterThan = { "aws:CurrentTime" = var.person_keys_of_any_level_until } } : operator => time if var.person_keys_of_any_level_until != null })
        },
        { Sid = "NoCodeFromAnApp", Effect = "Deny", Action = "iam:EnableMFADevice", Resource = "*", Condition = { Null = { "iam:RegisterSecurityKey" = "true" } } },
        { Sid = "NorIsOneMade", Effect = "Deny", Action = "iam:CreateVirtualMFADevice", Resource = "*" },
        { Sid = "NoOtherCredentialForAProgram", Effect = "Deny", Action = ["iam:CreateServiceSpecificCredential", "iam:UploadSSHPublicKey", "iam:UploadSigningCertificate"], Resource = "*" },
      ] : s if length(var.person_users) > 0], [
      {
        # aws:RequestedRegion is the endpoint, not where a bucket goes.
        Sid      = "DenyBucketsOutsideTheAppsRegion"
        Effect   = "Deny"
        Action   = "s3:CreateBucket"
        Resource = "*"
        Condition = {
          StringNotEquals = { "s3:LocationConstraint" = local.bucket_regions }
          Null            = { "s3:LocationConstraint" = "false" }
        }
      },
      ], [for s in [
        # DynamoDB left the first statement for the named tables' sake. These two take it back for all but them.
        {
          Sid       = "DenyDynamoDbInAnyOtherRegion"
          Effect    = "Deny"
          Action    = "dynamodb:*"
          Resource  = "*"
          Condition = { StringNotEquals = { "aws:RequestedRegion" = [var.region, local.second_region] } }
        },
        {
          Sid         = "DenyOtherTablesInTheSecondRegion"
          Effect      = "Deny"
          Action      = "dynamodb:*"
          NotResource = [for n in try(var.second_region_tables.names, []) : "arn:aws:dynamodb:${local.second_region}:*:table/${n}"]
          Condition   = { StringEquals = { "aws:RequestedRegion" = local.second_region } }
        },
    ] : s if var.second_region_tables != null])
  })
}

# Keep these two SCPs separate so the recovery allowlist and the shared global exemptions
# fit the Organizations 5,120-character per-policy limit.
resource "aws_organizations_policy" "recovery" {
  count       = var.recovery == null ? 0 : 1
  name        = "${var.app}-recovery"
  description = "${var.ou_name} OU: scoped recovery in ${var.recovery.region}"
  type        = "SERVICE_CONTROL_POLICY"
  content = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "DenyNonRecoveryActionsInRecoveryRegion"
        Effect = "Deny"
        # The separately attached ledger SCP binds the DynamoDB carve-out.
        NotAction = concat(var.global_actions, var.recovery.actions, local.recovery_table_name == null ? [] : ["dynamodb:*"])
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = var.recovery.region } }
      },
      {
        # The management VPC initiates the peering, and the recovery VPC accepts it.
        Sid    = "DenyPeeringFromOtherNetworks"
        Effect = "Deny"
        Action = [
          "ec2:AcceptVpcPeeringConnection",
          "ec2:DeleteVpcPeeringConnection",
          "ec2:ModifyVpcPeeringConnectionOptions",
        ]
        Resource  = "arn:aws:ec2:${var.recovery.region}:*:vpc-peering-connection/*"
        Condition = { ArnNotEquals = { "ec2:RequesterVpc" = var.recovery.peer_vpc_arn } }
      },
      {
        Sid       = "DenyKeyReplicationBeyondRecoveryRegion"
        Effect    = "Deny"
        Action    = "kms:ReplicateKey"
        Resource  = "*"
        Condition = { StringNotEquals = { "kms:ReplicaRegion" = var.recovery.region } }
      },
      {
        # ReplicateKey authorizes CreateKey in the destination as a replica.
        Sid      = "DenyNonReplicaKeysInRecoveryRegion"
        Effect   = "Deny"
        Action   = "kms:CreateKey"
        Resource = "*"
        Condition = {
          StringEquals    = { "aws:RequestedRegion" = var.recovery.region }
          StringNotEquals = { "kms:MultiRegionKeyType" = "REPLICA" }
        }
      },
      {
        # RDS can default a new instance to public if the request omits this setting.
        Sid      = "DenyPublicRecoveryDatabases"
        Effect   = "Deny"
        Action   = ["rds:CreateDBInstance", "rds:RestoreDBInstanceToPointInTime"]
        Resource = "arn:aws:rds:${var.recovery.region}:*:db:*"
        Condition = {
          StringEquals = { "aws:RequestedRegion" = var.recovery.region }
          BoolIfExists = { "rds:PubliclyAccessible" = "true" }
        }
      },
      {
        Sid      = "DenyPublicRecoveryDatabaseModification"
        Effect   = "Deny"
        Action   = "rds:ModifyDBInstance"
        Resource = "*"
        Condition = {
          StringEquals = { "aws:RequestedRegion" = var.recovery.region }
          Bool         = { "rds:PubliclyAccessible" = "true" }
        }
      },
      {
        # The independent dump drill creates an empty PostgreSQL instance in the backup account.
        Sid      = "DenyUnencryptedRecoveryDatabaseCreation"
        Effect   = "Deny"
        Action   = "rds:CreateDBInstance"
        Resource = "arn:aws:rds:${var.recovery.region}:*:db:*"
        Condition = {
          StringEquals = { "aws:RequestedRegion" = var.recovery.region }
          BoolIfExists = { "rds:StorageEncrypted" = "false" }
        }
      },
      {
        Sid      = "DenyNonPostgresRecoveryDatabaseCreation"
        Effect   = "Deny"
        Action   = "rds:CreateDBInstance"
        Resource = "arn:aws:rds:${var.recovery.region}:*:db:*"
        Condition = {
          StringEquals    = { "aws:RequestedRegion" = var.recovery.region }
          StringNotEquals = { "rds:DatabaseEngine" = "postgres" }
        }
      },
      {
        # These calls can initiate writes elsewhere from the primary region. The backup account's
        # role and destination policies in A5 constrain its S3 replication to the dump buckets.
        Sid    = "DenyUnreviewedCrossRegionCopies"
        Effect = "Deny"
        Action = concat(
          ["backup:StartCopyJob", "cloudformation:CreateStackInstances"],
          local.recovery_table_name == null ? ["dynamodb:CreateTableReplica"] : [],
          ["ecr:PutReplicationConfiguration", "lambda:EnableReplication*", "secretsmanager:ReplicateSecretToRegions"],
          var.recovery.allow_buckets ? [] : ["s3:PutReplicationConfiguration"],
        )
        Resource = "*"
      },
    ]
  })
  depends_on = [aws_organizations_policy_attachment.recovery_ledger]

  lifecycle {
    postcondition {
      condition     = length(self.content) <= 5120
      error_message = "The rendered recovery SCP exceeds the Organizations policy size limit."
    }
  }
}

# Attach this ceiling before relaxing the main recovery policy. The account
# does not get an ID until its OU policies are attached.
resource "aws_organizations_policy" "recovery_ledger" {
  count       = local.recovery_table_name == null ? 0 : 1
  name        = "${var.app}-recovery-ledger"
  description = "${var.ou_name} OU: only the named DynamoDB recovery replica"
  type        = "SERVICE_CONTROL_POLICY"
  content = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid         = "DenyOtherRecoveryTables"
        Effect      = "Deny"
        Action      = "dynamodb:*"
        NotResource = "arn:aws:dynamodb:${var.recovery.region}:*:table/${local.recovery_table_name}"
        Condition   = { StringEquals = { "aws:RequestedRegion" = var.recovery.region } }
      },
      {
        Sid       = "DenyUndeclaredLedgerRecoveryActions"
        Effect    = "Deny"
        NotAction = local.recovery_table_actions
        Resource  = "arn:aws:dynamodb:${var.recovery.region}:*:table/${local.recovery_table_name}"
        Condition = { StringEquals = { "aws:RequestedRegion" = var.recovery.region } }
      },
      {
        Sid         = "DenyOtherGlobalTableReplicas"
        Effect      = "Deny"
        Action      = "dynamodb:CreateTableReplica"
        NotResource = "arn:aws:dynamodb:${var.recovery.region}:*:table/${local.recovery_table_name}"
      },
      {
        Sid      = "DenyReplicaCreationByOtherRoles"
        Effect   = "Deny"
        Action   = "dynamodb:CreateTableReplica"
        Resource = "*"
        Condition = { ArnNotLike = {
          "aws:PrincipalArn" = "arn:aws:iam::*:role/${var.appliers.bootstrap_role_name}"
        } }
      },
    ]
  })
}

resource "aws_organizations_policy_attachment" "recovery_ledger" {
  count     = length(aws_organizations_policy.recovery_ledger)
  policy_id = aws_organizations_policy.recovery_ledger[0].id
  target_id = aws_organizations_organizational_unit.this.id
}

resource "aws_organizations_policy_attachment" "guardrails" {
  policy_id = aws_organizations_policy.guardrails.id
  target_id = aws_organizations_organizational_unit.this.id
}

resource "aws_organizations_policy_attachment" "recovery" {
  count     = var.recovery == null ? 0 : 1
  policy_id = aws_organizations_policy.recovery[0].id
  target_id = aws_organizations_organizational_unit.this.id
}

resource "aws_s3_account_public_access_block" "this" {
  provider                = aws.app
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
  depends_on              = [aws_iam_role.organization_access]
}

# ------------------------------------------------------------------------------------------ state bucket
resource "aws_s3_bucket" "state" {
  provider   = aws.app
  bucket     = "${var.app}-terraform-state-${local.account_id}"
  tags       = { Name = "${var.app}-terraform-state", Managed = "terraform" }
  depends_on = [aws_s3_account_public_access_block.this]
  lifecycle {
    prevent_destroy = true
  }
}
resource "aws_s3_bucket_versioning" "state" {
  provider = aws.app
  bucket   = aws_s3_bucket.state.id
  versioning_configuration {
    status = "Enabled"
  }
}
resource "aws_s3_bucket_public_access_block" "state" {
  provider                = aws.app
  bucket                  = aws_s3_bucket.state.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}
resource "aws_s3_bucket_server_side_encryption_configuration" "state" {
  provider = aws.app
  bucket   = aws_s3_bucket.state.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}
resource "aws_s3_bucket_ownership_controls" "state" {
  provider = aws.app
  bucket   = aws_s3_bucket.state.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}
# State can hold secret values: its objects are for the apply role and the access role only.
resource "aws_s3_bucket_policy" "state" {
  provider = aws.app
  bucket   = aws_s3_bucket.state.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.state.arn, "${aws_s3_bucket.state.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        Sid       = "StateObjectsForAppliersOnly"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource  = "${aws_s3_bucket.state.arn}/*"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = [local.terraform_role_arn, local.access_role_arn] } }
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.state]
}

# ------------------------------------------------------------------------------------------ apply roles
locals {
  # One instance renders as a string, exactly as before; break-glass instances make it a list.
  applier_instances = jsondecode(length(var.appliers.break_glass_instance_arns) == 0
    ? jsonencode(var.appliers.applier_instance_arn)
  : jsonencode(concat([var.appliers.applier_instance_arn], var.appliers.break_glass_instance_arns)))
  apply_trust = jsonencode({
    Version = "2012-10-17"
    Statement = concat([{
      Sid       = var.appliers.nextjs_dev_role_arn == null ? "DesignatedAdministrationInstance" : "FcvmArmOnly"
      Effect    = "Allow"
      Principal = { AWS = var.appliers.pinned_role_arn }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "ec2:SourceInstanceARN" = local.applier_instances } }
      }], var.appliers.nextjs_dev_role_arn == null ? [] : [{
      Sid       = "OwnersNextjsContainer"
      Effect    = "Allow"
      Principal = { AWS = var.appliers.nextjs_dev_role_arn }
      Action    = "sts:AssumeRole"
    }])
  })
}

# AWS Organizations creates the bootstrap role with management-account-wide trust. For a restricted
# account, import it on the first apply and narrow it to the same machine as the workload apply role.
resource "aws_iam_role" "organization_access" {
  count              = var.appliers.restrict_bootstrap ? 1 : 0
  provider           = aws.app
  name               = var.appliers.bootstrap_role_name
  assume_role_policy = local.apply_trust
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = var.bootstrap_audit_key_arn != null
      error_message = "The restricted account's bootstrap role requires the external audit key."
    }
  }
}

resource "aws_iam_role" "terraform" {
  provider             = aws.app
  name                 = "${var.app}-terraform"
  description          = var.appliers.nextjs_dev_role_arn == null ? "Applies ${var.app}'s Terraform from the designated administration instance." : "Applies ${var.app}'s Terraform in this account. Assumable only from fcvm-metal-arm's instance and the owner's nextjs-ct container (ejc3/aws modules/app-account)."
  max_session_duration = 3600
  assume_role_policy   = local.apply_trust
  tags                 = { Name = "${var.app}-terraform", Managed = "terraform" }
  depends_on           = [aws_iam_role.organization_access]
}
resource "aws_iam_role_policy_attachment" "terraform_admin" {
  provider   = aws.app
  role       = aws_iam_role.terraform.name
  policy_arn = "arn:aws:iam::aws:policy/AdministratorAccess"
}

# ------------------------------------------------------------------------------------------ budget
resource "aws_budgets_budget" "monthly" {
  count        = var.monthly_budget_usd == null ? 0 : 1
  provider     = aws.app
  name         = "${var.app}-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.monthly_budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"
  depends_on   = [aws_iam_role.organization_access]
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_email]
  }
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.budget_email]
  }
}

moved {
  from = aws_budgets_budget.monthly
  to   = aws_budgets_budget.monthly[0]
}

# ------------------------------------------------------------------------------------------ pointer
locals {
  # What the app's repository's backend and provider name (no credentials; Access's audience tag is not a secret).
  account_pointer = {
    account_id     = local.account_id
    region         = var.region
    state_bucket   = aws_s3_bucket.state.bucket
    terraform_role = aws_iam_role.terraform.arn
    stage          = var.stage == null ? null : local.stage_pointer
    email          = local.email_pointer
  }
  pointer = merge(
    local.account_pointer,
    var.recovery == null ? {} : { recovery_region = var.recovery.region },
    local.production_ingress_pointer == null ? {} : { ingress = local.production_ingress_pointer },
  )
}
#   aws ssm get-parameter --region <region> --name /infra/<app> --query Parameter.Value --output text
resource "aws_ssm_parameter" "pointer" {
  name        = "/infra/${var.app}"
  description = "${var.app}'s account, state bucket, apply role and staging settings (modules/app-account); no credentials"
  type        = "String"
  tier        = "Standard"
  value       = jsonencode(local.pointer)

  depends_on = [aws_secretsmanager_secret_version.production_tunnel, aws_secretsmanager_secret_version.production_sync_tunnel]
}
