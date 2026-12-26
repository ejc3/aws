# What ends the copies on time (purge.py), and what looks whether it does (watch.py), in two functions with two roles. S3's
# lifecycle rules in main.tf are the second line.

locals {
  functions = {
    # Never at the same moment: the watcher would see half of what the purge is ending.
    purge = { schedule = "cron(20 0/6 * * ? *)", timeout = 900, environment = {} }
    # Hourly, and not daily: a deletion is late after an hour.
    watch = { schedule = "cron(50 * * * ? *)", timeout = 300, environment = { INVENTORY_BUCKET = local.inventory_bucket, ENVIRONMENT = var.name } }
  }
}

resource "aws_cloudwatch_log_group" "function" {
  provider          = aws.copies
  for_each          = local.functions
  name              = "/aws/lambda/${local.prefix}-${each.key}"
  retention_in_days = 30
  tags              = local.tags
}

resource "aws_iam_role" "function" {
  provider           = aws.copies
  for_each           = local.functions
  name               = "${local.prefix}-${each.key}"
  assume_role_policy = local.function_trust
  tags               = local.tags
  depends_on         = [aws_organizations_policy_attachment.guard]
}

resource "aws_iam_role_policy" "function" {
  provider = aws.copies
  for_each = local.functions
  name     = each.key
  role     = aws_iam_role.function[each.key].id
  policy   = local.function_role_policies[each.key]
}

data "archive_file" "function" {
  for_each    = local.functions
  type        = "zip"
  output_path = "${path.root}/.terraform/${local.prefix}-${each.key}.zip"
  source {
    filename = "${each.key}.py"
    content  = file("${path.module}/${each.key}.py")
  }
}

resource "aws_lambda_function" "function" {
  provider         = aws.copies
  for_each         = local.functions
  function_name    = "${local.prefix}-${each.key}"
  role             = aws_iam_role.function[each.key].arn
  runtime          = "python3.13"
  handler          = "${each.key}.handler"
  architectures    = ["arm64"]
  memory_size      = 512
  timeout          = each.value.timeout
  filename         = data.archive_file.function[each.key].output_path
  source_code_hash = data.archive_file.function[each.key].output_base64sha256
  tags             = local.tags
  environment {
    variables = merge({ BUCKET = local.bucket, OPENED = local.opened_name }, each.value.environment)
  }
  depends_on = [aws_cloudwatch_log_group.function, aws_iam_role_policy.function]
}

resource "aws_cloudwatch_event_rule" "function" {
  provider            = aws.copies
  for_each            = local.functions
  name                = "${local.prefix}-${each.key}"
  description         = "The copies of Family's keys, ended on time: ${each.key}."
  schedule_expression = each.value.schedule
  tags                = local.tags
}

resource "aws_cloudwatch_event_target" "function" {
  provider = aws.copies
  for_each = local.functions
  rule     = aws_cloudwatch_event_rule.function[each.key].name
  arn      = aws_lambda_function.function[each.key].arn
}

resource "aws_lambda_permission" "function" {
  provider      = aws.copies
  for_each      = local.functions
  statement_id  = "AllowSchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.function[each.key].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.function[each.key].arn
}

# ------------------------------------------------------------------------------------------ S3's own list
# Names, versions and dates of what is in the copies' bucket, once a day, made by S3 and not by our code. A bucket of its
# own, without a lock: what is in it is a list and no copy, and it ends after 8 days.
resource "aws_s3_bucket" "inventory" {
  provider      = aws.copies
  bucket        = local.inventory_bucket
  force_destroy = true
  tags          = local.tags
}

resource "aws_s3_bucket_ownership_controls" "inventory" {
  provider = aws.copies
  bucket   = aws_s3_bucket.inventory.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "inventory" {
  provider                = aws.copies
  bucket                  = aws_s3_bucket.inventory.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_policy" "inventory" {
  provider   = aws.copies
  bucket     = aws_s3_bucket.inventory.id
  policy     = local.inventory_policy
  depends_on = [aws_s3_bucket_public_access_block.inventory]
}

resource "aws_s3_bucket_lifecycle_configuration" "inventory" {
  provider = aws.copies
  bucket   = aws_s3_bucket.inventory.id
  rule {
    id     = "end"
    status = "Enabled"
    filter {
      prefix = ""
    }
    expiration {
      days = 8
    }
  }
}

resource "aws_s3_bucket_inventory" "copies" {
  provider                 = aws.copies
  bucket                   = aws_s3_bucket.copies.id
  name                     = "all"
  included_object_versions = "All"
  optional_fields          = ["LastModifiedDate"]
  schedule {
    frequency = "Daily"
  }
  destination {
    bucket {
      bucket_arn = aws_s3_bucket.inventory.arn
      format     = "CSV"
    }
  }
  depends_on = [aws_s3_bucket_policy.inventory]
}
