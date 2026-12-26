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
        # RDS asks for this and a grant on behalf of whoever makes or restores a database (AWS, "Authorizing use of a customer managed key").
        Sid       = "SeeItForADatabase"
        Effect    = "Allow"
        Principal = { AWS = [local.admin, local.stack] }
        Action    = "kms:DescribeKey"
        Resource  = "*"
      },
      {
        # Only a grant that RDS makes for itself: neither role can lend the key to anybody.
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
        # For a copy of a snapshot AWS wants these too ("Required permissions for copying encrypted snapshots"), and it calls the copying
        # to the second Region a copy of snapshots and logs. Only through RDS: neither role can read anything with the key itself.
        Sid       = "LetRdsCopyADatabase"
        Effect    = "Allow"
        Principal = { AWS = [local.admin, local.stack] }
        Action    = ["kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey", "kms:GenerateDataKeyWithoutPlaintext", "kms:ReEncryptFrom", "kms:ReEncryptTo"]
        Resource  = "*"
        Condition = { StringEquals = { "kms:ViaService" = local.rds } }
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
        # Taking back what RDS holds would stop the database as surely as switching the key off. RDS itself is not bound by this.
        Sid       = "NobodyTakesTheKeyFromTheDatabase"
        Effect    = "Deny"
        Action    = ["kms:RetireGrant", "kms:RevokeGrant"]
        Resource  = local.key_arns
        Condition = { StringNotEquals = { "kms:ViaService" = local.rds } }
      },
      {
        # The key knows this role by an id of its own. Made again under the same name, it would be another, and nobody could change
        # the key's policy any more.
        Sid      = "TheRoleThatLooksAfterItStays"
        Effect   = "Deny"
        Action   = ["iam:DeleteRole", "iam:PassRole"]
        Resource = local.admin
      },
      {
        # And only it says who may take it on and what it may do, as in the key broker's rule (modules/family-key-broker).
        Sid    = "ThatRoleIsChangedOnlyByItself"
        Effect = "Deny"
        Action = [
          "iam:AttachRolePolicy",
          "iam:DeleteRolePermissionsBoundary",
          "iam:DeleteRolePolicy",
          "iam:DetachRolePolicy",
          "iam:PutRolePermissionsBoundary",
          "iam:PutRolePolicy",
          "iam:TagRole",
          "iam:UntagRole",
          "iam:UpdateAssumeRolePolicy",
          "iam:UpdateRole",
          "iam:UpdateRoleDescription",
        ]
        Resource  = local.admin
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.admin } }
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
