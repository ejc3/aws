# Who is told, and when: a try that was refused, an hourly look that found something, and an hourly look that didn't happen.
# Each hand-out sends its own message first (handout.py). What AWS refuses before a function runs is in the account's records, which
# family-watch-accounts.tf reads.

resource "aws_cloudwatch_metric_alarm" "refused" {
  provider            = aws.copies
  for_each            = { approver = "refused", handout = "refused", phone = "failed" }
  alarm_name          = "${local.roles[each.key]}-${each.value}"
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

# A message that is held back is no error, and after some hours it is dropped. The code in it is good for a quarter of an hour.
resource "aws_cloudwatch_metric_alarm" "held_back" {
  provider            = aws.copies
  alarm_name          = "${local.roles.phone}-held-back"
  alarm_description   = "The function that ${local.function_says.phone} wasn't let run, so a message is waiting."
  namespace           = "AWS/Lambda"
  metric_name         = "Throttles"
  dimensions          = { FunctionName = aws_lambda_function.function["phone"].function_name }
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

# Two of its own, so that a second thing is told while the first is on already. One number an hour, and none counts as fine: so each goes off
# and on again, and the owner hears it every hour for as long as it is so.
resource "aws_cloudwatch_metric_alarm" "check" {
  provider = aws.copies
  for_each = {
    off   = { metric = "RulesOff", says = "The rules on Family's recovery key are off. Told every hour until they are back on." }
    found = { metric = "Wrong", says = "The rules on Family's recovery key don't hold or can't be told, the statement about them is missing or wrong, or something stands in its tables that no function wrote: told every hour. Or no copy of the keys was opened for 15 days or more: told daily, and at most 4 days are left in which the last opened one is still there. The function's log says which." }
  }
  alarm_name          = "${local.roles.check}-${each.key}"
  alarm_description   = each.value.says
  namespace           = "Family/RecoveryKey"
  metric_name         = each.value.metric
  dimensions          = { Environment = local.settings.ENVIRONMENT }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [var.alarm_topic_arn]
  tags                = local.tags
}

# From Lambda's own numbers, which nobody else can write: whoever may write a log line could make up one of the look's.
resource "aws_cloudwatch_metric_alarm" "check_silent" {
  provider            = aws.copies
  alarm_name          = "${local.roles.check}-silent"
  alarm_description   = "Nobody has looked for 3 hours whether the rules on Family's recovery key hold, or each look failed."
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  evaluation_periods  = 1
  treat_missing_data  = "breaching"
  alarm_actions       = [var.alarm_topic_arn]
  ok_actions          = [var.alarm_topic_arn]
  tags                = local.tags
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
        dimensions  = { FunctionName = aws_lambda_function.function["check"].function_name }
        period      = 10800
        stat        = "Sum"
      }
    }
  }
}
