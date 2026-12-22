# What ends the dumps on time (dumps.py). S3's lifecycle rules, in modules/dump-bucket, are the second line: AWS gives them
# no deadline. Two functions, so that a purge that lists wrongly, or not at all, is not also the one that says all is well.
variable "alarm_topic_arn" {
  type        = string
  default     = null
  description = "Where the dump alarms go. Needed before the dumps hold anyone's data."
}

locals {
  dump_buckets = { (var.primary_region) = local.dump_primary_bucket, (var.recovery_region) = local.dump_recovery_bucket }
  dump_arns    = [local.dump_primary_arn, local.dump_recovery_arn]
  dump_expiry = {
    purge = {
      schedule = "rate(6 hours)"
      timeout  = 300
      statements = [
        { Effect = "Allow", Action = "s3:ListBucketVersions", Resource = local.dump_arns },
        { Effect = "Allow", Action = "s3:DeleteObjectVersion", Resource = [local.dump_primary_path, local.dump_recovery_path] },
      ]
    }
    watch = {
      schedule   = "rate(6 hours)"
      timeout    = 60
      statements = [{ Effect = "Allow", Action = "s3:ListBucketVersions", Resource = local.dump_arns }]
    }
  }
  dump_purge_role_arn = "arn:aws:iam::${var.backup_account_id}:role/family-backup-dump-purge"
  # On each bucket: the purge alone deletes a version, and S3 refuses even it while the lock holds. An administrator who has
  # to remove one changes this in review. A bucket policy does not hold back lifecycle's own deletions.
  dump_version_deletion = {
    Sid       = "OnlyThePurgeDeletesAVersion"
    Effect    = "Deny"
    Principal = "*"
    Action    = "s3:DeleteObjectVersion"
    Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.dump_purge_role_arn } }
  }
}

resource "aws_cloudwatch_log_group" "dump_expiry" {
  for_each          = local.dump_expiry
  name              = "/aws/lambda/family-backup-dump-${each.key}"
  retention_in_days = 30
}

resource "aws_iam_role" "dump_expiry" {
  for_each = local.dump_expiry
  name     = "family-backup-dump-${each.key}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "dump_expiry" {
  for_each = local.dump_expiry
  name     = each.key
  role     = aws_iam_role.dump_expiry[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(each.value.statements, [{
      Effect   = "Allow"
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = "arn:aws:logs:${var.primary_region}:${var.backup_account_id}:log-group:/aws/lambda/family-backup-dump-${each.key}:*"
    }])
  })
}

data "archive_file" "dump_expiry" {
  type        = "zip"
  output_path = "${path.root}/.terraform/family-backup-dumps.zip"
  source {
    filename = "dumps.py"
    content  = file("${path.module}/dumps.py")
  }
}

resource "aws_lambda_function" "dump_expiry" {
  for_each         = local.dump_expiry
  function_name    = "family-backup-dump-${each.key}"
  role             = aws_iam_role.dump_expiry[each.key].arn
  runtime          = "python3.13"
  handler          = "dumps.${each.key}_handler"
  architectures    = ["arm64"]
  filename         = data.archive_file.dump_expiry.output_path
  source_code_hash = data.archive_file.dump_expiry.output_base64sha256
  timeout          = each.value.timeout
  environment {
    variables = { BUCKETS = jsonencode(local.dump_buckets) }
  }
  depends_on = [aws_cloudwatch_log_group.dump_expiry, aws_iam_role_policy.dump_expiry]
}

resource "aws_cloudwatch_event_rule" "dump_expiry" {
  for_each            = local.dump_expiry
  name                = "family-backup-dump-${each.key}"
  description         = "Family's nightly dumps, ended on time: ${each.key}."
  schedule_expression = each.value.schedule
}

resource "aws_cloudwatch_event_target" "dump_expiry" {
  for_each = local.dump_expiry
  rule     = aws_cloudwatch_event_rule.dump_expiry[each.key].name
  arn      = aws_lambda_function.dump_expiry[each.key].arn
}

resource "aws_lambda_permission" "dump_expiry" {
  for_each      = local.dump_expiry
  statement_id  = "AllowSchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.dump_expiry[each.key].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.dump_expiry[each.key].arn
}

# A version past its date in either Region, or nothing said about that bucket for a day.
resource "aws_cloudwatch_metric_alarm" "dump_too_old" {
  for_each            = local.dump_buckets
  alarm_name          = "family-backup-dump-too-old-${each.key}"
  alarm_description   = "A dump in ${each.value} is past the day it had to be gone, or nothing is checking. It may hold what people deleted: Family's 37-day promise."
  namespace           = "Family/Backup"
  metric_name         = "OldestDumpDays"
  dimensions          = { Bucket = each.value }
  statistic           = "Maximum"
  period              = 86400
  evaluation_periods  = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 22
  treat_missing_data  = "breaching"
  alarm_actions       = var.alarm_topic_arn[*]
}

# The purge's own failures, days before a dump is too old.
resource "aws_cloudwatch_metric_alarm" "dump_purge_failed" {
  alarm_name          = "family-backup-dump-purge-failed"
  alarm_description   = "Family's dump purge failed in every run of a day, or did not run."
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  evaluation_periods  = 1
  treat_missing_data  = "breaching"
  alarm_actions       = var.alarm_topic_arn[*]
  metric_query {
    id          = "clean"
    expression  = "FILL(runs, 0) - FILL(errors, 0)"
    label       = "Clean runs"
    return_data = true
  }
  dynamic "metric_query" {
    for_each = { runs = "Invocations", errors = "Errors" }
    content {
      id = metric_query.key
      metric {
        namespace   = "AWS/Lambda"
        metric_name = metric_query.value
        dimensions  = { FunctionName = aws_lambda_function.dump_expiry["purge"].function_name }
        period      = 86400
        stat        = "Sum"
      }
    }
  }
}
