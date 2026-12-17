# dolphin-alerts.tf: the owner's email on the Dolphin platform's alert topic.
#
# dolphin-labs-hq/dolphin-aws (ecs.tf) owns the topic `dolphin-alerts` in the Dolphin account: every alarm on its ECS
# cluster and services notifies it. The address is read here from people/addresses (people.tf), so it is never written
# into either repository. Like cost_alerts_email, an email subscription stays PendingConfirmation until the owner clicks
# the link AWS sends.

# Looked up by name through the Dolphin provider: no account id is written here (scripts/test-dolphin-account.py keeps
# references to it out of the management account's files).
data "aws_sns_topic" "dolphin_alerts" {
  provider = aws.dolphin
  name     = "dolphin-alerts"
}

# Filtered on the alarm message's JSON body (dolphin-labs#6009): a new or recreated alarm's first INSUFFICIENT_DATA to OK
# is not mailed, so a batch of new alarms is not 16 mails of nothing. Everything else passes: any alarm moving to a state
# other than OK, an OK after anything but INSUFFICIENT_DATA (ALARM to OK is the recovery notice), and JSON that is not an
# alarm. A body filter drops a message that is not JSON, so the plain-text notices (Budgets, the Config recorder) are
# published to dolphin-notices instead, below, which is not filtered.
resource "aws_sns_topic_subscription" "dolphin_alerts_owner" {
  provider            = aws.dolphin
  topic_arn           = data.aws_sns_topic.dolphin_alerts.arn
  protocol            = "email"
  endpoint            = local.browser_manager_owner
  filter_policy_scope = "MessageBody"
  filter_policy = jsonencode({
    "$or" = [
      { NewStateValue = [{ "anything-but" = "OK" }] },
      { OldStateValue = [{ "anything-but" = "INSUFFICIENT_DATA" }] },
      { AlarmName = [{ exists = false }] },
    ]
  })
}

# dolphin-aws (alerts-github.tf) owns this topic. Unfiltered, and a new subscription: it stays PendingConfirmation until the
# owner clicks the link AWS sends.
data "aws_sns_topic" "dolphin_notices" {
  provider = aws.dolphin
  name     = "dolphin-notices"
}

resource "aws_sns_topic_subscription" "dolphin_notices_owner" {
  provider  = aws.dolphin
  topic_arn = data.aws_sns_topic.dolphin_notices.arn
  protocol  = "email"
  endpoint  = local.browser_manager_owner
}
