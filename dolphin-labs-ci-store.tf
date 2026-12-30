# dolphin-labs-ci-store.tf
#
# What dolphin-labs' CI makes once on main and its jobs take instead of making again, beside the Linux runners in
# us-east-2 (ohio.tf, runner-app.tf):
#
#   vm/      warm VMs of main, or warm files of it, that test jobs start from (dolphin-labs#13147). Gone after 3 days.
#   build/   Buck2 build results, kept by Buck2's own action digest (dolphin-labs#13187). Gone after 7 days.
#
# In this account because the runners are here: the Dolphin account may not use us-east-2 (dolphin-region-scp.tf), which
# stays so.
#
# WHO WRITES. What lies here is code that other jobs run. So each prefix has one writer: one workflow file on main of
# dolphin-labs-hq/dolphin-labs, by GitHub OIDC, with no key anywhere. The bucket's policy refuses every other principal's
# writes, and changes to the bucket, but administration's, whatever its own policies say. It refuses each writer the
# other's prefix.
# WHO READS. dolphin-labs' app runners, by their instance role: so any code a job there runs, a pull request's and its
# dependencies' included. dolphin-films and dolphin-maps share those hosts (GITHUB-RUNNERS.md, "Dolphin organization Linux
# pool"), as any repository added to that pool would, so their jobs can read it when GitHub gives them one. No job of
# another owner can. Nothing secret may be put here.
#
# THREE RULES FOR THE WRITING WORKFLOWS, which nothing here can hold them to: never a pull_request_target trigger or any
# other way to check out a branch that is not main (such a run carries main's identity); no artifact or cache that a pull
# request could have written; and nothing in the job but the build, since any step of it could take the role.
#
# COST, a month, us-east-2 (S3 Standard $0.023 a GB, $0.005 per 1,000 writes and lists, $0.0004 per 1,000 reads; reads
# from the same region pay no transfer). S3 removes an object at the midnight UTC after its days, so 3 days are at most 4.
#   vm/: 13.8 GB a full snapshot, up to 4 days: $1.27 for each made a day, and $0.13 for its upload in 16 MiB parts.
#   build/: about 26 writes a day of at most 1 GB, up to 8 days: 208 GB, $4.80. Its reads, $0.20.
#   Reading snapshots: 500 jobs a day, 900 ranges each: $5.50. Request metrics $4.80, alarms $0.60.
#   Five snapshots a day come to about $23, 14 to $35, 24 to $50. The two alarms ring at $23 of storage and at $0.50 of
#   requests a day ($15 a month), so with both at their line the whole is under $45.
#   NOT IN IT: transfer out of us-east-2, which neither alarm sees, as S3's metrics cannot tell it from free reads. vm/ is
#   given only to hosts in Ohio for that reason (below). What is left is build/ read from us-west-1, $0.02 a GB, and
#   somebody copying the store out on purpose, $0.09 a GB.

locals {
  dolphin_labs_ci_store_repo = "dolphin-labs-hq/dolphin-labs"
  # Each prefix: the one workflow file on main that writes it, and how many days what it writes is kept.
  dolphin_labs_ci_store = {
    vm    = { workflow = "vm-snapshot.yml", days = 3, issue = "dolphin-labs#13147" }
    build = { workflow = "build-results.yml", days = 7, issue = "dolphin-labs#13187" }
  }
}

resource "aws_s3_bucket" "dolphin_labs_ci_store" {
  provider = aws.ohio
  bucket   = "dolphin-labs-ci-store-${data.aws_caller_identity.current.account_id}"
  tags     = { Name = "dolphin-labs-ci-store", Project = "dolphin-labs" }
}

resource "aws_s3_bucket_public_access_block" "dolphin_labs_ci_store" {
  provider                = aws.ohio
  bucket                  = aws_s3_bucket.dolphin_labs_ci_store.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "dolphin_labs_ci_store" {
  provider = aws.ohio
  bucket   = aws_s3_bucket.dolphin_labs_ci_store.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "dolphin_labs_ci_store" {
  provider = aws.ohio
  bucket   = aws_s3_bucket.dolphin_labs_ci_store.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "dolphin_labs_ci_store" {
  provider = aws.ohio
  bucket   = aws_s3_bucket.dolphin_labs_ci_store.id

  dynamic "rule" {
    for_each = local.dolphin_labs_ci_store
    content {
      id     = "expire-${rule.key}"
      status = "Enabled"
      filter {
        prefix = "${rule.key}/"
      }
      expiration {
        days = rule.value.days
      }
    }
  }

  rule {
    id     = "unfinished-uploads"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

resource "aws_s3_bucket_policy" "dolphin_labs_ci_store" {
  provider = aws.ohio
  bucket   = aws_s3_bucket.dolphin_labs_ci_store.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        {
          Sid       = "TlsOnly"
          Effect    = "Deny"
          Principal = "*"
          Action    = "s3:*"
          Resource  = [aws_s3_bucket.dolphin_labs_ci_store.arn, "${aws_s3_bucket.dolphin_labs_ci_store.arn}/*"]
          Condition = { Bool = { "aws:SecureTransport" = "false" } }
        },
        {
          Sid       = "OnlyTheWritersAndAdministrationWrite"
          Effect    = "Deny"
          Principal = "*"
          Action    = ["s3:PutObject*", "s3:DeleteObject*", "s3:Replicate*"]
          Resource  = "${aws_s3_bucket.dolphin_labs_ci_store.arn}/*"
          Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.games_mp_admin_principals, [for role in aws_iam_role.dolphin_labs_ci_store_write : role.arn]) } }
        },
        {
          Sid       = "OnlyAdministrationChangesTheBucket"
          Effect    = "Deny"
          Principal = "*"
          Action    = ["s3:PutBucket*", "s3:DeleteBucket*", "s3:PutLifecycleConfiguration", "s3:PutReplicationConfiguration", "s3:PutEncryptionConfiguration"]
          Resource  = aws_s3_bucket.dolphin_labs_ci_store.arn
          Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
        },
      ],
      [for prefix, role in aws_iam_role.dolphin_labs_ci_store_write : {
        Sid       = "OnlyItsWriterAndAdministrationWrite${title(prefix)}"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:PutObject*", "s3:DeleteObject*", "s3:Replicate*"]
        Resource  = "${aws_s3_bucket.dolphin_labs_ci_store.arn}/${prefix}/*"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.games_mp_admin_principals, [role.arn]) } }
      }],
    )
  })
  depends_on = [aws_s3_bucket_public_access_block.dolphin_labs_ci_store]
}

# ============================================ the roles
# The writers: sub is GitHub's immutable form for main (local.dolphin_labs_main_sub, bedrock-haiku.tf), and
# job_workflow_ref narrows main to the one file. A job that declares a GitHub environment has another sub and gets nothing.
resource "aws_iam_role" "dolphin_labs_ci_store_write" {
  for_each             = local.dolphin_labs_ci_store
  name                 = "dolphin-labs-ci-store-write-${each.key}"
  description          = "Assumed by ${local.dolphin_labs_ci_store_repo} ${each.value.workflow} (main) via GitHub OIDC: write ${each.key}/ of the CI store (${each.value.issue})"
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.github.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud"              = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub"              = local.dolphin_labs_main_sub
          "token.actions.githubusercontent.com:job_workflow_ref" = "${local.dolphin_labs_ci_store_repo}/.github/workflows/${each.value.workflow}@refs/heads/main"
        }
      }
    }]
  })
  tags = { Name = "dolphin-labs-ci-store-write-${each.key}", Project = "dolphin-labs" }
}

# Listing is the whole bucket's for the writers and the reader: S3 answers a lookup that finds nothing with 404 only to who may
# list the bucket, and with 403 otherwise, and a build cache must be able to tell a miss from a refusal.
resource "aws_iam_role_policy" "dolphin_labs_ci_store_write" {
  for_each = local.dolphin_labs_ci_store
  name     = "write-${each.key}"
  role     = aws_iam_role.dolphin_labs_ci_store_write[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteAndReadItsPrefix"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:GetObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"]
        Resource = "${aws_s3_bucket.dolphin_labs_ci_store.arn}/${each.key}/*"
      },
      {
        Sid      = "List"
        Effect   = "Allow"
        Action   = "s3:ListBucket"
        Resource = aws_s3_bucket.dolphin_labs_ci_store.arn
      },
    ]
  })
}

# The reader: dolphin-labs' own app runners, through an instance role and profile of their own (runner-app.tf launches that
# repository's hosts with it, every other repository's with the shared one). By the host and not by GitHub OIDC: a pull
# request's job would need `id-token: write` for that, and the same token leases run.cloud simulators
# (run-cloud-broker.tf) and reads dolphin-labs' evidence ledger.
resource "aws_iam_role" "runner_app_dolphin_labs" {
  count              = var.enable_github_runner ? 1 : 0
  name               = "github-app-runner-dolphin-labs-role"
  description        = "dolphin-labs' app runners: the shared app runner role's rights, and reading the CI store"
  assume_role_policy = aws_iam_role.runner_app_instance[0].assume_role_policy
  tags               = { Name = "github-app-runner-dolphin-labs-role", Project = "dolphin-labs" }
}

# The shared role's own policy, by reference: a change there reaches this role too.
resource "aws_iam_role_policy" "runner_app_dolphin_labs" {
  count  = var.enable_github_runner ? 1 : 0
  name   = aws_iam_role_policy.runner_app_instance[0].name
  role   = aws_iam_role.runner_app_dolphin_labs[0].id
  policy = aws_iam_role_policy.runner_app_instance[0].policy
}

resource "aws_iam_role_policy" "runner_app_dolphin_labs_ci_store" {
  count = var.enable_github_runner ? 1 : 0
  name  = "read-ci-store"
  role  = aws_iam_role.runner_app_dolphin_labs[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadBuildResults"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${aws_s3_bucket.dolphin_labs_ci_store.arn}/build/*"
      },
      {
        # Only a host in the Ohio runners' network (EC2 puts it in the credentials it gives a host): a snapshot read
        # from us-west-1, where launches go when Ohio refuses, costs $0.28 in transfer. Such a job does without.
        Sid       = "ReadSnapshotsInOhio"
        Effect    = "Allow"
        Action    = "s3:GetObject"
        Resource  = "${aws_s3_bucket.dolphin_labs_ci_store.arn}/vm/*"
        Condition = { StringEquals = { "aws:Ec2InstanceSourceVpc" = aws_vpc.ohio_runner[0].id } }
      },
      {
        Sid      = "List"
        Effect   = "Allow"
        Action   = "s3:ListBucket"
        Resource = aws_s3_bucket.dolphin_labs_ci_store.arn
      },
    ]
  })
}

resource "aws_iam_instance_profile" "runner_app_dolphin_labs" {
  count = var.enable_github_runner ? 1 : 0
  name  = "github-app-runner-dolphin-labs-profile"
  role  = aws_iam_role.runner_app_dolphin_labs[0].name
}

# ============================================ size and requests
# Both alarms are in the bucket's region and reach the alert topic through the Ohio relay (watchdog-alarms.tf).
resource "aws_cloudwatch_metric_alarm" "dolphin_labs_ci_store_size" {
  provider    = aws.ohio
  alarm_name  = "dolphin-labs-ci-store-size"
  namespace   = "AWS/S3"
  metric_name = "BucketSizeBytes"
  dimensions  = { BucketName = aws_s3_bucket.dolphin_labs_ci_store.id, StorageType = "StandardStorage" }
  statistic   = "Maximum"
  period      = 86400
  # S3 reports the size once a day, hours late: two days always hold a reading.
  evaluation_periods  = 2
  datapoints_to_alarm = 1
  threshold           = 1000 * 1000 * 1000 * 1000
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_description   = "dolphin-labs' CI store holds over 1,000 GB, about $23 a month: more than 14 VM snapshots a day, or much larger ones, or an expiry that does not run. Nothing is broken. See how often vm-snapshot.yml and build-results.yml ran and what they stored (dolphin-labs-ci-store.tf)."
}

resource "aws_s3_bucket_metric" "dolphin_labs_ci_store" {
  provider = aws.ohio
  bucket   = aws_s3_bucket.dolphin_labs_ci_store.id
  name     = "all"
}

# In dollars, not in requests: a write or a list costs 12.5 times a read, and a delete nothing.
resource "aws_cloudwatch_metric_alarm" "dolphin_labs_ci_store_requests" {
  provider            = aws.ohio
  alarm_name          = "dolphin-labs-ci-store-requests"
  evaluation_periods  = 1
  threshold           = 0.5
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_description   = "Requests to dolphin-labs' CI store cost over $0.50 in a day, about $15 a month if it lasts: over a million reads, or 100,000 writes or lists. Look for a job that asks in a loop, or uploads in small parts (dolphin-labs-ci-store.tf)."

  metric_query {
    id          = "dollars"
    label       = "Requests, dollars a day"
    expression  = "(FILL(put, 0) + FILL(post, 0) + FILL(list, 0)) * 0.000005 + (FILL(get, 0) + FILL(head, 0)) * 0.0000004"
    return_data = true
  }

  dynamic "metric_query" {
    for_each = { put = "PutRequests", post = "PostRequests", list = "ListRequests", get = "GetRequests", head = "HeadRequests" }
    content {
      id = metric_query.key
      metric {
        namespace   = "AWS/S3"
        metric_name = metric_query.value
        dimensions  = { BucketName = aws_s3_bucket.dolphin_labs_ci_store.id, FilterId = aws_s3_bucket_metric.dolphin_labs_ci_store.name }
        stat        = "Sum"
        period      = 86400
      }
    }
  }
}

output "dolphin_labs_ci_store" {
  description = "For dolphin-labs-hq/dolphin-labs: the CI store's repository variables"
  value = {
    CI_STORE_BUCKET               = aws_s3_bucket.dolphin_labs_ci_store.bucket
    CI_STORE_REGION               = aws_s3_bucket.dolphin_labs_ci_store.region
    CI_STORE_VM_WRITE_ROLE_ARN    = aws_iam_role.dolphin_labs_ci_store_write["vm"].arn
    CI_STORE_BUILD_WRITE_ROLE_ARN = aws_iam_role.dolphin_labs_ci_store_write["build"].arn
  }
}
