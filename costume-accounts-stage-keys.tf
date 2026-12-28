# costume-accounts-stage-keys.tf
#
# The KMS keys and the lock tables of Costume Party's accounts on staging (costume-accounts-stage.tf), from the two modules that make
# Family's: modules/family-key-broker and modules/family-key-locks. AGENTS.md, "The Family key broker" and "The locks on Family's keys", say
# what each holds and why. Costume's have a federation provider, roles, keys, tables and account rules of their own, all named
# `costume-stage-...`, and nothing of Family's is in the same account.
#
# They are in the Dolphin account, where Costume's server runs (dolphin-costume.tf). The role that administers the keys is the one this
# repository applies with there. The roles that dolphin-aws applies with administer that account too, and the modules' account rules
# keep them, as everybody else there, from changing the roles, the keys or the tables.
#
# Off with costume_accounts_stage_keys_enabled. Once on, never off again: the keys, the tables, the roles and the rules refuse deletion.

locals {
  costume_accounts_stage_keys = var.costume_accounts_stage_keys_enabled ? {
    # What the service signs with (dolphin-labs services/identity/wrangler.jsonc, env.costume): the same values, changed in both
    # places in one review.
    stage = {
      issuer_url           = "https://${local.costume_accounts_stage_hostname}/aws-federation"
      audience             = "sts.amazonaws.com"
      subject              = "costume-accounts-stage:key-broker"
      person_token_issuers = ["https://${local.costume_accounts_stage_hostname}"]
    }
  } : {}
  costume_accounts_stage_admin_role_arn = "arn:aws:iam::${local.dolphin_account_id}:role/OrganizationAccountAccessRole"
  costume_accounts_stage_regions        = { first = "us-west-1", second = "us-west-2" }
  # Named here and not read from the module, so that the organization's trail (security-monitoring.tf) does not wait for the tables.
  costume_key_lock_tables = [for region in values(local.costume_accounts_stage_regions) :
    "arn:aws:dynamodb:${region}:${local.dolphin_account_id}:table/costume-stage-key-locks" if var.costume_accounts_stage_keys_enabled
  ]
}

module "costume_key_broker_stage" {
  for_each = local.costume_accounts_stage_keys
  source   = "./modules/family-key-broker"
  providers = {
    aws         = aws # the management account: the account guards
    aws.primary = aws.dolphin
    aws.replica = aws.dolphin
  }
  name               = "costume-stage"
  account_id         = local.dolphin_account_id
  primary_region     = local.costume_accounts_stage_regions.first
  key_admin_role_arn = local.costume_accounts_stage_admin_role_arn
  federation = {
    issuer_url = each.value.issuer_url
    audience   = each.value.audience
    subject    = each.value.subject
  }
  person_token_issuers = each.value.person_token_issuers
  # IAM reads the two documents there.
  depends_on = [cloudflare_zero_trust_access_application.costume_accounts_stage_federation]
}

module "costume_key_locks_stage" {
  # On with the broker, whose federation provider it trusts: the service refuses KMS settings without its lock tables'.
  for_each = module.costume_key_broker_stage
  source   = "./modules/family-key-locks"
  providers = {
    aws        = aws # the management account: the account guards
    aws.first  = aws.dolphin
    aws.second = aws.dolphin_us_west_2
  }
  name           = "costume-stage"
  account_id     = local.dolphin_account_id
  regions        = local.costume_accounts_stage_regions
  admin_role_arn = local.costume_accounts_stage_admin_role_arn
  federation = {
    oidc_provider_arn = each.value.broker.oidc_provider_arn
    audience          = each.value.broker.audience
    subject           = each.value.broker.subject
  }
  depends_on = [aws_organizations_organization.security]
}

output "costume_accounts_stage_keys" {
  description = "What dolphin-labs' env.costume is configured with for its KMS keys and lock tables (no credentials)."
  value = {
    broker = try(module.costume_key_broker_stage["stage"].broker, null)
    locks  = try(module.costume_key_locks_stage["stage"].locks, null)
  }
}
