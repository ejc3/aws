# lights-gear-photos.tf
#
# Photos on gear in the Lights app (owner, 2026-11-30: "I should be able to attach photos to my have things, we should run
# the aws image recognition service to scan for badness"). A person attaches up to five photos to a part they have; the
# Lights site Worker (lights-stage, ejc3/constellation apps/lights-web, docs/LIGHTS.md "Photos of your gear") shrinks
# each to a JPEG, checks it with Amazon Rekognition DetectModerationLabels, and keeps it only when it passes:
#
#   primary       R2 bucket lights-gear-photos (this file), bound to the Worker as GEAR_PHOTOS, private, no public
#                 domain, never destroyed by a plan. Keys gear-photos/<account hash>/<photo id>.jpg, written once
#                 (a new id per photo; the Worker's put refuses an existing key).
#   second copy   S3 bucket lights-gear-photos-archive-<account id> in the CONSTELLATION account (us-west-1), versioned,
#                 no public access, written by the Worker under the same key before it answers. R2 has no object
#                 versioning (the provider's R2 resources have no such setting), so the versions and the delete
#                 protection live here, on another provider: losing Cloudflare, the bucket or every R2 object loses no
#                 photo the site acknowledged.
#
# The Worker's AWS identity is a user of its own, lights-photos-worker-stage, in the constellation account, not the
# lights-vision key. The moderation files' reasons decide it: one user per Worker and purpose with exactly the
# permissions it needs (colton-games-moderation.tf, dolphin-maps-moderation.tf), rotated apart; and an account of its
# own for the calls, because Rekognition's CloudWatch metrics are per account and region only (dolphin-maps went to the
# Dolphin account for this). In this (management) account colton-games' checks share the same metric, so an alarm
# here could not tell a Lights runaway from a busy day of kids' pictures. In the constellation account Lights is the
# only Rekognition caller, its spend falls under that account's budget (constellation infra/aws budget.tf), and its
# alerts go to that account's topic `constellation-alerts`. The key is written here into the management account's
# workers-stage/lights/terraform (lights-vision.tf), which the loader already reads: a key of the constellation
# account held by administration here, never the other way round (constellation-account.tf).
#
# The user's grant, nothing else:
#   rekognition:DetectModerationLabels   us-west-1 (aws:RequestedRegion), as colton-games and dolphin-maps. The picture
#                                        travels in the request (Image.Bytes, at most 5 MB); Rekognition keeps nothing.
#   s3:PutObject, s3:DeleteObject        on the archive's gear-photos/* only. Versioning turns its delete into a delete
#                                        marker: the Worker cannot remove a version (no s3:DeleteObjectVersion, and
#                                        the bucket policy denies it to everyone but administration).
#
# Deletion (a person's Delete My Data, Remove on a photo, a removed house): the Worker deletes the R2 object and puts a
# delete marker on the archive's copy. The archive's lifecycle then removes a version that stopped being current after
# local.lights_gear_photos_noncurrent_days (5) days, so a deletion carried out on day 23 of a request (the app's undo
# window) is gone from both copies inside the 30 days the policy promises, and a mistaken delete can be put back by an
# administrator for those 5 days (docs/LIGHTS.md, "Photos of your gear", restore steps). No MFA delete: S3 refuses a
# lifecycle on an MFA-delete bucket, and without the lifecycle a deletion request would need the root MFA device for
# every photo; the protection is that only administration can remove a version or change the bucket's rules.
#
#   lights-stage   IAM user lights-photos-worker-stage; LIGHTS_PHOTOS_AWS_ACCESS_KEY_ID, LIGHTS_PHOTOS_AWS_SECRET_ACCESS_KEY,
#                  LIGHTS_PHOTOS_REGION and LIGHTS_PHOTOS_ARCHIVE go into workers-stage/lights/terraform beside the
#                  photo reader's key. The Worker keeps photos off, and says so on /api/health, until all four and
#                  the bucket binding are there.
#   lights-prod    when a production Worker exists: its own entry in local.lights_gear_photos_workers, its own user and
#                  its own workers-prod container (dolphin-maps-moderation.tf's map), never the staging key.
#
#   Rotate: terraform apply -replace='aws_iam_access_key.lights_gear_photos_worker["stage"]', then
#   scripts/workers-stage-secrets.sh lights, after a deploy has finished.
#
# Spend: Rekognition about $1 per 1,000 pictures; the site allows each account 50 checks a day (constellation
# apps/lights-web/worker/limits.ts). Storage: a photo is at most 5 MB after the site shrinks it, about 0.2 to 0.4 MB
# in practice, in R2 and S3 Standard. An alarm on constellation-alerts fires when an hour sees more than
# local.lights_gear_photos_hourly_alarm picture checks.
locals {
  lights_gear_photos_bucket  = "lights-gear-photos"
  lights_gear_photos_region  = "us-west-1"
  lights_gear_photos_prefix  = "gear-photos/"
  lights_gear_photos_archive = "lights-gear-photos-archive-${local.constellation_account_id}"
  # A version that stopped being current (a deletion's delete marker, or an administrator's overwrite) is removed after
  # this many days: inside the 30 days a deletion request is promised in (23 days of undo first), and long enough to put
  # back a mistaken delete.
  lights_gear_photos_noncurrent_days = 5
  # Lights is a small family app: a person attaching five photos to each of 30 parts is about 150 in an hour. 200 an
  # hour is above any real use and alerts on an unnoticed runaway (a retry loop, a leaked key) at roughly $0.20 of
  # picture calls an hour. A notification, not a cap: the Worker's own 50 a day per account is the cap. The Worker's
  # limits.ts names the same number (spendAlarmPerHour).
  lights_gear_photos_hourly_alarm = 200

  # One user per Worker. The staging container is the photo reader's (lights-vision.tf), which the loader reads.
  lights_gear_photos_workers = {
    stage = { user = "lights-photos-worker-stage", worker = "lights-stage", container = "workers-stage/lights/terraform" }
  }

  # Who may remove a version, change the archive's versioning, lifecycle or policy, or delete it: administration of the
  # constellation account as this repository reaches it.
  lights_gear_photos_archive_admins = [
    "arn:aws:iam::${local.constellation_account_id}:role/OrganizationAccountAccessRole",
  ]

  # What lights-vision.tf merges into the staging Worker's container.
  lights_gear_photos_stage_secrets = {
    LIGHTS_PHOTOS_AWS_ACCESS_KEY_ID     = aws_iam_access_key.lights_gear_photos_worker["stage"].id
    LIGHTS_PHOTOS_AWS_SECRET_ACCESS_KEY = aws_iam_access_key.lights_gear_photos_worker["stage"].secret
    LIGHTS_PHOTOS_REGION                = local.lights_gear_photos_region
    LIGHTS_PHOTOS_ARCHIVE               = aws_s3_bucket.lights_gear_photos_archive.bucket
  }
}

# ------------------------------------------------------------------------------------------------ primary: R2
resource "cloudflare_r2_bucket" "lights_gear_photos" {
  account_id    = var.cloudflare_account_id
  name          = local.lights_gear_photos_bucket
  location      = "wnam"
  storage_class = "Standard"

  # People's photos; never destroyed by a plan.
  lifecycle {
    prevent_destroy = true
  }
}

# No public bucket domain: the Worker is the only way in, and it serves a photo only to its own account.
resource "cloudflare_r2_managed_domain" "lights_gear_photos" {
  account_id  = var.cloudflare_account_id
  bucket_name = cloudflare_r2_bucket.lights_gear_photos.name
  enabled     = false
}

# ------------------------------------------------------------------------------------------------ second copy: S3
resource "aws_s3_bucket" "lights_gear_photos_archive" {
  provider = aws.constellation
  bucket   = local.lights_gear_photos_archive
  tags     = { Name = "lights-gear-photos-archive", Project = "constellation-lights", Managed = "ejc3/aws" }
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_versioning" "lights_gear_photos_archive" {
  provider = aws.constellation
  bucket   = aws_s3_bucket.lights_gear_photos_archive.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_public_access_block" "lights_gear_photos_archive" {
  provider                = aws.constellation
  bucket                  = aws_s3_bucket.lights_gear_photos_archive.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "lights_gear_photos_archive" {
  provider = aws.constellation
  bucket   = aws_s3_bucket.lights_gear_photos_archive.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_ownership_controls" "lights_gear_photos_archive" {
  provider = aws.constellation
  bucket   = aws_s3_bucket.lights_gear_photos_archive.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

# The only expiry: versions that are no longer current (what a deletion leaves), after a few days, and the delete
# markers left alone once those are gone. A current photo never expires.
resource "aws_s3_bucket_lifecycle_configuration" "lights_gear_photos_archive" {
  provider = aws.constellation
  bucket   = aws_s3_bucket.lights_gear_photos_archive.id

  rule {
    id     = "deleted-photos-leave-within-the-deletion-window"
    status = "Enabled"
    filter {
      prefix = local.lights_gear_photos_prefix
    }
    noncurrent_version_expiration {
      noncurrent_days = local.lights_gear_photos_noncurrent_days
    }
    expiration {
      expired_object_delete_marker = true
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }

  depends_on = [aws_s3_bucket_versioning.lights_gear_photos_archive]

  lifecycle {
    # 23 days of undo, then the deletion; the lifecycle runs within about a day of a version becoming eligible.
    precondition {
      condition     = local.lights_gear_photos_noncurrent_days >= 1 && 23 + local.lights_gear_photos_noncurrent_days + 2 <= 30
      error_message = "A deleted photo must leave the archive within the 30 days a deletion request is promised in (lights-gear-photos.tf)."
    }
  }
}

resource "aws_s3_bucket_policy" "lights_gear_photos_archive" {
  provider = aws.constellation
  bucket   = aws_s3_bucket.lights_gear_photos_archive.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.lights_gear_photos_archive.arn, "${aws_s3_bucket.lights_gear_photos_archive.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        # Delete protection: a version leaves only by the lifecycle above, by administration, or by the erasure job for
        # an account that asked to be deleted (lights-erasure.tf).
        Sid       = "OnlyAdministrationAndTheErasureJobRemoveVersions"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:DeleteObjectVersion"
        Resource  = "${aws_s3_bucket.lights_gear_photos_archive.arn}/*"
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
        Resource  = [aws_s3_bucket.lights_gear_photos_archive.arn, "${aws_s3_bucket.lights_gear_photos_archive.arn}/*"]
        Condition = { ArnNotLike = { "aws:PrincipalArn" = local.lights_gear_photos_archive_admins } }
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.lights_gear_photos_archive]
}

# ------------------------------------------------------------------------------------------------ the Worker's key
data "aws_iam_policy_document" "lights_gear_photos_worker" {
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
    sid       = "KeepTheSecondCopy"
    actions   = ["s3:PutObject", "s3:DeleteObject"]
    resources = ["${aws_s3_bucket.lights_gear_photos_archive.arn}/${local.lights_gear_photos_prefix}*"]
  }
}

resource "aws_iam_user" "lights_gear_photos_worker" {
  provider = aws.constellation
  for_each = local.lights_gear_photos_workers
  name     = each.value.user
  tags     = { Name = each.value.user, Project = "constellation-lights", Managed = "ejc3/aws" }
}

resource "aws_iam_user_policy" "lights_gear_photos_worker" {
  provider = aws.constellation
  for_each = local.lights_gear_photos_workers
  name     = "gear-photos"
  user     = aws_iam_user.lights_gear_photos_worker[each.key].name
  policy   = data.aws_iam_policy_document.lights_gear_photos_worker.json
}

resource "aws_iam_access_key" "lights_gear_photos_worker" {
  provider = aws.constellation
  for_each = local.lights_gear_photos_workers
  user     = aws_iam_user.lights_gear_photos_worker[each.key].name

  lifecycle {
    # Staging's key only in staging's container (the merge in lights-vision.tf); production gets its own.
    precondition {
      condition     = startswith(each.value.container, each.key == "prod" ? "workers-prod/" : "workers-stage/") && endswith(each.value.worker, "-${each.key}")
      error_message = "A gear-photos key must go only to its own environment's container (lights-gear-photos.tf)."
    }
  }
}

# ------------------------------------------------------------------------------------------------ spend alarm
# constellation infra/aws budget.tf owns the topic and lets this account's CloudWatch alarms publish to it; looked up by
# name, as dolphin-alerts.tf looks up the Dolphin account's.
data "aws_sns_topic" "constellation_alerts" {
  provider = aws.constellation
  name     = "constellation-alerts"
}

# A runaway loop or a leaked key shows up as an hour of far more picture checks than a family makes. Lights is the
# constellation account's only Rekognition caller, so the account's metric is Lights'.
resource "aws_cloudwatch_metric_alarm" "lights_gear_photos_moderation_volume" {
  provider            = aws.constellation
  alarm_name          = "lights-gear-photos-moderation-volume"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  threshold           = local.lights_gear_photos_hourly_alarm
  alarm_description   = "More than ${local.lights_gear_photos_hourly_alarm} Rekognition DetectModerationLabels calls in an hour (about $1 per 1,000): a loop in the Lights site or a leaked key (ejc3/aws lights-gear-photos.tf)"
  alarm_actions       = [data.aws_sns_topic.constellation_alerts.arn]
  treat_missing_data  = "notBreaching"
  namespace           = "AWS/Rekognition"
  metric_name         = "SuccessfulRequestCount"
  dimensions          = { Operation = "DetectModerationLabels" }
  statistic           = "Sum"
  period              = 3600

  lifecycle {
    precondition {
      condition     = var.aws_region == local.lights_gear_photos_region
      error_message = "The alarm is made in the aws.constellation provider's region, which must be Rekognition's (lights-gear-photos.tf)."
    }
  }
}

output "lights_gear_photos" {
  description = "Where Lights keeps photos of gear: the R2 bucket, the archive bucket and its account's region, and the Workers' containers."
  value = {
    bucket     = cloudflare_r2_bucket.lights_gear_photos.name
    archive    = aws_s3_bucket.lights_gear_photos_archive.bucket
    region     = local.lights_gear_photos_region
    containers = { for env, w in local.lights_gear_photos_workers : w.worker => w.container }
  }
}
