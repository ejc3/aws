mock_provider "aws" {
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::444455556666:role/example" }
  }
  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:us-west-1:444455556666:function:example" }
  }
  mock_resource "aws_cloudwatch_event_rule" {
    defaults = { arn = "arn:aws:events:us-west-1:444455556666:rule/example" }
  }
}
mock_provider "aws" { alias = "backup_recovery" }
mock_provider "aws" { alias = "prod" }
mock_provider "aws" { alias = "prod_recovery" }

override_resource {
  target = aws_iam_role.dump_writer
  values = { arn = "arn:aws:iam::111122223333:role/family-prod-dump" }
}

override_resource {
  target = aws_iam_role.dump_replication
  values = { arn = "arn:aws:iam::444455556666:role/family-backup-s3-replication" }
}

override_resource {
  target = aws_kms_key.dump
  values = { arn = "arn:aws:kms:us-west-1:444455556666:key/mrk-primary-dump" }
}

override_resource {
  target = aws_kms_replica_key.dump
  values = { arn = "arn:aws:kms:us-west-2:444455556666:key/mrk-primary-dump" }
}

override_resource {
  target = aws_dynamodb_table.ledger[0]
  values = { arn = "arn:aws:dynamodb:us-west-1:444455556666:table/family-backup-erasure" }
}

variables {
  restorers = {
    role_arn      = "arn:aws:iam::777788889999:role/example-admin"
    instance_arns = ["arn:aws:ec2:us-west-1:777788889999:instance/i-0123456789abcdef0"]
  }
  alarm_topic_arn       = "arn:aws:sns:us-west-1:444455556666:example-alerts"
  production_account_id = "111122223333"
  backup_account_id     = "444455556666"
  bootstrap_role_name   = "ExampleBootstrap"
  primary_region        = "us-west-1"
  recovery_region       = "us-west-2"
}

run "logical_dumps_only" {
  command = apply

  assert {
    condition = (
      output.recovery.rds_replicated_backup_arn == null &&
      output.recovery.ledger == null &&
      length(data.aws_db_instance.production) == 0 &&
      length(aws_db_instance_automated_backups_replication.production) == 0
    )
    error_message = "Dump storage does not require an RDS instance, an approved storage key, or a ledger."
  }

  assert {
    condition = (
      output.recovery.dumps.primary_bucket == "family-backup-dumps-444455556666-us-west-1" &&
      output.recovery.dumps.recovery_bucket == "family-backup-dumps-444455556666-us-west-2" &&
      aws_kms_key.dump.multi_region &&
      aws_kms_replica_key.dump.primary_key_arn == output.recovery.dumps.primary_key_arn
    )
    error_message = "Both buckets and their independent dump-key pair belong to the backup account."
  }

  assert {
    condition = jsondecode(aws_iam_role_policy.dump_writer.policy).Statement == jsondecode(jsonencode([
      {
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "arn:aws:s3:::family-backup-dumps-444455556666-us-west-1/dumps/*"
        Condition = {
          Bool = { "aws:SecureTransport" = "true" }
          StringEquals = {
            "s3:x-amz-server-side-encryption"                = "aws:kms"
            "s3:x-amz-server-side-encryption-aws-kms-key-id" = "arn:aws:kms:us-west-1:444455556666:key/mrk-primary-dump"
            "s3:if-none-match"                               = "*"
          }
        }
      },
      {
        Effect   = "Allow"
        Action   = "kms:GenerateDataKey"
        Resource = "arn:aws:kms:us-west-1:444455556666:key/mrk-primary-dump"
        Condition = {
          StringEquals = { "kms:ViaService" = "s3.us-west-1.amazonaws.com" }
          StringLike   = { "kms:EncryptionContext:aws:s3:arn" = "arn:aws:s3:::family-backup-dumps-444455556666-us-west-1/dumps/*" }
        }
      },
    ]))
    error_message = "The upload role can only create encrypted objects in the primary inbox and cannot read, delete, change retention, or assume recovery roles."
  }

  assert {
    condition = (
      one([for statement in jsondecode(aws_s3_bucket_policy.dump_primary.policy).Statement : statement
        if statement.Effect == "Allow"]) == jsondecode(jsonencode(merge(
          jsondecode(aws_iam_role_policy.dump_writer.policy).Statement[0],
          { Sid = "AllowOnlyProductionDumpUpload", Principal = { AWS = output.recovery.dumps.writer_role_arn } }
      ))) &&
      alltrue([for statement in jsondecode(aws_s3_bucket_policy.dump_recovery.policy).Statement : statement.Effect == "Deny"]) &&
      one([for statement in jsondecode(aws_kms_key.dump.policy).Statement : statement
        if statement.Sid == "AllowProductionWriterS3DataKey"]) == jsondecode(jsonencode(merge(
          jsondecode(aws_iam_role_policy.dump_writer.policy).Statement[1],
          { Sid = "AllowProductionWriterS3DataKey", Principal = { AWS = output.recovery.dumps.writer_role_arn }, Resource = "*" }
      )))
    )
    error_message = "The exact cross-account bucket grant and KMS grant both enforce the writer's identity, encryption and primary destination."
  }

  assert {
    condition = (
      aws_s3_bucket_replication_configuration.dump.bucket == output.recovery.dumps.primary_bucket &&
      aws_s3_bucket_replication_configuration.dump.role == "arn:aws:iam::444455556666:role/family-backup-s3-replication" &&
      one(aws_s3_bucket_replication_configuration.dump.rule).filter[0].prefix == "dumps/" &&
      one(aws_s3_bucket_replication_configuration.dump.rule).delete_marker_replication[0].status == "Disabled" &&
      one(aws_s3_bucket_replication_configuration.dump.rule).source_selection_criteria[0].sse_kms_encrypted_objects[0].status == "Enabled" &&
      one(aws_s3_bucket_replication_configuration.dump.rule).destination[0].bucket == "arn:aws:s3:::family-backup-dumps-444455556666-us-west-2" &&
      one(aws_s3_bucket_replication_configuration.dump.rule).destination[0].encryption_configuration[0].replica_kms_key_id == output.recovery.dumps.recovery_key_arn
    )
    error_message = "S3 replicates encrypted dumps to Oregon under the destination key and does not forward deletion markers."
  }

  assert {
    condition = jsondecode(aws_iam_role_policy.dump_replication.policy).Statement == jsondecode(jsonencode([
      {
        Effect   = "Allow"
        Action   = ["s3:GetReplicationConfiguration", "s3:ListBucket"]
        Resource = "arn:aws:s3:::family-backup-dumps-444455556666-us-west-1"
      },
      {
        Effect = "Allow"
        Action = [
          "s3:GetObjectLegalHold", "s3:GetObjectRetention", "s3:GetObjectVersionAcl",
          "s3:GetObjectVersionForReplication", "s3:GetObjectVersionTagging",
        ]
        Resource = "arn:aws:s3:::family-backup-dumps-444455556666-us-west-1/dumps/*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ReplicateObject", "s3:ReplicateTags"]
        Resource = "arn:aws:s3:::family-backup-dumps-444455556666-us-west-2/dumps/*"
      },
      {
        Effect   = "Allow"
        Action   = "kms:Decrypt"
        Resource = output.recovery.dumps.primary_key_arn
        Condition = {
          StringEquals = { "kms:ViaService" = "s3.us-west-1.amazonaws.com" }
          StringLike   = { "kms:EncryptionContext:aws:s3:arn" = "arn:aws:s3:::family-backup-dumps-444455556666-us-west-1/dumps/*" }
        }
      },
      {
        Effect   = "Allow"
        Action   = ["kms:Encrypt", "kms:GenerateDataKey"]
        Resource = output.recovery.dumps.recovery_key_arn
        Condition = {
          StringEquals = { "kms:ViaService" = "s3.us-west-2.amazonaws.com" }
          StringLike   = { "kms:EncryptionContext:aws:s3:arn" = "arn:aws:s3:::family-backup-dumps-444455556666-us-west-2/dumps/*" }
        }
      },
    ]))
    error_message = "The S3 role carries locked versions and their metadata between the exact buckets and keys."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role.dump_replication.assume_role_policy).Statement[0].Principal.Service == "s3.amazonaws.com" &&
      jsondecode(aws_iam_role.dump_writer.assume_role_policy).Statement[0].Principal.Service == "ecs-tasks.amazonaws.com" &&
      jsondecode(aws_iam_role.dump_writer.assume_role_policy).Statement[0].Condition.StringEquals["aws:SourceAccount"] == "111122223333" &&
      jsondecode(aws_iam_role.dump_writer.assume_role_policy).Statement[0].Condition.ArnLike["aws:SourceArn"] == "arn:aws:ecs:us-west-1:111122223333:*"
    )
    error_message = "S3 assumes the replication role. Only ECS tasks in the production account and primary region assume the writer."
  }

  assert {
    condition = alltrue([
      for policy in [aws_kms_key.dump.policy, aws_kms_replica_key.dump.policy] :
      one([for statement in jsondecode(policy).Statement : statement
      if statement.Sid == "ProtectDumpKey"]).Condition.ArnNotEquals["aws:PrincipalArn"] == "arn:aws:iam::444455556666:role/ExampleBootstrap" &&
      contains(one([for statement in jsondecode(policy).Statement : statement
      if statement.Sid == "ProtectDumpKey"]).Action, "kms:PutKeyPolicy")
    ])
    error_message = "The backup account bootstrap role alone can rewrite either key policy."
  }
}

run "a_restore_reads_and_changes_nothing" {
  command = apply
  assert {
    condition = one(jsondecode(aws_iam_role.restore_reader.assume_role_policy).Statement) == jsondecode(jsonencode({
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::777788889999:role/example-admin" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "ec2:SourceInstanceARN" = ["arn:aws:ec2:us-west-1:777788889999:instance/i-0123456789abcdef0"] } }
    }))
    error_message = "The administration role, on the named instances alone."
  }
  assert {
    condition = sort(distinct(flatten([for s in jsondecode(aws_iam_role_policy.restore_reader.policy).Statement : s.Action]))) == tolist([
      "kms:Decrypt", "s3:GetObject", "s3:GetObjectVersion", "s3:ListBucket", "s3:ListBucketVersions",
    ])
    error_message = "It reads."
  }
}

run "erasure_ledger_has_an_independent_recovery_copy" {
  command = apply

  variables {
    ledger_name = "family-backup-erasure"
  }

  assert {
    condition = (
      aws_dynamodb_table.ledger[0].deletion_protection_enabled &&
      one(aws_dynamodb_table.ledger[0].ttl).enabled &&
      one(aws_dynamodb_table.ledger[0].ttl).attribute_name == "expiresAt" &&
      one(aws_dynamodb_table.ledger[0].point_in_time_recovery).enabled &&
      one(aws_dynamodb_table.ledger[0].point_in_time_recovery).recovery_period_in_days == 35 &&
      one(aws_dynamodb_table.ledger[0].replica).region_name == "us-west-2" &&
      one(aws_dynamodb_table.ledger[0].replica).consistency_mode == "EVENTUAL" &&
      one(aws_dynamodb_table.ledger[0].replica).deletion_protection_enabled &&
      one(aws_dynamodb_table.ledger[0].replica).point_in_time_recovery
    )
    error_message = "The backup account keeps its protected erasure ledger and point-in-time recovery on both sides."
  }

  assert {
    condition     = output.recovery.ledger == { primary_table_arn = "arn:aws:dynamodb:us-west-1:444455556666:table/family-backup-erasure" }
    error_message = "The table, and no key: an entry has random ids alone."
  }

  assert {
    condition     = length(aws_dynamodb_table.ledger[0].server_side_encryption) == 0
    error_message = "With AWS's managed key nobody of another account could write: the table keeps the default one."
  }

  assert {
    condition = jsondecode(aws_dynamodb_resource_policy.ledger[0].policy).Statement[0] == jsondecode(jsonencode({
      Sid       = "ProductionsApiAddsAndReads"
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::111122223333:root" }
      Action    = ["dynamodb:GetItem", "dynamodb:PutItem"]
      Resource  = "arn:aws:dynamodb:us-west-1:444455556666:table/family-backup-erasure"
      Condition = { ArnEquals = { "aws:PrincipalArn" = "arn:aws:iam::111122223333:role/family-prod-task" } }
    })) && length([for s in concat(jsondecode(aws_dynamodb_resource_policy.ledger[0].policy).Statement, jsondecode(aws_dynamodb_resource_policy.ledger_copy[0].policy).Statement) : s if s.Effect == "Allow"]) == 1
    error_message = "Production's API alone is let in, to add and to read one, on the first side."
  }

  assert {
    condition = alltrue([for side in [
      { policy = aws_dynamodb_resource_policy.ledger[0], region = "us-west-1", adds = ["arn:aws:iam::111122223333:role/family-prod-task"] },
      { policy = aws_dynamodb_resource_policy.ledger_copy[0], region = "us-west-2", adds = [] },
      ] : side.policy.resource_arn == "arn:aws:dynamodb:${side.region}:444455556666:table/family-backup-erasure" &&
      jsonencode([for s in jsondecode(side.policy.policy).Statement : s if s.Effect == "Deny"]) == jsonencode([for rule in [
        { sid = "NobodyChangesAnEntry", but = [], actions = [
          "dynamodb:BatchWriteItem", "dynamodb:BulkPutItems", "dynamodb:DeleteItem", "dynamodb:PartiQLDelete", "dynamodb:PartiQLInsert", "dynamodb:PartiQLUpdate",
          "dynamodb:UpdateItem", "dynamodb:WriteDataForReplication",
        ] },
        { sid = "OnlyTheApiAdds", but = side.adds, actions = ["dynamodb:PutItem"] },
        { sid = "OnlyAReviewedApplyChangesTheTable", but = ["arn:aws:iam::444455556666:role/ExampleBootstrap"], actions = [
          "dynamodb:DeleteResourcePolicy", "dynamodb:DeleteTable", "dynamodb:DeleteTableReplica", "dynamodb:PutResourcePolicy", "dynamodb:UpdateContinuousBackups",
          "dynamodb:UpdateTable", "dynamodb:UpdateTimeToLive",
        ] },
        ] : {
        Sid       = rule.sid
        Effect    = "Deny"
        Principal = "*"
        Action    = rule.actions
        Resource  = "arn:aws:dynamodb:${side.region}:444455556666:table/family-backup-erasure"
        Condition = {
          ArnNotEquals = { "aws:PrincipalArn" = concat(rule.but, ["arn:aws:iam::444455556666:role/aws-service-role/replication.dynamodb.amazonaws.com/AWSServiceRoleForDynamoDBReplication"]) }
          BoolIfExists = { "aws:PrincipalIsAWSService" = "false" }
        }
    }])])
    error_message = "On both sides nobody changes an entry and nobody else adds one, and AWS's replication is never refused."
  }
}

run "the_dumps_end_on_time_by_a_role_of_their_own" {
  command = apply

  assert {
    condition = jsondecode(aws_iam_role_policy.dump_expiry["purge"].policy).Statement == jsondecode(jsonencode([
      {
        Effect    = "Allow"
        Action    = "s3:ListBucketVersions"
        Resource  = ["arn:aws:s3:::family-backup-dumps-444455556666-us-west-1", "arn:aws:s3:::family-backup-dumps-444455556666-us-west-2"]
        Condition = { StringEquals = { "s3:prefix" = "dumps/" } }
      },
      {
        Effect = "Allow"
        Action = "s3:DeleteObjectVersion"
        Resource = [
          "arn:aws:s3:::family-backup-dumps-444455556666-us-west-1/dumps/*",
          "arn:aws:s3:::family-backup-dumps-444455556666-us-west-2/dumps/*",
        ]
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "arn:aws:logs:us-west-1:444455556666:log-group:/aws/lambda/family-backup-dump-purge:*"
      },
    ]))
    error_message = "The purge may list versions and delete one by its id. It reads no dump and changes no lock."
  }

  assert {
    condition = [
      for s in jsondecode(aws_iam_role_policy.dump_expiry["watch"].policy).Statement : s.Action
    ] == [["s3:ListBucketMultipartUploads", "s3:ListBucketVersions"], "s3:GetObject", "kms:Decrypt", ["logs:CreateLogStream", "logs:PutLogEvents"]]
    error_message = "The watcher lists, and reads the manifests."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role_policy.dump_expiry["watch"].policy).Statement[1].Resource == "arn:aws:s3:::family-backup-dumps-444455556666-us-west-1/dumps/*.json" &&
      jsondecode(aws_iam_role_policy.dump_expiry["watch"].policy).Statement[2].Condition.StringLike["kms:EncryptionContext:aws:s3:arn"] == "arn:aws:s3:::family-backup-dumps-444455556666-us-west-1/dumps/*.json"
    )
    error_message = "No dump, not even with the key."
  }

  assert {
    condition = alltrue([
      for policy in [aws_s3_bucket_policy.dump_primary.policy, aws_s3_bucket_policy.dump_recovery.policy] :
      [for s in jsondecode(policy).Statement : [s.Effect, s.Principal, s.Action, s.Condition.ArnNotEquals["aws:PrincipalArn"]] if s.Sid == "OnlyThePurgeDeletesAVersion"]
      == [["Deny", "*", "s3:DeleteObjectVersion", "arn:aws:iam::444455556666:role/family-backup-dump-purge"]]
      ]) && [
      for policy in [aws_s3_bucket_policy.dump_primary.policy, aws_s3_bucket_policy.dump_recovery.policy] :
      one([for s in jsondecode(policy).Statement : s.Resource if s.Sid == "OnlyThePurgeDeletesAVersion"])
      ] == [
      "arn:aws:s3:::family-backup-dumps-444455556666-us-west-1/*", "arn:aws:s3:::family-backup-dumps-444455556666-us-west-2/*",
    ]
    error_message = "In both Regions no other role deletes a version."
  }

  assert {
    condition = [
      for policy in [aws_s3_bucket_policy.dump_primary.policy, aws_s3_bucket_policy.dump_recovery.policy] :
      one([for s in jsondecode(policy).Statement : [s.Effect, s.NotResource] if s.Sid == "NothingOutsideDumps"])
      ] == [
      ["Deny", "arn:aws:s3:::family-backup-dumps-444455556666-us-west-1/dumps/*"],
      ["Deny", "arn:aws:s3:::family-backup-dumps-444455556666-us-west-2/dumps/*"],
    ]
    error_message = "Nothing is written where nothing would delete it."
  }

  assert {
    condition = [
      for policy in [aws_s3_bucket_policy.dump_primary.policy, aws_s3_bucket_policy.dump_recovery.policy] :
      one([for s in jsondecode(policy).Statement : [s.Effect, s.Action, s.Resource, try(s.Condition.ArnNotEquals["aws:PrincipalArn"], "nobody")] if s.Sid == "OnlyTheNightlyJobUploads"])
      ] == [
      ["Deny", "s3:PutObject", "arn:aws:s3:::family-backup-dumps-444455556666-us-west-1/*", "arn:aws:iam::111122223333:role/family-prod-dump"],
      ["Deny", "s3:PutObject", "arn:aws:s3:::family-backup-dumps-444455556666-us-west-2/*", "nobody"],
    ]
    error_message = "Nobody copies an old dump to a new date: the job alone uploads, and only to the first Region."
  }

  assert {
    condition = (
      aws_lambda_function.dump_expiry["purge"].handler == "dumps.purge_handler" &&
      aws_lambda_function.dump_expiry["watch"].handler == "dumps.watch_handler" &&
      jsondecode(aws_lambda_function.dump_expiry["watch"].environment[0].variables.BUCKETS) == [
        ["us-west-1", "family-backup-dumps-444455556666-us-west-1"],
        ["us-west-2", "family-backup-dumps-444455556666-us-west-2"],
      ] &&
      !contains(keys(aws_lambda_function.dump_expiry["watch"].environment[0].variables), "ACCEPTED_FROM") &&
      aws_lambda_function.dump_expiry["purge"].environment[0].variables.BUCKETS == aws_lambda_function.dump_expiry["watch"].environment[0].variables.BUCKETS &&
      toset([for a in values(aws_cloudwatch_metric_alarm.dump_overdue) : a.dimensions.Bucket]) == toset([
        "family-backup-dumps-444455556666-us-west-1", "family-backup-dumps-444455556666-us-west-2",
      ]) &&
      toset(flatten([for a in values(aws_cloudwatch_metric_alarm.dump_unwatched) : [for q in a.metric_query : q.metric[0].dimensions.Bucket if q.id == "looked"]])) == toset([
        "family-backup-dumps-444455556666-us-west-1", "family-backup-dumps-444455556666-us-west-2",
      ]) &&
      alltrue([for a in concat(values(aws_cloudwatch_metric_alarm.dump_overdue), values(aws_cloudwatch_metric_alarm.dump_unwatched), [aws_cloudwatch_metric_alarm.dump_purge_failed, aws_cloudwatch_metric_alarm.dump_hollow]) :
      a.alarm_actions == toset(["arn:aws:sns:us-west-1:444455556666:example-alerts"])]) &&
      alltrue([for a in values(aws_cloudwatch_metric_alarm.dump_unwatched) : a.treat_missing_data == "breaching"]) &&
      aws_cloudwatch_metric_alarm.dump_purge_failed.treat_missing_data == "breaching"
    )
    error_message = "Both functions cover both buckets, and an old dump, a silent watcher and a failing purge each raise an alarm."
  }
}

run "there_is_no_dump_storage_without_somebody_to_tell" {
  command = plan
  variables {
    alarm_topic_arn = null
  }
  expect_failures = [var.alarm_topic_arn]
}

run "a_night_without_a_dump_is_noticed_once_dumps_are_expected" {
  command = plan

  variables {
    dumps_expected = true
  }

  assert {
    condition = (
      toset([for a in values(aws_cloudwatch_metric_alarm.dump_missing) : a.dimensions.Bucket]) == toset(values(local.dump_buckets)) &&
      alltrue([for a in values(aws_cloudwatch_metric_alarm.dump_missing) :
        a.metric_name == "NewestDumpHours" && a.threshold == 30 && a.comparison_operator == "GreaterThanThreshold" &&
      a.treat_missing_data == "breaching" && a.alarm_actions == toset([var.alarm_topic_arn])])
    )
    error_message = "Each Region's bucket has an alarm for a dump that is too old or missing, to the topic that reaches the owner."
  }
}

run "no_dump_is_missed_before_there_are_any" {
  command = plan

  assert {
    condition     = length(aws_cloudwatch_metric_alarm.dump_missing) == 0
    error_message = "Until the nightly dump runs, its absence is no alarm."
  }
}
