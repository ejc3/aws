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
  name = "delete-only-old-predeploy-snapshots"
  role = aws_iam_role.snapshots.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.snapshots.arn}:*" },
      { Effect = "Allow", Action = "rds:DescribeDBSnapshots", Resource = ["${local.rds}:db:*", "${local.rds}:snapshot:*"] },
      { Effect = "Allow", Action = "rds:DeleteDBSnapshot", Resource = "${local.rds}:snapshot:${local.prod}-predeploy-*" },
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
  description         = "Delete Family's old pre-deploy snapshots, and find any manual one kept too long."
  schedule_expression = "rate(12 hours)"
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
  alarm_description   = "A manual copy of Family's database is near the 37-day deletion limit, or nothing is checking."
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
