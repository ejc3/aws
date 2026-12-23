# family-outside-website.tf -- the outside watcher also asks Family's staging website (dolphin-labs #8192).
#
# The website is the Cloudflare Worker family-stage: nothing in AWS would notice it failing. The first watcher's two
# functions ask, over IPv4 and IPv6 each minute, its front page (the static files) and /api/health (which the Worker's
# own code answers). Not answering for 5 minutes, either of them over either network, sends once, and once when it is
# over. The site is behind Cloudflare Access; the watcher has a service token of its own for it.
#
# COST: about $2 a month (4 metrics, 4 alarms and the one over them).

locals {
  family_outside_website_site = "website-staging"
  family_outside_website_asks = [for service, path in { page = "/", worker = "/api/health" } : {
    site = local.family_outside_website_site, service = service, host = local.family_stage_hostname,
    path = path, status = 200, theirs = true, page = service == "page",
    says = service == "page" ? {} : { ok = true },
    headers = {
      "CF-Access-Client-Id"     = cloudflare_zero_trust_access_service_token.family_outside_website.client_id
      "CF-Access-Client-Secret" = cloudflare_zero_trust_access_service_token.family_outside_website.client_secret
    }
  }]
  family_outside_website_checks = {
    for pair in setproduct(["page", "worker"], local.family_outside_networks) :
    "${pair[0]}-${lower(pair[1])}" => { service = pair[0], network = pair[1] }
  }
}

resource "cloudflare_zero_trust_access_service_token" "family_outside_website" {
  account_id = var.cloudflare_account_id
  name       = "dolphin-labs-family-stage-watcher"
  duration   = "8760h"
}

resource "cloudflare_zero_trust_access_policy" "family_outside_website" {
  account_id       = var.cloudflare_account_id
  name             = "Family staging website watcher"
  decision         = "non_identity"
  session_duration = "24h"

  include = [{
    service_token = {
      token_id = cloudflare_zero_trust_access_service_token.family_outside_website.id
    }
  }]
}

resource "aws_cloudwatch_metric_alarm" "family_outside_website" {
  for_each            = local.family_outside_website_checks
  alarm_name          = "family-${local.family_outside_website_site}-${each.key}-silent"
  alarm_description   = "Family's staging website (${each.value.service}) has not answered over ${each.value.network} for 5 minutes. Sends nothing itself (family-outside-website.tf)."
  namespace           = "FamilyOutside"
  metric_name         = "Answered"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 5
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  dimensions = {
    Site    = local.family_outside_website_site
    Service = each.value.service
    Network = each.value.network
  }
}

resource "aws_cloudwatch_composite_alarm" "family_outside_website" {
  alarm_name        = "family-${local.family_outside_website_site}-not-answering"
  alarm_description = "Family's staging website has not answered from outside for 5 minutes. The log of the functions family-outside-ipv4 and -ipv6 says why. A status 302 or 403 is Access refusing the watcher: its token lasts a year, and terraform apply -replace=cloudflare_zero_trust_access_service_token.family_outside_website makes a new one. The site is the Worker family-stage."
  alarm_rule        = join(" OR ", [for key in sort(keys(aws_cloudwatch_metric_alarm.family_outside_website)) : "ALARM(\"${aws_cloudwatch_metric_alarm.family_outside_website[key].alarm_name}\")"])
  alarm_actions     = [aws_sns_topic.cost_alerts.arn]
  ok_actions        = [aws_sns_topic.cost_alerts.arn]
}
