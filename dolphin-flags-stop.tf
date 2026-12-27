# dolphin-flags-stop.tf: a key that can only STOP a feature flag, for an incident (dolphin-labs #11391).
#
# Dolphin's flags are set by a workflow in dolphin-labs, from main. Today's switch takes 52-53 s from press to written, and
# needs GitHub. A stop should need neither. This key lets the owner's own dev container stop a flag directly.
#
# What it can do is decided where it is checked, by the app's own route (dolphin-labs, packages/flags: the change that adds
# the route has a test for each line here). With this key the route:
#   - takes one flag's name and a reason, and stops that flag: it goes to the arm its definition calls `stopped`;
#   - never starts one, lifts a stop, sets a share or an arm, and answers with nothing but whether it was done;
#   - takes at most 20 in an hour;
#   - records each one in the flag's history, as made with this key.
# Until that route is live the Workers ignore the key. Nothing of the flags' build waits for it: without it a stop goes
# through the workflow.
#
# What somebody who stole it could do: turn features off. A person puts them back with the workflow, which this key cannot
# reach. It is not the switches' key (dolphin-sync-config.tf), and that one is still kept from the dev container.
#
# One key an app and an environment, so none stops anything in another:
#
#   key                 checked by             loaded with
#   sports/production   dolphin-labs-prod      scripts/workers-prod-secrets.sh dolphin-labs, from dolphin-labs/flags-stop
#   sports/staging      dolphin-labs-stage     scripts/workers-stage-secrets.sh dolphin-labs, from
#                                              workers-stage/dolphin-labs/terraform (dolphin-labs-stage-fantasy.tf)
#
# Who may read it: administration, and the owner's own container session (as workers-stage-agents/access, workers-stage.tf).
# No other person's container, no metal box, no function and no workflow.
#
# Each use is told: whoever reads it reads it from here (it is never kept on a disk), and every read or refused read with the
# dev containers' role goes to cost-alerts within minutes. A read with no stop in the flag's history is one to look into.
#
# Order: apply, then both loaders after the site's own deploy has finished.
# Revoking, at once: `npx wrangler secret delete FLAGS_STOP_SECRET --name dolphin-labs-prod` (or dolphin-labs-stage). The
# route refuses every request without it. Then `terraform apply -replace='random_password.dolphin_flags_stop["production"]'`
# and that environment's loader for a new one, or take this file away for good.

locals {
  dolphin_flags_stop_environments = toset(["production", "staging"])
  dolphin_flags_stop_prefix       = "dolphin-flags-stop/sports"
}

resource "random_password" "dolphin_flags_stop" {
  for_each = local.dolphin_flags_stop_environments
  length   = 48
  special  = false
}

# The Worker's copy in production, in the Dolphin account, for the loader. Staging's is in its container.
resource "aws_secretsmanager_secret" "dolphin_flags_stop_prod" {
  provider                = aws.dolphin
  name                    = "dolphin-labs/flags-stop"
  description             = "Dolphin site production: the key that can only stop a feature flag, JSON {FLAGS_STOP_SECRET} (dolphin-flags-stop.tf in ejc3/aws)"
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret_policy" "dolphin_flags_stop_prod" {
  provider            = aws.dolphin
  secret_arn          = aws_secretsmanager_secret.dolphin_flags_stop_prod.arn
  block_public_policy = true
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]
      Resource  = "*"
      Condition = { ArnNotLike = { "aws:PrincipalArn" = local.dolphin_maps_moderation_admins } }
    }]
  })
}

resource "aws_secretsmanager_secret_version" "dolphin_flags_stop_prod" {
  provider      = aws.dolphin
  secret_id     = aws_secretsmanager_secret.dolphin_flags_stop_prod.id
  secret_string = jsonencode({ FLAGS_STOP_SECRET = random_password.dolphin_flags_stop["production"].result })

  # Never in the container before it is closed to everyone but administration.
  depends_on = [aws_secretsmanager_secret_policy.dolphin_flags_stop_prod]
}

# The owner's container's copy, one secret an environment.
resource "aws_secretsmanager_secret" "dolphin_flags_stop" {
  for_each                = local.dolphin_flags_stop_environments
  name                    = "${local.dolphin_flags_stop_prefix}/${each.key}"
  description             = "Stops a feature flag of Dolphin Sports ${each.key}, and does nothing else, JSON {FLAGS_STOP_SECRET}. Each read is told (dolphin-flags-stop.tf)"
  recovery_window_in_days = 7
  tags                    = { Name = "${local.dolphin_flags_stop_prefix}/${each.key}", Managed = "terraform" }
}

resource "aws_secretsmanager_secret_policy" "dolphin_flags_stop" {
  for_each            = aws_secretsmanager_secret.dolphin_flags_stop
  secret_arn          = each.value.arn
  block_public_policy = true
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "OwnerContainerRead"
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.nextjs_dev.arn }
        Action    = "secretsmanager:GetSecretValue"
        Resource  = each.value.arn
        Condition = { StringEquals = { "aws:userid" = local.stage_workers_owner_session_id } }
      },
      {
        # Both tests must match for the deny: every member's container is another session of the same role.
        Sid       = "OnlyAdministrationAndTheOwnerCanRead"
        Effect    = "Deny"
        Principal = "*"
        Action    = "secretsmanager:GetSecretValue"
        Resource  = each.value.arn
        Condition = {
          ArnNotLike      = { "aws:PrincipalArn" = local.games_mp_admin_principals }
          StringNotEquals = { "aws:userid" = local.stage_workers_owner_session_id }
        }
      },
    ]
  })
}

resource "aws_secretsmanager_secret_version" "dolphin_flags_stop" {
  for_each      = aws_secretsmanager_secret.dolphin_flags_stop
  secret_id     = each.value.id
  secret_string = jsonencode({ FLAGS_STOP_SECRET = random_password.dolphin_flags_stop[each.key].result })

  depends_on = [aws_secretsmanager_secret_policy.dolphin_flags_stop]
}

# Every read of it from a dev container, and every refused one. Administration's own reads (a plan reads each version) are
# another role's, and are not told. A batch read is written down as one GetSecretValue a secret. GetSecretValue is a
# read-only management event, which a rule gets only in this state.
resource "aws_cloudwatch_event_rule" "dolphin_flags_stop_read" {
  name        = "dolphin-flags-stop-key-read"
  description = "The key that stops a Dolphin feature flag was read from a dev container (dolphin-flags-stop.tf)"
  state       = "ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS"
  event_pattern = jsonencode({
    source        = ["aws.secretsmanager"]
    "detail-type" = ["AWS API Call via CloudTrail"]
    detail = {
      eventSource       = ["secretsmanager.amazonaws.com"]
      eventName         = ["GetSecretValue"]
      requestParameters = { secretId = [{ wildcard = "*${local.dolphin_flags_stop_prefix}/*" }] }
      userIdentity      = { sessionContext = { sessionIssuer = { arn = [aws_iam_role.nextjs_dev.arn] } } }
    }
  })
}

resource "aws_cloudwatch_event_target" "dolphin_flags_stop_read" {
  rule      = aws_cloudwatch_event_rule.dolphin_flags_stop_read.name
  target_id = "cost-alerts"
  arn       = aws_sns_topic.cost_alerts.arn
  # Plain text: a body shaped like an alarm would be taken for one (cost-alerts.tf).
  input_transformer {
    input_paths = {
      secret = "$.detail.requestParameters.secretId"
      who    = "$.detail.userIdentity.principalId"
      at     = "$.detail.eventTime"
      error  = "$.detail.errorCode"
    }
    input_template = "\"FLAG STOP KEY: <secret> was read by <who> at <at>. Refused, if this says why: <error>. The flag's history says what was stopped; a read with no stop is one to look into (ejc3/aws dolphin-flags-stop.tf).\""
  }
  depends_on = [aws_sns_topic_policy.cost_alerts]
}
