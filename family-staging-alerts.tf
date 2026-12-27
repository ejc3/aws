# family-staging-alerts.tf -- the way to the owner for alarms in Family's staging account, and the alarms on its sign-in
# mail (dolphin-labs #8192). Staging gets them first; production has its own path (family-production-alerts.tf).
#
# TWO SWITCHES, turned on in this order, because the API's task may send on a configuration set only once it has been told:
#   1. family_staging_alerts_enabled: the alert topics with email and Telegram (modules/family-alerts), the configuration
#      set, and its alarms. One confirmation email goes to the owner: announce it first. The owner passes its link on and doesn't
#      click it (README.md, "Family staging's alarms").
#   2. dolphin-labs apps/family/infra/apps/family, applied with alerts_topic_arn (this file's output; its own alarms) and
#      sign_in.ses_configuration_set_arn (the set's ARN).
#   3. family_staging_sign_in_events_enabled: the sending identity uses the set, and the alarms on mail see something.
#      The plan fails unless the API's task role may already send on the set: a dolphin-labs checkout from before these
#      inputs drops them without a word, and every code would then be refused.
# To undo, in the opposite order: switch 3 off before the staging stack ever stops naming the set.
# Each new alarm sends one "OK" as it is made, and the backup alarm may send an ALARM first, before the first check has
# run: announce those with the confirmation email.
#
# COST: under $3 a month (2 alarms, a few custom metrics, two functions that run only for a message).

variable "family_staging_alerts_enabled" {
  type        = bool
  default     = true # the owner agreed on 2026-12-23: staging's alarms, under $3 a month, by email and Family's own Telegram bot
  description = "Create Family staging's alert path and the alarms on its sign-in mail."
}

variable "family_staging_sign_in_events_enabled" {
  type        = bool
  default     = true
  description = "Make the staging sending identity use the configuration set. Only after the API's task may send on it."
  validation {
    condition     = !var.family_staging_sign_in_events_enabled || var.family_staging_alerts_enabled
    error_message = "family_staging_sign_in_events_enabled needs family_staging_alerts_enabled."
  }
}

# The bot's token and the owner's chat. Terraform makes the empty container, and the value is put in right after the apply by the
# command in README, "Family staging's alarms". So no plan needs a private value, and none is in the state.
resource "aws_secretsmanager_secret" "family_staging_alert_telegram" {
  count                   = var.family_staging_alerts_enabled ? 1 : 0
  provider                = aws.family
  name                    = "family-alerts/telegram"
  description             = "Family's Telegram bot and the owner's chat, for staging's alarms (JSON bot_token, chat_id). Value put by README, Family staging's alarms."
  recovery_window_in_days = 0 # README's command makes the value again at any time, and the name has to be free if the switch goes off and on
}

# As the two secrets it is made from: the function reads it, the jumpbox's role fills it, and nobody else in the account does either.
resource "aws_secretsmanager_secret_policy" "family_staging_alert_telegram" {
  count      = var.family_staging_alerts_enabled ? 1 : 0
  provider   = aws.family
  secret_arn = aws_secretsmanager_secret.family_staging_alert_telegram[0].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "OnlyTheFunctionAndAdministrationRead"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]
        Resource  = "*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = [for role in ["OrganizationAccountAccessRole", "family-alerts-telegram"] : "arn:aws:iam::${module.family_account.account_id}:role/${role}"] } }
      },
      {
        Sid       = "OnlyAdministrationChanges"
        Effect    = "Deny"
        Principal = "*"
        Action = [
          "secretsmanager:DeleteResourcePolicy",
          "secretsmanager:DeleteSecret",
          "secretsmanager:PutResourcePolicy",
          "secretsmanager:PutSecretValue",
          "secretsmanager:UpdateSecret",
          "secretsmanager:UpdateSecretVersionStage",
        ]
        Resource  = "*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = "arn:aws:iam::${module.family_account.account_id}:role/OrganizationAccountAccessRole" } }
      },
    ]
  })
  block_public_policy = true
}

module "family_staging_alerts" {
  count  = var.family_staging_alerts_enabled ? 1 : 0
  source = "./modules/family-alerts"
  providers = {
    aws = aws.family
  }
  account_id          = module.family_account.account_id
  account_name        = "staging"
  region              = local.family_primary_region
  email_endpoint      = local.browser_manager_owner # as the account's budget
  telegram_secret_arn = aws_secretsmanager_secret.family_staging_alert_telegram[0].arn
}

resource "aws_sesv2_configuration_set" "family_staging" {
  count                  = var.family_staging_alerts_enabled ? 1 : 0
  provider               = aws.family
  configuration_set_name = "family-staging-sign-in"

  # Amazon answers with delivery options nobody set, `max_delivery_seconds = 0` among them, and the provider takes no 0
  # (300 or more). Without this every plan wants to clear them, with three resources behind it, and no apply does (#1676).
  # So a plan doesn't show it either if somebody sets one by hand.
  lifecycle {
    ignore_changes = [delivery_options]
  }
}

resource "aws_sesv2_configuration_set_event_destination" "family_staging" {
  count                  = var.family_staging_alerts_enabled ? 1 : 0
  provider               = aws.family
  configuration_set_name = aws_sesv2_configuration_set.family_staging[0].configuration_set_name
  event_destination_name = "counts"

  event_destination {
    enabled = true
    # Bounces alone: CloudWatch takes no delivery delays from a configuration set.
    matching_event_types = ["BOUNCE"]
    # Counts by set only: no address and no message reaches CloudWatch.
    cloud_watch_destination {
      dimension_configuration {
        dimension_name          = "ses:configuration-set"
        dimension_value_source  = "MESSAGE_TAG"
        default_dimension_value = "none"
      }
    }
  }
}

# Mail SES refuses as it is asked publishes no event (its "Reject" is only a virus): the app's own alarm on a code
# that could not be sent is what tells of that.
locals {
  family_staging_mail_alarms = !var.family_staging_alerts_enabled ? {} : {
    bounced = { metric = "Bounce", count = 3, minutes = 15, says = "3 sign-in codes or more bounced within 15 minutes" }
  }
}

resource "aws_cloudwatch_metric_alarm" "family_staging_mail" {
  for_each            = local.family_staging_mail_alarms
  provider            = aws.family
  alarm_name          = "family-staging-mail-${each.key}"
  alarm_description   = "${each.value.says}. Whoever asked for one may not be able to sign in. Look in SES (Family staging account, us-west-1)."
  namespace           = "AWS/SES"
  metric_name         = each.value.metric
  dimensions          = { "ses:configuration-set" = aws_sesv2_configuration_set.family_staging[0].configuration_set_name }
  statistic           = "Sum"
  period              = each.value.minutes * 60
  evaluation_periods  = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = each.value.count
  treat_missing_data  = "notBreaching" # no event, no metric
  alarm_actions       = [module.family_staging_alerts[0].ingress_topic_arn]
  ok_actions          = [module.family_staging_alerts[0].ingress_topic_arn]
}

# ------------------------------------------------------------ the database's backup, grown old
# RDS publishes no metric for it, so a function asks every five minutes (scripts/family-backup-age.py).
locals {
  family_staging_database = "family" # the instance dolphin-labs's staging stack makes
  family_staging_backup   = var.family_staging_alerts_enabled ? 1 : 0
}

data "archive_file" "family_staging_backup" {
  type        = "zip"
  output_path = "${path.module}/.terraform/family-backup-age.zip"
  source {
    filename = "index.py"
    content  = file("${path.module}/scripts/family-backup-age.py")
  }
}

resource "aws_iam_role" "family_staging_backup" {
  count    = local.family_staging_backup
  provider = aws.family
  name     = "family-backup-age"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_cloudwatch_log_group" "family_staging_backup" {
  count             = local.family_staging_backup
  provider          = aws.family
  name              = "/aws/lambda/family-backup-age"
  retention_in_days = 30
}

resource "aws_iam_role_policy" "family_staging_backup" {
  count    = local.family_staging_backup
  provider = aws.family
  name     = "family-backup-age"
  role     = aws_iam_role.family_staging_backup[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "rds:DescribeDBInstances"
        Resource = "arn:aws:rds:${local.family_primary_region}:${module.family_account.account_id}:db:${local.family_staging_database}"
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.family_staging_backup[0].arn}:*"
      },
    ]
  })
}

resource "aws_lambda_function" "family_staging_backup" {
  count            = local.family_staging_backup
  provider         = aws.family
  function_name    = "family-backup-age"
  role             = aws_iam_role.family_staging_backup[0].arn
  handler          = "index.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  timeout          = 30
  memory_size      = 128
  filename         = data.archive_file.family_staging_backup.output_path
  source_code_hash = data.archive_file.family_staging_backup.output_base64sha256
  environment {
    variables = { INSTANCE = local.family_staging_database }
  }
  depends_on = [aws_cloudwatch_log_group.family_staging_backup, aws_iam_role_policy.family_staging_backup]
}

resource "aws_cloudwatch_event_rule" "family_staging_backup" {
  count               = local.family_staging_backup
  provider            = aws.family
  name                = "family-backup-age"
  schedule_expression = "rate(5 minutes)"
}

resource "aws_cloudwatch_event_target" "family_staging_backup" {
  count    = local.family_staging_backup
  provider = aws.family
  rule     = aws_cloudwatch_event_rule.family_staging_backup[0].name
  arn      = aws_lambda_function.family_staging_backup[0].arn
}

resource "aws_lambda_permission" "family_staging_backup" {
  count         = local.family_staging_backup
  provider      = aws.family
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.family_staging_backup[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.family_staging_backup[0].arn
}

resource "aws_cloudwatch_metric_alarm" "family_staging_backup" {
  count               = local.family_staging_backup
  provider            = aws.family
  alarm_name          = "family-staging-backup-stale"
  alarm_description   = "Family's staging database can be restored to no moment newer than an hour ago, or nothing says. Look at the instance in RDS (Family staging account, us-west-1) and at the log of the function family-backup-age."
  namespace           = "FamilyBackup"
  metric_name         = "BackupAgeMinutes"
  dimensions          = { Instance = local.family_staging_database }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 3
  comparison_operator = "GreaterThanThreshold"
  threshold           = 60
  treat_missing_data  = "breaching"
  alarm_actions       = [module.family_staging_alerts[0].ingress_topic_arn]
  ok_actions          = [module.family_staging_alerts[0].ingress_topic_arn]
}

# Asked of IAM before the identity is moved to the set: may the API's task send on it, from its own address?
data "aws_iam_principal_policy_simulation" "family_staging_task_email" {
  count             = var.family_staging_sign_in_events_enabled ? 1 : 0
  provider          = aws.family
  policy_source_arn = "arn:aws:iam::${module.family_account.account_id}:role/family-task"
  action_names      = ["ses:SendEmail"]
  resource_arns     = [aws_sesv2_configuration_set.family_staging[0].arn]

  context {
    key    = "ses:FromAddress"
    type   = "string"
    values = ["${local.family_email_sender.from_local_part}@${local.family_email_sender.domain}"]
  }

  # The simulator has no Region of its own, and without one the account's rule on Regions refuses everything.
  context {
    key    = "aws:RequestedRegion"
    type   = "string"
    values = [local.family_primary_region]
  }

  lifecycle {
    postcondition {
      condition     = self.all_allowed
      error_message = "The API's task may not send on family-staging-sign-in yet: apply dolphin-labs's staging stack with sign_in.ses_configuration_set_arn first."
    }
  }
}

output "family_staging_alerts" {
  description = "What dolphin-labs's staging stack is given: alerts_topic_arn and sign_in.ses_configuration_set_arn."
  value = var.family_staging_alerts_enabled ? {
    alerts_topic_arn          = module.family_staging_alerts[0].ingress_topic_arn
    ses_configuration_set_arn = aws_sesv2_configuration_set.family_staging[0].arn
  } : null
}
