# user-storage.tf
#
# One private S3 bucket per account in local.nextjs_users (us-west-1, same region as nextjs-dev:
# $0 transfer) for large files, video/image renders, screenshots, and archives that do not belong
# on the shared 2.9 TB gp3 EBS volume ($96/TB-mo vs $26/TB-mo Standard, $14.40/TB-mo Standard-IA,
# $11.50/TB-mo One Zone-IA, $5/TB-mo Glacier Instant Retrieval).
#
# ZERO IAM ROLE POLICY FOOTPRINT (same-account bucket policies, matching snapshot-bench-bucket.tf
# and workers-stage.tf):
#   - dev-server-role is at both IAM's 20/20 managed-policy cap and its 10,240-byte inline-policy
#     cap, and nextjs_ct_member session policies are near 6,144 bytes.
#   - Granting same-account Allow directly on each bucket policy (scoped to that account's exact
#     container session aws:userid = "<nextjs_dev unique_id>:ct-<user>", plus dev-server-role on
#     ejc3's bucket only) uses 0 inline bytes and 0 managed policy slots on every role.
#   - Explicit Deny statements enforce TLS-only access, deny all object actions to every non-owner/
#     non-admin principal, and deny bucket-level actions to everyone except owner/admin and the
#     account's read-only AWS Config recorder (security-config-*) and IAM Access Analyzer
#     service-linked role (AWSServiceRoleForAccessAnalyzer) so Security Hub and Access Analyzer
#     bucket posture checks work without ACCESS_DENIED error findings.
#
# LIFECYCLE (supported S3 waterfall, non-overlapping rules, versioning intentionally off so deleted
# multi-GB renders do not linger):
#   - Incomplete multipart uploads aborted after 7 days.
#   - scratch/ prefix expires after 14 days (stays in S3 Standard, no 30-day IA minimum charge).
#   - Objects > 128 KiB (131,072 bytes) transition to STANDARD_IA at 30 days and GLACIER_IR at 90
#     days (smaller metadata/text files stay in Standard to avoid 128 KiB minimum-size billing).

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

  user_storage_config_role_arn          = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/security-config-*"
  user_storage_access_analyzer_role_arn = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/aws-service-role/access-analyzer.amazonaws.com/AWSServiceRoleForAccessAnalyzer"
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
      storage_class = "STANDARD_IA"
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
    Statement = concat(
      local.nextjs_ct_serving ? [
        {
          Sid       = "OwnerContainerAllow"
          Effect    = "Allow"
          Principal = { AWS = aws_iam_role.nextjs_dev.arn }
          Action    = local.user_storage_actions
          Resource  = [each.value.arn, "${each.value.arn}/*"]
          Condition = {
            StringEquals = {
              "aws:userid" = "${aws_iam_role.nextjs_dev.unique_id}:ct-${each.key}"
            }
          }
        },
      ] : [],
      each.key == "ejc3" ? [
        {
          Sid       = "MetalBoxesAllow"
          Effect    = "Allow"
          Principal = { AWS = aws_iam_role.dev_server.arn }
          Action    = local.user_storage_actions
          Resource  = [each.value.arn, "${each.value.arn}/*"]
        },
      ] : [],
      [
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
          Sid       = "OnlyOwnerAndAdminObjects"
          Effect    = "Deny"
          Principal = "*"
          Action    = "s3:*"
          Resource  = "${each.value.arn}/*"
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
        {
          Sid       = "OnlyOwnerAndAdminBucket"
          Effect    = "Deny"
          Principal = "*"
          Action    = "s3:*"
          Resource  = each.value.arn
          # Exempt read-only AWS Config recorder (security-config-*) and IAM Access Analyzer
          # (AWSServiceRoleForAccessAnalyzer) on bucket metadata alone so Security Hub and Access
          # Analyzer posture checks continue working; object access stays strictly denied above.
          Condition = merge(
            {
              ArnNotLike = {
                "aws:PrincipalArn" = concat(
                  local.games_mp_admin_principals,
                  [
                    local.user_storage_config_role_arn,
                    local.user_storage_access_analyzer_role_arn,
                  ],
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
      ],
    )
  })
}

output "user_storage_buckets" {
  description = "Per-user private S3 storage buckets in us-west-1"
  value       = { for u, b in aws_s3_bucket.user_storage : u => b.bucket }
}
