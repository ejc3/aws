# Every policy here is built from the module's inputs and the key's own ARN, so scripts/test-family-recovery-key.py renders
# this one block with Terraform's own console and checks who may do what, offline. Keep it that way: no other resource or
# data source here.
locals {
  prefix     = "${var.name}-recovery"
  bucket_arn = "arn:aws:s3:::${var.copies.bucket}"
  arn        = { for service in ["dynamodb", "lambda", "logs"] : service => "arn:aws:${service}:${var.region}:${var.account_id}" }

  roles = {
    restore  = "${var.name}-key-copies-restore" # the name that the bucket's policy lets read (modules/family-key-copies)
    approver = "${local.prefix}-approver"
    operator = "${local.prefix}-operator"
    key_end  = "${local.prefix}-key-end"
  }
  role_arns    = { for k, name in local.roles : k => "arn:aws:iam::${var.account_id}:role/${name}" }
  approver_log = "${local.arn.logs}:log-group:/aws/lambda/${local.prefix}-approver"
  function_arn = "${local.arn.lambda}:function:${local.prefix}-approver"
  table_arn    = "${local.arn.dynamodb}:table/${local.prefix}-approvals"

  # The longest that AWS lets a key wait for its end. It is the time to call it off, not 30 days more of use.
  end_waits_days = 30

  # What ends or loosens the key. Nobody does it while the two rules are on.
  key_never = [
    "kms:CreateGrant",
    "kms:DisableKey",
    "kms:PutKeyPolicy",
    "kms:ReEncryptFrom",
    "kms:ReEncryptTo",
    "kms:ReplicateKey",
    "kms:RevokeGrant",
  ]
  role_actions = [
    "iam:AttachRolePolicy",
    "iam:CreateRole",
    "iam:DeleteRole",
    "iam:DeleteRolePermissionsBoundary",
    "iam:DeleteRolePolicy",
    "iam:DetachRolePolicy",
    "iam:PassRole",
    "iam:PutRolePermissionsBoundary",
    "iam:PutRolePolicy",
    "iam:UpdateAssumeRolePolicy",
    "iam:UpdateRole",
  ]
  approval_writes = ["dynamodb:BatchWriteItem", "dynamodb:DeleteItem", "dynamodb:PartiQL*", "dynamodb:PutItem", "dynamodb:UpdateItem"]

  key_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "LookAfterItWithoutUse"
        Effect    = "Allow"
        Principal = { AWS = var.admin_role_arn }
        Action = [
          "kms:CancelKeyDeletion",
          "kms:CreateAlias",
          "kms:DeleteAlias",
          "kms:DescribeKey",
          "kms:EnableKey",
          "kms:GetKeyPolicy",
          "kms:GetKeyRotationStatus",
          "kms:GetPublicKey",
          "kms:ListGrants",
          "kms:ListKeyPolicies",
          "kms:ListResourceTags",
          "kms:PutKeyPolicy", # KMS refuses a policy that its writer couldn't change again. The two rules refuse the change.
          "kms:TagResource",
          "kms:UntagResource",
          "kms:UpdateAlias",
          "kms:UpdateKeyDescription",
        ]
        Resource = "*"
      },
      {
        Sid       = "ARestoreOpensTheCopies"
        Effect    = "Allow"
        Principal = { AWS = local.role_arns.restore }
        Action    = "kms:Decrypt"
        Resource  = "*"
        Condition = { StringEquals = { "kms:EncryptionAlgorithm" = "RSAES_OAEP_SHA_256" } }
      },
      {
        Sid       = "OneRoleMayAskForItsEnd"
        Effect    = "Allow"
        Principal = { AWS = local.role_arns.key_end }
        Action    = "kms:ScheduleKeyDeletion"
        Resource  = "*"
        Condition = { NumericEquals = { "kms:ScheduleKeyDeletionPendingWindowInDays" = tostring(local.end_waits_days) } }
      },
      {
        Sid       = "NobodyElseOpensThem"
        Effect    = "Deny"
        Principal = "*"
        Action    = "kms:Decrypt"
        Resource  = "*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.restore } }
      },
      {
        # ReEncryptFrom opens what is sealed as well.
        Sid       = "NoOtherWayToOpenAndNoOneToLendItTo"
        Effect    = "Deny"
        Principal = "*"
        Action    = [for a in local.key_never : a if !contains(["kms:PutKeyPolicy", "kms:RevokeGrant"], a)]
        Resource  = "*"
      },
      {
        Sid       = "NobodyElseAsksForItsEnd"
        Effect    = "Deny"
        Principal = "*"
        Action    = "kms:ScheduleKeyDeletion"
        Resource  = "*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.key_end } }
      },
      {
        # Also when the request names no number of days.
        Sid       = "ItsEndWaitsThirtyDays"
        Effect    = "Deny"
        Principal = "*"
        Action    = "kms:ScheduleKeyDeletion"
        Resource  = "*"
        Condition = { NumericNotEquals = { "kms:ScheduleKeyDeletionPendingWindowInDays" = tostring(local.end_waits_days) } }
      },
    ]
  })

  # ------------------------------------------------------------------------------------------ the roles
  # A restore's session comes from the approval function alone, and carries the approval's id wherever it goes.
  restore_trust = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyTheApprovalFunction"
      Effect    = "Allow"
      Principal = { AWS = local.role_arns.approver }
      Action    = ["sts:AssumeRole", "sts:SetSourceIdentity"]
      Condition = { StringLike = { "sts:SourceIdentity" = "approval-*" } }
    }]
  })

  # Reads the copies and the minute's lines, and opens what is sealed. It writes nothing, and has nothing outside this account:
  # what a real restore needs besides comes with the restore (KEY-COPIES.md, step 5).
  restore_actions = ["kms:Decrypt", "logs:FilterLogEvents", "logs:GetLogEvents", "s3:GetObject", "s3:GetObjectVersion", "s3:ListBucket", "s3:ListBucketVersions"]
  restore_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "ListTheCopies", Effect = "Allow", Action = ["s3:ListBucket", "s3:ListBucketVersions"], Resource = local.bucket_arn },
      { Sid = "ReadThem", Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectVersion"], Resource = "${local.bucket_arn}/copies/*" },
      { Sid = "OpenThem", Effect = "Allow", Action = "kms:Decrypt", Resource = local.key_arn },
      { Sid = "ReadTheMinutes", Effect = "Allow", Action = ["logs:FilterLogEvents", "logs:GetLogEvents"], Resource = "${local.arn.logs}:log-group:${var.copies.log_group}:*" },
      { Sid = "NothingElse", Effect = "Deny", NotAction = local.restore_actions, Resource = "*" },
    ]
  })

  approver_trust = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
  approver_actions = ["dynamodb:PutItem", "dynamodb:UpdateItem", "logs:CreateLogStream", "logs:PutLogEvents", "sts:AssumeRole", "sts:SetSourceIdentity"]
  approver_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "TheApprovals", Effect = "Allow", Action = ["dynamodb:PutItem", "dynamodb:UpdateItem"], Resource = local.table_arn },
      {
        Sid       = "TakeTheRestoresRole"
        Effect    = "Allow"
        Action    = ["sts:AssumeRole", "sts:SetSourceIdentity"]
        Resource  = local.role_arns.restore
        Condition = { ArnEquals = { "lambda:SourceFunctionArn" = local.function_arn } }
      },
      { Sid = "ItsOwnLog", Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${local.approver_log}:*" },
      { Sid = "NothingElse", Effect = "Deny", NotAction = local.approver_actions, Resource = "*" },
    ]
  })

  # Two roles for a person, taken only with credentials that a machine of the management account was given for that role. No
  # machine is named: a rebuilt one would then need this trust changed, which the rules refuse, just when a restore is needed.
  person_trust = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyTheAdministrationMachines"
      Effect    = "Allow"
      Principal = { AWS = var.operator_role_arn }
      Action    = "sts:AssumeRole"
      Condition = { ArnLike = { "ec2:SourceInstanceARN" = "arn:aws:ec2:*:${split(":", var.operator_role_arn)[4]}:instance/*" } }
    }]
  })
  operator_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "ApproveARestore", Effect = "Allow", Action = "lambda:InvokeFunction", Resource = local.function_arn },
      { Sid = "NothingElse", Effect = "Deny", NotAction = "lambda:InvokeFunction", Resource = "*" },
    ]
  })
  key_end_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "AskForTheKeysEnd", Effect = "Allow", Action = "kms:ScheduleKeyDeletion", Resource = local.key_arn },
      { Sid = "NothingElse", Effect = "Deny", NotAction = "kms:ScheduleKeyDeletion", Resource = "*" },
    ]
  })

  # The approvals: only the function writes one.
  table_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyTheApprovalFunctionWrites"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["dynamodb:BatchWriteItem", "dynamodb:DeleteItem", "dynamodb:PartiQLDelete", "dynamodb:PartiQLInsert", "dynamodb:PartiQLUpdate", "dynamodb:PutItem", "dynamodb:UpdateItem"]
      Resource  = local.table_arn
      Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.approver } }
    }]
  })

  # ------------------------------------------------------------------------------------------ the two organization rules
  # AWS has no waiting period for a policy change, so accounts are kept apart instead. The first binds everybody in this
  # account, its administrators, its root user and the role this repository applies with. Neither has an exception for it.
  inside_rule = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "TheKeyStaysAsItIs", Effect = "Deny", Action = local.key_never, Resource = local.key_arn },
      {
        Sid       = "OnlyARestoreOpensTheCopies"
        Effect    = "Deny"
        Action    = "kms:Decrypt"
        Resource  = local.key_arn
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.restore } }
      },
      {
        Sid       = "OneRoleMayAskForItsEnd"
        Effect    = "Deny"
        Action    = "kms:ScheduleKeyDeletion"
        Resource  = local.key_arn
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.key_end } }
      },
      {
        # AWS puts the function's ARN into each call that its code makes. So a function that somebody gave the same role, before
        # these rules were on or while they were off, gets no session.
        Sid       = "OnlyThisFunctionTakesTheRestoresRole"
        Effect    = "Deny"
        Action    = ["sts:AssumeRole", "sts:SetSourceIdentity"]
        Resource  = local.role_arns.restore
        Condition = { ArnNotEquals = { "lambda:SourceFunctionArn" = local.function_arn } }
      },
      # PassRole too: the function's role on another function would be another way to a session.
      { Sid = "TheRolesStayAsTheyAre", Effect = "Deny", Action = local.role_actions, Resource = values(local.role_arns) },
      {
        Sid    = "TheFunctionStaysAsItIs"
        Effect = "Deny"
        Action = ["lambda:Add*", "lambda:Create*", "lambda:Delete*", "lambda:Publish*", "lambda:Put*", "lambda:Remove*",
        "lambda:Update*"]
        Resource = [local.function_arn, "${local.function_arn}:*"]
      },
      {
        # A queue or a stream in front of the function would call it with whatever it holds.
        Sid       = "NothingElseIsPutInFrontOfIt"
        Effect    = "Deny"
        Action    = ["lambda:CreateEventSourceMapping", "lambda:UpdateEventSourceMapping"]
        Resource  = "*"
        Condition = { ArnLike = { "lambda:FunctionArn" = [local.function_arn, "${local.function_arn}:*"] } }
      },
      {
        Sid       = "OnlyTheOperatorCallsIt"
        Effect    = "Deny"
        Action    = ["lambda:InvokeAsync", "lambda:InvokeFunction", "lambda:InvokeFunctionUrl"]
        Resource  = [local.function_arn, "${local.function_arn}:*"]
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.operator } }
      },
      {
        Sid       = "OnlyTheFunctionWritesAnApproval"
        Effect    = "Deny"
        Action    = local.approval_writes
        Resource  = local.table_arn
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.approver } }
      },
      {
        # Who approved and who took a session is written here.
        Sid    = "TheFunctionsLogStays"
        Effect = "Deny"
        Action = ["logs:AssociateKmsKey", "logs:DeleteLogGroup", "logs:DeleteLogStream", "logs:DeleteRetentionPolicy", "logs:PutDataProtectionPolicy",
        "logs:PutRetentionPolicy", "logs:PutTransformer"]
        Resource = [local.approver_log, "${local.approver_log}:*"]
      },
      {
        Sid       = "OnlyTheFunctionWritesItsLog"
        Effect    = "Deny"
        Action    = "logs:PutLogEvents"
        Resource  = "${local.approver_log}:*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.approver } }
      },
      {
        Sid      = "TheApprovalsStay"
        Effect   = "Deny"
        Action   = ["dynamodb:DeleteResourcePolicy", "dynamodb:DeleteTable", "dynamodb:PutResourcePolicy", "dynamodb:RestoreTable*", "dynamodb:UpdateTable", "dynamodb:UpdateTimeToLive"]
        Resource = local.table_arn
      },
    ]
  })

  # The second is on the key itself, for callers from any account, the management account's included.
  outside_rule = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "TheKeyStaysAsItIs", Effect = "Deny", Principal = "*", Action = local.key_never, Resource = local.key_arn },
      {
        Sid       = "OnlyARestoreOpensTheCopies"
        Effect    = "Deny"
        Principal = "*"
        Action    = "kms:Decrypt"
        Resource  = local.key_arn
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.restore } }
      },
      {
        Sid       = "OneRoleMayAskForItsEnd"
        Effect    = "Deny"
        Principal = "*"
        Action    = "kms:ScheduleKeyDeletion"
        Resource  = local.key_arn
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.key_end } }
      },
    ]
  })
}
