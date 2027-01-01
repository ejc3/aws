# What is watched from outside the keepers: the table of dolphin-labs dolphin-ci/runner/README.md, row by row. Each exists only while
# the keepers are on, so that "off" is never an alarm.
#
# Not here: a small job every hour, which shows that the whole road works. It is a workflow in dolphin-labs, made when the switch is
# turned; while none of its jobs is taken, `queue` below rings.

locals {
  # From the keepers' log. A word is counted only when it is said, so a quiet month costs nothing.
  words = {
    turns = {
      metric  = "TurnsTaken"
      pattern = "{ $.event = \"turn taken\" }"
    }
    frozen = {
      metric  = "Frozen"
      pattern = "{ $.event = \"frozen\" }"
    }
    unknown-word = {
      metric = "UnknownWord"
      # A poll that GitHub refused is logged with its status; this is one it answered.
      pattern = "{ ($.call = \"poll\") && ($.status NOT EXISTS) && ($.kind != \"RunnerJobRequest\") && ($.kind != \"JobCancellation\") }"
    }
  }

  # over: the alarm rings above it. period x periods: for how long.
  alarms = {
    turn = {
      metric = "TurnStillSeconds", statistic = "Maximum", over = 300, period = 60, periods = 1
      # GitHub gives a job up 10 minutes after its last renewal, and a second keeper takes over after 2.
      why = "No keeper has the turn, or none that GitHub answers, for 5 minutes. Every job they hold is lost 10 minutes after its last renewal. See whether the two tasks run (Spot may have no room) and what their log says."
    }
    turns = {
      metric = "TurnsTaken", statistic = "Sum", over = 5, period = 3600, periods = 1
      # One at a start, one each time Spot or a new version takes the holder away.
      why = "The turn changed hands more than 5 times in an hour: the keepers take it from each other, or end again and again. Each change stops new work for 2 minutes."
    }
    intent = {
      metric = "IntentSeconds", statistic = "Maximum", over = 300, period = 60, periods = 1
      # It is asked for every 10 seconds, and GitHub gives it up after 10 minutes.
      why = "A job was offered 5 minutes ago and is still not taken: GitHub's answer is not understood, or its message is too large for an item (400 KB). It fails 10 minutes after the offer."
    }
    owed = {
      metric = "OwedSeconds", statistic = "Maximum", over = 900, period = 60, periods = 1
      # A machine gets 5 minutes to answer, and its cloud may take some more to end it.
      why = "For 15 minutes a job has waited for somebody's word: its machine that the VM is gone, the cloud that the machine is, or GitHub that the job has ended. The log names the job; a machine whose disk is full cannot confirm."
    }
    frozen = {
      metric = "Frozen", statistic = "Sum", over = 1, period = 86400, periods = 1
      # One can be chance. Two in a day is a host with too many VMs.
      why = "More than one VM stood still for 5 minutes and was ended today: their host is too full."
    }
    no-runner = {
      metric = "NoRunnerReady", statistic = "Minimum", over = 0, period = 60, periods = 5
      # Each job uses its runner up, and the next one is there within seconds.
      why = "For 5 minutes no virtual runner has been registered and online, so GitHub gives no job. No registration can be had (see the desk's log), or the runner's version is too old."
    }
    unknown-word = {
      metric = "UnknownWord", statistic = "Sum", over = 0, period = 300, periods = 1
      # Once is enough: undocumented calls change without notice.
      why = "GitHub said a word on a runner's line that the keeper does not know: the protocol changed, or it wants a newer runner. The word is in the keeper's log. The way back is GitHub's own runner."
    }
    queue = {
      metric = "MacQueuedSeconds", statistic = "Maximum", over = 600, period = 300, periods = 1
      # A ready runner is given its job within seconds; the launcher looks every 2 minutes.
      why = "A job for a virtual runner has waited at GitHub for more than 10 minutes, whatever the other alarms say."
    }
  }
}

resource "aws_cloudwatch_log_metric_filter" "word" {
  for_each       = var.enabled ? local.words : {}
  name           = "${local.name}-${each.key}"
  log_group_name = aws_cloudwatch_log_group.keeper.name
  pattern        = each.value.pattern
  metric_transformation {
    name      = each.value.metric
    namespace = "RunnerKeeper"
    value     = "1"
  }
}

# No figure is no trouble: the watch sends one only when something is wrong. That it runs is the alarm after this one.
resource "aws_cloudwatch_metric_alarm" "keeper" {
  for_each            = var.enabled ? local.alarms : {}
  alarm_name          = "${local.name}-${each.key}"
  alarm_description   = each.value.why
  namespace           = each.key == "queue" ? "GitHubAppRunner" : "RunnerKeeper"
  metric_name         = each.value.metric
  dimensions          = each.key == "queue" ? { LabelSet = "dolphin-virtual" } : {}
  statistic           = each.value.statistic
  comparison_operator = "GreaterThanThreshold"
  threshold           = each.value.over
  period              = each.value.period
  evaluation_periods  = each.value.periods
  datapoints_to_alarm = each.value.periods
  treat_missing_data  = "notBreaching"
  alarm_actions       = var.alarm_actions
  ok_actions          = var.alarm_actions
}

# Of the watch's rounds alone (its alias), never of a registration: one that a keeper was given says nothing about the watch. No figure
# at all is trouble here.
resource "aws_cloudwatch_metric_alarm" "watch" {
  count               = local.on
  alarm_name          = "${local.name}-watch"
  alarm_description   = "The watch over the virtual runners' keepers has had no good round for 10 minutes, so its alarms say nothing: it does not run, or cannot read the table or GitHub. See the log of ${local.name}-desk."
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  treat_missing_data  = "breaching"
  alarm_actions       = var.alarm_actions
  ok_actions          = var.alarm_actions

  metric_query {
    id          = "good"
    label       = "Good rounds"
    expression  = "rounds - bad"
    return_data = true
  }

  dynamic "metric_query" {
    for_each = { rounds = "Invocations", bad = "Errors" }
    content {
      id = metric_query.key
      metric {
        namespace   = "AWS/Lambda"
        metric_name = metric_query.value
        dimensions = {
          FunctionName = aws_lambda_function.desk.function_name
          Resource     = "${aws_lambda_function.desk.function_name}:${aws_lambda_alias.watch[0].name}"
        }
        stat   = "Sum"
        period = 300
      }
    }
  }
}

output "desk_role_arn" { value = aws_iam_role.desk.arn }
output "alarm_arns" { value = concat([for a in aws_cloudwatch_metric_alarm.keeper : a.arn], [for a in aws_cloudwatch_metric_alarm.watch : a.arn]) }
output "image" {
  value = { repository = aws_ecr_repository.keeper.repository_url, role = aws_iam_role.image_writer.arn }
}
