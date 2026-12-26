# lights-prod-archives.tf
#
# Photos of your gear and a house's own sequences on the Lights PRODUCTION site (lights-prod.tf). Production's R2 buckets
# exist already (lights-gear-photos-prod, lights-own-shows-prod); the Worker keeps both features off, and says so on
# /api/health, until it has a second copy to write to and a key to write it with. This file is those:
#
#   second copies   two S3 buckets in the CONSTELLATION account (us-west-1), production's own, never staging's:
#                   lights-gear-photos-archive-prod-<account id> and lights-own-shows-archive-prod-<account id>.
#                   Versioned, no public access, written by the Worker under the same key as R2's before it answers.
#   identity        IAM user lights-photos-worker-prod in the constellation account, never staging's: Amazon Rekognition
#                   DetectModerationLabels (a photo is kept only when it passes), and put and delete under each
#                   archive's own prefix. Versioning turns its delete into a delete marker; it cannot remove a version.
#                   lights-erasure.tf also lets it list one account's or one house's prefix and add a record to the ledger.
#   secrets         LIGHTS_PHOTOS_* and LIGHTS_OWN_ARCHIVE in workers-prod/lights/terraform (merged in lights-prod.tf).
#
# The rules are staging's, for the same reasons (lights-gear-photos.tf, lights-own-shows.tf): a current file never
# expires; a version that stopped being current leaves after 5 days, so a deletion carried out on day 23 of a request is
# gone from both copies inside the 30 days the policy promises; only administration and production's erasure job
# (lights-erasure.tf) remove a version, and only administration changes a rule. Unlike staging's, only administration reads a
# file, and the account's own administrator is held to all of it (lights-prod-guard.tf).
#
# Spend: Rekognition about $1 per 1,000 pictures, 50 a day an account at most (the Worker's limits.ts); S3 Standard for
# what people keep. lights-gear-photos.tf's hourly alarm counts the whole constellation account's picture checks, so
# production's are in it already.
#
# First activation: wait 15 minutes after versioning is enabled on both buckets for S3 propagation. After the apply
# succeeds and the site deploy finishes, run scripts/workers-prod-secrets.sh lights. Check /api/health for photos, sequences
# and the erasure ledger.
# To rotate without interrupting uploads, add a second access key in Terraform and switch the map below to that key in
# the same change. Apply and reload the Worker. Verify a photo upload and a sequence upload on the new key before a
# second Terraform change removes the previous key.
locals {
  lights_prod_archives = {
    gear-photos = { bucket = "lights-gear-photos-archive-prod-${local.constellation_account_id}", prefix = local.lights_gear_photos_prefix }
    own-shows   = { bucket = "lights-own-shows-archive-prod-${local.constellation_account_id}", prefix = local.lights_own_shows_prefix }
  }
  # Inside the 30 days a deletion request is promised in (23 days of undo first), as staging's.
  lights_prod_archives_noncurrent_days = 5

  # What lights-prod.tf merges into the production Worker's container.
  lights_prod_archive_secrets = {
    LIGHTS_PHOTOS_AWS_ACCESS_KEY_ID     = aws_iam_access_key.lights_prod_archives.id
    LIGHTS_PHOTOS_AWS_SECRET_ACCESS_KEY = aws_iam_access_key.lights_prod_archives.secret
    LIGHTS_PHOTOS_REGION                = local.lights_gear_photos_region
    LIGHTS_PHOTOS_ARCHIVE               = aws_s3_bucket.lights_prod_archives["gear-photos"].bucket
    LIGHTS_OWN_ARCHIVE                  = aws_s3_bucket.lights_prod_archives["own-shows"].bucket
  }
}

# ------------------------------------------------------------------------------------------------ second copies: S3
resource "aws_s3_bucket" "lights_prod_archives" {
  provider   = aws.constellation
  for_each   = local.lights_prod_archives
  bucket     = each.value.bucket
  tags       = { Name = "lights-${each.key}-archive-prod", Project = "dolphin-labs-lights", Managed = "ejc3/aws" }
  depends_on = [aws_organizations_policy_attachment.lights_prod_guard] # guarded before it is made (lights-prod-guard.tf)
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_versioning" "lights_prod_archives" {
  provider = aws.constellation
  for_each = local.lights_prod_archives
  bucket   = aws_s3_bucket.lights_prod_archives[each.key].id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_public_access_block" "lights_prod_archives" {
  provider                = aws.constellation
  for_each                = local.lights_prod_archives
  bucket                  = aws_s3_bucket.lights_prod_archives[each.key].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "lights_prod_archives" {
  provider = aws.constellation
  for_each = local.lights_prod_archives
  bucket   = aws_s3_bucket.lights_prod_archives[each.key].id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_ownership_controls" "lights_prod_archives" {
  provider = aws.constellation
  for_each = local.lights_prod_archives
  bucket   = aws_s3_bucket.lights_prod_archives[each.key].id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

# The only expiry: versions that are no longer current (what a deletion leaves). A current file never expires.
resource "aws_s3_bucket_lifecycle_configuration" "lights_prod_archives" {
  provider = aws.constellation
  for_each = local.lights_prod_archives
  bucket   = aws_s3_bucket.lights_prod_archives[each.key].id

  rule {
    id     = "deleted-files-leave-within-the-deletion-window"
    status = "Enabled"
    filter {
      prefix = each.value.prefix
    }
    noncurrent_version_expiration {
      noncurrent_days = local.lights_prod_archives_noncurrent_days
    }
    expiration {
      expired_object_delete_marker = true
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }

  depends_on = [aws_s3_bucket_versioning.lights_prod_archives]

  lifecycle {
    precondition {
      condition     = local.lights_prod_archives_noncurrent_days >= 1 && 23 + local.lights_prod_archives_noncurrent_days + 2 <= 30
      error_message = "A deleted file must leave the archive within the 30 days a deletion request is promised in (lights-prod-archives.tf)."
    }
  }
}

resource "aws_s3_bucket_policy" "lights_prod_archives" {
  provider = aws.constellation
  for_each = local.lights_prod_archives
  bucket   = aws_s3_bucket.lights_prod_archives[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.lights_prod_archives[each.key].arn, "${aws_s3_bucket.lights_prod_archives[each.key].arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        # Delete protection: a version leaves only by the lifecycle above, by administration, or by production's erasure job
        # for an account that asked to be deleted (lights-erasure.tf).
        Sid       = "OnlyAdministrationAndTheErasureJobRemoveVersions"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:DeleteObjectVersion"
        Resource  = "${aws_s3_bucket.lights_prod_archives[each.key].arn}/*"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.lights_gear_photos_archive_admins, [aws_iam_role.lights_erasure["prod"].arn]) } }
      },
      {
        # The site writes here and never reads: a copy is read back by administration alone.
        Sid       = "OnlyAdministrationReadsAFile"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:GetObject", "s3:GetObjectVersion"]
        Resource  = "${aws_s3_bucket.lights_prod_archives[each.key].arn}/*"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = local.lights_gear_photos_archive_admins } }
      },
      {
        Sid       = "OnlyAdministrationChangesTheRules"
        Effect    = "Deny"
        Principal = "*"
        Action = [
          "s3:PutBucketVersioning",
          "s3:PutLifecycleConfiguration",
          "s3:PutBucketPolicy",
          "s3:DeleteBucketPolicy",
          "s3:DeleteBucket",
          "s3:PutBucketObjectLockConfiguration",
        ]
        Resource  = [aws_s3_bucket.lights_prod_archives[each.key].arn, "${aws_s3_bucket.lights_prod_archives[each.key].arn}/*"]
        Condition = { ArnNotLike = { "aws:PrincipalArn" = local.lights_gear_photos_archive_admins } }
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.lights_prod_archives]
}

# ------------------------------------------------------------------------------------------------ the Worker's key
data "aws_iam_policy_document" "lights_prod_archives" {
  statement {
    sid       = "CheckPicturesForInappropriateContent"
    actions   = ["rekognition:DetectModerationLabels"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "aws:RequestedRegion"
      values   = [local.lights_gear_photos_region]
    }
  }

  statement {
    sid       = "KeepTheSecondCopies"
    actions   = ["s3:PutObject", "s3:DeleteObject"]
    resources = [for k, a in local.lights_prod_archives : "${aws_s3_bucket.lights_prod_archives[k].arn}/${a.prefix}*"]
  }
}

resource "aws_iam_user" "lights_prod_archives" {
  provider   = aws.constellation
  name       = "lights-photos-worker-prod"
  tags       = { Name = "lights-photos-worker-prod", Project = "dolphin-labs-lights", Managed = "ejc3/aws" }
  depends_on = [aws_organizations_policy_attachment.lights_prod_guard] # guarded before it is made (lights-prod-guard.tf)
}

resource "aws_iam_user_policy" "lights_prod_archives" {
  provider = aws.constellation
  name     = "photos-and-own-shows"
  user     = aws_iam_user.lights_prod_archives.name
  policy   = data.aws_iam_policy_document.lights_prod_archives.json
}

resource "aws_iam_access_key" "lights_prod_archives" {
  provider = aws.constellation
  user     = aws_iam_user.lights_prod_archives.name
}

output "lights_prod_archives" {
  description = "Where the Lights production site keeps the second copies of photos of gear and of own sequences."
  value       = { for k, b in aws_s3_bucket.lights_prod_archives : k => b.bucket }
}
