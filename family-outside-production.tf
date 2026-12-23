# family-outside-production.tf -- the outside watcher asks production too, from the apply that opens it to the public
# (family-production-public.tf; dolphin-labs #8192, line 36). Until local.family_production_public_enabled there is
# nothing here: no target, no alarm.
#
# The same checks as staging's, from both regions: the API's /healthz, with what it says of its database's rules, its
# sweep and an unread slot; sync's connection path on its own host, zero-cache's own 404; and the certificate. They send
# the way staging's do, not through production's own family-alerts, so that nothing of Family's account or region has
# to work for the owner to hear of it. The opening apply may send one "not answering" and its recovery: an alarm can
# look before the first result.
#
# COST once on: about $5 a month, and about $2 more with the second region.

locals {
  family_outside_production_site = "production"
  family_outside_production_targets = {
    api  = { host = local.family_production_api_host, path = "/healthz", status = 200, says = { family = "on" }, rules = true }
    sync = { host = local.family_production_sync_host, path = "/sync/v1/connect", status = 404, says = { error = "Not Found", statusCode = 404 }, rules = false }
  }
  family_outside_production_asks = [for service, target in local.family_outside_production_targets :
    merge(target, { site = local.family_outside_production_site, service = service })
  if local.family_production_public_enabled]
  # From production's own targets: one added to staging's alone must not give production an alarm that nothing feeds.
  family_outside_production_checks = { for pair in setproduct(keys(local.family_outside_production_targets), local.family_outside_networks) :
  "${pair[0]}-${lower(pair[1])}" => { service = pair[0], network = pair[1] } if local.family_production_public_enabled }
  # What /healthz says of the database, each with how many readings in a row and what the message says.
  family_outside_production_words = { for key, word in {
    database-rules-differ  = { metric = "RulesDiffer", minutes = 1, says = "Its database's access rules are not as they were set. Treat it as urgent." }
    database-rules-unclear = { metric = "RulesUnclear", minutes = 5, says = "Its database's access rules could not be checked." }
    sweep-late             = { metric = "SweepLate", minutes = 5, says = "What is due for deletion is not being swept, or the API does not say." }
    slot-unread            = { metric = "SlotUnread", minutes = 15, says = "A replication slot is not being read and fills the disk, or the API cannot tell." }
  } : key => word if local.family_production_public_enabled }
}

resource "aws_cloudwatch_metric_alarm" "family_outside_production" {
  for_each            = local.family_outside_production_checks
  alarm_name          = "family-prod-${each.key}-silent"
  alarm_description   = "Family's ${each.value.service} on production has not answered over ${each.value.network} for 5 minutes. Sends nothing itself."
  namespace           = "FamilyOutside"
  metric_name         = "Answered"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 5
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  dimensions = {
    Site    = local.family_outside_production_site
    Service = each.value.service
    Network = each.value.network
  }
}

resource "aws_cloudwatch_composite_alarm" "family_outside_production" {
  count             = local.family_production_public_enabled ? 1 : 0
  alarm_name        = "family-prod-not-answering"
  alarm_description = "Family's production has not answered from outside for 5 minutes. Which part (api or sync, IPv4 or IPv6) is in the alarm's reason. First look at the ECS service's events in the production account."
  alarm_rule        = join(" OR ", [for key in sort(keys(aws_cloudwatch_metric_alarm.family_outside_production)) : "ALARM(\"${aws_cloudwatch_metric_alarm.family_outside_production[key].alarm_name}\")"])
  alarm_actions     = [aws_sns_topic.cost_alerts.arn]
  ok_actions        = [aws_sns_topic.cost_alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "family_outside_production_words" {
  for_each            = local.family_outside_production_words
  alarm_name          = "family-prod-${each.key}"
  alarm_description   = "Family's production: ${each.value.says} (dolphin-labs docs/family/PRODUCTION.md)"
  namespace           = "FamilyOutside"
  metric_name         = each.value.metric
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = each.value.minutes
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "ignore"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  dimensions          = { Site = local.family_outside_production_site }
}

resource "aws_cloudwatch_metric_alarm" "family_outside_production_certificate" {
  for_each            = toset([for days in ["14", "7"] : days if local.family_production_public_enabled])
  alarm_name          = "family-prod-certificate-under-${each.key}-days"
  alarm_description   = "A public certificate of Family's production has under ${each.key} days left and has not renewed."
  namespace           = "FamilyOutside"
  metric_name         = "CertificateDays"
  statistic           = "Minimum"
  period              = 60
  evaluation_periods  = 5
  comparison_operator = "LessThanThreshold"
  threshold           = tonumber(each.key)
  treat_missing_data  = "ignore"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  dimensions          = { Site = local.family_outside_production_site }
}

# ------------------------------------------------------------ the second region's, where there is one
resource "aws_cloudwatch_metric_alarm" "outside_second_production" {
  for_each            = local.family_outside_second == 1 ? local.family_outside_production_checks : {}
  provider            = aws.outside_second
  alarm_name          = "family-prod-${each.key}-silent"
  alarm_description   = "Family's ${each.value.service} on production has not answered over ${each.value.network} for 5 minutes, seen from ${var.family_outside_second_region}. Sends nothing itself."
  namespace           = "FamilyOutside"
  metric_name         = "Answered"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 5
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  dimensions = {
    Site    = local.family_outside_production_site
    Service = each.value.service
    Network = each.value.network
  }
}

resource "aws_cloudwatch_composite_alarm" "outside_second_production" {
  count             = local.family_production_public_enabled ? local.family_outside_second : 0
  provider          = aws.outside_second
  alarm_name        = "family-prod-not-answering"
  alarm_description = "Family's production has not answered for 5 minutes, seen from ${var.family_outside_second_region}."
  alarm_rule        = join(" OR ", [for key in sort(keys(aws_cloudwatch_metric_alarm.outside_second_production)) : "ALARM(\"${aws_cloudwatch_metric_alarm.outside_second_production[key].alarm_name}\")"])
  alarm_actions     = [module.family_outside_alerts[0].ingress_topic_arn]
  ok_actions        = [module.family_outside_alerts[0].ingress_topic_arn]
}
