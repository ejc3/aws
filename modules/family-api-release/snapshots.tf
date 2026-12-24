# The release workflow may take a pre-deploy snapshot and may not delete one: a workflow that could
# delete backups is worth more to steal. This function deletes them once the rollback window is past.
variable "alarm_topic_arn" {
  type        = string
  description = "Where the snapshot alarm goes: A6's family-alerts topic. Releases take snapshots, so they need somebody to tell of an old one."
  validation {
    condition     = can(regex("^arn:aws:sns:", var.alarm_topic_arn))
    error_message = "Turn on family_prod_alerts_enabled first: nobody would be told of a snapshot kept too long."
  }
}

resource "aws_cloudwatch_log_group" "snapshots" {
  name              = "/aws/lambda/family-prod-snapshot-expiry"
  retention_in_days = 30
}

resource "aws_iam_role" "snapshots" {
  name = "family-prod-snapshot-expiry"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "lambda.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy" "snapshots" {
  name = "end-old-manual-snapshots"
  role = aws_iam_role.snapshots.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.snapshots.arn}:*" },
      { Effect = "Allow", Action = "rds:DescribeDBSnapshots", Resource = ["${local.rds}:db:*", "${local.rds}:snapshot:*"] },
      { Effect = "Allow", Action = "rds:ListTagsForResource", Resource = "${local.rds}:snapshot:*" },
      {
        # A new or changed hold blocks deletion even if it arrived after the Lambda listed this snapshot.
        Effect   = "Allow"
        Action   = "rds:DeleteDBSnapshot"
        Resource = "${local.rds}:snapshot:*"
        Condition = {
          Null                 = { "aws:ResourceTag/family-snapshot-owner-until" = "true" }
          StringEquals         = { "aws:ResourceTag/family-snapshot-checked-until" = "absent" }
          StringEqualsIfExists = { "aws:ResourceTag/family-snapshot-hold" = "$${aws:ResourceTag/family-snapshot-checked-hold}" }
        }
      },
      {
        Effect   = "Allow"
        Action   = "rds:DeleteDBSnapshot"
        Resource = "${local.rds}:snapshot:*"
        Condition = {
          StringEquals         = { "aws:ResourceTag/family-snapshot-owner-until" = "$${aws:ResourceTag/family-snapshot-checked-until}" }
          StringNotEquals      = { "aws:ResourceTag/family-snapshot-checked-until" = "absent" }
          StringEqualsIfExists = { "aws:ResourceTag/family-snapshot-hold" = "$${aws:ResourceTag/family-snapshot-checked-hold}" }
        }
      },
      {
        # The cleanup can record its decision but cannot alter either incident hold tag.
        Effect    = "Allow"
        Action    = "rds:AddTagsToResource"
        Resource  = "${local.rds}:snapshot:*"
        Condition = { "ForAllValues:StringEquals" = { "aws:TagKeys" = ["family-snapshot-notice", "family-snapshot-checked-hold", "family-snapshot-checked-until"] } }
      },
    ]
  })
}

data "archive_file" "snapshots" {
  type        = "zip"
  output_path = "${path.root}/.terraform/family-prod-snapshot-expiry.zip"
  source {
    filename = "snapshots.py"
    content  = file("${path.module}/snapshots.py")
  }
}

resource "aws_lambda_function" "snapshots" {
  function_name    = "family-prod-snapshot-expiry"
  role             = aws_iam_role.snapshots.arn
  runtime          = "python3.13"
  handler          = "snapshots.handler"
  architectures    = ["arm64"]
  filename         = data.archive_file.snapshots.output_path
  source_code_hash = data.archive_file.snapshots.output_base64sha256
  timeout          = 60
  depends_on       = [aws_iam_role_policy.snapshots]
}

resource "aws_cloudwatch_event_rule" "snapshots" {
  name                = "family-prod-snapshot-expiry"
  description         = "Delete Family's old manual database snapshots, with notice for any that a person took."
  schedule_expression = "cron(30 3,15 * * ? *)"
}

resource "aws_cloudwatch_event_target" "snapshots" {
  rule = aws_cloudwatch_event_rule.snapshots.name
  arn  = aws_lambda_function.snapshots.arn
}

resource "aws_lambda_permission" "snapshots" {
  statement_id  = "AllowSchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.snapshots.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.snapshots.arn
}

# Clean runs, not errors: a schedule that stops, or a function that cannot start, raises it too.
resource "aws_cloudwatch_metric_alarm" "snapshots" {
  alarm_name          = "family-prod-snapshot-expiry"
  alarm_description   = "Family's old database snapshots are not being ended, or nothing is checking."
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
        dimensions  = { FunctionName = aws_lambda_function.snapshots.function_name }
        period      = 86400
        stat        = "Sum"
      }
    }
  }
}

# What the function says in each of the day's two runs, and of a deletion to come in two of them. A few minutes without
# word put the alarm back to OK, so the next run's word is a new message.
resource "aws_cloudwatch_metric_alarm" "snapshot_word" {
  for_each = {
    notice  = { metric = "SnapshotsGivenNotice", says = "A manual snapshot is due for deletion. A late copy can expire this run. For an incident, set family-snapshot-hold to the reason. If the original date is unknown or the database is not family-prod, also set family-snapshot-owner-until to the owner's approved end date." }
    held    = { metric = "SnapshotsHeld", says = "A snapshot of Family's database is held for an incident. It keeps what people deleted. Take the tag off when the incident is over. A known-age family-prod snapshot's ordinary hold ends at 28 days. For other snapshots or longer holds, check the owner's approved end date." }
    unknown = { metric = "SnapshotsUnknown", says = "A manual snapshot is of a restored database, or has no first date, so nothing says how old its rows are." }
  }
  alarm_name          = "family-prod-snapshot-${each.key}"
  alarm_description   = each.value.says
  namespace           = "Family/Snapshots"
  metric_name         = each.value.metric
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [var.alarm_topic_arn]
}
