# Who reads a copy for a real restore. Apart from the weekly test's role in every way: another trust, no schedule, no task, and the copies of both
# Regions. A person takes it on the administration instances (README.md, "Family production's weekly test restore").
variable "restorers" {
  type = object({
    role_arn      = string
    instance_arns = list(string)
  })
  description = "The administration role, and the exact instances on which it may take the restore's reading role."
}

resource "aws_iam_role" "restore_reader" {
  name                 = "family-backup-restore-reader"
  description          = "Reads Family's nightly copies for a restore, and changes nothing"
  max_session_duration = 3600 # all that one role gives another
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = var.restorers.role_arn }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "ec2:SourceInstanceARN" = var.restorers.instance_arns } }
    }]
  })
}

resource "aws_iam_role_policy" "restore_reader" {
  name = "read-the-copies-only"
  role = aws_iam_role.restore_reader.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:ListBucket", "s3:ListBucketVersions"], Resource = local.dump_arns },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectVersion"], Resource = [local.dump_primary_path, local.dump_recovery_path] },
      { Effect = "Allow", Action = "kms:Decrypt", Resource = aws_kms_key.dump.arn, Condition = local.dump_primary_kms },
      { Effect = "Allow", Action = "kms:Decrypt", Resource = aws_kms_replica_key.dump.arn, Condition = local.dump_recovery_kms },
    ]
  })
}
