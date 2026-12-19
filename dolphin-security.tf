# dolphin-security.tf
#
# Security monitoring for the Dolphin member account (dolphin-account.tf), built from here like its state bucket
# (dolphin-bootstrap.tf) and never from dolphin-aws. Trust runs one way: this account oversees the Dolphin account and
# nothing in the Dolphin account may write into this one. So, unlike dev-staging, the Dolphin account is NOT in
# local.security_account_ids and forwards nothing to the central bus:
#
# - GuardDuty runs in the Dolphin account's three regions (local.dolphin_security_regions: its workload region,
#   us-west-2 for Bedrock, us-east-1 for global-service events) with modules/security-region and forward_findings =
#   false, and this account is its GuardDuty ADMINISTRATOR by invitation, region by region. An administrator's EventBridge receives its members'
#   findings, so the existing security-forward-findings rule in each region of this account forwards Dolphin's findings
#   with no new path.
# - Posture (Config, Security Hub with the foundational standard, Inspector) runs in us-west-1, where Dolphin's
#   resources live. Config delivers to a bucket IN the Dolphin account. This account is its Security Hub administrator
#   (us-west-1), so control failures arrive the same way; Inspector findings, which the shared pattern leaves to
#   Inspector's own events, get one rule here (dolphin_security_inspector).
# - A Config aggregator here reads the Dolphin account's configuration (Config console, "dolphin" aggregator).
# - The account defaults (modules/security-defaults) apply in the same three regions.
#
# Why three regions and not all 17 as for dev-staging: every provider alias is another terraform-provider-aws process
# in every plan, and sixteen more took a plan on the 8 GB jumpbox to 73 of them and out of memory (2026-10-12, with
# credential lookups timing out). The other regions are closed to the Dolphin account by policy: a service control
# policy on the Dolphin OU (dolphin-region-scp.tf) denies every regional action outside these three.
#
# What it does not cover: the Dolphin account's CloudTrail control-plane alerts (root sign-in, StopLogging, IAM
# changes) that security-forward-audit raises for the other two accounts; they need an event path into this account.
# The organization trail still records every call there. One exception stays inside the Dolphin account: its Config
# recorder being stopped, deleted or changed alerts dolphin-alerts (dolphin_config_recorder, at the end).

locals {
  # Workload region of the Dolphin account: posture, Security Hub administration and the Config aggregator.
  dolphin_security_region = "us-west-1"
  # Every region with a module "dolphin_security_<region>" below (the tests hold the two lists equal).
  dolphin_security_regions = ["us-west-1", "us-west-2", "us-east-1"]
}

provider "aws" {
  alias  = "dolphin_us_east_1"
  region = "us-east-1"
  assume_role {
    role_arn = "arn:aws:iam::${aws_organizations_account.dolphin.id}:role/OrganizationAccountAccessRole"
  }
}

provider "aws" {
  alias  = "dolphin_us_west_2"
  region = "us-west-2"
  assume_role {
    role_arn = "arn:aws:iam::${aws_organizations_account.dolphin.id}:role/OrganizationAccountAccessRole"
  }
}

# ------------------------------------------------------------------------------------------------ Config bucket
resource "aws_s3_bucket" "dolphin_security_config" {
  provider = aws.dolphin
  bucket   = "dolphin-security-records-${aws_organizations_account.dolphin.id}"
  tags     = { Name = "dolphin-security-records", Purpose = "security-baseline", Managed = "terraform" }
  lifecycle { prevent_destroy = true }
}

resource "aws_s3_bucket_public_access_block" "dolphin_security_config" {
  provider                = aws.dolphin
  bucket                  = aws_s3_bucket.dolphin_security_config.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "dolphin_security_config" {
  provider = aws.dolphin
  bucket   = aws_s3_bucket.dolphin_security_config.id
  rule { object_ownership = "BucketOwnerEnforced" }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "dolphin_security_config" {
  provider = aws.dolphin
  bucket   = aws_s3_bucket.dolphin_security_config.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_s3_bucket_versioning" "dolphin_security_config" {
  provider = aws.dolphin
  bucket   = aws_s3_bucket.dolphin_security_config.id
  versioning_configuration { status = "Enabled" }
  lifecycle { prevent_destroy = true }
}

resource "aws_s3_bucket_lifecycle_configuration" "dolphin_security_config" {
  provider = aws.dolphin
  bucket   = aws_s3_bucket.dolphin_security_config.id
  rule {
    id     = "one-year-security-records"
    status = "Enabled"
    filter {}
    expiration { days = 365 }
    noncurrent_version_expiration { noncurrent_days = 365 }
    abort_incomplete_multipart_upload { days_after_initiation = 7 }
  }
  depends_on = [aws_s3_bucket_versioning.dolphin_security_config]
}

# The recorder writes with its own role (security-config-<region>, modules/security-region); Config itself checks the
# bucket as the service. Both are pinned to the Dolphin account.
resource "aws_s3_bucket_policy" "dolphin_security_config" {
  provider = aws.dolphin
  bucket   = aws_s3_bucket.dolphin_security_config.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "RequireTLS"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.dolphin_security_config.arn, "${aws_s3_bucket.dolphin_security_config.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false", "aws:PrincipalIsAWSService" = "false" } }
      },
      {
        Sid       = "ConfigBucketCheck"
        Effect    = "Allow"
        Principal = { Service = "config.amazonaws.com" }
        Action    = ["s3:GetBucketAcl", "s3:ListBucket"]
        Resource  = aws_s3_bucket.dolphin_security_config.arn
        Condition = { StringEquals = { "aws:SourceAccount" = aws_organizations_account.dolphin.id } }
      },
      {
        Sid       = "ConfigServiceDelivery"
        Effect    = "Allow"
        Principal = { Service = "config.amazonaws.com" }
        Action    = "s3:PutObject"
        Resource  = "${aws_s3_bucket.dolphin_security_config.arn}/config/AWSLogs/${aws_organizations_account.dolphin.id}/Config/*"
        Condition = { StringEquals = {
          "aws:SourceAccount" = aws_organizations_account.dolphin.id
          "s3:x-amz-acl"      = "bucket-owner-full-control"
        } }
      }
    ]
  })
  depends_on = [
    aws_s3_bucket_public_access_block.dolphin_security_config,
    aws_s3_bucket_ownership_controls.dolphin_security_config,
    aws_s3_bucket_server_side_encryption_configuration.dolphin_security_config,
    aws_s3_bucket_versioning.dolphin_security_config,
  ]
}

# ------------------------------------------------------------------------------------------------ per region

# This account invites, the Dolphin account accepts: afterwards GuardDuty sends this account's EventBridge the Dolphin
# account's findings in ap-south-1.
# This account invites, the Dolphin account accepts: afterwards GuardDuty sends this account's EventBridge the Dolphin
# account's findings in ap-northeast-1.
# This account invites, the Dolphin account accepts: afterwards GuardDuty sends this account's EventBridge the Dolphin
# account's findings in ap-northeast-2.
# This account invites, the Dolphin account accepts: afterwards GuardDuty sends this account's EventBridge the Dolphin
# account's findings in ap-northeast-3.
# This account invites, the Dolphin account accepts: afterwards GuardDuty sends this account's EventBridge the Dolphin
# account's findings in ap-southeast-1.
# This account invites, the Dolphin account accepts: afterwards GuardDuty sends this account's EventBridge the Dolphin
# account's findings in ap-southeast-2.
# This account invites, the Dolphin account accepts: afterwards GuardDuty sends this account's EventBridge the Dolphin
# account's findings in ca-central-1.
# This account invites, the Dolphin account accepts: afterwards GuardDuty sends this account's EventBridge the Dolphin
# account's findings in eu-central-1.
# This account invites, the Dolphin account accepts: afterwards GuardDuty sends this account's EventBridge the Dolphin
# account's findings in eu-north-1.
# This account invites, the Dolphin account accepts: afterwards GuardDuty sends this account's EventBridge the Dolphin
# account's findings in eu-west-1.
# This account invites, the Dolphin account accepts: afterwards GuardDuty sends this account's EventBridge the Dolphin
# account's findings in eu-west-2.
# This account invites, the Dolphin account accepts: afterwards GuardDuty sends this account's EventBridge the Dolphin
# account's findings in eu-west-3.
# This account invites, the Dolphin account accepts: afterwards GuardDuty sends this account's EventBridge the Dolphin
# account's findings in sa-east-1.
module "dolphin_security_us_east_1" {
  source                = "./modules/security-region"
  providers             = { aws = aws.dolphin_us_east_1 }
  forward_findings      = false
  central_event_bus_arn = ""
  forwarding_role_arn   = ""
  audit_bucket_name     = aws_s3_bucket.dolphin_security_config.id
  audit_bucket_arn      = aws_s3_bucket.dolphin_security_config.arn
  posture_enabled       = false
  record_global_iam     = false
  depends_on            = [aws_s3_bucket_policy.dolphin_security_config]
}

module "security_defaults_dolphin_us_east_1" {
  source    = "./modules/security-defaults"
  providers = { aws = aws.dolphin_us_east_1 }
}

# This account invites, the Dolphin account accepts: afterwards GuardDuty sends this account's EventBridge the Dolphin
# account's findings in us-east-1.
resource "aws_guardduty_member" "dolphin_us_east_1" {
  provider                   = aws.dr
  account_id                 = aws_organizations_account.dolphin.id
  detector_id                = module.security_main_us_east_1.guardduty_detector_id
  email                      = local.dolphin_account_email
  invite                     = true
  disable_email_notification = true
  # InviteMembers needs GuardDuty already enabled in the member.
  depends_on = [module.dolphin_security_us_east_1]
}

resource "aws_guardduty_invite_accepter" "dolphin_us_east_1" {
  provider          = aws.dolphin_us_east_1
  detector_id       = module.dolphin_security_us_east_1.guardduty_detector_id
  master_account_id = data.aws_caller_identity.current.account_id
  depends_on        = [aws_guardduty_member.dolphin_us_east_1]
}

# This account invites, the Dolphin account accepts: afterwards GuardDuty sends this account's EventBridge the Dolphin
# account's findings in us-east-2.
module "dolphin_security_us_west_1" {
  source                = "./modules/security-region"
  providers             = { aws = aws.dolphin }
  forward_findings      = false
  central_event_bus_arn = ""
  forwarding_role_arn   = ""
  audit_bucket_name     = aws_s3_bucket.dolphin_security_config.id
  audit_bucket_arn      = aws_s3_bucket.dolphin_security_config.arn
  posture_enabled       = local.security_posture_enabled
  record_global_iam     = true
  # CloudWatch alarms and the Batch spot fleets change constantly: daily keeps their Config item cost down.
  extra_daily_resource_types = ["AWS::CloudWatch::Alarm", "AWS::EC2::EC2Fleet"]
  depends_on                 = [aws_s3_bucket_policy.dolphin_security_config]
}

module "security_defaults_dolphin_us_west_1" {
  source    = "./modules/security-defaults"
  providers = { aws = aws.dolphin }
}

# This account invites, the Dolphin account accepts: afterwards GuardDuty sends this account's EventBridge the Dolphin
# account's findings in us-west-1.
resource "aws_guardduty_member" "dolphin_us_west_1" {
  provider                   = aws
  account_id                 = aws_organizations_account.dolphin.id
  detector_id                = module.security_main_us_west_1.guardduty_detector_id
  email                      = local.dolphin_account_email
  invite                     = true
  disable_email_notification = true
  # InviteMembers needs GuardDuty already enabled in the member.
  depends_on = [module.dolphin_security_us_west_1]
}

resource "aws_guardduty_invite_accepter" "dolphin_us_west_1" {
  provider          = aws.dolphin
  detector_id       = module.dolphin_security_us_west_1.guardduty_detector_id
  master_account_id = data.aws_caller_identity.current.account_id
  depends_on        = [aws_guardduty_member.dolphin_us_west_1]
}

module "dolphin_security_us_west_2" {
  source                = "./modules/security-region"
  providers             = { aws = aws.dolphin_us_west_2 }
  forward_findings      = false
  central_event_bus_arn = ""
  forwarding_role_arn   = ""
  audit_bucket_name     = aws_s3_bucket.dolphin_security_config.id
  audit_bucket_arn      = aws_s3_bucket.dolphin_security_config.arn
  posture_enabled       = false
  record_global_iam     = false
  depends_on            = [aws_s3_bucket_policy.dolphin_security_config]
}

module "security_defaults_dolphin_us_west_2" {
  source    = "./modules/security-defaults"
  providers = { aws = aws.dolphin_us_west_2 }
}

# This account invites, the Dolphin account accepts: afterwards GuardDuty sends this account's EventBridge the Dolphin
# account's findings in us-west-2.
resource "aws_guardduty_member" "dolphin_us_west_2" {
  provider                   = aws.west2
  account_id                 = aws_organizations_account.dolphin.id
  detector_id                = module.security_main_us_west_2.guardduty_detector_id
  email                      = local.dolphin_account_email
  invite                     = true
  disable_email_notification = true
  # InviteMembers needs GuardDuty already enabled in the member.
  depends_on = [module.dolphin_security_us_west_2]
}

resource "aws_guardduty_invite_accepter" "dolphin_us_west_2" {
  provider          = aws.dolphin_us_west_2
  detector_id       = module.dolphin_security_us_west_2.guardduty_detector_id
  master_account_id = data.aws_caller_identity.current.account_id
  depends_on        = [aws_guardduty_member.dolphin_us_west_2]
}

# ------------------------------------------------------------------------------------------------ Security Hub and Config
resource "aws_securityhub_member" "dolphin" {
  account_id = aws_organizations_account.dolphin.id
  invite     = true
  # Security Hub must be enabled on both sides before the invitation.
  depends_on = [module.security_main_us_west_1, module.dolphin_security_us_west_1]
}

resource "aws_securityhub_invite_accepter" "dolphin" {
  provider   = aws.dolphin
  master_id  = data.aws_caller_identity.current.account_id
  depends_on = [aws_securityhub_member.dolphin, module.dolphin_security_us_west_1]
}

resource "aws_config_aggregate_authorization" "dolphin" {
  provider              = aws.dolphin
  account_id            = data.aws_caller_identity.current.account_id
  authorized_aws_region = local.dolphin_security_region
}

resource "aws_config_configuration_aggregator" "dolphin" {
  name = "dolphin"
  account_aggregation_source {
    account_ids = [aws_organizations_account.dolphin.id]
    regions     = [local.dolphin_security_region]
  }
  depends_on = [aws_config_aggregate_authorization.dolphin]
}

# Inspector findings reach Security Hub, and so this account, but the shared findings pattern skips Inspector's Security
# Hub copies (an account's own Inspector events notify directly; the Dolphin account's cannot reach here). This rule
# forwards exactly those copies for the Dolphin account to the central bus.
resource "aws_cloudwatch_event_rule" "dolphin_security_inspector" {
  name        = "dolphin-security-inspector"
  description = "Forward the Dolphin account's HIGH/CRITICAL Inspector findings (through Security Hub) to the central security bus"
  event_pattern = jsonencode({
    source        = ["aws.securityhub"]
    "detail-type" = ["Security Hub Findings - Imported"]
    detail = { findings = {
      AwsAccountId = [aws_organizations_account.dolphin.id]
      ProductArn   = [{ suffix = ":product/aws/inspector" }]
      Severity     = { Label = ["HIGH", "CRITICAL"] }
      RecordState  = ["ACTIVE"]
      Workflow     = { Status = ["NEW"] }
    } }
  })
}

resource "aws_cloudwatch_event_target" "dolphin_security_inspector" {
  rule      = aws_cloudwatch_event_rule.dolphin_security_inspector.name
  target_id = "central-security-alerts"
  arn       = aws_cloudwatch_event_bus.security_alerts.arn
  role_arn  = aws_iam_role.dolphin_security_inspector.arn
  dead_letter_config { arn = aws_sqs_queue.security_delivery_failures.arn }
}

# Its own role, not security-findings-forward: every security module depends on that role's policy, so changing that
# role's trust would defer every module's data sources to apply time and plan their Config roles for replacement.
# A same-account role needs no entry in the central bus policy; its identity policy is enough.
resource "aws_iam_role" "dolphin_security_inspector" {
  name = "dolphin-security-inspector-forward"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id }
        ArnEquals    = { "aws:SourceArn" = aws_cloudwatch_event_rule.dolphin_security_inspector.arn }
      }
    }]
  })
}

resource "aws_iam_role_policy" "dolphin_security_inspector" {
  name = "publish-central-security-events"
  role = aws_iam_role.dolphin_security_inspector.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "events:PutEvents"
      Resource = aws_cloudwatch_event_bus.security_alerts.arn
    }]
  })
}

# ---- the Dolphin Config recorder: stopping, deleting or reconfiguring it alerts (#564).
# Config.1 fails there by design (the recorder uses its own role, security-config-us-west-1), and a Security Hub rule
# cannot tell that apart from a recorder that stopped, so the suppression (dolphin-config-custom-recorder-role-by-design,
# security-hub-automation.tf) leans on this alarm. It stays inside the Dolphin account, as security-forward-audit does
# for the main account's recorder: an EventBridge rule on the Config calls that switch recording off, recorded by the
# organization trail, publishing to dolphin-alerts (dolphin-alerts.tf subscribes the owner). Nothing reaches this
# account from there. Denied attempts alert too. The recorder exists in us-west-1 only, so one rule covers it.
resource "aws_cloudwatch_event_rule" "dolphin_config_recorder" {
  provider    = aws.dolphin
  name        = "dolphin-config-recorder-changes"
  description = "Alert dolphin-alerts when the Config recorder or its delivery channel is stopped, deleted or changed"
  event_pattern = jsonencode({
    source        = ["aws.config"]
    "detail-type" = ["AWS API Call via CloudTrail"]
    detail = {
      eventSource = ["config.amazonaws.com"]
      eventName   = ["StopConfigurationRecorder", "DeleteConfigurationRecorder", "PutConfigurationRecorder", "DeleteDeliveryChannel", "PutDeliveryChannel"]
    }
  })
}

resource "aws_cloudwatch_event_target" "dolphin_config_recorder" {
  provider  = aws.dolphin
  rule      = aws_cloudwatch_event_rule.dolphin_config_recorder.name
  target_id = "dolphin-notices"
  arn       = data.aws_sns_topic.dolphin_notices.arn
  input_transformer {
    input_paths = {
      event  = "$.detail.eventName"
      who    = "$.detail.userIdentity.arn"
      at     = "$.time"
      region = "$.region"
    }
    input_template = "\"Dolphin account Config recorder: <event> by <who> in <region> at <at> (a denied attempt alerts too: see its CloudTrail record). Config.1 is suppressed on the strength of this alert (security-hub-automation.tf); check the recorder with aws configservice describe-configuration-recorder-status.\""
  }
  depends_on = [aws_sns_topic_policy.dolphin_notices]
}

# This repository alone owns the complete topic policy; dolphin-aws owns the topic and Batch rule.
# Keep the default same-account statement and the exact Batch EventBridge publisher here (the Config recorder rule and
# the budgets publish to dolphin-notices, below).
locals {
  # The runner alarms of this (the management) account that mean the Dolphin pool's jobs wait or its launcher stopped
  # (runner-app.tf, local.runner_stall_alarm_arns; #1261): CloudWatch publishes them to dolphin-alerts for the GitHub
  # router. Exactly those alarm ARNs, from this account; none when the runners are off (an empty ArnEquals is invalid).
  # Nothing in the Dolphin account gains a way back.
  dolphin_alerts_runner_statement = [for s in [{
    Sid       = "RunnerStallAlarms"
    Effect    = "Allow"
    Principal = { Service = "cloudwatch.amazonaws.com" }
    Action    = "sns:Publish"
    Resource  = data.aws_sns_topic.dolphin_alerts.arn
    Condition = {
      StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id }
      ArnEquals    = { "aws:SourceArn" = local.runner_stall_alarm_arns }
    }
  }] : s if length(local.runner_stall_alarm_arns) > 0]
}

resource "aws_sns_topic_policy" "dolphin_alerts" {
  provider = aws.dolphin
  arn      = data.aws_sns_topic.dolphin_alerts.arn
  policy = jsonencode({
    Version = "2008-10-17"
    Id      = "__default_policy_ID"
    Statement = concat([
      {
        Sid       = "__default_statement_ID"
        Effect    = "Allow"
        Principal = { AWS = "*" }
        Action    = ["SNS:GetTopicAttributes", "SNS:SetTopicAttributes", "SNS:AddPermission", "SNS:RemovePermission", "SNS:DeleteTopic", "SNS:Subscribe", "SNS:ListSubscriptionsByTopic", "SNS:Publish"]
        Resource  = data.aws_sns_topic.dolphin_alerts.arn
        Condition = { StringEquals = { "AWS:SourceOwner" = data.aws_caller_identity.dolphin.account_id } }
      },
      {
        Sid       = "BatchJobFailures"
        Effect    = "Allow"
        Principal = { Service = "events.amazonaws.com" }
        Action    = "sns:Publish"
        Resource  = data.aws_sns_topic.dolphin_alerts.arn
        Condition = { ArnEquals = { "aws:SourceArn" = "arn:aws:events:us-west-1:${data.aws_caller_identity.dolphin.account_id}:rule/dolphin-labs-podcast-whisper-failed" } }
      },
    ], local.dolphin_alerts_runner_statement)
  })
}

# dolphin-notices (dolphin-aws alerts-github.tf owns the topic): the plain-text notices, which the owner's email takes
# whole, while dolphin-alerts' email is filtered on the alarm's JSON body and would drop them (dolphin-labs#6009). This
# repository alone owns the complete policy: the default same-account statement, the Config recorder rule and the two
# budgets.
resource "aws_sns_topic_policy" "dolphin_notices" {
  provider = aws.dolphin
  arn      = data.aws_sns_topic.dolphin_notices.arn
  policy = jsonencode({
    Version = "2008-10-17"
    Id      = "__default_policy_ID"
    Statement = [
      {
        Sid       = "__default_statement_ID"
        Effect    = "Allow"
        Principal = { AWS = "*" }
        Action    = ["SNS:GetTopicAttributes", "SNS:SetTopicAttributes", "SNS:AddPermission", "SNS:RemovePermission", "SNS:DeleteTopic", "SNS:Subscribe", "SNS:ListSubscriptionsByTopic", "SNS:Publish"]
        Resource  = data.aws_sns_topic.dolphin_notices.arn
        Condition = { StringEquals = { "AWS:SourceOwner" = data.aws_caller_identity.dolphin.account_id } }
      },
      {
        Sid       = "ConfigRecorderAlarm"
        Effect    = "Allow"
        Principal = { Service = "events.amazonaws.com" }
        Action    = "sns:Publish"
        Resource  = data.aws_sns_topic.dolphin_notices.arn
        Condition = { ArnEquals = { "aws:SourceArn" = aws_cloudwatch_event_rule.dolphin_config_recorder.arn } }
      },
      # Only the two cost budgets defined in dolphin-budgets.tf.
      {
        Sid       = "DolphinBudgets"
        Effect    = "Allow"
        Principal = { Service = "budgets.amazonaws.com" }
        Action    = "sns:Publish"
        Resource  = data.aws_sns_topic.dolphin_notices.arn
        Condition = {
          StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.dolphin.account_id }
          ArnEquals    = { "aws:SourceArn" = local.dolphin_budget_arns }
        }
      },
    ]
  })
}

# A delivery that fails (a changed topic policy, a deleted topic) would otherwise leave the suppression with no alert
# behind it. CloudWatch alarms publish under the default statement, not the EventBridge one.
resource "aws_cloudwatch_metric_alarm" "dolphin_config_recorder_delivery" {
  provider            = aws.dolphin
  alarm_name          = "dolphin-config-recorder-alert-delivery-failed"
  alarm_description   = "The Config recorder alert rule could not deliver to dolphin-alerts (ejc3/aws dolphin-security.tf)"
  namespace           = "AWS/Events"
  metric_name         = "FailedInvocations"
  dimensions          = { RuleName = aws_cloudwatch_event_rule.dolphin_config_recorder.name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [data.aws_sns_topic.dolphin_alerts.arn]
}
