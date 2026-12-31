# lights-erasure.tf
#
# Delete My Data in Lights leaves nothing in the S3 archives by day 30 (#1440; dolphin-labs docs/lights/LIGHTS.md, "Erasing
# the archives"). The archives (lights-gear-photos.tf, lights-own-shows.tf, lights-prod-archives.tf) are versioned, and the site's own key can only
# mark an object deleted. A lifecycle rule removes what is marked, but AWS promises no day for it, and a copy the site lost
# track of was never marked. So:
#
#   ledger     S3 bucket lights-erasures-<site>-<account id>, in the CONSTELLATION account beside the archives, versioned.
#              When a deletion's undo is over, the site writes one record there: which prefixes (one account's photos, one
#              house's sequences each), when it was asked for, when it is due. Created once and never replaced (the
#              bucket's policy), and signed with a key that is not the site's AWS key.
#   job        Lambda lights-erasure-<site>, every 6 hours, with an identity of its own: the only one besides administration
#              that may delete a version in the archives. It believes only a signed record, waits 3 days after the commit,
#              removes every version under exactly the prefixes named, lists again to see that nothing is left, and keeps a
#              note (a random id and two times) under verified/. More than 25 records at once stops it before it removes
#              anything. The day before the deadline it removes the record itself.
#   alarms     to constellation-alerts: anything left two days before a deadline, a deletion the site never recorded, an
#              object in the ledger the site did not sign (treat it as a leaked key), the 25-record stop, a failed run, no
#              run, and a site that does not say what it still owes.
#
# The split is the point: a leaked site key can still mark objects deleted, and can destroy no version; the job can destroy
# versions, and only for a record that key cannot forge. The signing key sits in the Worker's container with its other
# secrets, so whoever controls the whole Worker could forge one: the 3 days and the 25 give time to see it.
#
# Production's half is also guarded from the constellation account's own administrator (lights-prod-guard.tf). Staging's is not.
#
# The code is lights-erasure/index.mjs, built in dolphin-labs (apps/lights/erasure, `pnpm --filter @lights/erasure bundle`)
# at commit c5b8d5161b92, and changes only by a pull request here: no CI role may update it, since whoever can change it can
# empty the archives. scripts/test-lights-erasure.py holds the file to its sha256. To check it against the source, build that
# commit and take the sha256 of apps/lights/erasure/dist/index.mjs (the script prints the zip's, which isn't this one).
#
# That build also removes the records of whose a deleted sign-in was, once ERASURE_CLAIMS_BUCKET names their bucket. A site gets
# both when lights-owners.tf turns it on. Until then it keeps the build before (lights-erasure/before-claims/index.mjs, commit
# c912ccd16029, on the branch lights-erasure-production-build), which refuses a record that names claims. Take that one out with production's switch.
#
# With accounts on, a deletion is two records, so the stop at 25 comes at about 12 deletions in one run. It stays at 25: nobody
# has accounts yet, and a stop removes nothing and alarms. Look at it again before production's accounts are turned on.
#
# To stop it at once: aws_scheduler_schedule.lights_erasure state = "DISABLED". To look and remove nothing: dry_run = true.
#
# ORDER (staging, then production by an entry of its own in local.lights_erasure_sites, never sharing anything):
#   1. Apply this with dry_run = true. Then scripts/workers-stage-secrets.sh lights, after a site deploy has finished: the
#      site before dolphin-labs' erasure change ignores the two new secrets.
#   2. Merge dolphin-labs' erasure change; it deploys staging. /api/health must say erasures: ledger on, owed 0. (Merged
#      before step 1, staging refuses new photos and sequences until the secrets come; nothing is lost.)
#   3. The one-time check for copies left by deletions carried out before this, and the proof on staging: dolphin-labs
#      docs/lights/LIGHTS.md, "Erasing the archives".
#   4. Staging: dry_run = false.
#   5. Production: its entry comes with its archives (lights-prod-archives.tf), dry_run = true. After the apply and a site
#      deploy, scripts/workers-prod-secrets.sh lights. /api/health must say photos, sequences and the ledger are on, owed 0.
#      Run the loader within six hours of the apply: until then the site says nothing of what it owes, and the second run
#      alarms (lights-erasure-prod-unread). lights-erasure-prod-not-run alarms at creation and clears after the first run.
#      Then dry_run = false, after staging's steps 3 and 4 and before Lights is public: while it only looks, no version is
#      removed.
#
# Changing the signing key: only while no record is in erasures/ and /api/health says owed: 0 (the job believes one public
# key). terraform apply -replace='tls_private_key.lights_erasure["<stage or prod>"]', then that site's loader.
#
# Spend: cents a month.
locals {
  lights_erasure_sites = {
    stage = {
      site    = "staging"
      photos  = aws_s3_bucket.lights_gear_photos_archive
      own     = aws_s3_bucket.lights_own_shows_archive
      user    = aws_iam_user.lights_gear_photos_worker["stage"].name
      health  = "https://${local.lights_stage_hostname}/api/health"
      dry_run = false
    }
    prod = {
      site    = "production"
      photos  = aws_s3_bucket.lights_prod_archives["gear-photos"]
      own     = aws_s3_bucket.lights_prod_archives["own-shows"]
      user    = aws_iam_user.lights_prod_archives.name
      health  = "https://${local.lights_prod_hostname}/api/health"
      dry_run = false
    }
  }
  lights_erasure_name = { for k, s in local.lights_erasure_sites : k => "lights-erasure-${k}" }

  # The reviewed builds, and which one each site runs.
  lights_erasure_builds = {
    claims = { file = "lights-erasure/index.mjs", sha256 = "efb7a29fe99695a1d04a842d7afd96d616f188f9193d3727566560271ef7b390" }
    before = { file = "lights-erasure/before-claims/index.mjs", sha256 = "871d8f7ba1900d5d373f0d216fe96352e77d0e549115976c6a11a3ea2728555b" }
  }
  lights_erasure_build = { for k, s in local.lights_erasure_sites : k => contains(keys(local.lights_owners_sites), k) ? "claims" : "before" }

  # What each site's own container gets: the ledger's name, and the key its records are signed with (PKCS#8 in base64: the
  # PEM's own body). lights-vision.tf merges staging's, lights-prod.tf production's.
  lights_erasure_secrets = {
    for k, key in tls_private_key.lights_erasure : k => {
      LIGHTS_ERASURE_LEDGER      = aws_s3_bucket.lights_erasure[k].bucket
      LIGHTS_ERASURE_SIGNING_KEY = replace(replace(key.private_key_pem_pkcs8, "/-----[A-Z ]+-----/", ""), "/\\s/", "")
    }
  }

  # The public half as the job reads it: the raw 32 bytes in base64. An Ed25519 public key in PEM is a fixed 12-byte header
  # (16 characters of base64) and those 32 bytes.
  lights_erasure_public_key = {
    for k, key in tls_private_key.lights_erasure :
    k => substr(replace(replace(key.public_key_pem, "/-----[A-Z ]+-----/", ""), "/\\s/", ""), 16, 44)
  }

  # Each: the metric, when it alarms, and what it means. All in LightsErasure, by Site.
  lights_erasure_alarms = {
    late    = { metric = "Late", statistic = "Maximum", op = "GreaterThanOrEqualToThreshold", threshold = 1, period = 21600, periods = 1, missing = "notBreaching", says = "something of a deleted account is still in an archive with two days or less to go" }
    never   = { metric = "OwedLate", statistic = "Maximum", op = "GreaterThanOrEqualToThreshold", threshold = 1, period = 21600, periods = 1, missing = "notBreaching", says = "a deletion is over a day past its undo and the site has written no record of it" }
    refused = { metric = "Refused", statistic = "Maximum", op = "GreaterThanOrEqualToThreshold", threshold = 1, period = 21600, periods = 1, missing = "notBreaching", says = "the ledger holds an object the site did not sign: treat it as a leaked key" }
    braked  = { metric = "Braked", statistic = "Maximum", op = "GreaterThanOrEqualToThreshold", threshold = 1, period = 21600, periods = 1, missing = "notBreaching", says = "more than 25 deletions at once: nothing was removed, look before raising the limit" }
    unread  = { metric = "SiteUnread", statistic = "Minimum", op = "GreaterThanOrEqualToThreshold", threshold = 1, period = 21600, periods = 2, missing = "notBreaching", says = "the site has not said for 12 hours what it still owes, so a deletion it never recorded would go unseen" }
    not-run = { metric = "Runs", statistic = "Sum", op = "LessThanThreshold", threshold = 1, period = 43200, periods = 1, missing = "breaching", says = "no run in 12 hours" }
  }
}

# ------------------------------------------------------------------------------------------------ the ledger
resource "aws_s3_bucket" "lights_erasure" {
  provider   = aws.constellation
  for_each   = local.lights_erasure_sites
  bucket     = "lights-erasures-${each.key}-${local.constellation_account_id}"
  tags       = { Name = "lights-erasures-${each.key}", Project = "dolphin-labs-lights", Managed = "ejc3/aws" }
  depends_on = [aws_organizations_policy_attachment.lights_prod_guard] # guarded before it is made (lights-prod-guard.tf)
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_versioning" "lights_erasure" {
  provider = aws.constellation
  for_each = local.lights_erasure_sites
  bucket   = aws_s3_bucket.lights_erasure[each.key].id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_public_access_block" "lights_erasure" {
  provider                = aws.constellation
  for_each                = local.lights_erasure_sites
  bucket                  = aws_s3_bucket.lights_erasure[each.key].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "lights_erasure" {
  provider = aws.constellation
  for_each = local.lights_erasure_sites
  bucket   = aws_s3_bucket.lights_erasure[each.key].id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_ownership_controls" "lights_erasure" {
  provider = aws.constellation
  for_each = local.lights_erasure_sites
  bucket   = aws_s3_bucket.lights_erasure[each.key].id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

# A record never expires by a rule: it goes only once the job has seen its data gone.
resource "aws_s3_bucket_lifecycle_configuration" "lights_erasure" {
  provider = aws.constellation
  for_each = local.lights_erasure_sites
  bucket   = aws_s3_bucket.lights_erasure[each.key].id

  rule {
    id     = "the-notes-are-kept-400-days"
    status = "Enabled"
    filter {
      prefix = "verified/"
    }
    expiration {
      days = 400
    }
  }

  rule {
    id     = "what-is-no-longer-current-leaves"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }

  depends_on = [aws_s3_bucket_versioning.lights_erasure]
}

resource "aws_s3_bucket_policy" "lights_erasure" {
  provider = aws.constellation
  for_each = local.lights_erasure_sites
  bucket   = aws_s3_bucket.lights_erasure[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.lights_erasure[each.key].arn, "${aws_s3_bucket.lights_erasure[each.key].arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        # Both writers send If-None-Match: *, so nothing written is ever replaced.
        Sid       = "RecordsAreCreatedOnceAndNeverReplaced"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${aws_s3_bucket.lights_erasure[each.key].arn}/*"
        Condition = { Null = { "s3:if-none-match" = "true" } }
      },
      {
        Sid       = "OnlyTheJobAndAdministrationDelete"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource  = "${aws_s3_bucket.lights_erasure[each.key].arn}/*"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.lights_gear_photos_archive_admins, [aws_iam_role.lights_erasure[each.key].arn]) } }
      },
      {
        Sid       = "OnlyAdministrationChangesTheRules"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:PutBucketVersioning", "s3:PutLifecycleConfiguration", "s3:PutBucketPolicy", "s3:DeleteBucketPolicy", "s3:DeleteBucket"]
        Resource  = aws_s3_bucket.lights_erasure[each.key].arn
        Condition = { ArnNotLike = { "aws:PrincipalArn" = local.lights_gear_photos_archive_admins } }
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.lights_erasure]
}

# ------------------------------------------------------------------------------------------------ the site's side
resource "tls_private_key" "lights_erasure" {
  for_each  = local.lights_erasure_sites
  algorithm = "ED25519"
}

# What the site's key gains: see one account's photos or one house's sequences in the archives (never the list of whose
# there are: the prefix must name one and end in a slash), and add a record. No versions, no reads, no deletes here.
resource "aws_iam_user_policy" "lights_erasure_worker" {
  provider = aws.constellation
  for_each = local.lights_erasure_sites
  name     = "erasures"
  user     = each.value.user
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "ListOneAccountsPhotos"
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = each.value.photos.arn
        Condition = { StringLike = { "s3:prefix" = "${local.lights_gear_photos_prefix}?*/" } }
      },
      {
        Sid       = "ListOneHousesSequences"
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = each.value.own.arn
        Condition = { StringLike = { "s3:prefix" = "${local.lights_own_shows_prefix}?*/" } }
      },
      {
        Sid      = "AddAnErasureRecord"
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "${aws_s3_bucket.lights_erasure[each.key].arn}/erasures/*"
      },
    ]
  })
}

# ------------------------------------------------------------------------------------------------ the job
resource "aws_iam_role" "lights_erasure" {
  provider = aws.constellation
  for_each = local.lights_erasure_sites
  name     = local.lights_erasure_name[each.key]
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags       = { Name = local.lights_erasure_name[each.key], Project = "dolphin-labs-lights", Managed = "ejc3/aws" }
  depends_on = [aws_organizations_policy_attachment.lights_prod_guard] # guarded before it is made (lights-prod-guard.tf)
}

# It can read no photo and no sequence, and write to neither archive.
resource "aws_iam_role_policy" "lights_erasure" {
  provider = aws.constellation
  for_each = local.lights_erasure_sites
  name     = "erase"
  role     = aws_iam_role.lights_erasure[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "ListOneAccountsPhotoVersions"
        Effect    = "Allow"
        Action    = "s3:ListBucketVersions"
        Resource  = each.value.photos.arn
        Condition = { StringLike = { "s3:prefix" = "${local.lights_gear_photos_prefix}?*/" } }
      },
      {
        Sid       = "ListOneHousesSequenceVersions"
        Effect    = "Allow"
        Action    = "s3:ListBucketVersions"
        Resource  = each.value.own.arn
        Condition = { StringLike = { "s3:prefix" = "${local.lights_own_shows_prefix}?*/" } }
      },
      {
        Sid    = "RemoveVersionsOfPhotosAndSequences"
        Effect = "Allow"
        Action = "s3:DeleteObjectVersion"
        Resource = [
          "${each.value.photos.arn}/${local.lights_gear_photos_prefix}*",
          "${each.value.own.arn}/${local.lights_own_shows_prefix}*",
        ]
      },
      {
        Sid       = "ListTheRecords"
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = aws_s3_bucket.lights_erasure[each.key].arn
        Condition = { StringEquals = { "s3:prefix" = "erasures/" } }
      },
      {
        Sid       = "ListARecordsVersions"
        Effect    = "Allow"
        Action    = "s3:ListBucketVersions"
        Resource  = aws_s3_bucket.lights_erasure[each.key].arn
        Condition = { StringLike = { "s3:prefix" = "erasures/*" } }
      },
      {
        Sid      = "ReadARecordAndRemoveItWhenDone"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:DeleteObjectVersion"]
        Resource = "${aws_s3_bucket.lights_erasure[each.key].arn}/erasures/*"
      },
      {
        Sid      = "NoteWhatWasVerified"
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "${aws_s3_bucket.lights_erasure[each.key].arn}/verified/*"
      },
      {
        Sid      = "ReadItsOwnAccessToken"
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = aws_secretsmanager_secret.lights_erasure_access[each.key].arn
      },
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.lights_erasure[each.key].arn}:*"
      },
    ]
  })
}

# Ids, counts and times, never whose: kept as long as the notes.
resource "aws_cloudwatch_log_group" "lights_erasure" {
  provider          = aws.constellation
  for_each          = local.lights_erasure_sites
  name              = "/aws/lambda/${local.lights_erasure_name[each.key]}"
  retention_in_days = 400
  depends_on        = [aws_organizations_policy_attachment.lights_prod_guard] # guarded before it is made (lights-prod-guard.tf)
}

data "archive_file" "lights_erasure" {
  for_each         = local.lights_erasure_builds
  type             = "zip"
  output_file_mode = "0664"
  source_file      = "${path.module}/${each.value.file}"
  output_path      = each.key == "before" ? "${path.module}/.terraform/lights-erasure.zip" : "${path.module}/.terraform/lights-erasure-${each.key}.zip"
}

resource "aws_lambda_function" "lights_erasure" {
  provider         = aws.constellation
  for_each         = local.lights_erasure_sites
  function_name    = local.lights_erasure_name[each.key]
  description      = "Lights: removes every version a person's deletion covers from the photo and sequence archives, and verifies it, by the site's signed records"
  role             = aws_iam_role.lights_erasure[each.key].arn
  handler          = "index.handler"
  runtime          = "nodejs22.x"
  architectures    = ["arm64"]
  memory_size      = 256
  timeout          = 900
  filename         = data.archive_file.lights_erasure[local.lights_erasure_build[each.key]].output_path
  source_code_hash = data.archive_file.lights_erasure[local.lights_erasure_build[each.key]].output_base64sha256

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.lights_erasure[each.key].name
  }

  environment {
    variables = merge({
      ERASURE_SITE             = each.value.site
      ERASURE_REGION           = local.lights_gear_photos_region
      ERASURE_LEDGER           = aws_s3_bucket.lights_erasure[each.key].bucket
      ERASURE_PHOTOS_ARCHIVE   = each.value.photos.bucket
      ERASURE_OWN_ARCHIVE      = each.value.own.bucket
      ERASURE_PUBLIC_KEY       = local.lights_erasure_public_key[each.key]
      ERASURE_HEALTH_URL       = each.value.health
      ERASURE_ACCESS_SECRET_ID = aws_secretsmanager_secret.lights_erasure_access[each.key].arn
      # Said outright: without a 1 or a 0 the job refuses to run.
      ERASURE_DRY_RUN = each.value.dry_run ? "1" : "0"
      }, {
      # The records of whose a deleted sign-in was (lights-owners.tf).
      for k, bucket in local.lights_owners_sites : "ERASURE_CLAIMS_BUCKET" => bucket if k == each.key
    })
  }

  tags = { Name = local.lights_erasure_name[each.key], Project = "dolphin-labs-lights", Managed = "ejc3/aws" }

  lifecycle {
    precondition {
      condition     = alltrue([for b in local.lights_erasure_builds : filesha256("${path.module}/${b.file}") == b.sha256])
      error_message = "A build of the erasure job is not the reviewed one: change its sha256 with it (lights-erasure.tf)."
    }
    precondition {
      condition     = can(regex("^[A-Za-z0-9+/]{43}=$", local.lights_erasure_public_key[each.key]))
      error_message = "The erasure key's public half did not come out as 32 bytes in base64 (lights-erasure.tf)."
    }
  }

  depends_on = [aws_iam_role_policy.lights_erasure, aws_iam_role_policy.lights_owners_job]
}

# The next run, six hours on, is the retry.
resource "aws_lambda_function_event_invoke_config" "lights_erasure" {
  provider                     = aws.constellation
  for_each                     = local.lights_erasure_sites
  function_name                = aws_lambda_function.lights_erasure[each.key].function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 3600
}

resource "aws_iam_role" "lights_erasure_scheduler" {
  provider = aws.constellation
  for_each = local.lights_erasure_sites
  name     = "${local.lights_erasure_name[each.key]}-scheduler"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = local.constellation_account_id } }
    }]
  })
  tags       = { Name = "${local.lights_erasure_name[each.key]}-scheduler", Project = "dolphin-labs-lights", Managed = "ejc3/aws" }
  depends_on = [aws_organizations_policy_attachment.lights_prod_guard] # guarded before it is made (lights-prod-guard.tf)
}

resource "aws_iam_role_policy" "lights_erasure_scheduler" {
  provider = aws.constellation
  for_each = local.lights_erasure_sites
  name     = "invoke"
  role     = aws_iam_role.lights_erasure_scheduler[each.key].id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "lambda:InvokeFunction", Resource = aws_lambda_function.lights_erasure[each.key].arn }]
  })
}

resource "aws_scheduler_schedule" "lights_erasure" {
  provider            = aws.constellation
  for_each            = local.lights_erasure_sites
  name                = local.lights_erasure_name[each.key]
  group_name          = "default"
  state               = "ENABLED"
  schedule_expression = "rate(6 hours)"

  flexible_time_window { mode = "OFF" }

  target {
    arn      = aws_lambda_function.lights_erasure[each.key].arn
    role_arn = aws_iam_role.lights_erasure_scheduler[each.key].arn

    retry_policy {
      maximum_retry_attempts       = 0
      maximum_event_age_in_seconds = 3600
    }
  }

  # The first run may come at once: it needs leave to start the job, and the job its token.
  depends_on = [aws_iam_role_policy.lights_erasure_scheduler, aws_secretsmanager_secret_version.lights_erasure_access]
}

# ------------------------------------------------------------------------------------------------ asking the site what it owes
# /api/health is behind Access. The job has a token of its own, read from a secret only it and administration can read, on
# the site's host application (constellation-stage-smoke.tf, lights-prod.tf). Not a path application for /api/health alone: that answer
# checks its own token's audience (accessCheck), which is the host application's.
resource "cloudflare_zero_trust_access_service_token" "lights_erasure" {
  for_each   = local.lights_erasure_sites
  account_id = var.cloudflare_account_id
  name       = local.lights_erasure_name[each.key]
  duration   = "8760h"
}

resource "cloudflare_zero_trust_access_policy" "lights_erasure" {
  for_each         = local.lights_erasure_sites
  account_id       = var.cloudflare_account_id
  name             = "Lights ${each.value.site}: the erasure job"
  decision         = "non_identity"
  session_duration = "24h"
  include          = [{ service_token = { token_id = cloudflare_zero_trust_access_service_token.lights_erasure[each.key].id } }]
}

resource "aws_secretsmanager_secret" "lights_erasure_access" {
  provider    = aws.constellation
  for_each    = local.lights_erasure_sites
  name        = "${local.lights_erasure_name[each.key]}/access"
  description = "Cloudflare Access service token the Lights erasure job asks /api/health with (ejc3/aws lights-erasure.tf)"
  tags        = { Project = "dolphin-labs-lights", Managed = "ejc3/aws" }
  depends_on  = [aws_organizations_policy_attachment.lights_prod_guard] # guarded before it is made (lights-prod-guard.tf)
}

# Its own policy, on both sites. Staging's holds against the account's everyday roles, not against its administrator, who
# could take it away; production's cannot be taken away from inside the account (lights-prod-guard.tf).
resource "aws_secretsmanager_secret_policy" "lights_erasure_access" {
  provider   = aws.constellation
  for_each   = local.lights_erasure_sites
  secret_arn = aws_secretsmanager_secret.lights_erasure_access[each.key].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationAndThisSitesJobRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]
      Resource  = aws_secretsmanager_secret.lights_erasure_access[each.key].arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.lights_gear_photos_archive_admins, [aws_iam_role.lights_erasure[each.key].arn]) } }
    }]
  })
  block_public_policy = true
}

resource "aws_secretsmanager_secret_version" "lights_erasure_access" {
  provider  = aws.constellation
  for_each  = local.lights_erasure_sites
  secret_id = aws_secretsmanager_secret.lights_erasure_access[each.key].id
  secret_string = jsonencode({
    client_id     = cloudflare_zero_trust_access_service_token.lights_erasure[each.key].client_id
    client_secret = cloudflare_zero_trust_access_service_token.lights_erasure[each.key].client_secret
  })
  depends_on = [aws_secretsmanager_secret_policy.lights_erasure_access]
}

# ------------------------------------------------------------------------------------------------ alarms
resource "aws_cloudwatch_metric_alarm" "lights_erasure" {
  provider = aws.constellation
  for_each = merge([for k, s in local.lights_erasure_sites : { for a, v in local.lights_erasure_alarms : "${k}-${a}" => merge(v, { key = k, site = s.site }) }]...)

  alarm_name          = "lights-erasure-${each.key}"
  alarm_description   = "Lights ${each.value.site} deletions: ${each.value.says} (ejc3/aws lights-erasure.tf)"
  namespace           = "LightsErasure"
  metric_name         = each.value.metric
  dimensions          = { Site = each.value.site }
  statistic           = each.value.statistic
  comparison_operator = each.value.op
  threshold           = each.value.threshold
  period              = each.value.period
  evaluation_periods  = each.value.periods
  treat_missing_data  = each.value.missing
  alarm_actions       = [data.aws_sns_topic.constellation_alerts.arn]
  depends_on          = [aws_organizations_policy_attachment.lights_prod_guard] # guarded before it is made (lights-prod-guard.tf)
}

resource "aws_cloudwatch_metric_alarm" "lights_erasure_errors" {
  provider            = aws.constellation
  for_each            = local.lights_erasure_sites
  alarm_name          = "${local.lights_erasure_name[each.key]}-errors"
  alarm_description   = "Lights ${each.value.site} deletions: a run of the erasure job failed (ejc3/aws lights-erasure.tf)"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.lights_erasure[each.key].function_name }
  statistic           = "Sum"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  period              = 21600
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = [data.aws_sns_topic.constellation_alerts.arn]
  depends_on          = [aws_organizations_policy_attachment.lights_prod_guard] # guarded before it is made (lights-prod-guard.tf)
}

output "lights_erasure" {
  description = "The Lights erasure job by site: its function, its ledger, and whether it only looks."
  value       = { for k, s in local.lights_erasure_sites : k => { function = local.lights_erasure_name[k], ledger = aws_s3_bucket.lights_erasure[k].bucket, dry_run = s.dry_run } }
}
