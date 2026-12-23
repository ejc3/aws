# family-account.tf
#
# Family's own AWS account (ejc3/constellation docs/APP-ACCOUNTS.md: one account per app, Family
# first), from modules/app-account: the account and its OU, guardrails (us-west-1 only, but for one
# table in us-west-2, no leaving
# the organization, no IAM users or keys), its state bucket and apply role `family-terraform`, a
# budget, the /infra/family pointer, and the SES sending domain for its sign-in codes. Its staging host
# is modules/app-stage-host, called below; the account holds the host's connector token. What runs in the
# account is dolphin-labs-hq/dolphin-labs's (apps/family/infra/apps/family, from
# apps/family/infra/modules/app), applied there with that role.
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
  # The second copy of the locks on the identity service's keys (family-key-locks.tf), and nothing else there.
  second_region_tables = { region = local.family_recovery_region, names = ["family-stage-key-locks"] }
  appliers = {
    pinned_role_arn      = aws_iam_role.dev_server.arn
    applier_instance_arn = local.constellation_applier_instance_arn
    nextjs_dev_role_arn  = aws_iam_role.nextjs_dev.arn
  }
  # The task and Postgres: about $43 a month with the task on (dolphin-labs docs/family/APP-ACCOUNTS.md).
  monthly_budget_usd = 60
  budget_email       = local.browser_manager_owner
  stage_host = {
    hostname           = module.family_stage_host.hostname
    access_team_domain = module.family_stage_host.access_team_domain
    access_aud         = module.family_stage_host.access_aud
    site_access_aud    = module.family_stage_host.site_access_aud
    tunnel_token       = module.family_stage_host.tunnel_token
  }
  # Family's sign-in codes (dolphin-labs docs/family/FAMILY.md, "Family's own sign-in"): sent through SES in
  # the Family account from sign-in@ this subdomain; its task role may send from that address only.
  email_sender = local.family_email_sender
}

# Family's staging host (Cloudflare only), apart from the account so that it outlives it. It takes nothing
# from module.family_account.
module "family_stage_host" {
  source  = "./modules/app-stage-host"
  app     = "family"
  ou_name = "Family"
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
  }
}

# The host was inside module.family_account: the same resources at new addresses.
moved {
  from = module.family_account.cloudflare_zero_trust_access_application.login[0]
  to   = module.family_stage_host.cloudflare_zero_trust_access_application.login
}
moved {
  from = module.family_account.cloudflare_zero_trust_access_policy.public[0]
  to   = module.family_stage_host.cloudflare_zero_trust_access_policy.public
}
moved {
  from = module.family_account.cloudflare_zero_trust_access_application.public[0]
  to   = module.family_stage_host.cloudflare_zero_trust_access_application.public
}
moved {
  from = module.family_account.cloudflare_zero_trust_tunnel_cloudflared.stage[0]
  to   = module.family_stage_host.cloudflare_zero_trust_tunnel_cloudflared.stage
}
moved {
  from = module.family_account.cloudflare_zero_trust_tunnel_cloudflared_config.stage[0]
  to   = module.family_stage_host.cloudflare_zero_trust_tunnel_cloudflared_config.stage
}
moved {
  from = module.family_account.cloudflare_dns_record.stage[0]
  to   = module.family_stage_host.cloudflare_dns_record.stage
}

output "family_terraform" {
  description = "What dolphin-labs-hq/dolphin-labs's apps/family/infra/apps/family backend and provider name (no credentials); also in /infra/family"
  value       = module.family_account.pointer
}
