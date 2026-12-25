# The locks on the keys Family's identity service stores (dolphin-labs docs/family/KEY-COPIES.md, step 1), from
# modules/family-key-locks: two tables, one in us-west-1 and one in us-west-2, and the one role that reads or writes a
# lock. The service signs in to it with the same federation token as to its KMS key (family-key-broker.tf), so this
# exists only where that environment is on.
#
# Order: applied with or before the service's KMS settings. dolphin-labs refuses to deploy KMS settings without the
# lock tables' (services/identity/scripts/deploy-check.mjs), so no root key is ever stored without a lock.
#
# Production is the second call below, on with its broker. Its recovery Region then admits the second table through
# modules/app-account's recovery input (family-production-accounts.tf).

locals {
  # Named here and not read from the module, so that the organization's trail does not wait for the tables.
  family_key_lock_tables = concat(
    [for r in [var.aws_region, local.family_recovery_region] :
      "arn:aws:dynamodb:${r}:${module.family_account.account_id}:table/family-stage-key-locks"
    ],
    [for r in [local.family_primary_region, local.family_recovery_region] :
      "arn:aws:dynamodb:${r}:${module.family_prod_account.account_id}:table/family-prod-key-locks"
      if local.family_key_broker_prod_on
    ],
  )
}

module "family_key_locks_stage" {
  # On and off with the broker, whose federation provider it trusts.
  for_each = module.family_key_broker_stage
  source   = "./modules/family-key-locks"
  providers = {
    aws        = aws # the management account: the account guard
    aws.first  = aws.family
    aws.second = aws.family_second
  }
  name           = "family-stage"
  account_id     = module.family_account.account_id
  regions        = { first = var.aws_region, second = local.family_recovery_region }
  admin_role_arn = "arn:aws:iam::${module.family_account.account_id}:role/OrganizationAccountAccessRole"
  federation = {
    oidc_provider_arn = each.value.broker.oidc_provider_arn
    audience          = each.value.broker.audience
    subject           = each.value.broker.subject
  }
  # The account's Region guardrail admits the second table first, and the organization knows the kind of policy.
  depends_on = [module.family_account, aws_organizations_organization.security]
}

module "family_key_locks_prod" {
  # On and off with production's broker, whose federation provider it trusts.
  for_each = module.family_key_broker_prod
  source   = "./modules/family-key-locks"
  providers = {
    aws        = aws # the management account: the account guard
    aws.first  = aws.family_prod
    aws.second = aws.family_prod_recovery
  }
  name           = "family-prod"
  account_id     = module.family_prod_account.account_id
  regions        = { first = local.family_primary_region, second = local.family_recovery_region }
  admin_role_arn = "arn:aws:iam::${module.family_prod_account.account_id}:role/${local.family_production_appliers.bootstrap_role_name}"
  federation = {
    oidc_provider_arn = each.value.broker.oidc_provider_arn
    audience          = each.value.broker.audience
    subject           = each.value.broker.subject
  }
  restore    = local.family_prod_whole_restore
  depends_on = [module.family_prod_account, aws_organizations_organization.security]
}

output "family_key_locks" {
  description = "What the identity service is configured with for its lock tables, per environment (no credentials)."
  value = {
    stage = try(module.family_key_locks_stage["stage"].locks, null)
    prod  = try(module.family_key_locks_prod["prod"].locks, null)
  }
}
