# dolphin-labs-packing.tf
#
# What a packing host of dolphin-labs' CI has of AWS (dolphin-labs#14508): one large machine that runs many jobs, each in a VM
# of its own. The host is runner-app/packing_host.py, the launcher runner-app/app_runner.py.
#
#   the table     what each host says of itself, and one item a VM (runner-app/packing.py names them). A host's rows are
#                 its own partition, keyed by its instance ARN.
#   the bucket    each VM's cores and memory, every second, by repository, workflow and job, with how the job ended. A host's
#                 records are under its own name, which is aws:userid of its role (<the role's ID>:<the instance's ID>):
#                   usage/live/<host>/...   a VM still running: the record so far, written over as it grows
#                   usage/v1/<host>/...     a VM that ended: written once, with If-None-Match: * in one PUT, and never again.
#                                           412 means that it is there already
#   the role      a host's, and no job's: a job runs in a VM, which the host's firewall refuses the metadata service. It
#                 reads and writes its own rows, takes the single-use runner registrations written for it, reads the
#                 warm snapshots and adds usage records. It never has the runner app's key, or a way to another host's rows.
#
# COST, a month, at 500 jobs a day of six minutes: 90,000 writes of records, $0.45 (one a minute while a VM runs, one at its
# end), under 1 GB kept. The table: a write every five seconds a host, 520,000 for one that never sleeps, $0.33, and
# a read a second of its few rows, 2.6 million, $0.65 to $2. Nothing while there is no host.

resource "aws_dynamodb_table" "runner_app_packing" {
  count        = var.enable_github_runner ? 1 : 0
  name         = "github-app-runner-packing"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "host"
  range_key    = "item"

  attribute {
    name = "host"
    type = "S"
  }

  attribute {
    name = "item"
    type = "S"
  }

  # Two days after a host's last word, or a VM's start: nothing here is a record. The records are in the bucket.
  ttl {
    attribute_name = "ttl"
    enabled        = true
  }

  point_in_time_recovery {
    enabled = false
  }

  tags = { Name = "github-app-runner-packing", Project = "dolphin-labs" }
}

# ============================================ what each job used
resource "aws_s3_bucket" "dolphin_labs_ci_usage" {
  provider = aws.ohio
  bucket   = "dolphin-labs-ci-usage-${data.aws_caller_identity.current.account_id}"
  tags     = { Name = "dolphin-labs-ci-usage", Project = "dolphin-labs" }
}

resource "aws_s3_bucket_public_access_block" "dolphin_labs_ci_usage" {
  provider                = aws.ohio
  bucket                  = aws_s3_bucket.dolphin_labs_ci_usage.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "dolphin_labs_ci_usage" {
  provider = aws.ohio
  bucket   = aws_s3_bucket.dolphin_labs_ci_usage.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "dolphin_labs_ci_usage" {
  provider = aws.ohio
  bucket   = aws_s3_bucket.dolphin_labs_ci_usage.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "dolphin_labs_ci_usage" {
  provider = aws.ohio
  bucket   = aws_s3_bucket.dolphin_labs_ci_usage.id

  # usage/live/ is the record so far of a VM still running, for a host that vanishes; the whole one follows under usage/v1/.
  dynamic "rule" {
    for_each = { live = 3, v1 = 180 }
    content {
      id     = "expire-${rule.key}"
      status = "Enabled"
      filter {
        prefix = "usage/${rule.key}/"
      }
      expiration {
        days = rule.value
      }
    }
  }

  # A host that vanishes in the middle of an upload leaves parts that no expiry above reaches.
  rule {
    id     = "unfinished-uploads"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

# There whenever the bucket is, with runners or without.
resource "aws_s3_bucket_policy" "dolphin_labs_ci_usage" {
  provider = aws.ohio
  bucket   = aws_s3_bucket.dolphin_labs_ci_usage.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "TlsOnly"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.dolphin_labs_ci_usage.arn, "${aws_s3_bucket.dolphin_labs_ci_usage.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        Sid       = "OnlyPackingHostsAndAdministrationWrite"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${aws_s3_bucket.dolphin_labs_ci_usage.arn}/*"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.games_mp_admin_principals, aws_iam_role.runner_app_packing[*].arn) } }
      },
      {
        Sid         = "AHostWritesUnderItsOwnName"
        Effect      = "Deny"
        Principal   = "*"
        Action      = "s3:PutObject"
        NotResource = [for kind in ["live", "v1"] : "${aws_s3_bucket.dolphin_labs_ci_usage.arn}/usage/${kind}/$${aws:userid}/*"]
        Condition   = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
      },
      {
        # Administration's too: a record that is wrong is deleted, not written over.
        Sid       = "AFinishedRecordIsWrittenOnce"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${aws_s3_bucket.dolphin_labs_ci_usage.arn}/usage/v1/*"
        Condition = { Null = { "s3:if-none-match" = "true" } }
      },
      {
        # "?*" is at least one more letter: every s3:PutObject... (Acl, Tagging, Retention, their Version forms) but s3:PutObject.
        Sid       = "OnlyAdministrationDeletesOrChangesARecord"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:DeleteObject*", "s3:PutObject?*", "s3:Replicate*"]
        Resource  = "${aws_s3_bucket.dolphin_labs_ci_usage.arn}/*"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
      },
      {
        # Put...Configuration: lifecycle, replication, encryption, inventory and the rest that are not named PutBucket...
        Sid       = "OnlyAdministrationChangesTheBucket"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:PutBucket*", "s3:DeleteBucket*", "s3:Put*Configuration"]
        Resource  = aws_s3_bucket.dolphin_labs_ci_usage.arn
        Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.dolphin_labs_ci_usage]
}

# ============================================ the host's role
resource "aws_iam_role" "runner_app_packing" {
  count              = var.enable_github_runner ? 1 : 0
  name               = "github-app-runner-packing-role"
  description        = "A packing host of dolphin-labs' CI: its own rows, its own runner registrations, the warm snapshots, usage records"
  assume_role_policy = aws_iam_role.runner_app_instance[0].assume_role_policy
  tags               = { Name = "github-app-runner-packing-role", Project = "dolphin-labs" }
}

# The registrations: the shared role's own policy, by reference. It allows only parameters tagged with this instance's ARN.
resource "aws_iam_role_policy" "runner_app_packing" {
  count  = var.enable_github_runner ? 1 : 0
  name   = aws_iam_role_policy.runner_app_instance[0].name
  role   = aws_iam_role.runner_app_packing[0].id
  policy = aws_iam_role_policy.runner_app_instance[0].policy
}

resource "aws_iam_role_policy" "runner_app_packing_host" {
  count = var.enable_github_runner ? 1 : 0
  name  = "own-rows-snapshots-and-usage"
  role  = aws_iam_role.runner_app_packing[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "OwnRows"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem", "dynamodb:UpdateItem"]
        Resource = aws_dynamodb_table.runner_app_packing[0].arn
        Condition = {
          "ForAllValues:StringEquals" = { "dynamodb:LeadingKeys" = ["$${ec2:SourceInstanceARN}"] }
          Null                        = { "dynamodb:LeadingKeys" = "false", "ec2:SourceInstanceARN" = "false" }
        }
      },
      {
        # In the Ohio runners' network only, as for every reader of a snapshot (dolphin-labs-ci-store.tf). The addresses the
        # host makes for fcvm are signed with these credentials, so they carry the same bound.
        Sid       = "ReadSnapshotsInOhio"
        Effect    = "Allow"
        Action    = "s3:GetObject"
        Resource  = "${aws_s3_bucket.dolphin_labs_ci_store.arn}/vm/*"
        Condition = { StringEquals = { "aws:Ec2InstanceSourceVpc" = aws_vpc.ohio_runner[0].id } }
      },
      {
        # To add, not to read: what other hosts' jobs used is no host's business. Under its own name only, and from Ohio only,
        # where these hosts run. The bucket's policy refuses another name and a second write too, whatever a role's own says.
        Sid      = "WriteOwnLiveRecords"
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "${aws_s3_bucket.dolphin_labs_ci_usage.arn}/usage/live/$${aws:userid}/*"
        Condition = {
          StringEquals = { "aws:Ec2InstanceSourceVpc" = aws_vpc.ohio_runner[0].id }
          Null         = { "ec2:SourceInstanceARN" = "false" }
        }
      },
      {
        Sid      = "AddOwnFinishedRecordsOnce"
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "${aws_s3_bucket.dolphin_labs_ci_usage.arn}/usage/v1/$${aws:userid}/*"
        Condition = {
          StringEquals = { "aws:Ec2InstanceSourceVpc" = aws_vpc.ohio_runner[0].id, "s3:if-none-match" = "*" }
          Null         = { "ec2:SourceInstanceARN" = "false" }
        }
      },
    ]
  })
}

resource "aws_iam_instance_profile" "runner_app_packing" {
  count = var.enable_github_runner ? 1 : 0
  name  = "github-app-runner-packing-profile"
  role  = aws_iam_role.runner_app_packing[0].name
}
