terraform {
  required_providers {
    aws        = { source = "hashicorp/aws" }
    cloudflare = { source = "ejc3/cloudflare" }
  }
}

variable "account_id" {
  type = string
}

variable "zone_id" {
  type = string
}

variable "sender_domain" {
  type = string
}

variable "dmarc_reports" {
  type      = string
  sensitive = true

  validation {
    condition     = can(regex("^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+$", var.dmarc_reports))
    error_message = "DMARC must use a single aggregate report mailbox."
  }
}

data "aws_caller_identity" "current" {}

# A6 owns the topic, owner subscription, and Family bot. These alarms require that topic.
data "aws_sns_topic" "family_alerts" {
  name = "family-alerts"
}

locals {
  tags = { App = "family-prod" }
  alarms = {
    bounce = {
      metric    = "Reputation.BounceRate"
      threshold = 0.02
    }
    complaint = {
      metric    = "Reputation.ComplaintRate"
      threshold = 0.0005
    }
  }
}

resource "aws_sesv2_configuration_set" "family" {
  configuration_set_name = "family-prod-sign-in"
  tags                   = local.tags

  # Amazon answers with delivery options nobody set (`max_delivery_seconds = 0`), which the provider
  # rejects if written back. Matches `family-staging-alerts.tf` (#1676 / #1680) so plans stay clean.
  lifecycle {
    ignore_changes = [delivery_options]
  }
}

resource "aws_sesv2_account_suppression_attributes" "family" {
  suppressed_reasons = ["BOUNCE", "COMPLAINT"]

  lifecycle {
    precondition {
      condition     = data.aws_caller_identity.current.account_id == var.account_id
      error_message = "Only the designated Family production account may receive the account-wide SES suppression settings."
    }
  }
}

resource "aws_sns_topic" "feedback" {
  name = "family-prod-ses-feedback"
  tags = local.tags
}

resource "aws_sns_topic_policy" "feedback" {
  arn = aws_sns_topic.feedback.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "AllowFamilyConfigurationSet"
        Effect    = "Allow"
        Principal = { Service = "ses.amazonaws.com" }
        Action    = "sns:Publish"
        Resource  = aws_sns_topic.feedback.arn
        Condition = {
          StringEquals = {
            "aws:SourceAccount" = data.aws_caller_identity.current.account_id
            "aws:SourceArn"     = aws_sesv2_configuration_set.family.arn
          }
        }
      },
      {
        Sid       = "DenyOtherPublishers"
        Effect    = "Deny"
        Principal = "*"
        Action    = "sns:Publish"
        Resource  = aws_sns_topic.feedback.arn
        Condition = {
          ArnNotEquals = { "aws:SourceArn" = aws_sesv2_configuration_set.family.arn }
        }
      },
      {
        Sid       = "DenyRawFeedbackSubscriptions"
        Effect    = "Deny"
        Principal = "*"
        Action    = "sns:Subscribe"
        Resource  = aws_sns_topic.feedback.arn
      }
    ]
  })
}

resource "aws_sesv2_configuration_set_event_destination" "feedback" {
  configuration_set_name = aws_sesv2_configuration_set.family.configuration_set_name
  event_destination_name = "private-feedback"

  event_destination {
    enabled              = true
    matching_event_types = ["BOUNCE", "COMPLAINT"]

    sns_destination {
      topic_arn = aws_sns_topic_policy.feedback.arn
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "reputation" {
  for_each            = local.alarms
  alarm_name          = "family-prod-ses-${each.key}-rate"
  alarm_description   = "Family production SES ${each.key} rate exceeded its limit. Stop sending and investigate in SES."
  namespace           = "AWS/SES"
  metric_name         = each.value.metric
  statistic           = "Average"
  period              = 300
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = each.value.threshold
  # Sparse traffic must not clear an alarm before a healthy datapoint arrives.
  treat_missing_data = "ignore"
  alarm_actions      = [data.aws_sns_topic.family_alerts.arn]
  tags               = local.tags
}

resource "cloudflare_dns_record" "dmarc" {
  zone_id = var.zone_id
  name    = "_dmarc.${var.sender_domain}"
  type    = "TXT"
  content = "\"v=DMARC1; p=none; rua=mailto:${var.dmarc_reports}\""
  proxied = false
  ttl     = 1
  comment = "Family SES aggregate reports. Review before changing the DMARC policy."
}

output "configuration_set" {
  value = {
    name = aws_sesv2_configuration_set_event_destination.feedback.configuration_set_name
    arn  = aws_sesv2_configuration_set.family.arn
  }

  depends_on = [
    aws_sesv2_account_suppression_attributes.family,
    aws_cloudwatch_metric_alarm.reputation,
  ]
}
