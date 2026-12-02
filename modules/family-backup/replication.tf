resource "aws_iam_role" "dump_replication" {
  name = "family-backup-s3-replication"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "s3.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "dump_replication" {
  name = "family-dump-replication"
  role = aws_iam_role.dump_replication.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:GetReplicationConfiguration", "s3:ListBucket"]
        Resource = local.dump_primary_arn
      },
      {
        Effect = "Allow"
        Action = [
          "s3:GetObjectLegalHold",
          "s3:GetObjectRetention",
          "s3:GetObjectVersionAcl",
          "s3:GetObjectVersionForReplication",
          "s3:GetObjectVersionTagging",
        ]
        Resource = local.dump_primary_path
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ReplicateObject", "s3:ReplicateTags"]
        Resource = local.dump_recovery_path
      },
      {
        Effect    = "Allow"
        Action    = "kms:Decrypt"
        Resource  = aws_kms_key.dump.arn
        Condition = local.dump_primary_kms
      },
      {
        Effect    = "Allow"
        Action    = ["kms:Encrypt", "kms:GenerateDataKey"]
        Resource  = aws_kms_replica_key.dump.arn
        Condition = local.dump_recovery_kms
      },
    ]
  })
}

resource "aws_s3_bucket_replication_configuration" "dump" {
  bucket = local.dump_primary_bucket
  role   = aws_iam_role.dump_replication.arn

  rule {
    id       = "family-dump-oregon"
    priority = 1
    status   = "Enabled"

    filter {
      prefix = "dumps/"
    }

    delete_marker_replication {
      status = "Disabled"
    }

    source_selection_criteria {
      sse_kms_encrypted_objects {
        status = "Enabled"
      }
    }

    destination {
      bucket = local.dump_recovery_arn
      encryption_configuration {
        replica_kms_key_id = aws_kms_replica_key.dump.arn
      }
    }
  }

  depends_on = [
    aws_iam_role_policy.dump_replication,
    aws_s3_bucket_policy.dump_recovery,
    module.dump_primary,
    module.dump_recovery,
  ]
}
