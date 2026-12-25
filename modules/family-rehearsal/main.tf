# The AWS side of a rehearsal: a key directory of its own, with made-up households, on which a whole restore is tried
# (dolphin-labs docs/family/KEY-RESTORE.md). It has what staging's directory has (modules/family-key-broker, family-key-locks and
# family-key-copies) under names of its own, and nothing that lasts: no lock on the bucket, no protection against deletion, no
# service control policy. So it can be gone on its day; a key waits 7 days more, opens nothing in them and costs nothing.
#
# The keys are in one Region, as staging's. Only the lock tables are in two: the service refuses fewer.

data "aws_caller_identity" "first" {
  provider = aws.first
}
data "aws_region" "first" {
  provider = aws.first
}
data "aws_caller_identity" "second" {
  provider = aws.second
}
data "aws_region" "second" {
  provider = aws.second
}

locals {
  # One value for all of it: the budget counts by it (family-rehearsal.tf).
  tags                 = { Purpose = local.prefix, Managed = "terraform" }
  admin_session_prefix = "arn:aws:sts::${var.account_id}:assumed-role/${element(split("/", var.admin_role_arn), 1)}/"
  key_arns             = { for k, key in aws_kms_key.key : k => key.arn }
  roles                = var.sign_in ? local.trust_policies : {}
  keys = {
    wrap = { usage = "ENCRYPT_DECRYPT", spec = "SYMMETRIC_DEFAULT", says = "wraps the rehearsal directory's root keys" }
    find = { usage = "GENERATE_VERIFY_MAC", spec = "HMAC_256", says = "the fingerprints that the rehearsal directory finds people by" }
    seal = { usage = "ENCRYPT_DECRYPT", spec = "RSA_4096", says = "opens the copies of the rehearsal directory's keys" }
  }
}

# ------------------------------------------------------------------------------------------ the sign-in
# IAM reads the issuer's two documents when the provider is made, so the address answers first.
resource "aws_iam_openid_connect_provider" "federation" {
  count          = var.sign_in ? 1 : 0
  provider       = aws.first
  url            = var.federation.issuer_url
  client_id_list = [var.federation.audience]
  tags           = local.tags
  lifecycle {
    precondition {
      condition     = data.aws_caller_identity.first.account_id == var.account_id && data.aws_region.first.region == var.regions.first
      error_message = "aws.first must be regions.first in account_id."
    }
    precondition {
      condition     = startswith(data.aws_caller_identity.first.arn, local.admin_session_prefix)
      error_message = "aws.first must apply as admin_role_arn."
    }
  }
}

resource "aws_iam_role" "role" {
  for_each             = local.roles
  provider             = aws.first
  name                 = "${local.prefix}-${each.key}"
  description          = "The rehearsal directory's ${each.key} role: made-up households only (ejc3/aws modules/family-rehearsal)."
  max_session_duration = 3600
  assume_role_policy   = each.value
  tags                 = local.tags
  depends_on           = [aws_iam_openid_connect_provider.federation]
}

resource "aws_iam_role_policy" "role" {
  for_each = local.roles
  provider = aws.first
  name     = "the-rehearsal-only"
  role     = aws_iam_role.role[each.key].id
  policy   = local.role_policies[each.key]
}

# ------------------------------------------------------------------------------------------ the keys
# "Multi-Region" is only the kind of name the service asks for: none has a copy, and none may be given one.
resource "aws_kms_key" "key" {
  for_each                 = local.keys
  provider                 = aws.first
  description              = "${local.prefix}: ${each.value.says} (ejc3/aws modules/family-rehearsal)."
  key_usage                = each.value.usage
  customer_master_key_spec = each.value.spec
  multi_region             = each.key != "seal"
  enable_key_rotation      = false
  deletion_window_in_days  = 7
  policy                   = local.key_policies[each.key]
  tags                     = local.tags
  lifecycle {
    precondition {
      condition     = startswith(data.aws_caller_identity.first.arn, local.admin_session_prefix)
      error_message = "aws.first must apply as admin_role_arn: the keys' policies leave them to nobody else."
    }
  }
}

resource "aws_kms_alias" "key" {
  for_each      = local.keys
  provider      = aws.first
  name          = "alias/${local.prefix}-${each.key}"
  target_key_id = aws_kms_key.key[each.key].key_id
}

data "aws_kms_public_key" "seal" {
  provider = aws.first
  key_id   = aws_kms_key.key["seal"].arn
}

# ------------------------------------------------------------------------------------------ the lock tables
# The two maximums bound what a fault can cost. A made-up household needs a few writes a day.
resource "aws_dynamodb_table" "first" {
  provider                    = aws.first
  name                        = local.table_name
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "id"
  deletion_protection_enabled = false
  stream_enabled              = false
  tags                        = local.tags
  attribute {
    name = "id"
    type = "S"
  }
  on_demand_throughput {
    max_read_request_units  = 25
    max_write_request_units = 25
  }
}

resource "aws_dynamodb_table" "second" {
  provider                    = aws.second
  name                        = local.table_name
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "id"
  deletion_protection_enabled = false
  stream_enabled              = false
  tags                        = local.tags
  attribute {
    name = "id"
    type = "S"
  }
  on_demand_throughput {
    max_read_request_units  = 25
    max_write_request_units = 25
  }
  lifecycle {
    precondition {
      condition     = data.aws_caller_identity.second.account_id == var.account_id && data.aws_region.second.region == var.regions.second && startswith(data.aws_caller_identity.second.arn, local.admin_session_prefix)
      error_message = "aws.second must be regions.second in account_id, and apply as admin_role_arn."
    }
  }
}

resource "aws_dynamodb_resource_policy" "first" {
  provider     = aws.first
  resource_arn = aws_dynamodb_table.first.arn
  policy       = local.table_policies[0]
}

resource "aws_dynamodb_resource_policy" "second" {
  provider     = aws.second
  resource_arn = aws_dynamodb_table.second.arn
  policy       = local.table_policies[1]
}

# ------------------------------------------------------------------------------------------ the copies
resource "aws_s3_bucket" "copies" {
  provider      = aws.first
  bucket        = local.bucket
  force_destroy = true
  tags          = local.tags
}

resource "aws_s3_bucket_versioning" "copies" {
  provider = aws.first
  bucket   = aws_s3_bucket.copies.id
  versioning_configuration {
    status = "Enabled" # as staging's: the restore reads by version
  }
}

resource "aws_s3_bucket_public_access_block" "copies" {
  provider                = aws.first
  bucket                  = aws_s3_bucket.copies.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_policy" "copies" {
  provider   = aws.first
  bucket     = aws_s3_bucket.copies.id
  policy     = local.bucket_policy
  depends_on = [aws_s3_bucket_public_access_block.copies]
}

resource "aws_cloudwatch_log_group" "copies" {
  provider          = aws.first
  name              = local.log_group
  retention_in_days = 30
  tags              = local.tags
}

resource "aws_cloudwatch_log_stream" "copies" {
  provider       = aws.first
  name           = local.log_stream
  log_group_name = aws_cloudwatch_log_group.copies.name
}

# ------------------------------------------------------------------------------------------ the records of the restore that is tried
resource "aws_s3_bucket" "records" {
  count         = var.tried == null ? 0 : 1
  provider      = aws.first
  bucket        = local.records
  force_destroy = true
  tags          = local.tags
}

resource "aws_s3_bucket_versioning" "records" {
  count    = var.tried == null ? 0 : 1
  provider = aws.first
  bucket   = aws_s3_bucket.records[0].id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_public_access_block" "records" {
  count                   = var.tried == null ? 0 : 1
  provider                = aws.first
  bucket                  = aws_s3_bucket.records[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_policy" "records" {
  count      = var.tried == null ? 0 : 1
  provider   = aws.first
  bucket     = aws_s3_bucket.records[0].id
  policy     = local.records_policy
  depends_on = [aws_s3_bucket_public_access_block.records]
}
