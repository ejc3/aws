# Every policy here is built from the module's inputs and the keys' ARNs alone, so scripts/test-family-rehearsal.py renders this one
# block with Terraform's own console and checks who may do what, offline, beside staging's own policies. No resource or data source here.
#
# A negated condition is true when the request lacks the key (modules/family-key-broker/policies.tf).
locals {
  prefix       = "${var.name}-rehearsal"
  issuer       = trimprefix(var.federation.issuer_url, "https://")
  provider_arn = "arn:aws:iam::${var.account_id}:oidc-provider/${local.issuer}"
  role_arns    = { for r in ["key-broker", "key-locks", "copier"] : r => "arn:aws:iam::${var.account_id}:role/${local.prefix}-${r}" }

  # The restore of the rehearsal, while it's being tried: it opens the copies, and writes locks and wrapped keys as the directory does.
  family_writers = var.family_writes == null ? [] : [for file in ["list", "removed"] : "arn:aws:iam::${var.account_id}:role/${local.prefix}-restore-${file}"]
  # a condition needs a value also while nothing is tried
  restorers_or_nobody = coalescelist(local.restorers, ["arn:aws:iam::${var.account_id}:role/nobody"])
  restorers           = var.tried == null ? [] : ["arn:aws:iam::${var.account_id}:role/${var.tried.restorer_role}"]

  records     = "${local.prefix}-records-${var.account_id}"
  records_arn = "arn:aws:s3:::${local.records}"

  table_name = "${local.prefix}-key-locks"
  table_arns = [for r in [var.regions.first, var.regions.second] : "arn:aws:dynamodb:${r}:${var.account_id}:table/${local.table_name}"]
  bucket     = "${local.prefix}-copies-${var.account_id}"
  bucket_arn = "arn:aws:s3:::${local.bucket}"
  copy_paths = ["${local.bucket_arn}/copies/*", "${local.bucket_arn}/deletions/*"]
  log_group  = "/family/${local.prefix}-copies"
  log_stream = "directory"
  log_arn    = "arn:aws:logs:${var.regions.first}:${var.account_id}:log-group:${local.log_group}:log-stream:${local.log_stream}"

  # ---------------------------------------------------------------- who may become what
  trust_policies = { for role, subject in { key-broker = var.federation.subjects.broker, key-locks = var.federation.subjects.broker, copier = var.federation.subjects.copier } : role => jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "FederationIssuerOnly"
      Effect    = "Allow"
      Principal = { Federated = local.provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals         = { "${local.issuer}:aud" = var.federation.audience, "${local.issuer}:sub" = subject }
        StringEqualsIfExists = { "${local.issuer}:oaud" = var.federation.audience }
      }
    }]
  }) }

  # ---------------------------------------------------------------- what each role may do, and that it's nothing else
  role_policies = {
    key-broker = jsonencode({
      Version = "2012-10-17"
      Statement = [
        { Sid = "WrapAndUnwrap", Effect = "Allow", Action = ["kms:Decrypt", "kms:Encrypt"], Resource = local.key_arns.wrap },
        { Sid = "Fingerprints", Effect = "Allow", Action = "kms:GenerateMac", Resource = local.key_arns.find },
        { Sid = "NothingElse", Effect = "Deny", NotAction = ["kms:Decrypt", "kms:Encrypt", "kms:GenerateMac"], Resource = "*" },
        { Sid = "NoOtherKey", Effect = "Deny", Action = "kms:*", NotResource = [local.key_arns.wrap, local.key_arns.find] },
      ]
    })
    key-locks = jsonencode({
      Version = "2012-10-17"
      Statement = [
        { Sid = "OneLockAtATime", Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:PutItem"], Resource = local.table_arns },
        { Sid = "NothingElse", Effect = "Deny", NotAction = ["dynamodb:GetItem", "dynamodb:PutItem"], Resource = "*" },
        { Sid = "NoOtherTable", Effect = "Deny", Action = "dynamodb:*", NotResource = local.table_arns },
      ]
    })
    # It sends numbers for alarms too, and is refused: their name says nothing of the environment, so they would count as staging's.
    copier = jsonencode({
      Version = "2012-10-17"
      Statement = concat([
        { Sid = "NewObjectsOnly", Effect = "Allow", Action = "s3:PutObject", Resource = local.copy_paths, Condition = { Null = { "s3:if-none-match" = "false" } } },
        { Sid = "TheMinutesLine", Effect = "Allow", Action = "logs:PutLogEvents", Resource = local.log_arn },
        { Sid = "NothingElse", Effect = "Deny", NotAction = ["logs:PutLogEvents", "s3:PutObject"], Resource = "*" },
        { Sid = "NowhereElse", Effect = "Deny", Action = ["logs:PutLogEvents", "s3:PutObject"], NotResource = concat(local.copy_paths, [local.log_arn]) },
        # The copies and the minute's line stop together and to the second, also for a session that the service has already. The times stand here long before, so nothing has to be done in that minute, and it
        # opens again by itself.
        ], [for i, shut in var.copier_shut : {
          Sid       = "Shut${i}"
          Effect    = "Deny"
          Action    = "*"
          Resource  = "*"
          Condition = { DateGreaterThanEquals = { "aws:CurrentTime" = shut.from }, DateLessThan = { "aws:CurrentTime" = shut.until } }
      }])
    })
  }

  # ---------------------------------------------------------------- the keys' own policies
  # As staging's (modules/family-key-broker), but that the administering role may also ask for the keys' end. A use needs both: this
  # policy, for the one role by its name, and the role's own. By name in a condition, so that the roles can go before the keys do.
  key_admin_actions = [
    "kms:CancelKeyDeletion", "kms:CreateAlias", "kms:DeleteAlias", "kms:EnableKey", "kms:EnableKeyRotation", "kms:PutKeyPolicy", "kms:ScheduleKeyDeletion",
    "kms:TagResource", "kms:UntagResource", "kms:UpdateAlias", "kms:UpdateKeyDescription",
  ]
  key_read_actions = ["kms:DescribeKey", "kms:GetKeyPolicy", "kms:GetKeyRotationStatus", "kms:GetPublicKey", "kms:ListKeyPolicies", "kms:ListKeyRotations", "kms:ListResourceTags"]
  key_uses = {
    wrap = {
      roles     = concat([local.role_arns.key-broker], local.restorers)
      actions   = ["kms:Decrypt", "kms:Encrypt"]
      condition = { StringLike = { "kms:EncryptionContext:dolphin-identity" = "root/*" }, "ForAllValues:StringEquals" = { "kms:EncryptionContextKeys" = ["dolphin-identity"] } }
    }
    find = { roles = [local.role_arns.key-broker], actions = ["kms:GenerateMac"], condition = { StringEquals = { "kms:MacAlgorithm" = "HMAC_SHA_256" } } }
    # The copies are sealed with its public half, which needs no right. Nobody opens one but the restore that is tried.
    seal = { roles = local.restorers, actions = ["kms:Decrypt"], condition = { StringEquals = { "kms:EncryptionAlgorithm" = "RSAES_OAEP_SHA_256" } } }
  }
  key_policies = { for key, statements in local.key_statements : key => jsonencode({
    Version   = "2012-10-17"
    Statement = [for s in statements : { for k, v in s : k => v if v != null }]
  }) }
  key_statements = { for key, use in local.key_uses : key => concat(
    [{ Sid = "Administer", Effect = "Allow", Principal = { AWS = var.admin_role_arn }, Action = concat(local.key_read_actions, local.key_admin_actions), Resource = "*" }],
    [for u in [use] : {
      Sid       = "ItsOwnRolesUseIt"
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${var.account_id}:root" }
      Action    = u.actions
      Resource  = "*"
      Condition = merge(u.condition, { ArnEquals = { "aws:PrincipalArn" = u.roles } })
    } if length(u.roles) > 0],
    [
      {
        Sid       = "NobodyElseUsesIt"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["kms:Decrypt", "kms:DeriveSharedSecret", "kms:Encrypt", "kms:GenerateDataKey*", "kms:GenerateMac", "kms:ReEncrypt*", "kms:Sign", "kms:VerifyMac"]
        Resource  = "*"
        Condition = length(use.roles) == 0 ? null : { ArnNotEquals = { "aws:PrincipalArn" = use.roles } }
      },
      {
        Sid       = "NobodyElseAdministersIt"
        Effect    = "Deny"
        Principal = "*"
        Action    = concat(local.key_admin_actions, ["kms:DisableKey", "kms:DisableKeyRotation", "kms:RotateKeyOnDemand"])
        Resource  = "*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.admin_role_arn } }
      },
      { Sid = "NoGrantsAndNoCopies", Effect = "Deny", Principal = "*", Action = ["kms:CreateGrant", "kms:ReplicateKey", "kms:UpdatePrimaryRegion"], Resource = "*" },
    ],
  ) }

  # ---------------------------------------------------------------- the tables' own policies
  # They grant nothing. No backup, no stream and no export either: with the tables, everything in them is gone.
  table_policies = [for arn in local.table_arns : jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "NoLockToAnyoneElse"
        Effect    = "Deny"
        Principal = "*"
        Action    = "dynamodb:GetItem"
        Resource  = arn
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = concat([local.role_arns.key-locks], local.restorers, var.reader_role_arn[*]) } }
      },
      {
        # As production's tables have it (modules/family-key-locks): a restore writes only the locks of a new pair, whose names begin with lr.
        Sid       = "NoRestoreWritesOverALockInUse"
        Effect    = "Deny"
        Principal = "*"
        Action    = "dynamodb:PutItem"
        Resource  = arn
        Condition = { ArnEquals = { "aws:PrincipalArn" = local.restorers_or_nobody }, "ForAnyValue:StringNotLike" = { "dynamodb:LeadingKeys" = "lr*" } }
      },
      {
        # And reads whole rows only of those. Of any other lock it asks by name for whether it was wiped.
        Sid       = "NorReadsAWholeOne"
        Effect    = "Deny"
        Principal = "*"
        Action    = "dynamodb:GetItem"
        Resource  = arn
        Condition = {
          ArnEquals                   = { "aws:PrincipalArn" = local.restorers_or_nobody }
          "ForAnyValue:StringNotLike" = { "dynamodb:LeadingKeys" = "lr*" }
          StringNotEquals             = { "dynamodb:Select" = "SPECIFIC_ATTRIBUTES" }
        }
      },
      {
        Sid       = "NorItsLockByName"
        Effect    = "Deny"
        Principal = "*"
        Action    = "dynamodb:GetItem"
        Resource  = arn
        Condition = {
          ArnEquals                     = { "aws:PrincipalArn" = local.restorers_or_nobody }
          "ForAnyValue:StringNotLike"   = { "dynamodb:LeadingKeys" = "lr*" }
          "ForAnyValue:StringNotEquals" = { "dynamodb:Attributes" = ["id", "wipedAt"] }
        }
      },
      {
        Sid       = "NoLockFromAnyoneElse"
        Effect    = "Deny"
        Principal = "*"
        Action    = "dynamodb:PutItem"
        Resource  = arn
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = concat([local.role_arns.key-locks], local.restorers) } }
      },
      {
        # The reader sees whether a row is there and when it was wiped, never the lock in it: it has to name what it asks for, and may name only these two.
        # A request that names nothing gets the whole row, and AWS may still count the row's own id as named. What tells it apart is Select, which AWS sets to ALL_ATTRIBUTES then.
        Sid       = "AReaderAsksForNoWholeRow"
        Effect    = "Deny"
        Principal = "*"
        Action    = "dynamodb:GetItem"
        Resource  = arn
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = concat([local.role_arns.key-locks], local.restorers) }, StringNotEquals = { "dynamodb:Select" = "SPECIFIC_ATTRIBUTES" } }
      },
      {
        Sid       = "AReaderNamesWhatItAsksFor"
        Effect    = "Deny"
        Principal = "*"
        Action    = "dynamodb:GetItem"
        Resource  = arn
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = concat([local.role_arns.key-locks], local.restorers) }, Null = { "dynamodb:Attributes" = "true" } }
      },
      {
        Sid       = "AndNeverTheLock"
        Effect    = "Deny"
        Principal = "*"
        Action    = "dynamodb:GetItem"
        Resource  = arn
        Condition = {
          ArnNotEquals                  = { "aws:PrincipalArn" = concat([local.role_arns.key-locks], local.restorers) }
          "ForAnyValue:StringNotEquals" = { "dynamodb:Attributes" = ["id", "wipedAt"] }
        }
      },
      {
        Sid       = "OneItemAtATimeAndNoHistory"
        Effect    = "Deny"
        Principal = "*"
        Action = [
          "dynamodb:BatchGetItem", "dynamodb:BatchWriteItem", "dynamodb:ConditionCheckItem", "dynamodb:DeleteItem", "dynamodb:PartiQLDelete", "dynamodb:PartiQLInsert",
          "dynamodb:PartiQLSelect", "dynamodb:PartiQLUpdate", "dynamodb:Query", "dynamodb:Scan", "dynamodb:UpdateItem",
          "dynamodb:CreateBackup", "dynamodb:EnableKinesisStreamingDestination", "dynamodb:ExportTableToPointInTime", "dynamodb:UpdateContinuousBackups",
        ]
        Resource = arn
      },
      {
        Sid       = "ChangedAndEndedByTheAdministeringRole"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["dynamodb:DeleteResourcePolicy", "dynamodb:DeleteTable", "dynamodb:PutResourcePolicy", "dynamodb:UpdateTable", "dynamodb:UpdateTimeToLive"]
        Resource  = arn
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.admin_role_arn } }
      },
    ]
  })]

  # ---------------------------------------------------------------- the bucket's own policy
  bucket_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "NobodyElseAtAll"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [local.bucket_arn, "${local.bucket_arn}/*"]
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = concat([var.admin_role_arn, local.role_arns.copier], local.restorers) } }
      },
      { Sid = "EncryptedOnTheWay", Effect = "Deny", Principal = "*", Action = "s3:*", Resource = [local.bucket_arn, "${local.bucket_arn}/*"], Condition = { Bool = { "aws:SecureTransport" = "false" } } },
    ]
  })

  # ---------------------------------------------------------------- the records of a restore that is tried
  # Each is written once, as a real restore's are (modules/family-restore-tasks). Without their lock: these go with the rest.
  records_policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid       = "NobodyElseAtAll"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [local.records_arn, "${local.records_arn}/*"]
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = concat([var.admin_role_arn], [for tried in [var.tried] : "arn:aws:iam::${var.account_id}:role/${tried.task_role}" if tried != null], local.family_writers) } }
      },
      { Sid = "EncryptedOnTheWay", Effect = "Deny", Principal = "*", Action = "s3:*", Resource = [local.records_arn, "${local.records_arn}/*"], Condition = { Bool = { "aws:SecureTransport" = "false" } } },
      { Sid = "NoLineIsWrittenOver", Effect = "Deny", Principal = "*", Action = "s3:PutObject", Resource = "${local.records_arn}/restore-reports/*", Condition = { Null = { "s3:if-none-match" = "true" } } },
      {
        Sid       = "TakenAwayOnlyWithTheRest"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion", "s3:PutLifecycleConfiguration"]
        Resource  = [local.records_arn, "${local.records_arn}/*"]
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.admin_role_arn } }
      },
      ],
      # Two files of Family's own for the restore, each from a task of its own in this account: that one file, in those days, and nothing else.
      flatten([for role in local.family_writers : [for statement in [
        { Sid = "OnlyWrites", NotAction = "s3:PutObject", Resource = [local.records_arn, "${local.records_arn}/*"], Condition = {} },
        { Sid = "OnlyItsFile", Action = "s3:PutObject", NotResource = [for end in ["", "-?"] : "${local.records_arn}/restore-reports/*/family-${reverse(split("-", role))[0]}${end}.json"], Condition = {} },
        { Sid = "NotBefore", Action = "s3:PutObject", Resource = "${local.records_arn}/*", Condition = { DateLessThan = { "aws:CurrentTime" = var.family_writes.from } } },
        { Sid = "NorAfter", Action = "s3:PutObject", Resource = "${local.records_arn}/*", Condition = { DateGreaterThanEquals = { "aws:CurrentTime" = var.family_writes.until } } },
        ] : merge({ for key, value in statement : key => value if key != "Condition" && value != null }, { Sid = "${statement.Sid}${title(reverse(split("-", role))[0])}", Effect = "Deny", Principal = "*",
    Condition = merge(statement.Condition, { ArnEquals = { "aws:PrincipalArn" = role } }) })]]))
  })
}
