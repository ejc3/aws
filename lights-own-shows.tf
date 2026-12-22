# lights-own-shows.tf
#
# A house's own sequences in the Lights app (ejc3/constellation docs/LIGHTS-FSEQ.md, launch scope item 5: "My own
# sequences on the hub"). A person who renders a show in xLights keeps its .fseq file and its song with their house
# on the site; the hub plays the file over DDP and the phones play the song. The pattern is the photos' (lights-gear-
# photos.tf), for files a person made, so the same rules apply (constellation AGENTS.md, "User data survives a
# disaster"):
#
#   primary       R2 bucket lights-own-shows, bound to the Worker as OWN_SHOWS, private, no public domain, never
#                 destroyed by a plan. Keys own-shows/<house id>/<id>.fseq, <id>.<m4a|mp3|wav> and <id>.json (the
#                 record, written last: a file with no record is a crash's leftover and the Worker removes it).
#   second copy   S3 bucket lights-own-shows-archive-<account id> in the CONSTELLATION account (us-west-1), versioned,
#                 no public access, written by the Worker under the same key before it answers, so a sequence the
#                 site lists always has both copies and losing Cloudflare loses nothing acknowledged.
#
# The Worker's AWS identity is the photos' user (lights-photos-worker-stage): one more statement on it, for this
# bucket's own-shows/* only. Its key, region and endpoint are the photos' (LIGHTS_PHOTOS_*); this adds the archive's
# name, LIGHTS_OWN_ARCHIVE, to the staging Worker's container. The Worker keeps sequences off, and says so on
# /api/health ("sequences"), until the bucket binding and LIGHTS_OWN_ARCHIVE are there.
#
# Deletion: Remove keeps the files a week (Undo) in both copies, then the Worker deletes the R2 objects and puts delete
# markers on the archive's. Remove for Good and Delete My Data (on day 23, after the undo window) do the same at once.
# The archive's lifecycle then removes a version that stopped being current after
# local.lights_own_shows_noncurrent_days (5) days, so a deletion carried out on day 23 is gone from both copies inside
# the 30 days the policy promises, and a mistaken delete can be put back by an administrator for those 5 days
# (constellation docs/LIGHTS-FSEQ.md, restore steps). As the photos', no MFA delete (S3 refuses a lifecycle on an
# MFA-delete bucket); only administration can remove a version or change the bucket's rules.
#
# Size: a file is at most 64 MiB and a song 40 MiB (the engine's `lights.own.rules`), 20 sequences and 1 GiB a house.
# R2 and S3 Standard; the Worker allows each account 40 uploads a day.
locals {
  lights_own_shows_bucket  = "lights-own-shows"
  lights_own_shows_prefix  = "own-shows/"
  lights_own_shows_archive = "lights-own-shows-archive-${local.constellation_account_id}"
  # As the photos': inside the 30 days a deletion request is promised in (23 days of undo first).
  lights_own_shows_noncurrent_days = 5

  # What lights-vision.tf merges into the staging Worker's container, beside the photos'.
  lights_own_shows_stage_secrets = {
    LIGHTS_OWN_ARCHIVE = aws_s3_bucket.lights_own_shows_archive.bucket
  }
}

# ------------------------------------------------------------------------------------------------ primary: R2
resource "cloudflare_r2_bucket" "lights_own_shows" {
  account_id    = var.cloudflare_account_id
  name          = local.lights_own_shows_bucket
  location      = "wnam"
  storage_class = "Standard"

  # People's own work; never destroyed by a plan.
  lifecycle {
    prevent_destroy = true
  }
}

# No public bucket domain: the Worker is the only way in, and it serves a file only to its house's people and its hub.
resource "cloudflare_r2_managed_domain" "lights_own_shows" {
  account_id  = var.cloudflare_account_id
  bucket_name = cloudflare_r2_bucket.lights_own_shows.name
  enabled     = false
}

# ------------------------------------------------------------------------------------------------ second copy: S3
resource "aws_s3_bucket" "lights_own_shows_archive" {
  provider = aws.constellation
  bucket   = local.lights_own_shows_archive
  tags     = { Name = "lights-own-shows-archive", Project = "constellation-lights", Managed = "ejc3/aws" }
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_versioning" "lights_own_shows_archive" {
  provider = aws.constellation
  bucket   = aws_s3_bucket.lights_own_shows_archive.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_public_access_block" "lights_own_shows_archive" {
  provider                = aws.constellation
  bucket                  = aws_s3_bucket.lights_own_shows_archive.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "lights_own_shows_archive" {
  provider = aws.constellation
  bucket   = aws_s3_bucket.lights_own_shows_archive.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_ownership_controls" "lights_own_shows_archive" {
  provider = aws.constellation
  bucket   = aws_s3_bucket.lights_own_shows_archive.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

# The only expiry: versions that are no longer current (what a deletion leaves). A current sequence never expires.
resource "aws_s3_bucket_lifecycle_configuration" "lights_own_shows_archive" {
  provider = aws.constellation
  bucket   = aws_s3_bucket.lights_own_shows_archive.id

  rule {
    id     = "deleted-sequences-leave-within-the-deletion-window"
    status = "Enabled"
    filter {
      prefix = local.lights_own_shows_prefix
    }
    noncurrent_version_expiration {
      noncurrent_days = local.lights_own_shows_noncurrent_days
    }
    expiration {
      expired_object_delete_marker = true
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }

  depends_on = [aws_s3_bucket_versioning.lights_own_shows_archive]

  lifecycle {
    precondition {
      condition     = local.lights_own_shows_noncurrent_days >= 1 && 23 + local.lights_own_shows_noncurrent_days + 2 <= 30
      error_message = "A deleted sequence must leave the archive within the 30 days a deletion request is promised in (lights-own-shows.tf)."
    }
  }
}

resource "aws_s3_bucket_policy" "lights_own_shows_archive" {
  provider = aws.constellation
  bucket   = aws_s3_bucket.lights_own_shows_archive.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.lights_own_shows_archive.arn, "${aws_s3_bucket.lights_own_shows_archive.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        # Delete protection: a version leaves only by the lifecycle above, by administration, or by the erasure job for
        # an account that asked to be deleted (lights-erasure.tf).
        Sid       = "OnlyAdministrationAndTheErasureJobRemoveVersions"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:DeleteObjectVersion"
        Resource  = "${aws_s3_bucket.lights_own_shows_archive.arn}/*"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.lights_gear_photos_archive_admins, [aws_iam_role.lights_erasure["stage"].arn]) } }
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
        Resource  = [aws_s3_bucket.lights_own_shows_archive.arn, "${aws_s3_bucket.lights_own_shows_archive.arn}/*"]
        Condition = { ArnNotLike = { "aws:PrincipalArn" = local.lights_gear_photos_archive_admins } }
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.lights_own_shows_archive]
}

# ------------------------------------------------------------------------------------------------ the Worker's key
# The photos' user (lights-gear-photos.tf), one more grant: put and delete under own-shows/ in this archive, nothing else.
# Versioning turns a delete into a delete marker; the Worker cannot remove a version.
data "aws_iam_policy_document" "lights_own_shows_worker" {
  statement {
    sid       = "KeepTheSecondCopyOfSequences"
    actions   = ["s3:PutObject", "s3:DeleteObject"]
    resources = ["${aws_s3_bucket.lights_own_shows_archive.arn}/${local.lights_own_shows_prefix}*"]
  }
}

resource "aws_iam_user_policy" "lights_own_shows_worker" {
  provider = aws.constellation
  for_each = local.lights_gear_photos_workers
  name     = "own-shows"
  user     = aws_iam_user.lights_gear_photos_worker[each.key].name
  policy   = data.aws_iam_policy_document.lights_own_shows_worker.json
}

output "lights_own_shows" {
  description = "Where Lights keeps a house's own sequences: the R2 bucket and the archive bucket."
  value = {
    bucket  = cloudflare_r2_bucket.lights_own_shows.name
    archive = aws_s3_bucket.lights_own_shows_archive.bucket
  }
}
