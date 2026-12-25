# family-prod-change-watch.tf -- tells the owner of changes to Family production at Cloudflare that are not a release.
#
# WHAT IS WATCHED (scripts/family-prod-change-watch.py has the one list): every write, successful or refused, in the
# Cloudflare account's audit log (v2) to
#   - the Workers in family_prod_change_watch_workers, everything under their names, live log sessions included;
#   - Durable Object namespaces and R2 buckets (all, until the variables name production's);
#   - every zone in family_prod_change_watch_zone_ids, the Workers' custom domains, the tunnels, certificates, rules,
#     mail routing, load balancing and domain registration;
#   - Access, all of it;
#   - the account's members, roles, API tokens, single sign-on, settings, log exports and audit log;
#   - an entry that names no path and no zone.
# With family_prod_change_watch_every_write, every write in the account counts.
# The only writes left out are a release's own calls on its own Worker by that Worker's release token
# (family_prod_change_watch_release_tokens, by immutable id). This repository's own applies count.
#
# HOW: a function in the main account reads the last hour every 5 minutes, and the last 48 hours once a day. It tells each
# entry once, by mail (its own topic, to the address of production's other alarms) and by Telegram (alerts/telegram), and
# keeps what it told in a table. Who and what: its log, /aws/lambda/family-prod-change-watch, change_outside_release.
# Two alarms stand behind it, to the same topic and to cost-alerts:
#   family-prod-cloudflare-changed       at least one such write in what was last read
#   family-prod-cloudflare-watch-blind   a run failed (a read, a partial one too, or a message), or none succeeded for 15
#                                        minutes. Missing data breaches. It may go off once when it is made.
# Releases have no part in it and no permission on it.
#
# AT THE FIRST APPLY the topic sends one confirmation mail: announce it, and confirm it as for Family staging's alarms
# (README.md, "Family staging's alarms"). No mail arrives before that.
#
# AN ACCOUNT OF PRODUCTION'S OWN: set family_prod_change_watch_account_id and family_prod_change_watch_every_write. First
# give this repository a provider that can mint tokens in that account (as cloudflare.token_minter does in the shared one,
# with its own account-owned token) and use it for the audit token below.
#
# THE DRILL, on staging, before anything depends on it. Apply with
#   -var family_prod_change_watch_enabled=true -var 'family_prod_change_watch_workers=["family-identity-stage"]'
# and see each of these, looking in the log at what Cloudflare recorded:
#   1. A harmless change to family-identity-stage by another token than the release's: one mail, one Telegram.
#   2. A refused attempt (a write with a token that may not make it): told, as not successful.
#   3. A live log session (wrangler tail family-identity-stage): told.
#   4. A query in the dashboard's data viewer on a staging Durable Object: told.
#   5. Two changes some minutes apart: two messages, and no entry told twice.
#   6. The audit token revoked in Cloudflare: family-prod-cloudflare-watch-blind goes off. The next apply makes it again.
#   7. A real release (dolphin-labs' deploy-family-identity.yml) with
#      -var 'family_prod_change_watch_release_tokens={"family-identity-stage":"<the staging deploy token's id>"}': nothing
#      is told. A call of the release's that is told belongs in RELEASE_CALLS.
# Then once in production: an Access or DNS change applied from the jumpbox is told.
#
# COST while on: about $1.30 a month (two alarms, one reading two metrics, $0.30; two custom metrics, $0.60; one secret,
# $0.40). The invocations, the table, the messages and the log are pennies.

variable "family_prod_change_watch_enabled" {
  type        = bool
  default     = false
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
  count      = local.family_prod_change_watch
  secret_arn = aws_secretsmanager_secret.family_prod_change_watch[0].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyTheFunctionAndAdministrationRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.family_prod_change_watch[0].arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.games_mp_admin_principals, [aws_iam_role.family_prod_change_watch[0].arn]) } }
    }]
  })
}

resource "aws_secretsmanager_secret_version" "family_prod_change_watch" {
  count         = local.family_prod_change_watch
  secret_id     = aws_secretsmanager_secret.family_prod_change_watch[0].id
  secret_string = cloudflare_account_token.family_prod_change_watch[0].value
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
  count             = local.family_prod_change_watch
  name              = "/aws/lambda/family-prod-change-watch"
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
        Resource = "${aws_cloudwatch_log_group.family_prod_change_watch[0].arn}:*"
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
  count            = local.family_prod_change_watch
  function_name    = "family-prod-change-watch"
  role             = aws_iam_role.family_prod_change_watch[0].arn
  handler          = "index.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  timeout          = 300
  memory_size      = 256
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
    }
  }
  depends_on = [aws_iam_role_policy.family_prod_change_watch, aws_cloudwatch_log_group.family_prod_change_watch]
}

resource "aws_cloudwatch_event_rule" "family_prod_change_watch" {
  for_each            = var.family_prod_change_watch_enabled ? { recent = "rate(5 minutes)", daily = "rate(1 day)" } : {}
  name                = "family-prod-change-watch-${each.key}"
  schedule_expression = each.value
}

resource "aws_cloudwatch_event_target" "family_prod_change_watch" {
  for_each   = aws_cloudwatch_event_rule.family_prod_change_watch
  rule       = each.value.name
  arn        = aws_lambda_function.family_prod_change_watch[0].arn
  input      = jsonencode({ check = each.key })
  depends_on = [aws_lambda_permission.family_prod_change_watch]
}

resource "aws_lambda_permission" "family_prod_change_watch" {
  for_each      = aws_cloudwatch_event_rule.family_prod_change_watch
  statement_id  = "AllowEventBridge-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.family_prod_change_watch[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = each.value.arn
}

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
  alarm_actions       = local.family_prod_change_watch_notify
  ok_actions          = local.family_prod_change_watch_notify
}

# Lambda's own Errors has the runs that raised or timed out; Looked has those that read the whole window.
resource "aws_cloudwatch_metric_alarm" "family_prod_cloudflare_watch_blind" {
  count               = local.family_prod_change_watch
  alarm_name          = "family-prod-cloudflare-watch-blind"
  alarm_description   = "Changes to Family production at Cloudflare may go untold: a run of family-prod-change-watch failed, or none succeeded for 15 minutes. Read /aws/lambda/family-prod-change-watch."
  evaluation_periods  = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  metric_query {
    id          = "blind"
    expression  = "IF(FILL(errors, 0) > 0 OR FILL(looked, 0) < 1, 1, 0)"
    return_data = true
  }
  metric_query {
    id = "errors"
    metric {
      namespace   = "AWS/Lambda"
      metric_name = "Errors"
      dimensions  = { FunctionName = aws_lambda_function.family_prod_change_watch[0].function_name }
      period      = 900
      stat        = "Sum"
    }
  }
  metric_query {
    id = "looked"
    metric {
      namespace   = "Family/ProdChangeWatch"
      metric_name = "Looked"
      period      = 900
      stat        = "Sum"
    }
  }
  alarm_actions = local.family_prod_change_watch_notify
  ok_actions    = local.family_prod_change_watch_notify
}
