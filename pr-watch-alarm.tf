# pr-watch-alarm.tf -- an alarm when the PR watch stops running (#1260).
#
# The watch (scripts/pr-watch/SKILL.md) runs as a recurring job inside the main jumpbox's interactive Claude sessions,
# every 30 minutes; the session that holds its heartbeat does the work (scripts/pr-watch/claim.sh). Nothing outside the
# box noticed when it stopped: a fix ready to merge then sat until someone looked (dolphin-labs#4140's post-mortem).
# Each claim by the owning session publishes PRWatch/Heartbeat; no heartbeat for 90 minutes (three runs) is a watch that
# has stopped: its session ended with no other session to take over, its job expired, or the jumpbox is down. Missing
# data is the signal. A heartbeat in any 30-minute period of the three keeps it quiet, so one slow run does not page.
resource "aws_cloudwatch_metric_alarm" "pr_watch_silent" {
  alarm_name          = "pr-watch-silent"
  comparison_operator = "LessThanThreshold"
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  threshold           = 1
  alarm_description   = "The PR watch on the main jumpbox has not run for 90 minutes: ready fixes in ejc3/aws and ejc3/agents-md are not being merged or applied. Start or prompt a Claude session there (its SessionStart hook recreates the /pr-watch job)."
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  namespace           = "PRWatch"
  metric_name         = "Heartbeat"
  statistic           = "SampleCount"
  period              = 1800
  treat_missing_data  = "breaching"
}
