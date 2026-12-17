mock_provider "aws" {

  mock_data "aws_caller_identity" {
    defaults = { account_id = "111122223333" }
  }

  mock_data "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-west-1:111122223333:family-alerts" }
  }

  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-west-1:111122223333:family-prod-ses-feedback" }
  }

  mock_resource "aws_sesv2_configuration_set" {
    defaults = { arn = "arn:aws:ses:us-west-1:111122223333:configuration-set/family-prod-sign-in" }
  }
}

mock_provider "cloudflare" {}

variables {
  account_id    = "111122223333"
  zone_id       = "0123456789abcdef0123456789abcdef"
  sender_domain = "family-mail.example.com"
  dmarc_reports = "dmarc@example.com"
}

run "raw_feedback_stays_on_its_exact_topic" {
  command = apply

  assert {
    condition = (
      output.configuration_set.name == "family-prod-sign-in" &&
      output.configuration_set.arn == "arn:aws:ses:us-west-1:111122223333:configuration-set/family-prod-sign-in" &&
      aws_sesv2_configuration_set_event_destination.feedback.event_destination[0].enabled &&
      toset(aws_sesv2_configuration_set_event_destination.feedback.event_destination[0].matching_event_types) == toset(["BOUNCE", "COMPLAINT"]) &&
      aws_sesv2_configuration_set_event_destination.feedback.event_destination[0].sns_destination[0].topic_arn == aws_sns_topic.feedback.arn &&
      toset(aws_sesv2_account_suppression_attributes.family.suppressed_reasons) == toset(["BOUNCE", "COMPLAINT"])
    )
    error_message = "The sign-in set must send only bounces and complaints to its own topic and suppress those recipients in SES."
  }

  assert {
    condition = jsondecode(aws_sns_topic_policy.feedback.policy) == jsondecode(jsonencode({
      Version = "2012-10-17"
      Statement = [
        {
          Sid       = "AllowFamilyConfigurationSet"
          Effect    = "Allow"
          Principal = { Service = "ses.amazonaws.com" }
          Action    = "sns:Publish"
          Resource  = "arn:aws:sns:us-west-1:111122223333:family-prod-ses-feedback"
          Condition = {
            StringEquals = {
              "aws:SourceAccount" = "111122223333"
              "aws:SourceArn"     = "arn:aws:ses:us-west-1:111122223333:configuration-set/family-prod-sign-in"
            }
          }
        },
        {
          Sid       = "DenyOtherPublishers"
          Effect    = "Deny"
          Principal = "*"
          Action    = "sns:Publish"
          Resource  = "arn:aws:sns:us-west-1:111122223333:family-prod-ses-feedback"
          Condition = {
            ArnNotEquals = { "aws:SourceArn" = "arn:aws:ses:us-west-1:111122223333:configuration-set/family-prod-sign-in" }
          }
        },
        {
          Sid       = "DenyRawFeedbackSubscriptions"
          Effect    = "Deny"
          Principal = "*"
          Action    = "sns:Subscribe"
          Resource  = "arn:aws:sns:us-west-1:111122223333:family-prod-ses-feedback"
        }
      ]
    }))
    error_message = "The raw topic grants only the exact SES configuration set and cannot forward feedback to a subscriber."
  }
}

run "only_aggregate_alarm_actions_reach_family_alerts" {
  command = apply

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.reputation["bounce"].metric_name == "Reputation.BounceRate" &&
      aws_cloudwatch_metric_alarm.reputation["bounce"].threshold == 0.02 &&
      aws_cloudwatch_metric_alarm.reputation["complaint"].metric_name == "Reputation.ComplaintRate" &&
      aws_cloudwatch_metric_alarm.reputation["complaint"].threshold == 0.0005 &&
      alltrue([
        for alarm in aws_cloudwatch_metric_alarm.reputation : (
          alarm.namespace == "AWS/SES" &&
          alarm.treat_missing_data == "ignore" &&
          length(coalesce(alarm.dimensions, {})) == 0 &&
          alarm.comparison_operator == "GreaterThanThreshold" &&
          toset(alarm.alarm_actions) == toset(["arn:aws:sns:us-west-1:111122223333:family-alerts"])
        )
      ])
    )
    error_message = "Only dimensionless account metrics above the approved thresholds reach the A6 alert path."
  }

  assert {
    condition = (
      cloudflare_dns_record.dmarc.name == "_dmarc.family-mail.example.com" &&
      !cloudflare_dns_record.dmarc.proxied &&
      cloudflare_dns_record.dmarc.content == "\"v=DMARC1; p=none; rua=mailto:dmarc@example.com\""
    )
    error_message = "DMARC starts in monitoring mode and sends only aggregate reports."
  }
}

run "suppression_refuses_the_wrong_account" {
  command = plan

  variables {
    account_id = "444455556666"
  }

  expect_failures = [aws_sesv2_account_suppression_attributes.family]
}
