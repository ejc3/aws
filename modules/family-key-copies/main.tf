# The copies of one Family environment's keys, outside Cloudflare (dolphin-labs docs/family/KEY-COPIES.md, "What is copied" and
# "Ending the copies"): the bucket, the log with one line a minute, and the one role that writes both. Each object is
# sealed to a recovery key before it comes here.
#
# Two things pull against each other. For 10 days nobody can remove a copy. And no copy may outlast what the design allows, so
# nothing here may keep one longer: no replica, no backup, no second bucket, no longer lock, no legal hold.

data "aws_caller_identity" "copies" {
  provider = aws.copies
}
data "aws_region" "copies" {
  provider = aws.copies
}

locals {
  tags = { Purpose = local.prefix, Managed = "terraform" }
  # The design's days. The purge (its own change) deletes on day 11, and may keep the last whole set until day 20.
  locked_days = 10
  # The second line, and only that: AWS gives lifecycle rules no deadline.
  lifecycle_days = { "copies/" = 21, "canary/" = 21, "deletions/" = 46 }
}

# The guard names only what the inputs name, so it is attached before the bucket and the role exist.
resource "aws_organizations_policy" "guard" {
  name        = "${var.name}-key-copies-guard"
  description = "${var.name}: nobody keeps a copy of the identity service's keys longer, reads one outside a restore or removes one early (ejc3/aws modules/family-key-copies)."
  type        = "SERVICE_CONTROL_POLICY"
  content     = local.guard_policy
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = length(local.guard_policy) <= 5120
      error_message = "The copies' guard must stay under this module's 5,120-character cap (Organizations allows 10,240)."
    }
  }
}

resource "aws_organizations_policy_attachment" "guard" {
  policy_id = aws_organizations_policy.guard.id
  target_id = var.account_id
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket" "copies" {
  provider            = aws.copies
  bucket              = local.bucket
  object_lock_enabled = true
  force_destroy       = false
  tags                = local.tags
  depends_on          = [aws_organizations_policy_attachment.guard]
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = data.aws_caller_identity.copies.account_id == var.account_id && data.aws_region.copies.region == var.region
      error_message = "aws.copies must be region in account_id."
    }
    precondition {
      condition     = startswith(data.aws_caller_identity.copies.arn, "arn:aws:sts::${var.account_id}:assumed-role/${element(split("/", var.admin_role_arn), 1)}/")
      error_message = "aws.copies must apply as admin_role_arn."
    }
  }
}

resource "aws_s3_bucket_ownership_controls" "copies" {
  provider = aws.copies
  bucket   = aws_s3_bucket.copies.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "copies" {
  provider                = aws.copies
  bucket                  = aws_s3_bucket.copies.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "copies" {
  provider = aws.copies
  bucket   = aws_s3_bucket.copies.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_object_lock_configuration" "copies" {
  provider = aws.copies
  bucket   = aws_s3_bucket.copies.id
  rule {
    default_retention {
      mode = "COMPLIANCE"
      days = local.locked_days
    }
  }
  depends_on = [aws_s3_bucket_versioning.copies]
}

# S3's own key: what is inside is sealed already, and the copier may have no permission on any KMS key.
resource "aws_s3_bucket_server_side_encryption_configuration" "copies" {
  provider = aws.copies
  bucket   = aws_s3_bucket.copies.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_policy" "copies" {
  provider   = aws.copies
  bucket     = aws_s3_bucket.copies.id
  policy     = local.bucket_policy
  depends_on = [aws_s3_bucket_public_access_block.copies]
}

resource "aws_s3_bucket_lifecycle_configuration" "copies" {
  provider = aws.copies
  bucket   = aws_s3_bucket.copies.id

  dynamic "rule" {
    for_each = local.lifecycle_days
    content {
      id     = "end-${trimsuffix(rule.key, "/")}"
      status = "Enabled"
      filter {
        prefix = rule.key
      }
      expiration {
        days = rule.value
      }
      noncurrent_version_expiration {
        noncurrent_days = 1
      }
      abort_incomplete_multipart_upload {
        days_after_initiation = 1
      }
    }
  }

  rule {
    id     = "expired-markers"
    status = "Enabled"
    filter {
      prefix = ""
    }
    expiration {
      expired_object_delete_marker = true
    }
  }

  depends_on = [aws_s3_bucket_object_lock_configuration.copies]
}

resource "aws_cloudwatch_log_group" "minutes" {
  provider          = aws.copies
  name              = local.log_group
  retention_in_days = 30
  tags              = local.tags
  depends_on        = [aws_organizations_policy_attachment.guard]
  lifecycle {
    prevent_destroy = true
  }
}

# Made here, so that the copier needs no right to make one.
resource "aws_cloudwatch_log_stream" "directory" {
  provider       = aws.copies
  name           = local.log_stream
  log_group_name = aws_cloudwatch_log_group.minutes.name
}

# With the service's sign-in. The rules above name this role already, so nobody else can make one of that name meanwhile.
resource "aws_iam_role" "copier" {
  count                = var.federation == null ? 0 : 1
  provider             = aws.copies
  name                 = "${local.prefix}-copier"
  description          = "${var.name}: the identity service writes the copies of its keys, and can read, list or delete none (ejc3/aws modules/family-key-copies)."
  max_session_duration = 3600
  assume_role_policy   = local.copier_trust
  tags                 = local.tags
  depends_on           = [aws_organizations_policy_attachment.guard]
}

resource "aws_iam_role_policy" "copier" {
  count    = var.federation == null ? 0 : 1
  provider = aws.copies
  name     = "write-new-copies"
  role     = aws_iam_role.copier[0].id
  policy   = local.copier_policy
}
