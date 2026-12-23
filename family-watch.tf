# family-watch.tf -- tells the owner when a protection of Family's accounts is changed.
#
# WHY (dolphin-labs #8592, a condition before the first real household): the organization's rules stop a key of Family's from being
# deleted, and a copy of its database from leaving, whoever administers the account. Taking one off, or changing it, is one call
# here, and nothing told anybody.
#
# WHAT: scripts/family-watch.py turns each such call into one plain sentence (who, what, when), and says whether somebody announced
# it. It goes to the topic of the other security messages (cost-alerts: the email, and Telegram). This part is the organization's
# rules, for all of Family's accounts. The accounts' own roles and mail follow.
#
#   AWS records calls to Organizations in us-east-1, whoever makes them and from wherever
#     -> the rule there -> the bus here -> the function -> the topic
#
# EXPECTED OR NOT: scripts/family-announce.sh says beforehand what will be changed, for at most two hours. Whoever applies a reviewed
# change to these rules runs it first. The words are part of the message, so that the owner can compare.
#
# IF THIS STOPS: the function sends itself a probe along the whole way every hour, and an alarm goes off when three are missing.
# Another goes off for an event that could not be reported.
#
# It reports; it stops nothing. Whoever administers this account can switch it off, as every alarm here.
#
# COST: under a dollar a month (2 alarms, 1 metric).

locals {
  family_watch_accounts = {
    staging    = module.family_account
    production = module.family_prod_account
    backup     = module.family_backup_account
  }
  # Each account and the group it is in, by the name a person knows.
  family_watch_places = merge([for name, account in local.family_watch_accounts : {
    (account.account_id)             = name
    (account.organizational_unit_id) = name
  }]...)

  # A deleted rule is not here: AWS deletes none that is still on an account.
  family_watch_organization_events = [
    "AttachPolicy", "DetachPolicy", "UpdatePolicy",
    "DisablePolicyType", "EnablePolicyType",
    "CloseAccount", "LeaveOrganization", "MoveAccount", "RemoveAccountFromOrganization",
    "DeleteResourcePolicy", "PutResourcePolicy", "RegisterDelegatedAdministrator",
  ]
  family_watch_pattern = jsonencode({
    "$or" = [
      {
        source        = ["aws.organizations"]
        "detail-type" = ["AWS API Call via CloudTrail"]
        detail        = { eventName = local.family_watch_organization_events }
      },
      { source = ["family.watch"] },
    ]
  })
}

data "archive_file" "family_watch" {
  type        = "zip"
  output_path = "${path.module}/.terraform/family-watch.zip"
  source {
    filename = "index.py"
    content  = file("${path.module}/scripts/family-watch.py")
  }
}

resource "aws_ssm_parameter" "family_watch_announced" {
  name        = "/security/family-watch/announced"
  description = "What somebody said would be changed in Family's protections, and until when (scripts/family-announce.sh). No secret."
  type        = "String"
  value       = jsonencode({ what = "", from = "1970-01-01T00:00:00Z", until = "1970-01-01T00:00:00Z" })
  lifecycle { ignore_changes = [value] }
}

# ---------------------------------------------------------------- from us-east-1 to here
resource "aws_cloudwatch_event_bus" "family_watch" {
  name = "family-watch"
}

resource "aws_cloudwatch_event_rule" "family_watch_source" {
  provider      = aws.dr
  name          = "family-watch"
  description   = "Changes to the organization's rules, and this check's own probe, to the bus family-watch in ${var.aws_region}"
  event_pattern = local.family_watch_pattern
}

resource "aws_iam_role" "family_watch_forward" {
  name = "family-watch-forward"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id }
        ArnEquals    = { "aws:SourceArn" = aws_cloudwatch_event_rule.family_watch_source.arn }
      }
    }]
  })
}

resource "aws_iam_role_policy" "family_watch_forward" {
  name = "to-the-family-watch-bus"
  role = aws_iam_role.family_watch_forward.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "events:PutEvents"
      Resource = aws_cloudwatch_event_bus.family_watch.arn
    }]
  })
}

resource "aws_cloudwatch_event_target" "family_watch_forward" {
  provider   = aws.dr
  rule       = aws_cloudwatch_event_rule.family_watch_source.name
  target_id  = "family-watch-bus"
  arn        = aws_cloudwatch_event_bus.family_watch.arn
  role_arn   = aws_iam_role.family_watch_forward.arn
  depends_on = [aws_iam_role_policy.family_watch_forward]
}

resource "aws_cloudwatch_event_rule" "family_watch" {
  name           = "family-watch-report"
  event_bus_name = aws_cloudwatch_event_bus.family_watch.name
  event_pattern  = local.family_watch_pattern
}

resource "aws_cloudwatch_event_target" "family_watch" {
  event_bus_name = aws_cloudwatch_event_bus.family_watch.name
  rule           = aws_cloudwatch_event_rule.family_watch.name
  target_id      = "family-watch"
  arn            = aws_lambda_function.family_watch.arn
}

# ---------------------------------------------------------------- the function
resource "aws_iam_role" "family_watch" {
  name = "family-watch"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_cloudwatch_log_group" "family_watch" {
  name              = "/aws/lambda/family-watch"
  retention_in_days = 90
}

resource "aws_iam_role_policy" "family_watch" {
  name = "read-the-rules-and-report"
  role = aws_iam_role.family_watch.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # What a rule is called and whom it is for: never a change.
        Effect   = "Allow"
        Action   = ["organizations:DescribePolicy", "organizations:ListTargetsForPolicy"]
        Resource = "*"
      },
      { Effect = "Allow", Action = "ssm:GetParameter", Resource = aws_ssm_parameter.family_watch_announced.arn },
      { Effect = "Allow", Action = "sns:Publish", Resource = aws_sns_topic.cost_alerts.arn },
      { Effect = "Allow", Action = "sqs:SendMessage", Resource = aws_sqs_queue.family_watch_failed.arn },
      {
        Effect    = "Allow"
        Action    = "events:PutEvents"
        Resource  = "arn:aws:events:us-east-1:${data.aws_caller_identity.current.account_id}:event-bus/default"
        Condition = { StringEquals = { "events:source" = "family.watch" } }
      },
      {
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = "Family/Watch" } }
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.family_watch.arn}:*"
      },
    ]
  })
}

resource "aws_lambda_function" "family_watch" {
  function_name    = "family-watch"
  role             = aws_iam_role.family_watch.arn
  handler          = "index.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  timeout          = 30
  memory_size      = 128
  filename         = data.archive_file.family_watch.output_path
  source_code_hash = data.archive_file.family_watch.output_base64sha256
  environment {
    variables = {
      SNS_TOPIC_ARN       = aws_sns_topic.cost_alerts.arn
      ANNOUNCED_PARAMETER = aws_ssm_parameter.family_watch_announced.name
      PROBE_REGION        = "us-east-1"
      FAMILY              = jsonencode(local.family_watch_places)
      PEOPLE              = jsonencode({ (aws_iam_role.jumpbox_admin[0].name) = "the owner's jumpbox" })
    }
  }
  tags       = { Name = "family-watch" }
  depends_on = [aws_cloudwatch_log_group.family_watch, aws_iam_role_policy.family_watch]
}

resource "aws_lambda_permission" "family_watch" {
  for_each      = { report = aws_cloudwatch_event_rule.family_watch.arn, probe = aws_cloudwatch_event_rule.family_watch_probe.arn }
  statement_id  = "AllowEventBridge-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.family_watch.function_name
  principal     = "events.amazonaws.com"
  source_arn    = each.value
}

# What could not be reported after three tries, kept for two weeks.
resource "aws_sqs_queue" "family_watch_failed" {
  name                      = "family-watch-failed"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_lambda_function_event_invoke_config" "family_watch" {
  function_name                = aws_lambda_function.family_watch.function_name
  maximum_retry_attempts       = 2
  maximum_event_age_in_seconds = 3600
  destination_config {
    on_failure { destination = aws_sqs_queue.family_watch_failed.arn }
  }
}

# ---------------------------------------------------------------- is it still looking
resource "aws_cloudwatch_event_rule" "family_watch_probe" {
  name                = "family-watch-probe"
  schedule_expression = "rate(1 hour)"
}

resource "aws_cloudwatch_event_target" "family_watch_probe" {
  rule      = aws_cloudwatch_event_rule.family_watch_probe.name
  target_id = "family-watch"
  arn       = aws_lambda_function.family_watch.arn
  input     = jsonencode({ probe = true })
}

resource "aws_cloudwatch_metric_alarm" "family_watch_silent" {
  alarm_name          = "family-watch-silent"
  alarm_description   = "Nobody would hear of a change to Family's protections now. The hourly test of that alarm has not arrived for three hours. See family-watch.tf."
  namespace           = "Family/Watch"
  metric_name         = "ProbeArrived"
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "family_watch_failed" {
  alarm_name          = "family-watch-unreported"
  alarm_description   = "A change to Family's protections could not be reported. It waits in the queue family-watch-failed. See family-watch.tf."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.family_watch_failed.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
}
