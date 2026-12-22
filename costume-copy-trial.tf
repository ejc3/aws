# costume-copy-trial.tf
#
# TEMPORARY (issue #1212): the trial copy for Costume Party's move from the constellation account to the Dolphin account
# (dolphin-labs-hq/dolphin-labs#2503), with made-up files only. It answers, before anything real is touched: does S3 keep
# every version, version id, date and delete marker across the two accounts; does nothing under holdem/ cross; how long
# would the copy take. scripts/costume-copy-trial.py fills, copies, compares and reports. Remove this file, by pull
# request, when the report is in: force_destroy empties the buckets.
#
# Two pairs, one for each way to leave out holdem/:
#   not       the rule excludes it (Filter/Not/Prefix; the script sets it, since the AWS provider has no Not)
#   prefixes  one rule for each prefix that is copied, and the replication and batch roles are denied holdem/* as well.
# (One rule for the whole bucket and only the deny would not do: S3 marks what it is refused as failed, and expires
# nothing so marked, so Hold'em's own clean-up would stop.)
#
# Every role here reaches the trial's buckets and nothing else, but for one thing: the script's role can create a batch
# job (as the trial's batch role only) and read the state of any batch job in the constellation account, which has no
# other today. Each has one inline policy, and no production bucket's policy names any of them. The two the script uses can be assumed from this account's administration only.

locals {
  costume_copy_trial_ways = toset(["not", "prefixes"])
  costume_copy_trial = {
    source = { for w in local.costume_copy_trial_ways : w => "costume-copy-trial-source-${w}-${local.constellation_account_id}" }
    copy   = { for w in local.costume_copy_trial_ways : w => "costume-copy-trial-copy-${w}-${local.dolphin_account_id}" }
    work   = "costume-copy-trial-work-${local.constellation_account_id}"
  }
  costume_copy_trial_source_arns = [for b in local.costume_copy_trial.source : "arn:aws:s3:::${b}"]
  costume_copy_trial_copy_arns   = [for b in local.costume_copy_trial.copy : "arn:aws:s3:::${b}"]
  costume_copy_trial_tags        = { Name = "costume-copy-trial", Managed = "terraform", Temporary = "issue-1212" }
}

# ------------------------------------------------------------------------------------------------ the older side
# Versioning is the script's to turn on: a file put before that has the version id "null", which the trial needs.
resource "aws_s3_bucket" "costume_copy_trial_source" {
  provider      = aws.constellation
  for_each      = local.costume_copy_trial.source
  bucket        = each.value
  force_destroy = true
  tags          = local.costume_copy_trial_tags
}

resource "aws_s3_bucket" "costume_copy_trial_work" {
  provider      = aws.constellation
  bucket        = local.costume_copy_trial.work
  force_destroy = true
  tags          = local.costume_copy_trial_tags
}

resource "aws_s3_bucket_ownership_controls" "costume_copy_trial_source" {
  provider = aws.constellation
  for_each = aws_s3_bucket.costume_copy_trial_source
  bucket   = each.value.id
  rule { object_ownership = "BucketOwnerEnforced" }
}

# As the real bucket's clips: S3 itself makes a delete marker a day later, on its own schedule.
resource "aws_s3_bucket_lifecycle_configuration" "costume_copy_trial_source" {
  provider = aws.constellation
  for_each = aws_s3_bucket.costume_copy_trial_source
  bucket   = each.value.id
  rule {
    id     = "expire"
    status = "Enabled"
    filter { prefix = "expire/" }
    expiration { days = 1 }
  }
}

# S3 replicates as this role, one for each way.
resource "aws_iam_role" "costume_copy_trial_replication" {
  provider = aws.constellation
  for_each = local.costume_copy_trial_ways
  name     = "costume-copy-trial-replication-${each.key}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "s3.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = local.constellation_account_id } }
    }]
  })
  tags = local.costume_copy_trial_tags
}

resource "aws_iam_role_policy" "costume_copy_trial_replication" {
  provider = aws.constellation
  for_each = local.costume_copy_trial_ways
  name     = "trial-buckets-only"
  role     = aws_iam_role.costume_copy_trial_replication[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Effect   = "Allow"
        Action   = ["s3:GetReplicationConfiguration", "s3:ListBucket"]
        Resource = "arn:aws:s3:::${local.costume_copy_trial.source[each.key]}"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:GetObjectVersionForReplication", "s3:GetObjectVersionAcl", "s3:GetObjectVersionTagging"]
        Resource = "arn:aws:s3:::${local.costume_copy_trial.source[each.key]}/*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ReplicateObject", "s3:ReplicateDelete", "s3:ReplicateTags"]
        Resource = "arn:aws:s3:::${local.costume_copy_trial.copy[each.key]}/*"
        # As the real copy has it: a mistyped bucket of somebody else's would get nothing.
        Condition = { StringEquals = { "aws:ResourceAccount" = local.dolphin_account_id } }
      },
      ], each.key == "prefixes" ? [{
        Sid      = "NeverHoldem"
        Effect   = "Deny"
        Action   = "s3:*"
        Resource = [for b in [local.costume_copy_trial.source.prefixes, local.costume_copy_trial.copy.prefixes] : "arn:aws:s3:::${b}/holdem/*"]
    }] : [])
  })
}

# The batch job that asks for the copy of what is already there.
resource "aws_iam_role" "costume_copy_trial_batch" {
  provider = aws.constellation
  name     = "costume-copy-trial-batch"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "batchoperations.s3.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = local.constellation_account_id } }
    }]
  })
  tags = local.costume_copy_trial_tags
}

resource "aws_iam_role_policy" "costume_copy_trial_batch" {
  provider = aws.constellation
  name     = "trial-buckets-only"
  role     = aws_iam_role.costume_copy_trial_batch.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "s3:InitiateReplication", Resource = [for a in local.costume_copy_trial_source_arns : "${a}/*"] },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectVersion"], Resource = "arn:aws:s3:::${local.costume_copy_trial.work}/lists/*" },
      { Effect = "Allow", Action = "s3:PutObject", Resource = "arn:aws:s3:::${local.costume_copy_trial.work}/reports/*" },
      {
        Sid      = "NeverHoldem"
        Effect   = "Deny"
        Action   = "s3:*"
        Resource = "arn:aws:s3:::${local.costume_copy_trial.source.prefixes}/holdem/*"
      },
    ]
  })
}

# What the script runs as, on this side. Never through administration's own rights on the real buckets.
resource "aws_iam_role" "costume_copy_trial_operator" {
  provider             = aws.constellation
  name                 = "costume-copy-trial-operator"
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${local.constellation_account_id}:role/OrganizationAccountAccessRole" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = local.costume_copy_trial_tags
}

resource "aws_iam_role_policy" "costume_copy_trial_operator" {
  provider = aws.constellation
  name     = "trial-buckets-only"
  role     = aws_iam_role.costume_copy_trial_operator.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = ["s3:ListBucket", "s3:ListBucketVersions", "s3:GetBucketVersioning", "s3:PutBucketVersioning",
        "s3:GetReplicationConfiguration", "s3:PutReplicationConfiguration"]
        Resource = local.costume_copy_trial_source_arns
      },
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource = [for a in local.costume_copy_trial_source_arns : "${a}/*"]
      },
      { Effect = "Allow", Action = "s3:ListBucket", Resource = "arn:aws:s3:::${local.costume_copy_trial.work}" },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject"], Resource = "arn:aws:s3:::${local.costume_copy_trial.work}/*" },
      # Creating a job can't be tied to a bucket; what a job may touch is the role passed to it, just below.
      { Effect = "Allow", Action = "s3:CreateJob", Resource = "*" },
      { Effect = "Allow", Action = "s3:DescribeJob", Resource = "arn:aws:s3:${var.aws_region}:${local.constellation_account_id}:job/*" },
      {
        Effect   = "Allow"
        Action   = "iam:PassRole"
        Resource = concat([aws_iam_role.costume_copy_trial_batch.arn], [for r in aws_iam_role.costume_copy_trial_replication : r.arn])
      },
    ]
  })
}

# ------------------------------------------------------------------------------------------------ the newer side
resource "aws_s3_bucket" "costume_copy_trial_copy" {
  provider      = aws.dolphin
  for_each      = local.costume_copy_trial.copy
  bucket        = each.value
  force_destroy = true
  tags          = local.costume_copy_trial_tags
}

resource "aws_s3_bucket_versioning" "costume_copy_trial_copy" {
  provider = aws.dolphin
  for_each = aws_s3_bucket.costume_copy_trial_copy
  bucket   = each.value.id
  versioning_configuration { status = "Enabled" }
}

resource "aws_s3_bucket_ownership_controls" "costume_copy_trial_copy" {
  provider = aws.dolphin
  for_each = aws_s3_bucket.costume_copy_trial_copy
  bucket   = each.value.id
  rule { object_ownership = "BucketOwnerEnforced" }
}

resource "aws_s3_bucket_policy" "costume_copy_trial_copy" {
  provider = aws.dolphin
  for_each = aws_s3_bucket.costume_copy_trial_copy
  bucket   = each.value.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "TheTrialsReplicationRole"
      Effect    = "Allow"
      Principal = { AWS = aws_iam_role.costume_copy_trial_replication[each.key].arn }
      Action    = ["s3:ReplicateObject", "s3:ReplicateDelete", "s3:ReplicateTags"]
      Resource  = "${each.value.arn}/*"
    }]
  })
}

resource "aws_iam_role" "costume_copy_trial_reader" {
  provider             = aws.dolphin
  name                 = "costume-copy-trial-reader"
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${local.dolphin_account_id}:role/OrganizationAccountAccessRole" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = local.costume_copy_trial_tags
}

resource "aws_iam_role_policy" "costume_copy_trial_reader" {
  provider = aws.dolphin
  name     = "trial-buckets-only"
  role     = aws_iam_role.costume_copy_trial_reader.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:ListBucket", "s3:ListBucketVersions"], Resource = local.costume_copy_trial_copy_arns },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectVersion"], Resource = [for a in local.costume_copy_trial_copy_arns : "${a}/*"] },
    ]
  })
}

# What scripts/costume-copy-trial.py reads (terraform output -json costume_copy_trial). Names, no credential.
output "costume_copy_trial" {
  value = {
    region   = var.aws_region
    account  = local.constellation_account_id
    source   = local.costume_copy_trial.source
    copy     = local.costume_copy_trial.copy
    work     = local.costume_copy_trial.work
    operator = aws_iam_role.costume_copy_trial_operator.arn
    reader   = aws_iam_role.costume_copy_trial_reader.arn
    batch    = aws_iam_role.costume_copy_trial_batch.arn
    # Through these, from the management account's administration (role chaining: one-hour sessions).
    admin       = { source = "arn:aws:iam::${local.constellation_account_id}:role/OrganizationAccountAccessRole", copy = "arn:aws:iam::${local.dolphin_account_id}:role/OrganizationAccountAccessRole" }
    replication = { for w, r in aws_iam_role.costume_copy_trial_replication : w => r.arn }
  }
}
