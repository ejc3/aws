# Each promise of the design that stops being true tells the owner (KEY-COPIES.md, "The heartbeat and the alarms"). What
# the service says of itself is in Family/Copies, and what the watcher sees is in Family/CopiesWatch. Lambda's own numbers
# say whether the two functions ran, since a function that stops can't.
#
# No number here while the service is silent: that is the first alarm's to say, and the others stay as they are.

locals {
  hour = 3600
  # over: the most that is still right
  service_alarms = {
    deletion-late = { metric = "DeletionLateSeconds", over = local.hour, says = "A deletion of a household or an account is more than an hour late. Its key still opens what it sealed." }
    wipe-owed     = { metric = "WipeOwedSeconds", over = local.hour, says = "The lock of a destroyed key has not been wiped in both Regions for more than an hour." }
    lock-faults   = { metric = "LockFaults", over = 0, says = "A lock on one of Family's keys is missing in both Regions, or doesn't open its key. The last copy that has the key ends 11 days later: repair it before." }
    key-waits     = { metric = "KeyWaitsSeconds", over = 600, says = "Somebody has been waiting for a new key for more than 10 minutes, such as for a new household." }
    not-copied    = { metric = "OldestUnconfirmedSeconds", over = 600, says = "Changes to Family's keys have not been copied out of Cloudflare for more than 10 minutes." }
  }
  watch_alarms = {
    overdue            = { metric = "OverdueCopies", over = 0, says = "A copy of Family's keys is still there after the day it had to be gone. It may hold a deleted household's key: Family's 37-day promise." }
    deletion-late-seen = { metric = "LateDeletions", over = 0, says = "By the deletion records in the bucket, a deletion is more than an hour late." }
    no-daily-set       = { metric = "NewestSetHours", over = 26, says = "No whole daily set of Family's keys that a restore could use has arrived for 26 hours. If the directory is lost and not restored within 20 days of the last one, every household is lost." }
    lifecycle          = { metric = "LifecycleLate", over = 0, says = "S3's own rules for ending old copies are not working. The purge still ends them, without a second line." }
  }
  # Clean runs wanted in a day (the purge) or in 6 hours (the watcher).
  silence_alarms = {
    purge = { period = 24 * local.hour, says = "The purge of Family's old key copies failed in every run of a day, or did not run." }
    watch = { period = 6 * local.hour, says = "Nothing could tell for 6 hours whether Family's old key copies end on time." }
  }
}

# An alarm may name a topic that isn't there, and then tells nobody. This fails the plan instead.
data "aws_sns_topic" "alarms" {
  provider = aws.copies
  name     = element(split(":", var.alarm_topic_arn), 5)
}

resource "aws_cloudwatch_metric_alarm" "quiet" {
  provider            = aws.copies
  alarm_name          = "${local.prefix}-quiet"
  alarm_description   = "Family's key service has not reported for 15 minutes. While it is silent, its other alarms can't tell."
  namespace           = local.metric_space
  metric_name         = "Heartbeat"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 3
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  actions_enabled     = var.armed
  alarm_actions       = [var.alarm_topic_arn]
  ok_actions          = [var.alarm_topic_arn]
  tags                = local.tags
}

resource "aws_cloudwatch_metric_alarm" "service" {
  provider            = aws.copies
  for_each            = local.service_alarms
  alarm_name          = "${local.prefix}-${each.key}"
  alarm_description   = each.value.says
  namespace           = local.metric_space
  metric_name         = each.value.metric
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = each.value.over
  treat_missing_data  = "ignore"
  actions_enabled     = var.armed
  alarm_actions       = [var.alarm_topic_arn]
  ok_actions          = [var.alarm_topic_arn]
  tags                = local.tags
}

resource "aws_cloudwatch_metric_alarm" "watch" {
  provider            = aws.copies
  for_each            = local.watch_alarms
  alarm_name          = "${local.prefix}-${each.key}"
  alarm_description   = each.value.says
  namespace           = "Family/CopiesWatch"
  metric_name         = each.value.metric
  dimensions          = { Environment = var.name }
  statistic           = "Maximum"
  period              = local.hour
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = each.value.over
  treat_missing_data  = "ignore"
  actions_enabled     = var.armed
  alarm_actions       = [var.alarm_topic_arn]
  ok_actions          = [var.alarm_topic_arn]
  tags                = local.tags
}

resource "aws_cloudwatch_metric_alarm" "silence" {
  provider            = aws.copies
  for_each            = local.silence_alarms
  alarm_name          = "${local.prefix}-${each.key}-silent"
  alarm_description   = each.value.says
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  evaluation_periods  = 1
  treat_missing_data  = "breaching"
  actions_enabled     = var.armed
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
        dimensions  = { FunctionName = aws_lambda_function.function[each.key].function_name }
        period      = each.value.period
        stat        = "Sum"
      }
    }
  }
}
