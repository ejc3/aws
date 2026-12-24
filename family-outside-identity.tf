# family-outside-identity.tf -- the outside watcher also asks Family's key directory (dolphin-labs #8192), staging's first.
#
# It is a Cloudflare Worker: nothing in AWS runs it, so nothing in AWS would notice it gone. The first watcher's two
# functions ask GET /health over IPv4 and IPv6 each minute. The second region's copy does not. What it says, one message when each starts and one when it is over:
#   - not answering: no healthy answer (200) for 5 minutes, over either.
#   - unwell: deleted people's fingerprints have outlasted their day, or the birth dates aren't open, 3 readings in a row. One message, also if the other one follows while it is on.
#   - household open: a person's access was ended and Family has not closed the household, 3 readings in a row. The same number, and an alarm of its own, so that nothing hides it.
#   - case waits: something waits for a person, who has to decide by a day (endingWaits: long), or the next one.
#   - job stopped: the job that carries out deletions stands still, or nobody can tell (stopped, a word nobody knows, or none once waits_live).
# The last two come again every day, with how many wait and by which day: family-outside-waiting.tf.
#
# OFF, each environment for itself. In order: enabled; closing_expected once Family's key is on the service; waits_live once the version that says
# endingWaits is live there; off_is_wrong before real people can delete anything there.
#
# STAGING'S health address is behind Cloudflare Access. The watcher has a service token of its own, which opens that hostname, all of it, and no other (the
# policy is on the application in family-identity-stage.tf). It is in the parameter store, not in the functions' settings; whoever may
# read every parameter of this account can read it, and Terraform's state has it too. PRODUCTION'S answers everybody and needs none.
#
# COST, list prices, a month for each environment once on: $2.20. Five numbers $1.50 (Answered counts twice), and six alarms $0.70, one of which reads two numbers.
# family-outside-waiting.tf adds $0.20 for all of them together. The certificate has one alarm, at 14 days, since the daily message repeats it once waits_live is on.

locals {
  family_outside_identity = {
    stage = {
      enabled          = false
      site             = "identity-staging"
      says             = "staging"
      host             = local.family_identity_stage_hostname
      behind_access    = true
      closing_expected = false
      waits_live       = false
      off_is_wrong     = false
    }
    prod = {
      enabled          = false
      site             = "identity-production"
      says             = "production"
      host             = null # none is chosen yet
      behind_access    = false
      closing_expected = false
      waits_live       = false
      off_is_wrong     = false
    }
  }
  family_outside_identity_on     = { for env, one in local.family_outside_identity : env => one if one.enabled }
  family_outside_identity_access = { for env, one in local.family_outside_identity_on : env => one if one.behind_access }
  family_outside_identity_asks = [for env, one in local.family_outside_identity_on : merge({
    site    = one.site, service = "identity", host = one.host, path = "/health", status = 200, says = {}, promises = true,
    closing = one.closing_expected, waits_live = one.waits_live, off_is_wrong = one.off_is_wrong,
  }, one.behind_access ? { access = aws_ssm_parameter.family_outside_identity[env].name } : {})]
  # What the first watcher's functions ask: Family, as both regions do, and the directory.
  family_outside_asks_here = jsonencode(concat(jsondecode(local.family_outside_asks), local.family_outside_identity_asks))

  # What the directory says of itself, each with how many readings in a row, from which value on, and what the message says.
  family_outside_identity_words = {
    unwell         = { metric = "Unwell", minutes = 3, from = 1, says = "answers, and says that something is wrong, or more than one thing. GET /health says what: index (a deleted person's fingerprints have outlasted their day), dates (the birth dates aren't open, and what needs one is refused) or householdClosing (which has an alarm of its own)." }
    household-open = { metric = "Unwell", minutes = 3, from = 2, says = "ended a person's access and Family has not closed the household, or it cannot tell. The keys go out again after an hour: look now. The Worker's log names the household." }
    case-waits     = { metric = "EndingWaits", minutes = 2, from = 1, says = "has something that waits for a person, who has to decide by a day, or its job that carries out deletions stands still. A message each day says how many and until when. The Worker's log says what." }
    job-stopped    = { metric = "EndingWaits", minutes = 2, from = 2, says = "says that its job that carries out deletions stands still, or doesn't say how it is. Nothing that is due is deleted meanwhile. The Worker's log says why." }
  }
  family_outside_identity_word_alarms = { for pair in setproduct(keys(local.family_outside_identity_on), keys(local.family_outside_identity_words)) :
  "${pair[0]}-${pair[1]}" => merge(local.family_outside_identity_words[pair[1]], { env = pair[0], name = pair[1] }) }
}

resource "cloudflare_zero_trust_access_service_token" "family_outside_identity" {
  for_each   = local.family_outside_identity_access
  account_id = var.cloudflare_account_id
  name       = "dolphin-labs-family-identity-${each.key}-watcher"
  duration   = "8760h"
}

resource "cloudflare_zero_trust_access_policy" "family_outside_identity" {
  for_each         = local.family_outside_identity_access
  account_id       = var.cloudflare_account_id
  name             = "Family ${each.value.says} identity watcher"
  decision         = "non_identity"
  session_duration = "24h"

  include = [{
    service_token = {
      token_id = cloudflare_zero_trust_access_service_token.family_outside_identity[each.key].id
    }
  }]
}

check "family_outside_identity_token_lasts" {
  assert {
    condition     = alltrue([for token in cloudflare_zero_trust_access_service_token.family_outside_identity : timecmp(plantimestamp(), timeadd(token.expires_at, "-1440h")) < 0])
    error_message = "The token with which the outside watcher reaches Family's key directory ends within 60 days: raise its duration (family-outside-identity.tf)."
  }
}

resource "aws_ssm_parameter" "family_outside_identity" {
  for_each    = local.family_outside_identity_access
  name        = "/family-outside/identity-${each.key}-access"
  description = "The outside watcher's Access token for Family's ${each.value.says} key directory (family-outside-identity.tf). For its two functions."
  type        = "SecureString"
  value = jsonencode({
    "CF-Access-Client-Id"     = cloudflare_zero_trust_access_service_token.family_outside_identity[each.key].client_id
    "CF-Access-Client-Secret" = cloudflare_zero_trust_access_service_token.family_outside_identity[each.key].client_secret
  })
}

resource "aws_iam_role_policy" "family_outside_identity" {
  for_each = local.family_outside_identity_access
  name     = "read-the-access-token-${each.key}"
  role     = aws_iam_role.family_outside.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "ReadItsOwnToken"
      Effect   = "Allow"
      Action   = "ssm:GetParameter"
      Resource = aws_ssm_parameter.family_outside_identity[each.key].arn
    }]
  })
}

# One alarm over both networks. In a sum CloudWatch takes a missing value for 0, so a network that is silent gives 1, and with both there is nothing, which counts as silence too.
# No FILL: it would take a newest minute that is only late for a failed one.
resource "aws_cloudwatch_metric_alarm" "family_outside_identity" {
  for_each            = local.family_outside_identity_on
  alarm_name          = "family-${each.value.site}-not-answering"
  alarm_description   = "Family's ${each.value.says} key directory has not answered healthy from outside for 5 minutes, over IPv4 or IPv6, so nobody can tell whether a case waits for a person there. The log of the functions family-outside-ipv4 and -ipv6 says which and why (and, at 503, which part). A status 302 or 403 means the watcher's own Access token is refused or has run out."
  comparison_operator = "LessThanThreshold"
  threshold           = 2
  evaluation_periods  = 5
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  metric_query {
    id          = "both"
    expression  = "ipv4 + ipv6"
    label       = "Networks over which it answers"
    return_data = true
  }
  dynamic "metric_query" {
    for_each = local.family_outside_networks
    content {
      id = lower(metric_query.value)
      metric {
        namespace   = "FamilyOutside"
        metric_name = "Answered"
        dimensions  = { Site = each.value.site, Service = "identity", Network = metric_query.value }
        period      = 60
        stat        = "Maximum"
      }
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "family_outside_identity_words" {
  for_each            = local.family_outside_identity_word_alarms
  alarm_name          = "family-${local.family_outside_identity[each.value.env].site}-${each.value.name}"
  alarm_description   = "Family's ${local.family_outside_identity[each.value.env].says} key directory ${each.value.says}"
  namespace           = "FamilyOutside"
  metric_name         = each.value.metric
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = each.value.minutes
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = each.value.from
  treat_missing_data  = "ignore" # not answering is no all-clear: the alarm on that speaks, and this one stays as it is
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  dimensions          = { Site = local.family_outside_identity[each.value.env].site }
}

# The directory's host has a certificate of its own, not Family's.
resource "aws_cloudwatch_metric_alarm" "family_outside_identity_certificate" {
  for_each            = local.family_outside_identity_on
  alarm_name          = "family-${each.value.site}-certificate-under-14-days"
  alarm_description   = "The public certificate of ${each.value.host} has under 14 days left and has not renewed. Look at it in Cloudflare."
  namespace           = "FamilyOutside"
  metric_name         = "CertificateDays"
  statistic           = "Minimum"
  period              = 60
  evaluation_periods  = 5
  comparison_operator = "LessThanThreshold"
  threshold           = 14
  treat_missing_data  = "ignore"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  dimensions          = { Site = each.value.site }
}
