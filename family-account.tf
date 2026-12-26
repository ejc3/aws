# family-account.tf
#
# Family's own AWS account (ejc3/constellation docs/APP-ACCOUNTS.md: one account per app, Family
# first), from modules/app-account: the account and its OU, guardrails (us-west-1 only, but for one
# table in us-west-2, no leaving
# the organization, no IAM users or keys), its state bucket and apply role `family-terraform`, a
# budget, the /infra/family pointer, its staging host, and the SES sending domain for its sign-in
# codes. What runs in the account is dolphin-labs-hq/dolphin-labs's (apps/family/infra/apps/family,
# from apps/family/infra/modules/app), applied there with that role.
#
# First apply, as for every account: the provider alias below needs the account id, so apply the
# account first (-target=module.family_account.aws_organizations_account.this), then everything.

locals {
  family_email_sender = {
    zone_id         = var.dolphin_zone_id
    domain          = "family-mail.dolphin-labs.dev"
    from_local_part = "sign-in"
  }
}

provider "aws" {
  alias  = "family"
  region = var.aws_region
  assume_role {
    role_arn = "arn:aws:iam::${module.family_account.account_id}:role/OrganizationAccountAccessRole"
  }
}

provider "aws" {
  alias  = "family_second"
  region = local.family_recovery_region
  assume_role {
    role_arn = "arn:aws:iam::${module.family_account.account_id}:role/OrganizationAccountAccessRole"
  }
}

module "family_account" {
  source = "./modules/app-account"
  providers = {
    aws     = aws
    aws.app = aws.family
  }
  app     = "family"
  ou_name = "Family"
  email   = local.family_account_email
  # From the organization resource, not the data source: the guardrail SCP is then ordered after
  # the organization's policy types are enabled (security-organization.tf), as Astryx's depends_on does.
  organization_root_id = aws_organizations_organization.security.roots[0].id
  region               = var.aws_region
  global_actions       = local.dolphin_region_scp_global_actions
  # The second copy of the locks on the identity service's keys (family-key-locks.tf), and nothing else there but, while there is a
  # rehearsal, its own second table (family-rehearsal.tf).
  second_region_tables = { region = local.family_recovery_region, names = concat(["family-stage-key-locks"], local.family_rehearsal_tables) }
  # The owner's own sign-in for a restore (family-owner-sign-in.tf), while it's enabled.
  person_users                   = local.family_owner_sign_in.stage.enabled ? [for who in keys(local.family_owner_sign_in.stage.keys) : who == "everyday" ? "family-stage-owner" : "family-stage-owner-${who}"] : []
  person_keys_of_any_level_until = local.family_owner_sign_in.stage.any_level_until
  appliers = {
    pinned_role_arn      = aws_iam_role.dev_server.arn
    applier_instance_arn = local.constellation_applier_instance_arn
    nextjs_dev_role_arn  = aws_iam_role.nextjs_dev.arn
  }
  # The task and Postgres: about $43 a month with the task on (dolphin-labs docs/family/APP-ACCOUNTS.md).
  monthly_budget_usd = 60
  budget_email       = local.browser_manager_owner
  stage = {
    cloudflare_account_id = var.cloudflare_account_id
    zone_id               = var.dolphin_zone_id
    hostname              = "family-sync-stage.dolphin-labs.dev"
    team_name             = "ejc3"
    access_issuer         = local.browser_manager_issuer
    site_access_aud       = cloudflare_zero_trust_access_application.family_stage_check.aud
    idp_ids = concat(
      cloudflare_zero_trust_access_identity_provider.github[*].id,
      cloudflare_zero_trust_access_identity_provider.google[*].id,
      [cloudflare_zero_trust_access_identity_provider.onetimepin.id],
    )
    # The API (API_APPS=family, :8081): its sign-in behind Access; /family/v1/* and /family/native/*
    # with the app's own token; /healthz. zero-cache (:4848) gets the sync connection only. The API's
    # /family/zero/* (zero-cache's calls, on the task's localhost) is never routed, nor is any other path.
    api_port         = 8081
    zero_port        = 4848
    login_path       = "/family/native/login"
    api_path_regex   = "^/(family/(v1|native)/|healthz$)"
    login_policy_ids = [cloudflare_zero_trust_access_policy.cc_games_allowed.id]
    # zero-cache's own address, for when it runs as a service of its own (dolphin-labs docs/family/PRODUCTION.md).
    # Nothing answers there before the app's own Terraform starts its connector.
    sync_hostname = "family-live-stage.dolphin-labs.dev"
  }
  # Family's sign-in codes (dolphin-labs docs/family/FAMILY.md, "Family's own sign-in"): sent through SES in
  # the Family account from sign-in@ this subdomain; its task role may send from that address only.
  # With the staging mail events on, the identity uses their configuration set (family-staging-alerts.tf); else null.
  email_sender = merge(local.family_email_sender, {
    configuration_set = one([
      for set in aws_sesv2_configuration_set.family_staging : { name = set.configuration_set_name, arn = set.arn }
      # Read through the permission check, so that the identity waits for it.
      if var.family_staging_sign_in_events_enabled && alltrue(data.aws_iam_principal_policy_simulation.family_staging_task_email[*].all_allowed)
    ])
  })
}

output "family_terraform" {
  description = "What dolphin-labs-hq/dolphin-labs's apps/family/infra/apps/family backend and provider name (no credentials); also in /infra/family"
  value       = module.family_account.pointer
}
