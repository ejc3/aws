# A7 of the Family production plan (dolphin-labs-hq/dolphin-labs docs/family/PRODUCTION.md A7, ENCRYPTION.md 5.3):
# the identity broker's AWS side, from modules/family-key-broker. Per environment, in that environment's own
# account: a multi-Region KMS key that wraps the identity instance's root keys, the one role that may use it (only
# Encrypt and Decrypt, only with the root-key encryption context), assumable only with a token from the instance's
# own AWS-federation issuer, never with a person's token. No principal can delete or disable the key, the
# administering role included. Production adds the replica in the recovery Region and an alarm in both Regions.
#
# Staging is here; production follows A1. Both stay off (nothing is created) until their federation issuer is set,
# because the owner has not chosen the identity instance's hostname (PRODUCTION.md section 1; ENCRYPTION.md K1.3
# proposes it). IAM also fetches the issuer's certificate when the federation provider is created, so K1 serves the
# issuer's discovery document and keys before an environment is switched on here.
#
# Production, once A1 (ejc3/aws#1206) has landed, is a second call of the same module with A1's names:
#   providers          = { aws.primary = aws.family_prod, aws.replica = <A1's account in local.family_recovery_region> }
#   name               = "family-prod"
#   account_id         = module.family_prod_account.account_id
#   primary_region     = local.family_primary_region
#   replica_region     = local.family_recovery_region
#   key_admin_role_arn = the role A1 applies with there (local.family_production_appliers.bootstrap_role_name)
#   alarm_topic_arn    = A6's family-alerts topic in the primary Region
# and A1's family-prod recovery actions gain local.family_key_broker_recovery_actions, for the replica's alarm.
#
# Neither key serves the database. RDS recovery points, the dump bucket and the backup writer use keys of their
# own: the broker key refuses every grant, and every use by any principal but the broker role.

locals {
  # One object per environment: { issuer_url, audience, subject, person_token_issuers }. null: off.
  family_key_broker_federation = {
    stage = null
  }

  # What the replica's alarm needs in the recovery Region beyond A1's KMS actions: its rule and the rule's target.
  # The role it passes is IAM's, which the region guardrail exempts.
  family_key_broker_recovery_actions = [
    "events:DeleteRule",
    "events:DescribeRule",
    "events:ListTagsForResource",
    "events:ListTargetsByRule",
    "events:PutRule",
    "events:PutTargets",
    "events:RemoveTargets",
    "events:TagResource",
    "events:UntagResource",
  ]
}

module "family_key_broker_stage" {
  # for_each, not count: the inputs are read only when the environment is on.
  for_each = local.family_key_broker_federation.stage == null ? {} : { stage = local.family_key_broker_federation.stage }
  source   = "./modules/family-key-broker"
  providers = {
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

output "family_key_broker" {
  description = "What K1 configures the identity instance with, per environment (no credentials)."
  value = {
    stage = try(module.family_key_broker_stage["stage"].broker, null)
  }
}
