# Built from the module's inputs and the keys' ARNs alone, so scripts/test-family-database-key.py renders this one block with
# Terraform's own console and checks who may do what, offline. Keep it that way.
locals {
  name  = "family-prod-database"
  admin = "arn:aws:iam::${var.account_id}:role/${var.admin_role_name}"
  stack = "arn:aws:iam::${var.account_id}:role/${var.stack_role_name}"
  rds   = [for r in [var.regions.primary, var.regions.replica] : "rds.${r}.amazonaws.com"]

  # One policy for both keys. It has no statement for the account as a whole, so no policy inside the account can let anybody else
  # use the key. AWS warns that a refusal of use to everybody but a few would stop RDS as well, so there is none: whoever isn't
  # named here simply isn't let in.
  key_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "LookAfterIt"
        Effect    = "Allow"
        Principal = { AWS = local.admin }
        Action = [
          "kms:CancelKeyDeletion",
          "kms:CreateAlias",
          "kms:DescribeKey",
          "kms:EnableKey",
          "kms:EnableKeyRotation",
          "kms:GetKeyPolicy",
          "kms:GetKeyRotationStatus",
          "kms:ListGrants",
          "kms:ListKeyPolicies",
          "kms:ListKeyRotations",
          "kms:ListResourceTags",
          "kms:PutKeyPolicy",
          "kms:ReplicateKey",
          "kms:TagResource",
          "kms:UntagResource",
          "kms:UpdateAlias",
          "kms:UpdateKeyDescription",
        ]
        Resource = "*"
      },
      {
        # RDS asks for both on behalf of whoever makes, copies or restores a database ("Authorizing use of a customer managed key").
        Sid       = "SeeItForADatabase"
        Effect    = "Allow"
        Principal = { AWS = [local.admin, local.stack] }
        Action    = "kms:DescribeKey"
        Resource  = "*"
      },
      {
        # Only a grant that RDS makes for itself. Neither role can read anything with the key, or lend it to anybody.
        Sid       = "LetRdsUseItForADatabase"
        Effect    = "Allow"
        Principal = { AWS = [local.admin, local.stack] }
        Action    = "kms:CreateGrant"
        Resource  = "*"
        Condition = {
          Bool         = { "kms:GrantIsForAWSResource" = "true" }
          StringEquals = { "kms:ViaService" = local.rds }
        }
      },
      {
        Sid       = "NeverDeletedOrSwitchedOff"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["kms:DisableKey", "kms:ScheduleKeyDeletion"]
        Resource  = "*"
      },
    ]
  })

  # From the management account, on the production account alone. It has no exception for the role this repository applies with,
  # but for a reviewed change of the key's policy.
  guard_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "TheDatabasesKeyIsNeverDeletedOrSwitchedOff"
        Effect   = "Deny"
        Action   = ["kms:DisableKey", "kms:ScheduleKeyDeletion"]
        Resource = local.key_arns
      },
      {
        Sid       = "ItsPolicyChangesOnlyFromHere"
        Effect    = "Deny"
        Action    = "kms:PutKeyPolicy"
        Resource  = local.key_arns
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.admin } }
      },
      {
        # KMS refuses a policy that its writer couldn't change again, unless the call asks it not to look.
        Sid       = "NoPolicyThatNobodyCanChange"
        Effect    = "Deny"
        Action    = "kms:PutKeyPolicy"
        Resource  = local.key_arns
        Condition = { Bool = { "kms:BypassPolicyLockoutSafetyCheck" = "true" } }
      },
    ]
  })
}
