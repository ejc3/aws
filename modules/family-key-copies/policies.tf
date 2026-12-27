# Every policy here is built from the module's inputs alone, so scripts/test-family-key-copies.py renders this one block
# with Terraform's own console and checks who may do what, offline. Keep it that way: no resource or data source here.
locals {
  prefix     = "${var.name}-key-copies"
  bucket     = "${local.prefix}-${var.account_id}"
  bucket_arn = "arn:aws:s3:::${local.bucket}"
  issuer     = var.federation == null ? "none" : split(":oidc-provider/", var.federation.oidc_provider_arn)[1]

  # The names are the design's (dolphin-labs docs/family/KEY-COPIES.md, "Who may do what"). The restore's role comes with the
  # recovery key, and until then nobody reads a copy.
  role_arns = { for r in ["copier", "purge", "watch", "restore"] : r => "arn:aws:iam::${var.account_id}:role/${local.prefix}-${r}" }

  # Where objects may be: the copies, the deletion records, and the watcher's own small objects, which show that S3's
  # lifecycle rules work.
  copy_paths   = ["${local.bucket_arn}/copies/*", "${local.bucket_arn}/deletions/*"]
  canary_path  = "${local.bucket_arn}/canary/*"
  log_group    = "/family/${local.prefix}"
  log_stream   = "directory"
  log_arn      = "arn:aws:logs:${var.region}:${var.account_id}:log-group:${local.log_group}"
  metric_space = "Family/Copies"
  # Which set was opened last, written by scripts/family-recovery-key-say.py after each opening. Until then it isn't there.
  opened_name  = "/family/${var.name}-recovery/opened-set"
  reads_opened = { Sid = "ReadWhichSetWasOpened", Effect = "Allow", Action = ["ssm:GetParameter"], Resource = ["arn:aws:ssm:${var.region}:${var.account_id}:parameter${local.opened_name}"] }

  # S3's own list of the copies' names, for the watcher. It holds no copy.
  inventory_bucket = "${local.prefix}-inventory-${var.account_id}"
  inventory_arn    = "arn:aws:s3:::${local.inventory_bucket}"

  read_actions = [
    "s3:GetObject",
    "s3:GetObjectAttributes",
    "s3:GetObjectTorrent",
    "s3:GetObjectVersion",
    "s3:GetObjectVersionAttributes",
    "s3:GetObjectVersionForReplication",
    "s3:GetObjectVersionTorrent",
  ]
  # What nobody ever does to an object. A longer lock or a legal hold would keep a deleted household's key past the day it
  # has to end, a replica would be a copy that nothing ends, a plain delete only hides a copy behind a marker, and a copy
  # encrypted again under somebody's own key is one that a restore can't read.
  never_actions = [
    "s3:BypassGovernanceRetention",
    "s3:DeleteObject",
    "s3:PutObjectLegalHold",
    "s3:PutObjectRetention",
    "s3:ReplicateDelete",
    "s3:ReplicateObject",
    "s3:UpdateObjectEncryption",
  ]
  # Making one too: a role that somebody else made under one of these names would be there before ours.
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
    "iam:TagRole",
    "iam:UntagRole",
    "iam:UpdateAssumeRolePolicy",
    "iam:UpdateRole",
    "iam:UpdateRoleDescription",
  ]

  # The service's own federation token, for this audience and the copier's subject, both by equality. The key broker's and
  # the lock tables' roles name another subject, so neither token takes the other's role.
  copier_trust = var.federation == null ? null : jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "FederationIssuerOnly"
      Effect    = "Allow"
      Principal = { Federated = var.federation.oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "${local.issuer}:aud" = var.federation.audience
          "${local.issuer}:sub" = var.federation.subject
        }
        StringEqualsIfExists = { "${local.issuer}:oaud" = var.federation.audience }
      }
    }]
  })

  # Objects under new names, lines in the one stream, numbers in the one namespace. It reads, lists and deletes nothing,
  # and has no key.
  copier_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "NewObjectsOnly"
        Effect    = "Allow"
        Action    = "s3:PutObject"
        Resource  = local.copy_paths
        Condition = { Null = { "s3:if-none-match" = "false" } }
      },
      {
        Sid      = "TheMinutesLine"
        Effect   = "Allow"
        Action   = "logs:PutLogEvents"
        Resource = "${local.log_arn}:log-stream:${local.log_stream}"
      },
      {
        Sid       = "TheHeartbeat"
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = local.metric_space } }
      },
      {
        Sid       = "NothingElse"
        Effect    = "Deny"
        NotAction = ["cloudwatch:PutMetricData", "logs:PutLogEvents", "s3:PutObject"]
        Resource  = "*"
      },
    ]
  })

  # What the two functions may do. The purge deletes and can read no copy. The watcher lists, and can delete nothing.
  function_log_actions = ["logs:CreateLogStream", "logs:PutLogEvents"]
  function_policies = {
    purge = [
      { Sid = "ListTheCopies", Effect = "Allow", Action = ["s3:ListBucketVersions"], Resource = [local.bucket_arn] },
      { Sid = "DeleteAVersion", Effect = "Allow", Action = ["s3:DeleteObjectVersion"], Resource = local.copy_paths },
      local.reads_opened,
    ]
    watch = [
      { Sid = "ListTheCopies", Effect = "Allow", Action = ["s3:ListBucketVersions"], Resource = [local.bucket_arn] },
      { Sid = "ItsOwnObjectADay", Effect = "Allow", Action = ["s3:PutObject"], Resource = [local.canary_path] },
      { Sid = "ListTheInventory", Effect = "Allow", Action = ["s3:ListBucket"], Resource = [local.inventory_arn] },
      { Sid = "ReadTheInventory", Effect = "Allow", Action = ["s3:GetObject"], Resource = ["${local.inventory_arn}/*"] },
      local.reads_opened,
    ]
  }
  function_role_policies = { for f, statements in local.function_policies : f => jsonencode({
    Version = "2012-10-17"
    Statement = concat(statements, [
      {
        Sid      = "ItsOwnLog"
        Effect   = "Allow"
        Action   = local.function_log_actions
        Resource = ["arn:aws:logs:${var.region}:${var.account_id}:log-group:/aws/lambda/${local.prefix}-${f}:*"]
      },
      {
        Sid       = "NothingElse"
        Effect    = "Deny"
        NotAction = concat(local.function_log_actions, flatten(statements[*].Action))
        Resource  = ["*"]
      },
    ])
  }) }
  function_trust = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })

  inventory_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "S3WritesTheInventory"
      Effect    = "Allow"
      Principal = { Service = "s3.amazonaws.com" }
      Action    = "s3:PutObject"
      Resource  = "${local.inventory_arn}/*"
      Condition = {
        ArnEquals    = { "aws:SourceArn" = local.bucket_arn }
        StringEquals = { "aws:SourceAccount" = var.account_id, "s3:x-amz-acl" = "bucket-owner-full-control" }
      }
    }]
  })

  # The bucket's own policy grants nothing. S3's lifecycle rules are not held back by it.
  bucket_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "TlsOnly"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [local.bucket_arn, "${local.bucket_arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        # Nothing would end an object anywhere else.
        Sid         = "NothingOutsideThePrefixes"
        Effect      = "Deny"
        Principal   = "*"
        Action      = "s3:PutObject"
        NotResource = concat(local.copy_paths, [local.canary_path])
      },
      {
        # Refuses an upload in parts as well, which cannot carry the header when it begins.
        Sid       = "OnlyUnderANewName"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${local.bucket_arn}/*"
        Condition = { Null = { "s3:if-none-match" = "true" } }
      },
      {
        # Anybody else could copy an old copy under a new name, with a new date and a new lock.
        Sid       = "OnlyTheCopierWrites"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = local.copy_paths
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.copier } }
      },
      {
        Sid       = "OnlyTheWatcherWritesItsOwn"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = local.canary_path
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.watch } }
      },
      {
        Sid       = "OnlyThePurgeDeletesAVersion"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:DeleteObjectVersion"
        Resource  = "${local.bucket_arn}/*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.purge } }
      },
      {
        Sid       = "OnlyARestoreReads"
        Effect    = "Deny"
        Principal = "*"
        Action    = local.read_actions
        Resource  = "${local.bucket_arn}/*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.restore } }
      },
      {
        Sid       = "NeverByAnybody"
        Effect    = "Deny"
        Principal = "*"
        Action    = local.never_actions
        Resource  = "${local.bucket_arn}/*"
      },
    ]
  })

  # A service control policy that the management account attaches to the account. The account's own administrators (the
  # workload's apply role has AdministratorAccess) could rewrite the bucket's policy or a role. This holds from outside the
  # account, for the administering role as well where it names no exception. It binds no lifecycle rule.
  guard_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # The bucket's rules, the minute's log, and the log of each function here: CloudWatch takes the numbers of the alarms out of that one.
        # A log is kept, and readable: no key of somebody else's, no masking, no rewriting.
        Sid    = "RulesAndLogsChangeOnlyFromHere"
        Effect = "Deny"
        Action = ["logs:AssociateKmsKey", "logs:DeleteLogGroup", "logs:DeleteLogStream", "logs:DeleteRetentionPolicy", "logs:PutDataProtectionPolicy",
        "logs:PutRetentionPolicy", "logs:PutTransformer", "s3:CreateBucket*", "s3:DeleteBucket*", "s3:Put*", "s3:TagResource", "s3:UntagResource", "s3:Update*"]
        Resource  = [local.bucket_arn, local.log_arn, "${local.log_arn}:*", "arn:aws:logs:${var.region}:${var.account_id}:log-group:/aws/lambda/${local.prefix}-*"]
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.admin_role_arn } }
      },
      {
        # No exception, the administering role included.
        Sid      = "NoReplicaAndNoEndOfTheBucket"
        Effect   = "Deny"
        Action   = ["s3:DeleteBucket", "s3:PutReplicationConfiguration"]
        Resource = local.bucket_arn
      },
      {
        Sid      = "NeverByAnybody"
        Effect   = "Deny"
        Action   = local.never_actions
        Resource = "${local.bucket_arn}/*"
      },
      {
        Sid       = "OnlyTheCopierWrites"
        Effect    = "Deny"
        Action    = "s3:PutObject"
        Resource  = local.copy_paths
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.copier } }
      },
      {
        Sid       = "OnlyThePurgeDeletesAVersion"
        Effect    = "Deny"
        Action    = "s3:DeleteObjectVersion"
        Resource  = "${local.bucket_arn}/*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.purge } }
      },
      {
        Sid       = "OnlyARestoreReads"
        Effect    = "Deny"
        Action    = local.read_actions
        Resource  = "${local.bucket_arn}/*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.restore } }
      },
      {
        # One for every log of the account, so it names none: it could mask or rewrite the lines as well.
        Sid       = "NoRuleOverEveryLog"
        Effect    = "Deny"
        Action    = "logs:PutAccountPolicy"
        Resource  = "*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.admin_role_arn } }
      },
      {
        # A restore calls its copies complete by the last of these lines.
        Sid       = "OnlyTheCopierAddsALine"
        Effect    = "Deny"
        Action    = "logs:PutLogEvents"
        Resource  = "${local.log_arn}:*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.copier } }
      },
      {
        # This covers the direct call only. CloudWatch also takes numbers out of log lines, and an administrator of the account
        # can write such a line. So these numbers tell of faults, and don't prove that nobody in the account made them up.
        Sid      = "OnlyTheCopierReportsAsTheDirectory"
        Effect   = "Deny"
        Action   = "cloudwatch:PutMetricData"
        Resource = "*"
        Condition = {
          StringEquals = { "cloudwatch:namespace" = local.metric_space }
          ArnNotEquals = { "aws:PrincipalArn" = local.role_arns.copier }
        }
      },
      {
        # The promise of 37 days rests on these reaching somebody: the alarms here, and the way to the owner in the next two.
        Sid       = "TheAlarmsChangeOnlyFromHere"
        Effect    = "Deny"
        Action    = ["cloudwatch:DeleteAlarms", "cloudwatch:DisableAlarmActions", "cloudwatch:PutAlarmMuteRule", "cloudwatch:PutMetricAlarm", "cloudwatch:SetAlarmState"]
        Resource  = "arn:aws:cloudwatch:${var.region}:${var.account_id}:alarm:${local.prefix}-*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.admin_role_arn } }
      },
      {
        Sid       = "TheWayToTheOwnerStays"
        Effect    = "Deny"
        Action    = ["sns:AddPermission", "sns:DeleteTopic", "sns:PutDataProtectionPolicy", "sns:RemovePermission", "sns:Set*", "sns:Subscribe", "sns:Unsubscribe"]
        Resource  = "arn:aws:sns:${var.region}:${var.account_id}:family-alerts*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.admin_role_arn } }
      },
      {
        # Whoever could change the purge's code, or stop it, could keep a copy or end one early.
        Sid    = "TheFunctionsChangeOnlyFromHere"
        Effect = "Deny"
        Action = ["events:DeleteRule", "events:DisableRule", "events:Put*", "events:RemoveTargets",
        "lambda:Add*", "lambda:Create*", "lambda:Delete*", "lambda:Put*", "lambda:Remove*", "lambda:Update*"]
        Resource = concat([for a in ["events:${var.region}:${var.account_id}:rule/", "lambda:${var.region}:${var.account_id}:function:"] :
        "arn:aws:${a}${local.prefix}-*"], ["arn:aws:lambda:${var.region}:${var.account_id}:function:family-alerts-*"])
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.admin_role_arn } }
      },
      {
        Sid       = "TheRolesChangeOnlyFromHere"
        Effect    = "Deny"
        Action    = local.role_actions
        Resource  = [for r in [local.prefix, "family-alerts"] : "arn:aws:iam::${var.account_id}:role/${r}-*"]
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.admin_role_arn } }
      },
    ]
  })
}
