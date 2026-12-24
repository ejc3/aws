# Who is told, and when: a try that was refused, an hourly look that found something, and an hourly look that didn't happen.
# Each hand-out sends its own message first (handout.py). What AWS refuses before a function runs is in the account's records, which
# family-watch-accounts.tf reads.

resource "aws_cloudwatch_metric_alarm" "refused" {
  provider            = aws.copies
  for_each            = toset(["approver", "handout"])
  alarm_name          = "${local.roles[each.key]}-refused"
  alarm_description   = "The function that ${local.function_says[each.key]} refused somebody, or failed."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.function[each.key].function_name }
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [var.alarm_topic_arn]
  tags                = local.tags
}

resource "aws_cloudwatch_event_rule" "check" {
  provider            = aws.copies
  name                = local.roles.check
  description         = "Whether the rules on Family's recovery key hold, each hour."
  schedule_expression = "cron(35 * * * ? *)"
  tags                = local.tags
}

resource "aws_cloudwatch_event_target" "check" {
  provider = aws.copies
  rule     = aws_cloudwatch_event_rule.check.name
  arn      = aws_lambda_function.function["check"].arn
}

resource "aws_lambda_permission" "check" {
  provider      = aws.copies
  statement_id  = "AllowSchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.function["check"].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.check.arn
}

resource "aws_cloudwatch_metric_alarm" "check" {
  provider            = aws.copies
  alarm_name          = "${local.roles.check}-found"
  alarm_description   = "The rules on Family's recovery key are off or don't hold, the statement about them is missing, or something stands in its tables that no function wrote."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.function["check"].function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "ignore" # one run an hour: it stays as it is until the next one
  alarm_actions       = [var.alarm_topic_arn]
  ok_actions          = [var.alarm_topic_arn]
  tags                = local.tags
}

resource "aws_cloudwatch_metric_alarm" "check_silent" {
  provider            = aws.copies
  alarm_name          = "${local.roles.check}-silent"
  alarm_description   = "Nobody has looked for 3 hours whether the rules on Family's recovery key hold."
  namespace           = "AWS/Lambda"
  metric_name         = "Invocations"
  dimensions          = { FunctionName = aws_lambda_function.function["check"].function_name }
  statistic           = "Sum"
  period              = 10800
  evaluation_periods  = 1
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  alarm_actions       = [var.alarm_topic_arn]
  ok_actions          = [var.alarm_topic_arn]
  tags                = local.tags
}
