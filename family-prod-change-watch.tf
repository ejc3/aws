# family-prod-change-watch.tf -- tells the owner of changes to Family production at Cloudflare that are not a release.
#
# WHAT IS WATCHED (scripts/family-prod-change-watch.py has the lists): every write, successful or refused, in the
# Cloudflare account's audit log (v2) to
#   - the Workers in family_prod_change_watch_workers, everything under their names, live log sessions included;
#   - Durable Object namespaces and R2 buckets (all, until the variables name production's);
#   - every zone in family_prod_change_watch_zone_ids, the Workers' custom domains, the tunnels, certificates, rules,
#     mail routing, load balancing and domain registration;
#   - Access, all of it;
#   - the account's members, roles, API tokens, single sign-on, settings, log exports and audit log;
#   - every other part of the account and of the API, but for the few the script names as not watched, and an entry that
#     cannot be placed.
# With family_prod_change_watch_every_write, every write in the account counts.
# A read of the token of production's tunnels counts too, but for the token this repository applies with
# (family_prod_change_watch_admin_token_id). Cloudflare's documents say the log has reads "for supported endpoints" and do
# not say whether this is one: the alarm may not see it.
# The only writes left out are a release's own calls on its own Worker by that Worker's release token
# (family_prod_change_watch_release_tokens, by immutable id). This repository's own applies count.
#
# TWO KINDS OF TELLING. At once, by mail and Telegram: all of the above, except a change in a zone or in Access that shows
# it is not production's. It shows that when it is about an Access application, policy or group that is not in the lists of
# production's (given that list has any), or it makes a DNS record, route or application for a name that is none of
# production's. A change to an application that stays (not its deletion) must also show such a name. A name is production's
# when it is one of family_prod_change_watch_hostnames, is under one or above one, with its zone or without (a hostname
# that is a zone's own name covers no name under it). Those that wait go once a day in one mail, by number and kind. What does not show either way is told at once.
#
# HOW: two functions in the main account, one for the last hour every 5 minutes and one for the last 48 hours once a day.
# Each entry is told once: mail to the function's own topic (to the address of production's other alarms), Telegram with
# alerts/telegram; what was told is kept in a table, and a run takes an entry there before it sends it. A message has at
# most 20 changes, and what is over goes in more messages. Who and what: their logs, /aws/lambda/family-prod-change-watch and
# -daily, change_outside_release. Four alarms stand behind them:
#   family-prod-cloudflare-changed       something was to be told at once. To the topic of this file only, and no OK.
#   family-prod-cloudflare-watch-blind   the 5-minute run read nothing whole for 15 minutes. Missing data breaches. It may
#                                        go off once when it is made.
#   family-prod-cloudflare-watch-errors  a message could not be sent, or the daily run failed.
#   family-prod-cloudflare-watch-daily   a day passed with no daily run that read its whole window. Missing data breaches.
#                                        It may go off once when it is made.
# The last three go to the topic of this file and to cost-alerts. Releases have no part in it and no permission on it.
#
# AT THE FIRST APPLY the topic sends one confirmation mail: announce it, and confirm it as for Family staging's alarms
# (README.md, "Family staging's alarms"). No mail arrives before that.
#
# AN ACCOUNT OF PRODUCTION'S OWN: set family_prod_change_watch_account_id and family_prod_change_watch_every_write. First
# give this repository a provider that can mint tokens in that account (as cloudflare.token_minter does in the shared one,
# with its own account-owned token) and use it for the audit token below.
#
# THE DRILL, on staging, before anything depends on it. Apply with
#   -var 'family_prod_change_watch_workers=["family-identity-stage"]'
# and see each of these, looking in the logs at what Cloudflare recorded:
#   1. A harmless change to family-identity-stage by another token than the release's: one mail, one Telegram.
#   2. A refused attempt (a write with a token that may not make it): told, as not successful.
#   3. A live log session (wrangler tail family-identity-stage): told.
#   4. A query in the dashboard's data viewer on a staging Durable Object: told.
#   5. Two changes some minutes apart: two messages, and no entry told twice.
#   6. An entry keeps its id between two reads: read the same window twice, some minutes apart, and compare. The logs of
#      two runs show no entry a second time.
#   7. A read of a tunnel's token (with a staging tunnel's id put in the function's TUNNELS): see whether the log has it,
#      and set family_prod_change_watch_admin_token_id if the applying token's reads are told.
#   8. Zone and Access entries: see whether most show a hostname or an id of the lists. If most do not, so that nearly all
#      are told at once, the two kinds of telling need another way.
#   9. The audit token revoked in Cloudflare: family-prod-cloudflare-watch-blind goes off. The next apply makes it again.
#  10. A real release (dolphin-labs' deploy-family-identity.yml) with
#      -var 'family_prod_change_watch_release_tokens={"family-identity-stage":"<the staging deploy token's id>"}': nothing
#      is told. A call of the release's that is told belongs in RELEASE_CALLS.
#  11. The request body: see that the entry for a changed Access application has it, with the application's names.
#  12. A certificate ordered for a production name through Cloudflare (a certificate pack, a custom hostname) is told at
#      once.
# On the day it is switched on: compare the lists of production's applications, policies and groups with what Cloudflare
# shows, and set the variables for any that are missing.
# Then once in production: an Access or DNS change applied from the jumpbox is told.
#
# COST while on: about $2.10 a month (four alarms, one reading two metrics, $0.50; four custom metrics, $1.20; one
# secret, $0.40). The invocations, the table, the messages and the logs are pennies.

variable "family_prod_change_watch_enabled" {
  type        = bool
  default     = true
  description = "Tell of changes to Family production at Cloudflare that are not a release."
}

# The production website's Worker name is not decided yet; add it here when it is.
variable "family_prod_change_watch_workers" {
  type        = set(string)
  default     = ["family-identity"]
  description = "Family production's Workers, by script name."
  validation {
    condition     = length(var.family_prod_change_watch_workers) > 0 && alltrue([for w in var.family_prod_change_watch_workers : can(regex("^[a-z0-9_-]+$", w))])
    error_message = "Name at least one Worker, each by its script name."
  }
}

variable "family_prod_change_watch_release_tokens" {
  type        = map(string)
  default     = {}
  description = "For each Worker, the Cloudflare id of the token its releases deploy with. A Worker with none has every write counted."
  validation {
    condition     = alltrue([for id in values(var.family_prod_change_watch_release_tokens) : can(regex("^[0-9a-f]{32}$", id))])
    error_message = "A token id is 32 hex digits. It is not the token."
  }
}

variable "family_prod_change_watch_account_id" {
  type        = string
  default     = null
  description = "The Cloudflare account Family production is in. Null is the shared account (cloudflare_account_id)."
}

variable "family_prod_change_watch_every_write" {
  type        = bool
  default     = false
  description = "Count every write in the account that is not a release: for an account of production's own."
}

variable "family_prod_change_watch_zone_ids" {
  type        = set(string)
  default     = null
  description = "Zones in which every write counts. Null is dolphin-labs.dev (dolphin_zone_id), where production's names are."
  validation {
    condition     = var.family_prod_change_watch_zone_ids == null || alltrue([for id in coalesce(var.family_prod_change_watch_zone_ids, []) : can(regex("^[0-9a-f]{32}$", id))])
    error_message = "A zone id is 32 hex digits."
  }
}

variable "family_prod_change_watch_bucket_names" {
  type        = set(string)
  default     = []
  description = "Production's R2 buckets. Empty counts writes to every bucket."
}

variable "family_prod_change_watch_durable_object_namespace_ids" {
  type        = set(string)
  default     = []
  description = "Production's Durable Object namespaces. Empty counts writes to every namespace."
}

variable "family_prod_change_watch_hostnames" {
  type        = set(string)
  default     = null
  description = "Production's hostnames. Null is those of the API, the sync connection, the mail, the identity service and the website."
}

variable "family_prod_change_watch_access_app_ids" {
  type        = set(string)
  default     = []
  description = "Access applications that are production's, besides those this repository makes."
}

variable "family_prod_change_watch_access_policy_ids" {
  type        = set(string)
  default     = []
  description = "Access policies that are production's, besides those this repository makes."
}

variable "family_prod_change_watch_access_group_ids" {
  type        = set(string)
  default     = []
  description = "Access groups that production's policies use."
}

variable "family_prod_change_watch_admin_token_id" {
  type        = string
  default     = null
  description = "The Cloudflare id of the token this repository applies with: its reads of a tunnel's token are not counted."
  validation {
    condition     = var.family_prod_change_watch_admin_token_id == null || can(regex("^[0-9a-f]{32}$", var.family_prod_change_watch_admin_token_id))
    error_message = "A token id is 32 hex digits. It is not the token."
  }
}

locals {
  family_prod_change_watch         = var.family_prod_change_watch_enabled ? 1 : 0
  family_prod_change_watch_account = coalesce(var.family_prod_change_watch_account_id, var.cloudflare_account_id)
  family_prod_change_watch_zones   = var.family_prod_change_watch_zone_ids == null ? compact([var.dolphin_zone_id]) : tolist(var.family_prod_change_watch_zone_ids)
  # Production's two tunnels once they exist. Until then writes to every tunnel count.
  family_prod_change_watch_tunnels = compact([
    try(module.family_prod_account.production_tunnels.api, ""),
    try(module.family_prod_account.production_tunnels.sync, ""),
  ])
  family_prod_change_watch_notify = concat(aws_sns_topic.family_prod_change_watch[*].arn, var.family_prod_change_watch_enabled ? [aws_sns_topic.cost_alerts.arn] : [])
  family_prod_change_watch_hosts = var.family_prod_change_watch_hostnames != null ? tolist(var.family_prod_change_watch_hostnames) : [
    local.family_production_api_host,
    local.family_production_sync_host,
    local.family_email_sender.domain,
    "family-identity.dolphin-labs.dev",
    "family.dolphin-labs.dev",
  ]
  family_prod_change_watch_apps = concat(tolist(var.family_prod_change_watch_access_app_ids),
  [for app in values(cloudflare_zero_trust_access_application.family_production_public) : app.id])
  family_prod_change_watch_policies = concat(tolist(var.family_prod_change_watch_access_policy_ids),
  cloudflare_zero_trust_access_policy.family_production_public[*].id)
  # The two functions, by the run each makes.
  family_prod_change_watch_runs = var.family_prod_change_watch_enabled ? {
    recent = { name = "family-prod-change-watch", rate = "rate(5 minutes)", memory = 256 }
    daily  = { name = "family-prod-change-watch-daily", rate = "rate(1 day)", memory = 512 }
  } : {}
}

# Account Settings Read is all the audit log asks for. It can change nothing.
resource "cloudflare_account_token" "family_prod_change_watch" {
  count      = local.family_prod_change_watch
  provider   = cloudflare.token_minter
  account_id = local.family_prod_change_watch_account
  name       = "family-prod-change-watch-audit-read"
  policies = [{
    effect            = "allow"
    permission_groups = [{ id = local.account_settings_read }]
    resources         = jsonencode({ "com.cloudflare.api.account.${local.family_prod_change_watch_account}" = "*" })
  }]
}

resource "aws_secretsmanager_secret" "family_prod_change_watch" {
  count                   = local.family_prod_change_watch
  name                    = "family-prod-change-watch/cloudflare-audit-read"
  description             = "Read-only Cloudflare token (Account Settings Read) for family-prod-change-watch. Written by Terraform."
  recovery_window_in_days = 0 # Terraform writes the value again, and the name has to be free if the switch goes off and on
}

resource "aws_secretsmanager_secret_policy" "family_prod_change_watch" {
  count               = local.family_prod_change_watch
  secret_arn          = aws_secretsmanager_secret.family_prod_change_watch[0].arn
  block_public_policy = true
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyTheFunctionAndAdministrationRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]
      Resource  = aws_secretsmanager_secret.family_prod_change_watch[0].arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.games_mp_admin_principals, [aws_iam_role.family_prod_change_watch[0].arn]) } }
    }]
  })
}

resource "aws_secretsmanager_secret_version" "family_prod_change_watch" {
  count         = local.family_prod_change_watch
  secret_id     = aws_secretsmanager_secret.family_prod_change_watch[0].id
  secret_string = cloudflare_account_token.family_prod_change_watch[0].value

  # The access boundary exists before the first readable token value.
  depends_on = [aws_secretsmanager_secret_policy.family_prod_change_watch]
}

resource "aws_dynamodb_table" "family_prod_change_watch" {
  count        = local.family_prod_change_watch
  name         = "family-prod-change-watch"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "id"

  attribute {
    name = "id"
    type = "S"
  }

  ttl {
    attribute_name = "expires"
    enabled        = true
  }
}

resource "aws_sns_topic" "family_prod_change_watch" {
  count = local.family_prod_change_watch
  name  = "family-prod-change-watch"
}

resource "aws_sns_topic_subscription" "family_prod_change_watch_owner" {
  count     = local.family_prod_change_watch
  topic_arn = aws_sns_topic.family_prod_change_watch[0].arn
  protocol  = "email"
  endpoint  = local.browser_manager_owner # as production's other alarms
}

resource "aws_iam_role" "family_prod_change_watch" {
  count = local.family_prod_change_watch
  name  = "family-prod-change-watch"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_cloudwatch_log_group" "family_prod_change_watch" {
  for_each          = local.family_prod_change_watch_runs
  name              = "/aws/lambda/${each.value.name}"
  retention_in_days = 90
}

resource "aws_iam_role_policy" "family_prod_change_watch" {
  count = local.family_prod_change_watch
  name  = "read-and-tell"
  role  = aws_iam_role.family_prod_change_watch[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = [for group in aws_cloudwatch_log_group.family_prod_change_watch : "${group.arn}:*"]
      },
      {
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = "Family/ProdChangeWatch" } }
      },
      {
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = [aws_secretsmanager_secret.family_prod_change_watch[0].arn, aws_secretsmanager_secret.alert_telegram.arn]
      },
      {
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem"]
        Resource = aws_dynamodb_table.family_prod_change_watch[0].arn
      },
      { Effect = "Allow", Action = "sns:Publish", Resource = aws_sns_topic.family_prod_change_watch[0].arn },
    ]
  })
}

data "archive_file" "family_prod_change_watch" {
  count       = local.family_prod_change_watch
  type        = "zip"
  output_path = "${path.module}/.terraform/family-prod-change-watch.zip"
  source {
    filename = "index.py"
    content  = file("${path.module}/scripts/family-prod-change-watch.py")
  }
}

resource "aws_lambda_function" "family_prod_change_watch" {
  for_each         = local.family_prod_change_watch_runs
  function_name    = each.value.name
  role             = aws_iam_role.family_prod_change_watch[0].arn
  handler          = "index.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  timeout          = 300
  memory_size      = each.value.memory
  filename         = data.archive_file.family_prod_change_watch[0].output_path
  source_code_hash = data.archive_file.family_prod_change_watch[0].output_base64sha256
  # One at a time, so that no entry is told twice by two runs side by side.
  reserved_concurrent_executions = 1
  environment {
    variables = {
      CF_TOKEN_SECRET = aws_secretsmanager_secret.family_prod_change_watch[0].arn
      CF_ACCOUNT_ID   = local.family_prod_change_watch_account
      WORKERS         = jsonencode(var.family_prod_change_watch_workers)
      RELEASE_TOKENS  = jsonencode(var.family_prod_change_watch_release_tokens)
      ZONES           = jsonencode(local.family_prod_change_watch_zones)
      TUNNELS         = jsonencode(local.family_prod_change_watch_tunnels)
      BUCKETS         = jsonencode(var.family_prod_change_watch_bucket_names)
      NAMESPACES      = jsonencode(var.family_prod_change_watch_durable_object_namespace_ids)
      EVERY_WRITE     = tostring(var.family_prod_change_watch_every_write)
      STATE_TABLE     = aws_dynamodb_table.family_prod_change_watch[0].name
      TOPIC_ARN       = aws_sns_topic.family_prod_change_watch[0].arn
      TELEGRAM_SECRET = aws_secretsmanager_secret.alert_telegram.arn
      HOSTS           = jsonencode(local.family_prod_change_watch_hosts)
      APPS            = jsonencode(local.family_prod_change_watch_apps)
      POLICIES        = jsonencode(local.family_prod_change_watch_policies)
      GROUPS          = jsonencode(var.family_prod_change_watch_access_group_ids)
      ADMIN_TOKEN_ID  = var.family_prod_change_watch_admin_token_id == null ? "" : var.family_prod_change_watch_admin_token_id
    }
  }
  depends_on = [
    aws_iam_role_policy.family_prod_change_watch,
    aws_cloudwatch_log_group.family_prod_change_watch,
    aws_secretsmanager_secret_policy.family_prod_change_watch,
    aws_secretsmanager_secret_version.family_prod_change_watch,
    aws_secretsmanager_secret_policy.alert_telegram,
  ]
}

resource "aws_cloudwatch_event_rule" "family_prod_change_watch" {
  for_each            = local.family_prod_change_watch_runs
  name                = each.value.name
  schedule_expression = each.value.rate
}

resource "aws_cloudwatch_event_target" "family_prod_change_watch" {
  for_each   = aws_cloudwatch_event_rule.family_prod_change_watch
  rule       = each.value.name
  arn        = aws_lambda_function.family_prod_change_watch[each.key].arn
  input      = jsonencode({ check = each.key })
  depends_on = [aws_lambda_permission.family_prod_change_watch]
}

resource "aws_lambda_permission" "family_prod_change_watch" {
  for_each      = aws_cloudwatch_event_rule.family_prod_change_watch
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.family_prod_change_watch[each.key].function_name
  principal     = "events.amazonaws.com"
  source_arn    = each.value.arn
}

# One topic and no OK: it is the backstop of the messages, which the functions send themselves.
resource "aws_cloudwatch_metric_alarm" "family_prod_cloudflare_changed" {
  count               = local.family_prod_change_watch
  alarm_name          = "family-prod-cloudflare-changed"
  alarm_description   = "Family production was changed at Cloudflare outside a release. Who and what: /aws/lambda/family-prod-change-watch, change_outside_release. See family-prod-change-watch.tf."
  namespace           = "Family/ProdChangeWatch"
  metric_name         = "Changes"
  statistic           = "Maximum"
  period              = 900
  evaluation_periods  = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "notBreaching" # the alarm below tells of no data
  alarm_actions       = aws_sns_topic.family_prod_change_watch[*].arn
}

# Looked is put by a 5-minute run that read its whole window, so one failed run of three does not set this off.
resource "aws_cloudwatch_metric_alarm" "family_prod_cloudflare_watch_blind" {
  count               = local.family_prod_change_watch
  alarm_name          = "family-prod-cloudflare-watch-blind"
  alarm_description   = "Changes to Family production at Cloudflare may go untold: the audit log has not been read for 15 minutes. Read /aws/lambda/family-prod-change-watch."
  namespace           = "Family/ProdChangeWatch"
  metric_name         = "Looked"
  statistic           = "Sum"
  period              = 900
  evaluation_periods  = 1
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  alarm_actions       = local.family_prod_change_watch_notify
  ok_actions          = local.family_prod_change_watch_notify
}

resource "aws_cloudwatch_metric_alarm" "family_prod_cloudflare_watch_errors" {
  count               = local.family_prod_change_watch
  alarm_name          = "family-prod-cloudflare-watch-errors"
  alarm_description   = "A message about a change to Family production could not be sent, or the daily run failed. Read /aws/lambda/family-prod-change-watch and family-prod-change-watch-daily."
  evaluation_periods  = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "notBreaching"
  metric_query {
    id          = "failed"
    expression  = "FILL(notsent, 0) + FILL(daily, 0)"
    return_data = true
  }
  metric_query {
    id = "notsent"
    metric {
      namespace   = "Family/ProdChangeWatch"
      metric_name = "NotSent"
      period      = 900
      stat        = "Sum"
    }
  }
  metric_query {
    id = "daily"
    metric {
      namespace   = "AWS/Lambda"
      metric_name = "Errors"
      dimensions  = { FunctionName = aws_lambda_function.family_prod_change_watch["daily"].function_name }
      period      = 900
      stat        = "Sum"
    }
  }
  alarm_actions = local.family_prod_change_watch_notify
  ok_actions    = local.family_prod_change_watch_notify
}

# Hours, not one period of a day, so that a run a little later than the last day's does not set it off.
resource "aws_cloudwatch_metric_alarm" "family_prod_cloudflare_watch_daily" {
  count               = local.family_prod_change_watch
  alarm_name          = "family-prod-cloudflare-watch-daily"
  alarm_description   = "No daily run of family-prod-change-watch-daily has read its whole window for over a day. Read /aws/lambda/family-prod-change-watch-daily."
  namespace           = "Family/ProdChangeWatch"
  metric_name         = "DailyLooked"
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 25
  datapoints_to_alarm = 25
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  alarm_actions       = local.family_prod_change_watch_notify
  ok_actions          = local.family_prod_change_watch_notify
}
