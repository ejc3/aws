# user-storage.tf
#
# One private S3 bucket per account in local.nextjs_users (us-west-1, same region as nextjs-dev:
# $0 transfer) for large files, video/image renders, screenshots, and archives that do not belong
# on the shared 2.9 TB gp3 EBS volume ($96/TB-mo vs $26/TB-mo Standard, $11.50/TB-mo One Zone-IA,
# $5/TB-mo Glacier Instant Retrieval).
#
# ISOLATION WITHOUT GROWING MEMBER SESSION POLICIES:
#   - nextjs-dev-role gets one inline policy allowing S3 access to the exact user-storage buckets.
#   - Each bucket's bucket policy explicitly DENIES everyone except:
#       * local.games_mp_admin_principals (administration jumpboxes / root / SSO Admin)
#       * that account's own nextjs-dev container session (aws:userid = "<role unique_id>:ct-<user>")
#       * for ejc3 only, dev-server-role (metal boxes, which run as ubuntu for the owner)
#   - Zero managed-policy slots consumed on nextjs-dev-role or dev-server-role, and zero bytes
#     added to aws_iam_policy.nextjs_ct_member (which is near IAM's 6,144-byte limit).
#
# LIFECYCLE (non-overlapping rules, versioning intentionally off so deleted multi-GB renders do
# not linger):
#   - Incomplete multipart uploads aborted after 7 days.
#   - scratch/ prefix expires after 14 days (stays in S3 Standard, no 30-day IA minimum charge).
#   - Objects > 128 KiB (131,072 bytes) transition to ONEZONE_IA at 30 days and GLACIER_IR at 90 days.
#     (Smaller metadata/text files stay in Standard so they never incur 128 KiB minimum-size fees.
#      Upload finished archives directly with `--storage-class GLACIER_IR` for day-0 $5/TB-mo.)

locals {
  user_storage_buckets = {
    for u in local.nextjs_users : u => "ejc3-user-storage-${u}-${data.aws_caller_identity.current.account_id}"
  }

  user_storage_actions = [
    "s3:ListBucket",
    "s3:GetBucketLocation",
    "s3:GetObject",
    "s3:PutObject",
    "s3:DeleteObject",
    "s3:AbortMultipartUpload",
    "s3:ListBucketMultipartUploads",
    "s3:ListMultipartUploadParts",
  ]
}

resource "aws_s3_bucket" "user_storage" {
  for_each      = local.user_storage_buckets
  bucket        = each.value
  force_destroy = false
  tags = {
    Name    = each.value
    Purpose = "per-user-storage"
    Owner   = each.key
  }
}

resource "aws_s3_bucket_public_access_block" "user_storage" {
  for_each                = aws_s3_bucket.user_storage
  bucket                  = each.value.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "user_storage" {
  for_each = aws_s3_bucket.user_storage
  bucket   = each.value.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "user_storage" {
  for_each = aws_s3_bucket.user_storage
  bucket   = each.value.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "user_storage" {
  for_each = aws_s3_bucket.user_storage
  bucket   = each.value.id

  rule {
    id     = "abort-incomplete-multipart"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  rule {
    id     = "scratch-expire-14d"
    status = "Enabled"
    filter {
      prefix = "scratch/"
    }
    expiration {
      days = 14
    }
  }

  rule {
    id     = "default-tiering"
    status = "Enabled"
    filter {
      object_size_greater_than = 131072
    }
    transition {
      days          = 30
      storage_class = "ONEZONE_IA"
    }
    transition {
      days          = 90
      storage_class = "GLACIER_IR"
    }
  }
}

resource "aws_s3_bucket_policy" "user_storage" {
  for_each   = aws_s3_bucket.user_storage
  bucket     = each.value.id
  depends_on = [aws_s3_bucket_public_access_block.user_storage]

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [each.value.arn, "${each.value.arn}/*"]
        Condition = {
          Bool = { "aws:SecureTransport" = "false" }
        }
      },
      {
        Sid       = "OnlyOwnerAndAdmin"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [each.value.arn, "${each.value.arn}/*"]
        # Both tests must match for the deny (same pattern as workers-stage.tf).
        # No non-owner container, host session, or unrelated role can access this bucket.
        Condition = merge(
          {
            ArnNotLike = {
              "aws:PrincipalArn" = concat(
                local.games_mp_admin_principals,
                each.key == "ejc3" ? [aws_iam_role.dev_server.arn] : [],
              )
            }
          },
          local.nextjs_ct_serving ? {
            StringNotEquals = {
              "aws:userid" = "${aws_iam_role.nextjs_dev.unique_id}:ct-${each.key}"
            }
          } : {},
        )
      },
    ]
  })
}

# Inline role policies (0 managed-policy slots used): each container's access is narrowed to its
# own bucket by that bucket's OnlyOwnerAndAdmin explicit Deny above.
resource "aws_iam_role_policy" "nextjs_dev_user_storage" {
  name = "user-storage-buckets"
  role = aws_iam_role.nextjs_dev.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "UserStorageBuckets"
        Effect = "Allow"
        Action = local.user_storage_actions
        Resource = flatten([
          for b in values(aws_s3_bucket.user_storage) : [b.arn, "${b.arn}/*"]
        ])
      },
    ]
  })
}

resource "aws_iam_role_policy" "dev_server_user_storage" {
  name = "owner-user-storage-bucket"
  role = aws_iam_role.dev_server.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "OwnerUserStorageBucket"
        Effect = "Allow"
        Action = local.user_storage_actions
        Resource = [
          aws_s3_bucket.user_storage["ejc3"].arn,
          "${aws_s3_bucket.user_storage["ejc3"].arn}/*",
        ]
      },
    ]
  })
}

output "user_storage_buckets" {
  description = "Per-user private S3 storage buckets in us-west-1"
  value       = { for u, b in aws_s3_bucket.user_storage : u => b.bucket }
}
