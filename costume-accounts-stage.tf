# costume-accounts-stage.tf
#
# The hostname of Costume Party's own accounts on staging: dolphin-labs-hq/dolphin-labs services/identity, `env.costume`, the Worker
# `costume-accounts-stage` (its docs/ACCOUNTS.md 11.2). It is the code that Family's staging identity runs (family-identity-stage.tf)
# with a directory, keys, lock tables and mail of its own, and shares none of them with Family. It is set up the same way:
#
#   - https://costume-accounts-stage.dolphin-labs.dev, all of it behind Access, with the staging Workers' own policies
#     (workers-stage.tf), and a service token of its own for the deploy's check.
#   - Two documents with no sign-in: the federation issuer's OpenID configuration and its public signing keys, which AWS reads and
#     which hold public keys and URLs only. No other path is open, and opening one is another reviewed change.
#
# THREE SWITCHES, each needing the one before it, and all on. Turning one on was a change of its
# default here, in review. README, "Costume Party's accounts on staging", has the order and the checks.
#   costume_accounts_stage_address_enabled  the hostname. Only once dolphin-labs' first deploy has made the Worker, which a custom
#                                           domain and the import below name.
#   costume_accounts_stage_keys_enabled     the KMS keys and the lock tables (costume-accounts-stage-keys.tf). Only once the two
#                                           documents answer: IAM reads them when it creates the federation provider.
#   costume_accounts_stage_mail_enabled     the sending domain and the mail role (costume-accounts-stage-mail.tf).
# With all of them off this makes one thing, the empty secret container workers-stage/costume-accounts (workers-stage-secrets.tf).
# Beside it, and behind no switch either, is the empty container of the shown address (below).

variable "costume_accounts_stage_address_enabled" {
  type        = bool
  default     = true
  description = "Give the Worker costume-accounts-stage its address, behind Access. Only after dolphin-labs' first deploy of it."
}

variable "costume_accounts_stage_keys_enabled" {
  type        = bool
  default     = true
  description = "Make the KMS keys and the lock tables of Costume's accounts on staging. Never off again. Needs costume_accounts_stage_address_enabled, and the two federation documents answering."
  validation {
    condition     = !var.costume_accounts_stage_keys_enabled || var.costume_accounts_stage_address_enabled
    error_message = "Turn on costume_accounts_stage_address_enabled first: AWS reads the federation documents at that address."
  }
}

variable "costume_accounts_stage_mail_enabled" {
  type        = bool
  default     = true
  description = "Make the sending domain and the mail role of Costume's accounts on staging. Needs costume_accounts_stage_keys_enabled."
  validation {
    condition     = !var.costume_accounts_stage_mail_enabled || var.costume_accounts_stage_keys_enabled
    error_message = "Turn on costume_accounts_stage_keys_enabled first: the mail role trusts the same federation provider."
  }
}

locals {
  costume_accounts_stage_hostname = "costume-accounts-stage.dolphin-labs.dev"
  costume_accounts_stage_worker   = "costume-accounts-stage"
  # The issuer is https://<hostname>/aws-federation. Access matches a path and what is under it; the Worker answers these two exactly.
  costume_accounts_stage_public_paths = [
    "aws-federation/.well-known/jwks.json",
    "aws-federation/.well-known/openid-configuration",
  ]
  costume_accounts_stage_address = toset(var.costume_accounts_stage_address_enabled ? ["stage"] : [])
}

# One made-up mailbox at Amazon's simulator, whose sign-in code the service answers with and doesn't mail (`REVIEW_ADDRESS`): staging lets in
# listed addresses alone, and this one makes the list. For whoever may already pass the staging Workers' sign-in with the agents' token
# (workers-stage.tf), and nobody else. Behind no switch. scripts/costume-accounts-stage-key.mjs draws it (`review`) and writes it here: no value
# is in Terraform's state.
resource "aws_secretsmanager_secret" "costume_accounts_stage_review" {
  name        = "workers-stage-agents/costume-accounts-review"
  description = "The made-up address that our agents sign in with at Costume Party's accounts on staging (address)"
  tags        = { Name = "workers-stage-agents/costume-accounts-review", Managed = "terraform" }
}

resource "aws_secretsmanager_secret_policy" "costume_accounts_stage_review" {
  secret_arn = aws_secretsmanager_secret.costume_accounts_stage_review.arn
  # the same readers as the token's, word for word
  policy = replace(aws_secretsmanager_secret_policy.stage_workers_agent_access.policy,
  aws_secretsmanager_secret.stage_workers_agent_access.arn, aws_secretsmanager_secret.costume_accounts_stage_review.arn)
}

# The deploy's check token, admitted to this hostname alone. Rotate between deploys with
# terraform apply -replace='cloudflare_zero_trust_access_service_token.costume_accounts_stage_check["stage"]'
resource "cloudflare_zero_trust_access_service_token" "costume_accounts_stage_check" {
  for_each   = local.costume_accounts_stage_address
  account_id = var.cloudflare_account_id
  name       = "dolphin-labs-costume-accounts-stage-check"
  duration   = "8760h"
}

resource "cloudflare_zero_trust_access_policy" "costume_accounts_stage_check" {
  for_each         = local.costume_accounts_stage_address
  account_id       = var.cloudflare_account_id
  name             = "Costume Party staging accounts check"
  decision         = "non_identity"
  session_duration = "24h"

  include = [{
    service_token = {
      token_id = cloudflare_zero_trust_access_service_token.costume_accounts_stage_check[each.key].id
    }
  }]
}

resource "cloudflare_zero_trust_access_application" "costume_accounts_stage_host" {
  for_each         = local.costume_accounts_stage_address
  account_id       = var.cloudflare_account_id
  name             = "Costume Party staging accounts (protected host)"
  type             = "self_hosted"
  domain           = local.costume_accounts_stage_hostname
  session_duration = "24h"

  destinations = [
    { type = "public", uri = local.costume_accounts_stage_hostname },
  ]

  # The same as cloudflare_zero_trust_access_application.workers_stage, and the check's token. Declared here, never left
  # out: an application with no policy attached lets every request through.
  policies = [
    { id = cloudflare_zero_trust_access_policy.cc_games_allowed.id, precedence = 1 },
    { id = cloudflare_zero_trust_access_policy.cc_games_service.id, precedence = 2 },
    { id = cloudflare_zero_trust_access_policy.workers_stage_agents.id, precedence = 3 },
    { id = cloudflare_zero_trust_access_policy.costume_accounts_stage_check[each.key].id, precedence = 4 },
  ]

  lifecycle {
    # Without it the hostname would fall to the previews' wildcard application, whose policy is another list of people.
    prevent_destroy = true
  }
}

# The Worker's own URLs, workers.dev and previews, held off: Access covers the hostname above and not those.
import {
  for_each = local.costume_accounts_stage_address
  to       = cloudflare_workers_script_subdomain.costume_accounts_stage[each.key]
  id       = "${var.cloudflare_account_id}/${local.costume_accounts_stage_worker}"
}

resource "cloudflare_workers_script_subdomain" "costume_accounts_stage" {
  for_each         = local.costume_accounts_stage_address
  account_id       = var.cloudflare_account_id
  script_name      = local.costume_accounts_stage_worker
  enabled          = false
  previews_enabled = false
}

resource "cloudflare_workers_custom_domain" "costume_accounts_stage" {
  for_each   = local.costume_accounts_stage_address
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.costume_accounts_stage_hostname
  service    = local.costume_accounts_stage_worker
  # Protected, and with no other address, before it is routed.
  depends_on = [
    cloudflare_zero_trust_access_application.costume_accounts_stage_host,
    cloudflare_workers_script_subdomain.costume_accounts_stage,
  ]

  lifecycle {
    # Without it the zone's `*` record would send this name, its two public paths included, to the previews' tunnel, and
    # whatever answered there could publish signing keys that AWS trusts.
    prevent_destroy = true
  }
}

resource "cloudflare_zero_trust_access_policy" "costume_accounts_stage_federation" {
  for_each   = local.costume_accounts_stage_address
  account_id = var.cloudflare_account_id
  name       = "Costume Party staging accounts: AWS federation documents (public)"
  decision   = "bypass"

  include = [{
    everyone = {}
  }]
}

resource "cloudflare_zero_trust_access_application" "costume_accounts_stage_federation" {
  for_each   = local.costume_accounts_stage_address
  account_id = var.cloudflare_account_id
  name       = "Costume Party staging accounts: AWS federation documents (public)"
  type       = "self_hosted"
  domain     = "${local.costume_accounts_stage_hostname}/${local.costume_accounts_stage_public_paths[0]}"

  destinations = [
    for path in local.costume_accounts_stage_public_paths : { type = "public", uri = "${local.costume_accounts_stage_hostname}/${path}" }
  ]

  policies = [
    { id = cloudflare_zero_trust_access_policy.costume_accounts_stage_federation[each.key].id, precedence = 1 },
  ]
  # The rest of the host is behind Access before any of it is not.
  depends_on = [cloudflare_workers_custom_domain.costume_accounts_stage]
}

# dolphin-labs' main-only `cloudflare-deploy` environment (dolphin-labs-ci-logs.tf), for the check after a deploy. The address is set last.
resource "github_actions_environment_secret" "costume_accounts_stage_check_id" {
  for_each        = local.costume_accounts_stage_address
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = "COSTUME_ACCOUNTS_STAGE_ACCESS_CLIENT_ID"
  plaintext_value = cloudflare_zero_trust_access_service_token.costume_accounts_stage_check[each.key].client_id
  depends_on      = [github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main]
}

resource "github_actions_environment_secret" "costume_accounts_stage_check_secret" {
  for_each        = local.costume_accounts_stage_address
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = "COSTUME_ACCOUNTS_STAGE_ACCESS_CLIENT_SECRET"
  plaintext_value = cloudflare_zero_trust_access_service_token.costume_accounts_stage_check[each.key].client_secret
  depends_on      = [github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main]
}

resource "github_actions_environment_variable" "costume_accounts_stage_url" {
  for_each      = local.costume_accounts_stage_address
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  variable_name = "COSTUME_ACCOUNTS_STAGE_URL"
  value         = "https://${local.costume_accounts_stage_hostname}"

  depends_on = [
    cloudflare_zero_trust_access_application.costume_accounts_stage_federation,
    github_actions_environment_secret.costume_accounts_stage_check_id,
    github_actions_environment_secret.costume_accounts_stage_check_secret,
  ]
}
