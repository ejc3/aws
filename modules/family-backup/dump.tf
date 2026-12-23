locals {
  dump_primary_bucket  = "family-backup-dumps-${var.backup_account_id}-${var.primary_region}"
  dump_recovery_bucket = "family-backup-dumps-${var.backup_account_id}-${var.recovery_region}"
  dump_primary_arn     = "arn:aws:s3:::${local.dump_primary_bucket}"
  dump_recovery_arn    = "arn:aws:s3:::${local.dump_recovery_bucket}"
  dump_primary_path    = "${local.dump_primary_arn}/dumps/*"
  dump_recovery_path   = "${local.dump_recovery_arn}/dumps/*"
  dump_primary_kms = {
    StringEquals = { "kms:ViaService" = "s3.${var.primary_region}.amazonaws.com" }
    StringLike   = { "kms:EncryptionContext:aws:s3:arn" = local.dump_primary_path }
  }
  dump_recovery_kms = {
    StringEquals = { "kms:ViaService" = "s3.${var.recovery_region}.amazonaws.com" }
    StringLike   = { "kms:EncryptionContext:aws:s3:arn" = local.dump_recovery_path }
  }
  dump_key_admin = [
    {
      Sid       = "DelegateToBackupAccount"
      Effect    = "Allow"
      Principal = { AWS = local.backup_root }
      Action    = "kms:*"
      Resource  = "*"
    },
    {
      Sid       = "ProtectDumpKey"
      Effect    = "Deny"
      Principal = "*"
      Action = [
        "kms:CreateGrant",
        "kms:DisableKey",
        "kms:DisableKeyRotation",
        "kms:PutKeyPolicy",
        "kms:ReplicateKey",
        "kms:ScheduleKeyDeletion",
        "kms:UpdatePrimaryRegion",
      ]
      Resource  = "*"
      Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.backup_bootstrap } }
    },
  ]

  dump_write_conditions = {
    Bool = { "aws:SecureTransport" = "true" }
    StringEquals = {
      "s3:x-amz-server-side-encryption"                = "aws:kms"
      "s3:x-amz-server-side-encryption-aws-kms-key-id" = aws_kms_key.dump.arn
      "s3:if-none-match"                               = "*"
    }
  }

  bucket_tls = [
    {
      Sid       = "RequireTLS"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Condition = { Bool = {
        "aws:SecureTransport"       = "false"
        "aws:PrincipalIsAWSService" = "false"
      } }
    },
  ]
}

resource "aws_iam_role" "dump_writer" {
  provider = aws.prod
  name     = "family-prod-dump"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.production_account_id }
        ArnLike      = { "aws:SourceArn" = "arn:aws:ecs:${var.primary_region}:${var.production_account_id}:*" }
      }
    }]
  })
}

resource "aws_kms_key" "dump" {
  description             = "Family backup account logical dump inbox"
  multi_region            = true
  deletion_window_in_days = 30
  enable_key_rotation     = true
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(local.dump_key_admin, [{
      Sid       = "AllowProductionWriterS3DataKey"
      Effect    = "Allow"
      Principal = { AWS = aws_iam_role.dump_writer.arn }
      Action    = "kms:GenerateDataKey"
      Resource  = "*"
      Condition = local.dump_primary_kms
    }])
  })

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_kms_replica_key" "dump" {
  provider                = aws.backup_recovery
  description             = "Family backup account logical dump recovery"
  primary_key_arn         = aws_kms_key.dump.arn
  deletion_window_in_days = 30
  policy                  = jsonencode({ Version = "2012-10-17", Statement = local.dump_key_admin })

  lifecycle {
    prevent_destroy = true
  }
}

module "dump_primary" {
  source      = "./modules/dump-bucket"
  name        = local.dump_primary_bucket
  kms_key_arn = aws_kms_key.dump.arn
}

module "dump_recovery" {
  source      = "./modules/dump-bucket"
  providers   = { aws = aws.backup_recovery }
  name        = local.dump_recovery_bucket
  kms_key_arn = aws_kms_replica_key.dump.arn
}

resource "aws_s3_bucket_policy" "dump_primary" {
  bucket = local.dump_primary_bucket
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [for statement in local.bucket_tls : merge(statement, { Resource = [local.dump_primary_arn, "${local.dump_primary_arn}/*"] })],
      [merge(local.dump_version_deletion, { Resource = "${local.dump_primary_arn}/*" }), merge(local.dump_only_dumps, { NotResource = local.dump_primary_path }), merge(local.dump_only_writer, { Resource = "${local.dump_primary_arn}/*", Condition = { ArnNotEquals = { "aws:PrincipalArn" = aws_iam_role.dump_writer.arn } } })],
      [{
        Sid       = "AllowOnlyProductionDumpUpload"
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.dump_writer.arn }
        Action    = "s3:PutObject"
        Resource  = local.dump_primary_path
        Condition = local.dump_write_conditions
      }]
    )
  })
  depends_on = [module.dump_primary]
}

resource "aws_s3_bucket_policy" "dump_recovery" {
  provider = aws.backup_recovery
  bucket   = local.dump_recovery_bucket
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [for statement in local.bucket_tls : merge(statement, { Resource = [local.dump_recovery_arn, "${local.dump_recovery_arn}/*"] })],
      [merge(local.dump_version_deletion, { Resource = "${local.dump_recovery_arn}/*" }), merge(local.dump_only_dumps, { NotResource = local.dump_recovery_path }), merge(local.dump_only_writer, { Resource = "${local.dump_recovery_arn}/*" })],
    )
  })
  depends_on = [module.dump_recovery]
}

resource "aws_iam_role_policy" "dump_writer" {
  provider = aws.prod
  name     = "family-dump-write-only"
  role     = aws_iam_role.dump_writer.name
  depends_on = [
    aws_s3_bucket_policy.dump_primary,
    aws_s3_bucket_replication_configuration.dump,
  ]
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Action    = "s3:PutObject"
        Resource  = local.dump_primary_path
        Condition = local.dump_write_conditions
      },
      {
        Effect    = "Allow"
        Action    = "kms:GenerateDataKey"
        Resource  = aws_kms_key.dump.arn
        Condition = local.dump_primary_kms
      },
    ]
  })
}
