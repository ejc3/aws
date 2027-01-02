# costume-accounts-stage.tf
#
# The hostname of Costume Party's own accounts on staging: dolphin-labs-hq/dolphin-labs services/identity, `env.costume`, the Worker
# `costume-accounts-stage` (its docs/ACCOUNTS.md 11.2). It is the code that Family's staging identity runs (family-identity-stage.tf)
# with a directory, keys, lock tables and mail of its own, and shares none of them with Family. It is set up the same way:
#
#   - https://costume-accounts-stage.dolphin-labs.dev, all of it behind Access, with the staging Workers' own policies
#     (workers-stage.tf), and a service token of its own for the deploy's check.
#   - Two documents with no sign-in: the federation issuer's OpenID configuration and its public signing keys, which AWS reads and
#     which hold public keys and URLs only. No other path is open before the last switch, and adding one is another reviewed change.
#
# FOUR SWITCHES. The first three are on, each needing the one before it; the last needs the first, and is off. Turning one on is a change of
# its default here, in review. README, "Costume Party's accounts on staging", has the order and the checks.
#   costume_accounts_stage_address_enabled  the hostname. Only once dolphin-labs' first deploy has made the Worker, which a custom
#                                           domain and the import below name.
#   costume_accounts_stage_keys_enabled     the KMS keys and the lock tables (costume-accounts-stage-keys.tf). Only once the two
#                                           documents answer: IAM reads them when it creates the federation provider.
#   costume_accounts_stage_mail_enabled     the sending domain and the mail role (costume-accounts-stage-mail.tf).
#   costume_accounts_stage_routes_enabled   the addresses that the app, its server and a mail's link call, with no Access sign-in. Only once
#                                           dolphin-labs has opened its routes and its check after that deploy has passed.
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

variable "costume_accounts_stage_routes_enabled" {
  type        = bool
  default     = false
  description = "Let the Costume app, its server and the links in its mails reach their addresses without the Access sign-in. Needs costume_accounts_stage_address_enabled, and the routes open in dolphin-labs."
  validation {
    condition     = !var.costume_accounts_stage_routes_enabled || var.costume_accounts_stage_address_enabled
    error_message = "Turn on costume_accounts_stage_address_enabled first: the rest of the host is behind Access before any of it is not."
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
  # What is called with no Access sign-in, which neither a phone nor Costume's server has. The service decides about each call itself: by a
  # sign-in's token, a proof from Apple or a mailed code, the secret in a mail's link, or the server's signature. dolphin-labs
  # services/identity/scripts/deploy-check.mjs (`costume`, `opens`) has to open each too, and the two change in one review. Linking or
  # unlinking a way to sign in, taking an address off, backup codes and getting back in with one are not among them: they open together, later.
  costume_accounts_stage_open_paths = [
    # signing in inside the app, and the keys that Costume's server checks its tokens with
    ".well-known/jwks.json", "auth/challenge", "auth/token", "auth/revoke",
    # one's account, one's sign-ins and a fresh proof
    "v1/me", "v1/notices", "v1/sessions", "v1/sessions/end", "v1/sessions/end-others",
    "v1/signin/nonce", "v1/emails/code", "v1/stepup",
    # deleting the account, what waits for it, and "that wasn't me"
    "v1/waits", "v1/waits/stop",
    "v1/waits/leave", "v1/waits/leave/now", "v1/waits/leave/no", "v1/account/delete", "v1/account/delete/cancel",
    # the two pages that a mail's link leads to, about a new sign-in and about a deletion, and what the first asks
    "auth/stop", "v1/stop", "auth/keep",
    # what Costume's server asks, signed with its own key: what has ended, and that an account's data is gone
    "v1/server/ended", "v1/erasing/done",
  ]
  costume_accounts_stage_routes = toset(var.costume_accounts_stage_routes_enabled ? ["stage"] : [])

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

# ============================================================ the routes, behind costume_accounts_stage_routes_enabled

# What is beneath an open address stays behind Access with the host's own policies: Access lets a path's rule reach what is under it, `<path>/*` is
# what is under the path and not the path itself, and the more specific application wins. So `v1/waits/x` is shut though `v1/waits` is open, and
# `v1/waits/stop` is open by its own name alone. At most 50 addresses fit in one application.
resource "cloudflare_zero_trust_access_application" "costume_accounts_stage_beneath" {
  for_each         = local.costume_accounts_stage_routes
  account_id       = var.cloudflare_account_id
  name             = "Costume Party staging accounts: beneath the open addresses (protected)"
  type             = "self_hosted"
  domain           = "${local.costume_accounts_stage_hostname}/${local.costume_accounts_stage_open_paths[0]}/*"
  session_duration = "24h"

  destinations = [
    for path in local.costume_accounts_stage_open_paths : { type = "public", uri = "${local.costume_accounts_stage_hostname}/${path}/*" }
  ]

  policies = [
    { id = cloudflare_zero_trust_access_policy.cc_games_allowed.id, precedence = 1 },
    { id = cloudflare_zero_trust_access_policy.cc_games_service.id, precedence = 2 },
    { id = cloudflare_zero_trust_access_policy.workers_stage_agents.id, precedence = 3 },
    { id = cloudflare_zero_trust_access_policy.costume_accounts_stage_check[each.key].id, precedence = 4 },
  ]
  depends_on = [cloudflare_workers_custom_domain.costume_accounts_stage]
}

resource "cloudflare_zero_trust_access_policy" "costume_accounts_stage_open" {
  for_each   = local.costume_accounts_stage_routes
  account_id = var.cloudflare_account_id
  name       = "Costume Party staging accounts: the open addresses (public)"
  decision   = "bypass"

  include = [{
    everyone = {}
  }]
}

# One application for each address, as Family's (family-identity-stage.tf). People sign in at the service itself.
resource "cloudflare_zero_trust_access_application" "costume_accounts_stage_open" {
  for_each   = toset(var.costume_accounts_stage_routes_enabled ? local.costume_accounts_stage_open_paths : [])
  account_id = var.cloudflare_account_id
  name       = "Costume Party staging accounts: /${each.value} (public)"
  type       = "self_hosted"
  domain     = "${local.costume_accounts_stage_hostname}/${each.value}"

  destinations = [
    { type = "public", uri = "${local.costume_accounts_stage_hostname}/${each.value}" },
  ]

  policies = [
    { id = cloudflare_zero_trust_access_policy.costume_accounts_stage_open["stage"].id, precedence = 1 },
  ]
  # The rest of the host, and what is beneath each, is behind Access before any of it is not.
  depends_on = [
    cloudflare_workers_custom_domain.costume_accounts_stage,
    cloudflare_zero_trust_access_application.costume_accounts_stage_beneath,
  ]
}
