mock_provider "aws" {}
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

override_resource {
  target = aws_secretsmanager_secret.ledger_key[0]
  values = { arn = "arn:aws:secretsmanager:us-west-1:444455556666:secret:family-backup/erasure-ledger-hmac-EXAMPL" }
}

variables {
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
      if statement.Sid == "AllowProductionWriterS3DataKey"]).Condition ==
      jsondecode(aws_iam_role_policy.dump_writer.policy).Statement[1].Condition
    )
    error_message = "The exact cross-account bucket grant and KMS grant both enforce the writer's identity, encryption and primary destination."
  }

  assert {
    condition = (
      one(aws_s3_bucket_replication_configuration.dump.rule).filter[0].prefix == "dumps/" &&
      one(aws_s3_bucket_replication_configuration.dump.rule).delete_marker_replication[0].status == "Disabled" &&
      one(aws_s3_bucket_replication_configuration.dump.rule).source_selection_criteria[0].sse_kms_encrypted_objects[0].status == "Enabled" &&
      one(aws_s3_bucket_replication_configuration.dump.rule).destination[0].bucket == "arn:aws:s3:::family-backup-dumps-444455556666-us-west-2" &&
      one(aws_s3_bucket_replication_configuration.dump.rule).destination[0].encryption_configuration[0].replica_kms_key_id == output.recovery.dumps.recovery_key_arn
    )
    error_message = "S3 replicates encrypted dumps to Oregon under the destination key and does not forward deletion markers."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role.dump_replication.assume_role_policy).Statement[0].Principal.Service == "s3.amazonaws.com" &&
      toset(jsondecode(aws_iam_role_policy.dump_replication.policy).Statement[1].Action) == toset([
        "s3:GetObjectLegalHold", "s3:GetObjectRetention", "s3:GetObjectVersionAcl",
        "s3:GetObjectVersionForReplication", "s3:GetObjectVersionTagging",
      ]) &&
      toset(jsondecode(aws_iam_role_policy.dump_replication.policy).Statement[2].Action) == toset(["s3:ReplicateObject", "s3:ReplicateTags"]) &&
      jsondecode(aws_iam_role_policy.dump_replication.policy).Statement[3].Resource == output.recovery.dumps.primary_key_arn &&
      jsondecode(aws_iam_role_policy.dump_replication.policy).Statement[4].Resource == output.recovery.dumps.recovery_key_arn
    )
    error_message = "The S3 role carries lock metadata and can replicate, but cannot delete the destination or assume backup administration."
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
      one(aws_dynamodb_table.ledger[0].ttl).attribute_name == "expiresAt" &&
      one(aws_dynamodb_table.ledger[0].point_in_time_recovery).recovery_period_in_days == 35 &&
      one(aws_dynamodb_table.ledger[0].replica).region_name == "us-west-2" &&
      one(aws_dynamodb_table.ledger[0].replica).deletion_protection_enabled &&
      one(aws_dynamodb_table.ledger[0].replica).point_in_time_recovery
    )
    error_message = "The backup account keeps its protected erasure ledger and point-in-time recovery on both sides."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role.ledger_writer[0].assume_role_policy).Statement[0].Condition.ArnEquals["aws:PrincipalArn"] == "arn:aws:iam::111122223333:role/family-prod-task" &&
      jsondecode(aws_iam_role_policy.ledger_writer[0].policy).Statement[0].Action == "dynamodb:PutItem" &&
      jsondecode(aws_iam_role_policy.ledger_writer[0].policy).Statement[0].Resource == "arn:aws:dynamodb:us-west-1:444455556666:table/family-backup-erasure" &&
      jsondecode(aws_iam_role_policy.ledger_writer[0].policy).Statement[0].Condition.StringEqualsIfExists["dynamodb:ReturnValues"] == "NONE" &&
      length(jsondecode(aws_iam_role_policy.ledger_writer[0].policy).Statement) == 2 &&
      jsondecode(aws_iam_role_policy.ledger_writer[0].policy).Statement[1].Action == "secretsmanager:GetSecretValue" &&
      jsondecode(aws_iam_role_policy.ledger_writer[0].policy).Statement[1].Resource == output.recovery.ledger.key_secret_arn
    )
    error_message = "Only the production API task can assume the dedicated ledger role. It may put new records in the primary table and read only its HMAC key."
  }
}
