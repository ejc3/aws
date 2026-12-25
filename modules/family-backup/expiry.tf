# What ends the dumps on time (dumps.py). S3's lifecycle rules, in modules/dump-bucket, are the second line: AWS gives them
# no deadline. Two functions, so that a purge that lists wrongly, or not at all, is not also the one that says all is well.
variable "alarm_topic_arn" {
  type        = string
  description = "Where the dump alarms go: a topic in this account and Region that reaches the owner. There is no dump storage without one."
  validation {
    condition     = can(regex("^arn:aws:sns:${var.primary_region}:${var.backup_account_id}:[A-Za-z0-9_-]+$", var.alarm_topic_arn))
    error_message = "Dump storage needs an alarm topic in the backup account and the primary Region: nobody would be told of an overdue dump."
  }
}

locals {
  dump_buckets = { (var.primary_region) = local.dump_primary_bucket, (var.recovery_region) = local.dump_recovery_bucket }
  dump_arns    = [local.dump_primary_arn, local.dump_recovery_arn]
  dump_expiry = {
    purge = {
      schedule = "rate(6 hours)"
      timeout  = 300
      statements = [
        { Effect = "Allow", Action = "s3:ListBucketVersions", Resource = local.dump_arns, Condition = { StringEquals = { "s3:prefix" = "dumps/" } } },
        { Effect = "Allow", Action = "s3:DeleteObjectVersion", Resource = [local.dump_primary_path, local.dump_recovery_path] },
      ]
    }
    watch = {
      schedule = "rate(6 hours)"
      timeout  = 60
      statements = [
        { Effect = "Allow", Action = ["s3:ListBucketMultipartUploads", "s3:ListBucketVersions"], Resource = local.dump_arns },
        # The manifests alone, which have counts: no dump.
        { Effect = "Allow", Action = "s3:GetObject", Resource = "${local.dump_primary_arn}/dumps/*.json" },
        {
          Effect = "Allow", Action = "kms:Decrypt", Resource = aws_kms_key.dump.arn
          Condition = {
            StringEquals = local.dump_primary_kms.StringEquals
            StringLike   = { "kms:EncryptionContext:aws:s3:arn" = "${local.dump_primary_arn}/dumps/*.json" }
          }
        },
      ]
    }
  }
  dump_purge_role_arn = "arn:aws:iam::${var.backup_account_id}:role/family-backup-dump-purge"
  # On each bucket: nothing is written outside dumps/, where neither the purge nor lifecycle would end it.
  dump_only_dumps = {
    Sid       = "NothingOutsideDumps"
    Effect    = "Deny"
    Principal = "*"
    Action    = ["s3:PutObject", "s3:ReplicateObject"]
  }
  # On each bucket: only the nightly job uploads, and it can read nothing. Anyone else could copy an old dump under a new
  # name, with a new date and a new lock. What S3 replicates between the two keeps its date, and is another action.
  dump_only_writer = {
    Sid       = "OnlyTheNightlyJobUploads"
    Effect    = "Deny"
    Principal = "*"
    Action    = "s3:PutObject"
  }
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
    # In this order: the first is the one that the nightly job writes to.
    variables = merge(
      { BUCKETS = jsonencode([for region in [var.primary_region, var.recovery_region] : [region, local.dump_buckets[region]]]) },
      each.key == "watch" && var.dumps_accepted_from != null ? { ACCEPTED_FROM = var.dumps_accepted_from } : {},
    )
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

# A version past its date in either Region, seen by the watcher or by a purge that came late.
resource "aws_cloudwatch_metric_alarm" "dump_overdue" {
  for_each            = local.dump_buckets
  alarm_name          = "family-backup-dump-overdue-${each.key}"
  alarm_description   = "A dump in ${each.value} was still there past the day it had to be gone. It may hold what people deleted: Family's 37-day promise."
  namespace           = "Family/Backup"
  metric_name         = "OverdueDumps"
  dimensions          = { Bucket = each.value }
  statistic           = "Maximum"
  period              = 3600
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  # it runs every 6 hours, and its silence has an alarm of its own
  treat_missing_data = "ignore"
  alarm_actions      = [var.alarm_topic_arn]
}

resource "aws_cloudwatch_metric_alarm" "dump_unwatched" {
  for_each            = local.dump_buckets
  alarm_name          = "family-backup-dump-unwatched-${each.key}"
  alarm_description   = "Nothing has looked for overdue dumps in ${each.value} for a day. It also fires when it is first switched on, until the first look."
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  evaluation_periods  = 1
  treat_missing_data  = "breaching"
  alarm_actions       = [var.alarm_topic_arn]
  metric_query {
    id          = "looks"
    expression  = "FILL(looked, 0)"
    label       = "Looks"
    return_data = true
  }
  metric_query {
    id = "looked"
    metric {
      namespace   = "Family/Backup"
      metric_name = "Looked"
      dimensions  = { Bucket = each.value }
      period      = 86400
      stat        = "Sum"
    }
  }
}

variable "dumps_accepted_from" {
  type        = string
  default     = null
  description = "After family-backup-dump-hollow, once a person has found that the smaller database is right: the upload time from which dumps are compared (2027-01-31T12:00:00Z). Earlier ones no longer count."
  validation {
    condition     = var.dumps_accepted_from == null ? true : can(regex("^20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$", var.dumps_accepted_from))
    error_message = "A time looks like 2027-01-31T12:00:00Z."
  }
}

variable "dumps_expected" {
  type        = bool
  default     = false
  description = "Whether the nightly dump runs. Until it does, there is none to miss."
}

# A night without a finished dump, in either Region: the job failed or never ran, or the copy to the second Region stopped.
# It runs once a day, so a dump is up to 24 hours old, and the watcher looks every 6.
resource "aws_cloudwatch_metric_alarm" "dump_missing" {
  for_each            = var.dumps_expected ? local.dump_buckets : {}
  alarm_name          = "family-backup-dump-missing-${each.key}"
  alarm_description   = "The newest finished dump of Family's database in ${each.value} is more than 30 hours old, or there is none."
  namespace           = "Family/Backup"
  metric_name         = "NewestDumpHours"
  dimensions          = { Bucket = each.value }
  statistic           = "Maximum"
  period              = 43200
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 30
  treat_missing_data  = "breaching"
  alarm_actions       = [var.alarm_topic_arn]
}

# A whole copy of an emptied database, or of another one. It would pass every check of its own while the good ones end after 21 days.
resource "aws_cloudwatch_metric_alarm" "dump_hollow" {
  alarm_name          = "family-backup-dump-hollow"
  alarm_description   = "The newest dump of Family's database has far fewer rows than one that is still kept, a household or a table fewer, a table that is empty now, or another ledger, or they can't be compared. The log of family-backup-dump-watch says which. The older dumps are kept for 21 days from their upload: find out before they end. It rings once a day until dumps_accepted_from says that the new level is right."
  namespace           = "Family/Backup"
  metric_name         = "HollowDump"
  dimensions          = { Bucket = local.dump_primary_bucket }
  statistic           = "Maximum"
  period              = 3600
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "ignore" # it looks every 6 hours, and its silence has an alarm of its own
  alarm_actions       = [var.alarm_topic_arn]
}

# The purge's own failures, days before a dump is too old.
resource "aws_cloudwatch_metric_alarm" "dump_purge_failed" {
  alarm_name          = "family-backup-dump-purge-failed"
  alarm_description   = "Family's dump purge failed in every run of a day, or did not run."
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  evaluation_periods  = 1
  treat_missing_data  = "breaching"
  alarm_actions       = [var.alarm_topic_arn]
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
