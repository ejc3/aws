# A7 of the Family production plan (dolphin-labs-hq/dolphin-labs docs/family/PRODUCTION.md A7, ENCRYPTION.md 5.3):
# the identity broker's AWS side, from modules/family-key-broker. Per environment, in that environment's own
# account: a multi-Region KMS key that wraps the identity instance's root keys, another that people are found by (an
# HMAC key), the one role that may use them (Encrypt and Decrypt with the root-key encryption context on the first,
# GenerateMac on the second), assumable only with a token from the instance's
# own AWS-federation issuer, never with a person's token. No principal can delete or disable the key, the
# administering role included: the key policy says so, and a service control policy from this (the management)
# account says so again, out of reach of the account's own administrators. A second one keeps the broker role, its
# federation provider and the alarm to the administering role. Production adds the replica in the recovery Region and
# an alarm in both Regions.
#
# Staging is here and on; production follows A1. An environment is off (nothing is created) until its federation issuer is
# set, and never off again after that. The hostnames were decided on dolphin-labs#3605. IAM connects to the issuer when it creates the federation provider, and STS
# reads the issuer's discovery document and keys at every sign-in, so K1 first serves those two, reachable from AWS
# without a Cloudflare Access sign-in; then an environment is switched on here; then K1 uses the broker.
#
# Production is wired below and off: setting local.family_key_broker_federation.prod switches on the broker, the lock
# tables, what the recovery Region admits, the audit of the locks and the key alarm's own topic (README, "Family key
# broker", has the order).
#
# Neither key serves the database. The proposal (dolphin-labs#3585 asks for the plan's wording to match) is that RDS
# recovery points, the dump bucket and the backup writer use keys of their own: the broker key refuses every grant,
# and every use by any principal but the broker role.

locals {
  # One object per environment: { issuer_url, audience, subject, person_token_issuers }. null: off.
  family_key_broker_federation = {
    # What the staging identity service signs with (dolphin-labs services/identity/wrangler.jsonc, env.staging): the same
    # three values, changed in both places in one review. Its hostname is family-identity-stage.tf's, which is applied, and
    # answers with the issuer's two documents, before this is: IAM reads them when it creates the federation provider.
    stage = {
      issuer_url = "https://family-identity-stage.dolphin-labs.dev/aws-federation"
      audience   = "sts.amazonaws.com"
      subject    = "family-identity-stage:key-broker"
      # The service has no person, app, device or model tokens yet. When K2 turns them on, this is their issuer.
      person_token_issuers = ["https://family-identity-stage.dolphin-labs.dev"]
    }
    # What production's identity service signs with (dolphin-labs services/identity/wrangler.jsonc, env.production). Never changed again: AWS trusts exactly this.
    prod = {
      issuer_url           = "https://family-identity.dolphin-labs.dev/aws-federation"
      audience             = "sts.amazonaws.com"
      subject              = "family-identity:key-broker"
      person_token_issuers = ["https://family-identity.dolphin-labs.dev"]
    }
  }
  family_key_broker_prod_on = local.family_key_broker_federation.prod != null

  # What the replicas need in the recovery Region beyond A1's KMS actions: their alarm's rule and target (the role it
  # passes is IAM's, which the region guardrail exempts, and EnableRule to restore a disabled one), the broker's own
  # GenerateMac on the finding key (A1 has its Encrypt and Decrypt), and the two calls that undo a deletion or a disabling for break-glass. The key policies allow those two to the administering role alone, and nothing there can delete or
  # disable a key in the first place. Left out on purpose: kms:DeleteAlias (the replica's alias never changes name),
  # kms:ScheduleKeyDeletion and kms:DisableKey. scripts/test-family-key-broker.py holds the call-by-call decision.
  family_key_broker_recovery_actions = [
    "events:DeleteRule",
    "events:DescribeRule",
    "events:EnableRule",
    "events:ListTagsForResource",
    "events:ListTargetsByRule",
    "events:PutRule",
    "events:PutTargets",
    "events:RemoveTargets",
    "events:TagResource",
    "events:UntagResource",
    "kms:CancelKeyDeletion",
    "kms:EnableKey",
    "kms:GenerateMac",
  ]
}

module "family_key_broker_stage" {
  # for_each, not count: the inputs are read only when the environment is on.
  for_each = local.family_key_broker_federation.stage == null ? {} : { stage = local.family_key_broker_federation.stage }
  source   = "./modules/family-key-broker"
  providers = {
    aws         = aws # the management account: the account guard
    aws.primary = aws.family
    aws.replica = aws.family
  }
  name           = "family-stage"
  account_id     = module.family_account.account_id
  primary_region = var.aws_region
  # The role this repository applies with in the staging account (family-account.tf's provider). The staging
  # stack's own apply role, family-terraform, is not named: it can neither use nor change the key.
  key_admin_role_arn = "arn:aws:iam::${module.family_account.account_id}:role/OrganizationAccountAccessRole"
  federation = {
    issuer_url = each.value.issuer_url
    audience   = each.value.audience
    subject    = each.value.subject
  }
  person_token_issuers = each.value.person_token_issuers
}

# Production: the same module with production's names, in its account and the recovery Region (family-production-accounts.tf
# admits the key and the second lock table there once this is on).
#
# Its key alarm has a topic of its own, by email: family-alerts (modules/family-alerts) takes only CloudWatch alarms,
# and this alarm is an event that a role publishes. The email has to be confirmed by hand, with authenticated
# unsubscribe, or the link in any message ends the subscription.
locals {
  # Built, not read from the topic: the module counts on it, so it must be known at plan.
  family_prod_key_alarm_arn = "arn:aws:sns:${local.family_primary_region}:${module.family_prod_account.account_id}:family-prod-key-alarm"
}

resource "aws_sns_topic" "family_prod_key_alarm" {
  count    = local.family_key_broker_prod_on ? 1 : 0
  provider = aws.family_prod
  name     = "family-prod-key-alarm"

  lifecycle {
    prevent_destroy = true
    precondition {
      condition = alltrue([for value in ["issuer_url", "subject"] :
      try(local.family_key_broker_federation.prod[value] != local.family_key_broker_federation.stage[value], true)])
      error_message = "Production's identity service has its own issuer and subject, never staging's."
    }
    precondition {
      condition = try(length(setintersection(local.family_key_broker_federation.prod.person_token_issuers,
      local.family_key_broker_federation.stage.person_token_issuers)) == 0, true)
      error_message = "Production's person tokens have issuers of their own, never staging's."
    }
  }
}

resource "aws_sns_topic_subscription" "family_prod_key_alarm" {
  count     = local.family_key_broker_prod_on ? 1 : 0
  provider  = aws.family_prod
  topic_arn = aws_sns_topic.family_prod_key_alarm[0].arn
  protocol  = "email"
  endpoint  = local.browser_manager_owner # as production's other alarms
}

# Only the administering role may delete the topic, change who may publish to it or take its subscription away.
resource "aws_organizations_policy" "family_prod_key_alarm_guard" {
  count = local.family_key_broker_prod_on ? 1 : 0
  name  = "family-prod-key-alarm-guard"
  type  = "SERVICE_CONTROL_POLICY"
  content = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "OnlyTheAdministeringRoleTouchesTheKeyAlarm"
      Effect   = "Deny"
      Action   = ["sns:DeleteTopic", "sns:SetTopicAttributes", "sns:AddPermission", "sns:RemovePermission", "sns:Unsubscribe", "sns:SetSubscriptionAttributes"]
      Resource = [local.family_prod_key_alarm_arn, "${local.family_prod_key_alarm_arn}:*"]
      Condition = { ArnNotEquals = {
        "aws:PrincipalArn" = "arn:aws:iam::${module.family_prod_account.account_id}:role/${local.family_production_appliers.bootstrap_role_name}"
      } }
    }]
  })
  depends_on = [aws_organizations_organization.security]

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_organizations_policy_attachment" "family_prod_key_alarm_guard" {
  count     = local.family_key_broker_prod_on ? 1 : 0
  policy_id = aws_organizations_policy.family_prod_key_alarm_guard[0].id
  target_id = module.family_prod_account.account_id

  lifecycle {
    prevent_destroy = true
  }
}

module "family_key_broker_prod" {
  for_each = local.family_key_broker_prod_on ? { prod = local.family_key_broker_federation.prod } : {}
  source   = "./modules/family-key-broker"
  providers = {
    aws         = aws # the management account: the account guard
    aws.primary = aws.family_prod
    aws.replica = aws.family_prod_recovery
  }
  name               = "family-prod"
  account_id         = module.family_prod_account.account_id
  primary_region     = local.family_primary_region
  replica_region     = local.family_recovery_region
  key_admin_role_arn = "arn:aws:iam::${module.family_prod_account.account_id}:role/${local.family_production_appliers.bootstrap_role_name}"
  federation = {
    issuer_url = each.value.issuer_url
    audience   = each.value.audience
    subject    = each.value.subject
  }
  person_token_issuers = each.value.person_token_issuers
  alarm_topic_arn      = local.family_prod_key_alarm_arn
  depends_on           = [module.family_prod_account, aws_sns_topic.family_prod_key_alarm]
}

output "family_key_broker" {
  description = "What K1 configures the identity instance with, per environment (no credentials)."
  value = {
    stage = try(module.family_key_broker_stage["stage"].broker, null)
    prod  = try(module.family_key_broker_prod["prod"].broker, null)
  }
}
