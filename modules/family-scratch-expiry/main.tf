# Ends a restore drill's test database a day after it was made (scratch.py), in one account and every Region that a drill
# uses there. dolphin-labs docs/family/PRODUCTION.md, "What can still hold a person's name, and until when".
terraform {
  required_providers {
    aws     = { source = "hashicorp/aws" }
    archive = { source = "hashicorp/archive" }
  }
}

variable "account_id" { type = string }

variable "regions" {
  type        = list(string)
  description = "Every Region that a drill restores in. The function itself runs in the first."
}

variable "production" {
  type        = map(string)
  default     = {}
  description = "The one database that belongs in this account, by its Region. The same name in the other Region is a copy, and is reported. With none, it may also delete backups that were kept of a scratch database."
}

variable "alarm_topic_arn" {
  type        = string
  description = "Where its alarms go: a topic in this account and the first Region that reaches the owner."
  validation {
    condition     = can(regex("^arn:aws:sns:${var.regions[0]}:${var.account_id}:[A-Za-z0-9_-]+$", var.alarm_topic_arn))
    error_message = "A database left behind has to be told to somebody: give a topic in this account and Region."
  }
}

locals {
  name = "family-scratch-expiry"
}

resource "aws_cloudwatch_log_group" "this" {
  name              = "/aws/lambda/${local.name}"
  retention_in_days = 14
}

resource "aws_iam_role" "this" {
  name = local.name
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "lambda.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy" "this" {
  name = "delete-only-scratch-databases"
  role = aws_iam_role.this.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      { Effect = "Allow", Action = "rds:DescribeDBInstances", Resource = [for r in var.regions : "arn:aws:rds:${r}:${var.account_id}:db:*"] },
      { Effect = "Allow", Action = "rds:DescribeDBInstanceAutomatedBackups", Resource = [for r in var.regions : "arn:aws:rds:${r}:${var.account_id}:auto-backup:*"] },
      {
        # its own mark, that it gave notice, and no other tag
        Effect    = "Allow"
        Action    = "rds:AddTagsToResource"
        Resource  = [for r in var.regions : "arn:aws:rds:${r}:${var.account_id}:db:family-scratch-*"]
        Condition = { "ForAllValues:StringEquals" = { "aws:TagKeys" = ["family-scratch-notice"] } }
      },
      { Effect = "Allow", Action = "rds:DeleteDBInstance", Resource = [for r in var.regions : "arn:aws:rds:${r}:${var.account_id}:db:family-scratch-*"] },
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "arn:aws:logs:${var.regions[0]}:${var.account_id}:log-group:/aws/lambda/${local.name}:*" },
      ], length(var.production) > 0 ? [] : [
      # Backups kept of a deleted database. A backup's ARN does not say whose it is, so only where no production database is.
      { Effect = "Allow", Action = "rds:DeleteDBInstanceAutomatedBackup", Resource = [for r in var.regions : "arn:aws:rds:${r}:${var.account_id}:auto-backup:*"] },
    ])
  })
}

data "archive_file" "this" {
  type        = "zip"
  output_path = "${path.root}/.terraform/${local.name}-${var.account_id}.zip"
  source {
    filename = "scratch.py"
    content  = file("${path.module}/scratch.py")
  }
}

resource "aws_lambda_function" "this" {
  function_name    = local.name
  role             = aws_iam_role.this.arn
  runtime          = "python3.13"
  handler          = "scratch.handler"
  architectures    = ["arm64"]
  filename         = data.archive_file.this.output_path
  source_code_hash = data.archive_file.this.output_base64sha256
  timeout          = 60
  environment {
    variables = { REGIONS = jsonencode(var.regions), PRODUCTION = jsonencode(var.production) }
  }
  depends_on = [aws_cloudwatch_log_group.this, aws_iam_role_policy.this]
}

resource "aws_cloudwatch_event_rule" "this" {
  name                = local.name
  description         = "Delete a restore drill's test database a day after it was made."
  schedule_expression = "rate(1 hour)"
}

resource "aws_cloudwatch_event_target" "this" {
  rule = aws_cloudwatch_event_rule.this.name
  arn  = aws_lambda_function.this.arn
}

resource "aws_lambda_permission" "this" {
  statement_id  = "AllowSchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.this.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.this.arn
}

# Still there an hour after the function should have deleted it, or not its to delete.
resource "aws_cloudwatch_metric_alarm" "left" {
  for_each            = toset(var.regions)
  alarm_name          = "family-scratch-left-${each.key}"
  alarm_description   = "A copy of Family's database in ${each.key} is more than a day old and is neither production nor gone. It holds what people deleted."
  namespace           = "Family/Scratch"
  metric_name         = "DatabasesLeft"
  dimensions          = { Region = each.key }
  statistic           = "Minimum"
  period              = 3600
  evaluation_periods  = 2
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "ignore" # its silence has an alarm of its own
  alarm_actions       = [var.alarm_topic_arn]
}

# Half a day's notice before one is deleted, for whoever has begun to rely on it. It is said in two runs for each database, and
# a few minutes without word put the alarm back to OK, so the next database's notice is a new message.
resource "aws_cloudwatch_metric_alarm" "ending" {
  for_each            = toset(var.regions)
  alarm_name          = "family-scratch-ending-${each.key}"
  alarm_description   = "A test copy of Family's database in ${each.key} will be deleted within 12 hours, for good. To keep it, turn on its deletion protection."
  namespace           = "Family/Scratch"
  metric_name         = "DatabasesEnding"
  dimensions          = { Region = each.key }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [var.alarm_topic_arn]
}

# Nothing has reported on a Region for a day: its two alarms above would then stay as they were.
resource "aws_cloudwatch_metric_alarm" "unwatched" {
  for_each            = toset(var.regions)
  alarm_name          = "family-scratch-unwatched-${each.key}"
  alarm_description   = "Nothing has looked for old test copies of Family's database in ${each.key} for a day. It also fires when it is first switched on, until the first look."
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
      namespace   = "Family/Scratch"
      metric_name = "Looked"
      dimensions  = { Region = each.key }
      period      = 86400
      stat        = "Sum"
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "failing" {
  alarm_name          = "family-scratch-expiry-failing"
  alarm_description   = "Nothing has looked for old copies of Family's database without an error for a day."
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
        dimensions  = { FunctionName = aws_lambda_function.this.function_name }
        period      = 86400
        stat        = "Sum"
      }
    }
  }
}
