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
    handout  = "${local.prefix}-handout"
    check    = "${local.prefix}-check"
    practice = "${local.prefix}-practice"
    phone    = "${local.prefix}-phone"
    operator = "${local.prefix}-operator"
    key_end  = "${local.prefix}-key-end"
  }
  role_arns    = { for k, name in local.roles : k => "arn:aws:iam::${var.account_id}:role/${name}" }
  functions    = ["approver", "handout", "check", "phone"]
  readers      = ["approver", "handout", "check"] # of the two tables
  function_log = { for f in local.functions : f => "${local.arn.logs}:log-group:/aws/lambda/${local.roles[f]}" }
  function_arn = { for f in local.functions : f => "${local.arn.lambda}:function:${local.roles[f]}" }
  # One writer each, so that neither function can change what the other wrote.
  table_arn = { for table in ["approvals", "uses"] : table => "${local.arn.dynamodb}:table/${local.prefix}-${table}" }
  # Since when the two rules are on, or that they are off. Written from the management account after it has looked (README).
  rules_name = "/family/${local.prefix}/rules"
  rules_arn  = "arn:aws:ssm:${var.region}:${var.account_id}:parameter${local.rules_name}"
  # That the key opened something under them, for the release checks of the identity service (family-recovery-key-ready.tf).
  ready_name = "/family/${local.prefix}/ready"
  ready_arn  = "arn:aws:ssm:${var.region}:${var.account_id}:parameter${local.ready_name}"
  # Which set was opened last: modules/family-key-copies keeps that one longer.
  opened_arn = "arn:aws:ssm:${var.region}:${var.account_id}:parameter/family/${local.prefix}/opened-set"

  # The bot's token and the owner's chat, for what the restores' topic is told. Apart from the one of Family's other alarms, which the
  # role that applies may change at any time.
  secret_name = "${local.prefix}/telegram"
  secret_arn  = "arn:aws:secretsmanager:${var.region}:${var.account_id}:secret:${local.secret_name}-*"

  # The one task that may ask for a session, and where it runs (modules/family-restore-tasks).
  runner_role_arn    = "arn:aws:iam::${var.account_id}:role/${var.restores.runner.role}"
  rehearsal_role_arn = var.rehearsal == null ? null : "arn:aws:iam::${var.account_id}:role/${var.rehearsal.runner.role}"
  cluster_arn        = "arn:aws:ecs:${var.region}:${var.account_id}:cluster/${var.restores.cluster}"
  cluster_tasks      = "arn:aws:ecs:${var.region}:${var.account_id}:task/${var.restores.cluster}/*"
  topic_arn          = "arn:aws:sns:${var.region}:${var.account_id}:${var.restores.topic}"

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
  table_writes = ["dynamodb:BatchWriteItem", "dynamodb:DeleteItem", "dynamodb:PartiQL*", "dynamodb:PutItem", "dynamodb:UpdateItem"]
  table_reads  = ["dynamodb:BatchGetItem", "dynamodb:ConditionCheckItem", "dynamodb:CreateBackup", "dynamodb:ExportTableToPointInTime", "dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"]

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
        # Neither opens anything. Without them, an end that was asked for couldn't be called off once the management account is gone.
        Sid       = "AndCallItOff"
        Effect    = "Allow"
        Principal = { AWS = local.role_arns.key_end }
        Action    = ["kms:CancelKeyDeletion", "kms:EnableKey"]
        Resource  = "*"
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
  # A restore's session comes from the function that hands it out alone, and carries the approval's id wherever it goes.
  # The practice role's comes from there too: it opens made-up copies with a made-up key, and has no right to the real ones.
  restore_trust = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyTheHandOut"
      Effect    = "Allow"
      Principal = { AWS = local.role_arns.handout }
      Action    = ["sts:AssumeRole", "sts:SetSourceIdentity"]
      Condition = { StringLike = { "sts:SourceIdentity" = "approval-*" } }
    }]
  })

  # Reads the copies and the minute's lines, and opens what is sealed. Without var.serves it writes nothing and has nothing outside this account. With it, a whole restore may also write the new pair's own
  # locks, see of every other lock whether it was wiped, and wrap and unwrap root keys: in the account of the service, whose own policies say the same (modules/family-key-locks and -key-broker, `restore`).
  # A condition on the names or the fields is also true of a request that has none, so each says beside it that there have to be some.
  serves_context = { StringLike = { "kms:EncryptionContext:dolphin-identity" = "root/*" }, "ForAllValues:StringEquals" = { "kms:EncryptionContextKeys" = ["dolphin-identity"] } }
  serves_wrap    = [for key in var.serves[*].wrapping_key : { Effect = "Allow", Action = ["kms:Decrypt", "kms:Encrypt"], Resource = key, Condition = local.serves_context }]
  serves_locks = { for names in ["lr*", "lr@PAIR@_*"] : names => [for tables in var.serves[*].lock_tables :
  { Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:PutItem"], Resource = tables, Condition = { "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = names }, Null = { "dynamodb:LeadingKeys" = "false" } } }] }
  serves_wiped = [for tables in var.serves[*].lock_tables :
  { Effect = "Allow", Action = "dynamodb:GetItem", Resource = tables, Condition = { StringEquals = { "dynamodb:Select" = "SPECIFIC_ATTRIBUTES" }, "ForAllValues:StringEquals" = { "dynamodb:Attributes" = ["id", "wipedAt"] }, Null = { "dynamodb:Attributes" = "false" } } }]
  restore_actions = concat(local.trial_actions, var.serves == null ? [] : ["dynamodb:GetItem", "dynamodb:PutItem", "kms:Encrypt"])
  trial_actions   = ["kms:Decrypt", "logs:FilterLogEvents", "logs:GetLogEvents", "s3:GetObject", "s3:GetObjectVersion", "s3:ListBucket", "s3:ListBucketVersions"]
  restore_policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      { Sid = "ListTheCopies", Effect = "Allow", Action = ["s3:ListBucket", "s3:ListBucketVersions"], Resource = local.bucket_arn },
      { Sid = "ReadThem", Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectVersion"], Resource = "${local.bucket_arn}/copies/*" },
      { Sid = "OpenThem", Effect = "Allow", Action = "kms:Decrypt", Resource = local.key_arn },
      { Sid = "ReadTheMinutes", Effect = "Allow", Action = ["logs:FilterLogEvents", "logs:GetLogEvents"], Resource = "${local.arn.logs}:log-group:${var.copies.log_group}:*" },
      { Sid = "NothingElse", Effect = "Deny", NotAction = local.restore_actions, Resource = "*" },
      ], local.serves_locks["lr*"], local.serves_wiped, local.serves_wrap, [for statement in [
        { Sid = "NoOtherTable", Effect = "Deny", Action = ["dynamodb:GetItem", "dynamodb:PutItem"], NotResource = try(var.serves.lock_tables, []) },
        { Sid = "NoOtherKey", Effect = "Deny", Action = ["kms:Decrypt", "kms:Encrypt"], NotResource = [local.key_arn, try(var.serves.wrapping_key, "")] },
    ] : statement if var.serves != null])
  })

  practice_bucket     = "${local.prefix}-practice-${var.account_id}"
  practice_bucket_arn = "arn:aws:s3:::${local.practice_bucket}"
  practice_actions    = ["kms:Decrypt", "s3:GetObject", "s3:GetObjectVersion", "s3:ListBucket", "s3:ListBucketVersions"]
  practice_allows = [
    { Effect = "Allow", Action = ["s3:ListBucket", "s3:ListBucketVersions"], Resource = local.practice_bucket_arn },
    { Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectVersion"], Resource = "${local.practice_bucket_arn}/copies/*" },
    { Effect = "Allow", Action = "kms:Decrypt", Resource = local.practice_key_arn },
  ]
  # A whole restore, tried on a key service of its own (dolphin-labs docs/family/KEY-RESTORE.md, "The rehearsal on staging"): that service's copies with the
  # key they are sealed to, its minute's lines, its locks and its wrapping key. Nothing of any other. It writes, so it's a purpose of its own, and there is none while var.rehearsal is null. A real restore
  # has no such right anywhere yet: "restore" is refused until a session for it is written here.
  # IAM can't tell the first write of a lock from one over it. The program's own condition does, and every table here is made up.
  rehearsal_actions = var.rehearsal == null ? [] : ["dynamodb:GetItem", "dynamodb:PutItem", "kms:Encrypt", "logs:FilterLogEvents", "logs:GetLogEvents"]
  rehearsal_keys    = var.rehearsal == null ? [] : [var.rehearsal.sealing_key, var.rehearsal.wrapping_key]
  rehearsal_bucket  = "arn:aws:s3:::${try(var.rehearsal.bucket, "")}"
  rehearsal_allows_for = { for names in ["lr*", "lr@PAIR@_*"] : names => [for statement in [
    { Effect = "Allow", Action = ["s3:ListBucket", "s3:ListBucketVersions"], Resource = local.rehearsal_bucket },
    { Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectVersion"], Resource = "${local.rehearsal_bucket}/copies/*" },
    { Effect = "Allow", Action = ["logs:FilterLogEvents", "logs:GetLogEvents"], Resource = "${local.arn.logs}:log-group:${try(var.rehearsal.log_group, "")}:*" },
    { Effect = "Allow", Action = "kms:Decrypt", Resource = try(var.rehearsal.sealing_key, "") },
    # As a real restore will be held to it: the approved new pair's own locks whole, whose names begin with lr and its number, and of every other lock only whether it was wiped. A condition on the names or the fields is also true
    # of a request that has none, so each says beside it that there have to be some; and a request that names no field gets the whole row, which AWS calls ALL_ATTRIBUTES in Select.
    {
      Effect    = "Allow"
      Action    = ["dynamodb:GetItem", "dynamodb:PutItem"]
      Resource  = try(var.rehearsal.lock_tables, [])
      Condition = { "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = names }, Null = { "dynamodb:LeadingKeys" = "false" } }
    },
    {
      Effect   = "Allow"
      Action   = "dynamodb:GetItem"
      Resource = try(var.rehearsal.lock_tables, [])
      Condition = {
        StringEquals                = { "dynamodb:Select" = "SPECIFIC_ATTRIBUTES" }
        "ForAllValues:StringEquals" = { "dynamodb:Attributes" = ["id", "wipedAt"] }
        Null                        = { "dynamodb:Attributes" = "false" }
      }
    },
    {
      Effect   = "Allow"
      Action   = ["kms:Decrypt", "kms:Encrypt"]
      Resource = try(var.rehearsal.wrapping_key, "")
      # as modules/family-key-broker has it for the service itself: root keys only, and nothing else said with them
      Condition = { StringLike = { "kms:EncryptionContext:dolphin-identity" = "root/*" }, "ForAllValues:StringEquals" = { "kms:EncryptionContextKeys" = ["dolphin-identity"] } }
    },
  ] : statement if var.rehearsal != null] }
  practice_policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(local.practice_allows, local.rehearsal_allows_for["lr*"], [{ Effect = "Deny", NotAction = concat(local.practice_actions, local.rehearsal_actions), Resource = "*" }],
      [for statement in [
        { Effect = "Deny", Action = ["dynamodb:GetItem", "dynamodb:PutItem"], NotResource = try(var.rehearsal.lock_tables, []) },
        { Effect = "Deny", Action = ["kms:Decrypt", "kms:Encrypt"], NotResource = concat([local.practice_key_arn], local.rehearsal_keys) },
        # A key's ARN says nothing of whose it is, so its alias has to: given another environment's by mistake, it's refused.
        { Effect = "Deny", Action = ["kms:Decrypt", "kms:Encrypt"], Resource = local.rehearsal_keys, Condition = { "ForAllValues:StringNotLike" = { "kms:ResourceAliases" = "alias/${var.name}-rehearsal-*" } } },
    ] : statement if var.rehearsal != null])
  })
  practice_key_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "LookAfterIt", Effect = "Allow", Principal = { AWS = var.admin_role_arn }, Action = "kms:*", Resource = "*" },
      {
        Sid       = "PracticeOpensMadeUpCopies"
        Effect    = "Allow"
        Principal = { AWS = local.role_arns.practice }
        Action    = "kms:Decrypt"
        Resource  = "*"
        Condition = { StringEquals = { "kms:EncryptionAlgorithm" = "RSAES_OAEP_SHA_256" } }
      },
    ]
  })

  # What one hand-out carries, by the approval's purpose: less than the role may, only from the restores' own network, and until
  # @END@, which the function puts in. AWS takes at most 2,048 characters. A purpose without a file here gets no session.
  # For a whole restore and a rehearsal it also puts in @PAIR@, the new pair's number from the approval, so that no lock of another pair can be written. "way" isn't a purpose: it's what "restore" gets for a number from 900001 on, which is
  # a try of the way to the tables and the wrapping key, and opens no copy.
  session_ends = [
    { Effect = "Deny", Action = "*", Resource = "*", Condition = { DateGreaterThanEquals = { "aws:CurrentTime" = "@END@" } } },
    { Effect = "Deny", Action = "*", Resource = "*", Condition = { StringNotEquals = { "aws:SourceVpc" = var.restores.vpc } } },
  ]
  trial_allows = [
    { Effect = "Allow", Action = ["s3:ListBucket", "s3:ListBucketVersions"], Resource = local.bucket_arn },
    { Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectVersion"], Resource = "${local.bucket_arn}/copies/*" },
    { Effect = "Allow", Action = "kms:Decrypt", Resource = local.key_arn },
    { Effect = "Allow", Action = ["logs:FilterLogEvents", "logs:GetLogEvents"], Resource = "${local.arn.logs}:log-group:${var.copies.log_group}:*" },
  ]
  serves_allows = concat(local.serves_locks["lr@PAIR@_*"], local.serves_wiped, local.serves_wrap)
  sessions = merge(var.serves == null ? {} : {
    restore = jsonencode({ Version = "2012-10-17", Statement = concat(local.trial_allows, local.serves_allows, local.session_ends) })
    way     = jsonencode({ Version = "2012-10-17", Statement = concat(local.serves_allows, local.session_ends) })
    }, var.rehearsal == null ? {} : {
    rehearsal = jsonencode({ Version = "2012-10-17", Statement = concat(local.rehearsal_allows_for["lr@PAIR@_*"], local.session_ends) })
    }, {
    practice = jsonencode({ Version = "2012-10-17", Statement = concat(local.practice_allows, local.session_ends) })
    trial    = jsonencode({ Version = "2012-10-17", Statement = concat(local.trial_allows, local.session_ends) })
  })

  function_trust = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
  log_actions = ["logs:CreateLogStream", "logs:PutLogEvents"]
  # For a read that AWS lets nobody limit to one resource: the Region that the functions run in, and no other.
  here_alone = { StringEquals = { "aws:RequestedRegion" = var.region } }

  # Writes down what a person approved, after the message about it is on its way. It has no way to a session.
  approver_actions = concat(["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query", "ecs:DescribeTaskDefinition", "ecs:DescribeTasks", "sns:Publish"], local.log_actions)
  approver_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "TheApprovals", Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query"], Resource = local.table_arn.approvals },
      { Sid = "LookAtTheTask", Effect = "Allow", Action = "ecs:DescribeTasks", Resource = local.cluster_tasks },
      { Sid = "AndWhatItRuns", Effect = "Allow", Action = "ecs:DescribeTaskDefinition", Resource = "*", Condition = local.here_alone }, # AWS has no narrower form
      { Sid = "TellTheOwner", Effect = "Allow", Action = "sns:Publish", Resource = local.topic_arn },
      { Sid = "ItsOwnLog", Effect = "Allow", Action = local.log_actions, Resource = "${local.function_log.approver}:*" },
      { Sid = "NothingElse", Effect = "Deny", NotAction = local.approver_actions, Resource = "*" },
    ]
  })

  # Reads what was approved, writes down the use, and only then takes the restore's role for the one task.
  handout_actions = concat(["dynamodb:ConditionCheckItem", "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query", "ec2:DescribeNetworkInterfaces",
  "ecs:DescribeTaskDefinition", "ecs:DescribeTasks", "logs:PutRetentionPolicy", "sns:Publish", "ssm:GetParameter", "sts:AssumeRole", "sts:SetSourceIdentity"], local.log_actions)
  handout_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "ReadTheApprovals", Effect = "Allow", Action = ["dynamodb:ConditionCheckItem", "dynamodb:GetItem", "dynamodb:Query"], Resource = local.table_arn.approvals },
      { Sid = "TheUses", Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:PutItem"], Resource = local.table_arn.uses },
      { Sid = "LookAtTheTask", Effect = "Allow", Action = "ecs:DescribeTasks", Resource = local.cluster_tasks },
      { Sid = "AndWhatItRunsWhere", Effect = "Allow", Action = ["ec2:DescribeNetworkInterfaces", "ecs:DescribeTaskDefinition"], Resource = "*", Condition = local.here_alone }, # AWS has no narrower form
      { Sid = "WhetherTheRulesAreOn", Effect = "Allow", Action = "ssm:GetParameter", Resource = local.rules_arn },
      { Sid = "TellTheOwner", Effect = "Allow", Action = "sns:Publish", Resource = local.topic_arn },
      {
        Sid       = "TakeTheRestoresRole"
        Effect    = "Allow"
        Action    = ["sts:AssumeRole", "sts:SetSourceIdentity"]
        Resource  = local.role_arns.restore
        Condition = { ArnEquals = { "lambda:SourceFunctionArn" = local.function_arn.handout } }
      },
      {
        Sid       = "OrTheOneForPractice"
        Effect    = "Allow"
        Action    = ["sts:AssumeRole", "sts:SetSourceIdentity"]
        Resource  = local.role_arns.practice
        Condition = { ArnEquals = { "lambda:SourceFunctionArn" = local.function_arn.handout } }
      },
      # The harmless change that the rules refuse. Unless they do, right before it hands out, nobody gets a session for the real copies.
      { Sid = "WhetherTheRulesHold", Effect = "Allow", Action = "logs:PutRetentionPolicy", Resource = [local.function_log.handout, "${local.function_log.handout}:*"] },
      { Sid = "ItsOwnLog", Effect = "Allow", Action = local.log_actions, Resource = "${local.function_log.handout}:*" },
      { Sid = "NothingElse", Effect = "Deny", NotAction = local.handout_actions, Resource = "*" },
    ]
  })

  # Each hour, whether the rules really hold: it asks for one harmless change that its own rights allow and the rules refuse, and looks
  # for entries in the two tables that no function wrote.
  check_actions = concat(["dynamodb:Scan", "logs:PutRetentionPolicy", "ssm:GetParameter", "ssm:PutParameter"], local.log_actions)
  check_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "WhatStandsInTheTables", Effect = "Allow", Action = "dynamodb:Scan", Resource = values(local.table_arn) },
      { Sid = "TheChangeThatIsRefused", Effect = "Allow", Action = "logs:PutRetentionPolicy", Resource = [local.function_log.handout, "${local.function_log.handout}:*"] },
      { Sid = "WhatIsSaid", Effect = "Allow", Action = "ssm:GetParameter", Resource = [local.rules_arn, local.ready_arn] },
      # To take it away once the rules are gone. While they are on, they refuse this.
      { Sid = "TheReleasesStatement", Effect = "Allow", Action = "ssm:PutParameter", Resource = local.ready_arn },
      { Sid = "ItsOwnLog", Effect = "Allow", Action = local.log_actions, Resource = "${local.function_log.check}:*" },
      { Sid = "NothingElse", Effect = "Deny", NotAction = local.check_actions, Resource = "*" },
    ]
  })

  # Carries the topic's messages to the owner's phone.
  phone_actions = concat(["secretsmanager:GetSecretValue"], local.log_actions)
  phone_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "TheBot", Effect = "Allow", Action = "secretsmanager:GetSecretValue", Resource = local.secret_arn },
      { Sid = "ItsOwnLog", Effect = "Allow", Action = local.log_actions, Resource = "${local.function_log.phone}:*" },
      { Sid = "NothingElse", Effect = "Deny", NotAction = local.phone_actions, Resource = "*" },
    ]
  })
  # Filled by the role that applies, before the rules are on. Only the function reads it.
  secret_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyTheFunctionReadsIt"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["secretsmanager:BatchGetSecretValue", "secretsmanager:GetSecretValue"]
      Resource  = "*"
      Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.phone } }
    }]
  })

  # Two roles for a person, taken only with credentials that a machine of the management account was given for that role. No
  # machine is named: a rebuilt one would then need this trust changed, which the rules refuse, just when a restore is needed.
  # With the owner's own sign-in (modules/family-owner-sign-in) no machine takes them: only that person, who signed in with a hardware key within the hour.
  # Plain Bool, since a request that says nothing of a second factor is one without.
  person_trust = length(var.people) > 0 ? jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyTheOwnerWithAKeyWithinTheHour"
      Effect    = "Allow"
      Principal = { AWS = var.people }
      Action    = "sts:AssumeRole"
      Condition = { Bool = { "aws:MultiFactorAuthPresent" = "true" }, NumericLessThan = { "aws:MultiFactorAuthAge" = "3600" } }
    }]
    }) : jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyTheAdministrationMachines"
      Effect    = "Allow"
      Principal = { AWS = var.operator_role_arn }
      Action    = "sts:AssumeRole"
      Condition = { ArnLike = { "ec2:SourceInstanceARN" = "arn:aws:ec2:*:${split(":", var.operator_role_arn)[4]}:instance/*" } }
    }]
  })
  # The browser's command window, which AWS opens as the chosen role: by name, and only while a person signs in. Its two transfers of files are refused, against a slip.
  shell_actions = length(var.people) == 0 ? [] : ["cloudshell:CreateEnvironment", "cloudshell:CreateSession", "cloudshell:DeleteEnvironment", "cloudshell:DescribeEnvironments",
  "cloudshell:GetEnvironmentStatus", "cloudshell:PutCredentials", "cloudshell:StartEnvironment", "cloudshell:StopEnvironment"]
  shell_allows = length(var.people) == 0 ? [] : [{ Sid = "TheCommandWindow", Effect = "Allow", Action = local.shell_actions, Resource = "*", Condition = { StringEquals = { "aws:RequestedRegion" = var.region } } }]
  operator_policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      { Sid = "ApproveARestore", Effect = "Allow", Action = "lambda:InvokeFunction", Resource = local.function_arn.approver },
      { Sid = "NothingElse", Effect = "Deny", NotAction = concat(["lambda:InvokeFunction"], local.shell_actions), Resource = "*" },
    ], local.shell_allows)
  })
  key_end_actions = ["kms:CancelKeyDeletion", "kms:EnableKey", "kms:ScheduleKeyDeletion"]
  key_end_policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      { Sid = "AskForTheKeysEndOrCallItOff", Effect = "Allow", Action = local.key_end_actions, Resource = local.key_arn },
      { Sid = "NothingElse", Effect = "Deny", NotAction = concat(local.key_end_actions, local.shell_actions), Resource = "*" },
    ], local.shell_allows)
  })

  # Only its one function writes a table.
  table_policy = { for table, writer in { approvals = "approver", uses = "handout" } : table => jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyItsOneFunctionWrites"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["dynamodb:BatchWriteItem", "dynamodb:DeleteItem", "dynamodb:PartiQLDelete", "dynamodb:PartiQLInsert", "dynamodb:PartiQLUpdate", "dynamodb:PutItem", "dynamodb:UpdateItem"]
      Resource  = local.table_arn[table]
      Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns[writer] } }
    }]
  }) }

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
        Resource  = [local.role_arns.restore, local.role_arns.practice]
        Condition = { ArnNotEquals = { "lambda:SourceFunctionArn" = local.function_arn.handout } }
      },
      # PassRole too: the function's role on another function would be another way to a session.
      { Sid = "TheRolesStayAsTheyAre", Effect = "Deny", Action = local.role_actions, Resource = values(local.role_arns) },
      {
        Sid    = "TheFunctionsStayAsTheyAre"
        Effect = "Deny"
        Action = ["lambda:Add*", "lambda:Create*", "lambda:Delete*", "lambda:Publish*", "lambda:Put*", "lambda:Remove*",
        "lambda:Update*"]
        Resource = "${local.arn.lambda}:function:${local.prefix}-*"
      },
      {
        # A queue or a stream in front of a function would call it with whatever it holds.
        Sid       = "NothingElseIsPutInFrontOfThem"
        Effect    = "Deny"
        Action    = ["lambda:CreateEventSourceMapping", "lambda:UpdateEventSourceMapping"]
        Resource  = "*"
        Condition = { ArnLike = { "lambda:FunctionArn" = "${local.arn.lambda}:function:${local.prefix}-*" } }
      },
      # What approves is called by a person alone, and what hands out by a restore's task alone: neither can do the other's part.
      {
        Sid       = "OnlyAPersonApproves"
        Effect    = "Deny"
        Action    = "lambda:Invoke*"
        Resource  = "${local.function_arn.approver}*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.operator } }
      },
      {
        Sid       = "OnlyARestoresTaskAsks"
        Effect    = "Deny"
        Action    = "lambda:Invoke*"
        Resource  = "${local.function_arn.handout}*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = compact([local.runner_role_arn, local.rehearsal_role_arn]) } }
      },
      {
        # The topic calls it, and AWS's own services aren't bound by a rule like this one. Whoever else could, would write to the owner's phone in
        # the recovery key's name.
        Sid      = "NobodyCallsWhatWritesToThePhone"
        Effect   = "Deny"
        Action   = "lambda:Invoke*"
        Resource = "${local.function_arn.phone}*"
      },
      {
        # Nobody, the role that applies included: with another value in it, the codes would go to somebody else.
        Sid    = "ThePhoneStaysTheOwners"
        Effect = "Deny"
        Action = ["secretsmanager:CancelRotateSecret", "secretsmanager:Delete*", "secretsmanager:Put*", "secretsmanager:RemoveRegionsFromReplication",
        "secretsmanager:Replicate*", "secretsmanager:RotateSecret", "secretsmanager:StopReplicationToReplica", "secretsmanager:Update*"]
        Resource = local.secret_arn
      },
      {
        Sid       = "OnlyItsFunctionReadsTheBot"
        Effect    = "Deny"
        Action    = ["secretsmanager:BatchGetSecretValue", "secretsmanager:GetSecretValue"]
        Resource  = local.secret_arn
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.phone } }
      },
      {
        Sid       = "OnlyTheFunctionWritesAnApproval"
        Effect    = "Deny"
        Action    = local.table_writes
        Resource  = local.table_arn.approvals
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.approver } }
      },
      {
        Sid       = "OnlyTheHandOutWritesAUse"
        Effect    = "Deny"
        Action    = local.table_writes
        Resource  = local.table_arn.uses
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.handout } }
      },
      # And only from the function itself: a session of its role that was taken while the rules were off would write on for hours. Apart from
      # the two above, since keys in one condition refuse only when all of them are wrong.
      {
        Sid       = "AnApprovalFromItsFunctionAlone"
        Effect    = "Deny"
        Action    = local.table_writes
        Resource  = local.table_arn.approvals
        Condition = { ArnNotEquals = { "lambda:SourceFunctionArn" = local.function_arn.approver } }
      },
      {
        Sid       = "AUseFromItsFunctionAlone"
        Effect    = "Deny"
        Action    = local.table_writes
        Resource  = local.table_arn.uses
        Condition = { ArnNotEquals = { "lambda:SourceFunctionArn" = local.function_arn.handout } }
      },
      {
        Sid       = "NobodyElseReadsThem"
        Effect    = "Deny"
        Action    = local.table_reads
        Resource  = values(local.table_arn)
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = [for f in local.readers : local.role_arns[f]] } }
      },
      {
        # Written after every look from the management account, with the role this repository applies with.
        Sid       = "OnlyTheApplySaysHowThingsStand"
        Effect    = "Deny"
        Action    = ["ssm:DeleteParameter*", "ssm:LabelParameterVersion", "ssm:PutParameter", "ssm:UnlabelParameterVersion"]
        Resource  = [local.rules_arn, local.ready_arn, local.opened_arn]
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.admin_role_arn } }
      },
      {
        # Who approved and who got a session is written here.
        Sid    = "TheFunctionsLogsStay"
        Effect = "Deny"
        Action = ["logs:AssociateKmsKey", "logs:DeleteLogGroup", "logs:DeleteLogStream", "logs:DeleteRetentionPolicy", "logs:PutDataProtectionPolicy",
        "logs:PutRetentionPolicy", "logs:PutTransformer"]
        Resource = "${local.arn.logs}:log-group:/aws/lambda/${local.prefix}-*"
      },
      {
        Sid       = "OnlyTheFunctionsWriteThem"
        Effect    = "Deny"
        Action    = "logs:PutLogEvents"
        Resource  = "${local.arn.logs}:log-group:/aws/lambda/${local.prefix}-*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = [for f in local.functions : local.role_arns[f]] } }
      },
      {
        # The hourly look, what starts it, and the alarms on it and on a refused try.
        Sid    = "TheHourlyLookStays"
        Effect = "Deny"
        Action = ["cloudwatch:DeleteAlarms", "cloudwatch:DisableAlarmActions", "cloudwatch:PutAlarmMuteRule", "cloudwatch:PutMetricAlarm", "cloudwatch:SetAlarmState",
        "events:DeleteRule", "events:DisableRule", "events:PutRule", "events:PutTargets", "events:RemoveTargets"]
        Resource = ["arn:aws:cloudwatch:${var.region}:${var.account_id}:alarm:${local.prefix}-*", "arn:aws:events:${var.region}:${var.account_id}:rule/${local.prefix}-*"]
      },
      {
        Sid      = "TheTablesStay"
        Effect   = "Deny"
        Action   = ["dynamodb:DeleteResourcePolicy", "dynamodb:DeleteTable", "dynamodb:EnableKinesis*", "dynamodb:PutResourcePolicy", "dynamodb:RestoreTable*", "dynamodb:UpdateKinesis*", "dynamodb:UpdateTable", "dynamodb:UpdateTimeToLive"]
        Resource = values(local.table_arn)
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
