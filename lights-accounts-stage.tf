# lights-accounts-stage.tf
#
# The hostname of Lights' own accounts on staging: dolphin-labs-hq/dolphin-labs services/identity, `env.lights`, the Worker
# `lights-accounts-stage` (its docs/lights/LIGHTS-ACCOUNTS.md, step 4), for made-up test people alone. It is the code that Costume
# Party's accounts run (costume-accounts-stage.tf) with a directory, keys, lock tables and mail of its own, and shares none of them.
# It is set up the same way:
#
#   - https://lights-accounts-stage.dolphin-labs.dev, all of it behind Access, with the staging Workers' own policies
#     (workers-stage.tf), and a service token of its own for the deploy's check.
#   - Two documents with no sign-in: the federation issuer's OpenID configuration and its public signing keys, which AWS reads and
#     which hold public keys and URLs only.
#
# Its KMS keys, lock tables, roles, sending domain and secret container (workers-stage/lights-accounts) are in the Dolphin account and
# dolphin-labs-hq/dolphin-aws makes them (its lights-accounts-stage.tf).
#
# FOUR SWITCHES, each of which makes nothing while it is off. Turning one on is a change of its default here, in a pull request of its own.
# README, "Lights' accounts on staging", has the order and the checks.
#   lights_accounts_stage_address_enabled   the hostname. Only once the Worker has its two signing keys: loading them
#                                           (scripts/workers-stage-secrets.sh lights-accounts) also makes the Worker, which a custom
#                                           domain and the import below name. dolphin-labs deploys nothing before both are there.
#   lights_accounts_stage_mail_dns_enabled  the DNS records of its sending domain (lights-accounts-stage-mail.tf). Only once
#                                           dolphin-aws has made the domain at Amazon.
#   lights_accounts_stage_routes_enabled    thirteen addresses for the app with no Access sign-in, and a service token with which
#                                           Lights' staging site asks three more. Only once dolphin-labs has opened its routes and its
#                                           check after that deploy has passed.
#   lights_accounts_stage_page_enabled      six addresses of the sign-in page in a browser, with no Access sign-in: where somebody signs in who
#                                           connects an agent to Lights. Off. Only once the service has the two secrets of step 9 and
#                                           dolphin-labs has opened the page.
#
# BEHIND NONE OF THEM, at the end of this file: the key with which Lights' staging site signs its own questions, the agent server's
# own key (outputting only its public half until lights_mcp_stage_accounts is on), and the secret from which our agents read the one
# made-up address whose code the service shows.

variable "lights_accounts_stage_address_enabled" {
  type        = bool
  default     = true
  description = "Give the Worker lights-accounts-stage its address, behind Access. Only after its two signing keys are loaded, which makes the Worker."
}

variable "lights_accounts_stage_mail_dns_enabled" {
  type        = bool
  default     = true
  description = "Make the DNS records of the sending domain of Lights' accounts on staging. Needs lights_accounts_stage_address_enabled, and the domain that dolphin-aws makes at Amazon."
  validation {
    condition     = !var.lights_accounts_stage_mail_dns_enabled || var.lights_accounts_stage_address_enabled
    error_message = "Turn on lights_accounts_stage_address_enabled first: dolphin-aws makes the sending domain only after AWS has read the federation documents at that address."
  }
}

variable "lights_accounts_stage_routes_enabled" {
  type        = bool
  default     = true
  description = "Let the Lights app reach its thirteen addresses without the Access sign-in, and Lights' staging site its three with a token. Needs lights_accounts_stage_address_enabled, and the routes open in dolphin-labs."
  validation {
    condition     = !var.lights_accounts_stage_routes_enabled || var.lights_accounts_stage_address_enabled
    error_message = "Turn on lights_accounts_stage_address_enabled first: the rest of the host is behind Access before any of it is not."
  }
}

variable "lights_accounts_stage_page_enabled" {
  type        = bool
  default     = false
  description = "Let a browser, and Lights' staging agent server, reach the six addresses of the sign-in page without the Access sign-in. Needs lights_accounts_stage_routes_enabled, and the page open in dolphin-labs."
  validation {
    condition     = !var.lights_accounts_stage_page_enabled || var.lights_accounts_stage_routes_enabled
    error_message = "Turn on lights_accounts_stage_routes_enabled first: what is beneath each address is behind Access before the address itself is not."
  }
}

locals {
  lights_accounts_stage_hostname = "lights-accounts-stage.dolphin-labs.dev"
  lights_accounts_stage_worker   = "lights-accounts-stage"
  # The issuer is https://<hostname>/aws-federation. Access matches a path and what is under it; the Worker answers these two exactly.
  lights_accounts_stage_public_paths = [
    "aws-federation/.well-known/jwks.json",
    "aws-federation/.well-known/openid-configuration",
  ]
  # What the app calls itself, since a phone can't sign in at Access: signing in, one's own account and one's own sign-ins. The same
  # thirteen as in dolphin-labs services/identity/scripts/deploy-check.mjs (`lights`, `opens`), changed in both places in one review. The
  # service lets in only its listed test people.
  lights_accounts_stage_app_paths = [for name in [
    "signin-nonce", "signin-provider", "signin-code-ask", "signin-code-use", "signup", "refresh", "signout", "me", "tokens",
    "stepup", "session-list", "session-end-one", "session-end-others",
  ] : "v1/app/${name}"]
  # What Lights' staging site asks from its server: the public keys that app tokens are checked with, whether an account holds an Apple
  # identity, and whether an account still stands (both POST; services/identity/src/held.ts). The last it signs with its own key, below. All
  # three stay behind Access.
  lights_accounts_stage_site_paths = ["v1/identity/held", "v1/identity/stands", "v1/keys"]

  # The sign-in page (dolphin-labs services/identity/scripts/deploy-check.mjs, `LIGHTS_PAGE`, changed in both places in one review): the page, its
  # three forms, and what the agent server asks with the page's code, as a client with a key of its own. Each by itself, never `auth/*`: what
  # else the service may have there one day, Apple's and Google's ways and the web's signing out, stays behind Access.
  lights_accounts_stage_page_paths = ["auth/authorize", "auth/mail", "auth/code", "auth/signup", "auth/token", ".well-known/jwks.json"]

  lights_accounts_stage_address = toset(var.lights_accounts_stage_address_enabled ? ["stage"] : [])
  lights_accounts_stage_routes  = toset(var.lights_accounts_stage_routes_enabled ? ["stage"] : [])

  # The two halves of the site's token, which lights-vision.tf merges into the site's container. None while the switch is off.
  lights_accounts_stage_site_secrets = var.lights_accounts_stage_routes_enabled ? {
    LIGHTS_ACCOUNTS_ACCESS_ID     = cloudflare_zero_trust_access_service_token.lights_accounts_stage_site["stage"].client_id
    LIGHTS_ACCOUNTS_ACCESS_SECRET = cloudflare_zero_trust_access_service_token.lights_accounts_stage_site["stage"].client_secret
  } : {}

  # Lights' staging agent server at the service (dolphin-labs apps/lights/mcp/src/account.ts), which lights-mcp-stage.tf merges into that Worker's
  # container behind a switch of its own. The day in the name is written down, as for the site's key.
  lights_accounts_stage_agents_key_name = "lights-stage-agents-2027-01-02"
  lights_accounts_stage_agents_secrets = {
    LIGHTS_ACCOUNTS_ISSUER = "https://${local.lights_accounts_stage_hostname}"
    LIGHTS_ACCOUNTS_KEY    = "${local.lights_accounts_stage_agents_key_name}:${tls_private_key.lights_accounts_stage_agents.private_key_pem_pkcs8}"
  }

  # The site's own key as the site takes it, `<name>:<Ed25519 seed in hex>` (dolphin-labs apps/lights/web/worker/exchange.ts), which
  # lights-vision.tf merges into the same container. The day in the name is written down, not read from a clock: name and key stay together.
  lights_accounts_stage_site_key = {
    DOLPHIN_ACCOUNTS_KEY = "lights-stage-site-2026-12-31:${random_bytes.lights_accounts_stage_site_key.hex}"
  }
}

# The deploy's check token, admitted to this hostname alone. Rotate between deploys with
# terraform apply -replace='cloudflare_zero_trust_access_service_token.lights_accounts_stage_check["stage"]'
resource "cloudflare_zero_trust_access_service_token" "lights_accounts_stage_check" {
  for_each   = local.lights_accounts_stage_address
  account_id = var.cloudflare_account_id
  name       = "dolphin-labs-lights-accounts-stage-check"
  duration   = "8760h"
}

resource "cloudflare_zero_trust_access_policy" "lights_accounts_stage_check" {
  for_each         = local.lights_accounts_stage_address
  account_id       = var.cloudflare_account_id
  name             = "Lights staging accounts check"
  decision         = "non_identity"
  session_duration = "24h"

  include = [{
    service_token = {
      token_id = cloudflare_zero_trust_access_service_token.lights_accounts_stage_check[each.key].id
    }
  }]
}

resource "cloudflare_zero_trust_access_application" "lights_accounts_stage_host" {
  for_each         = local.lights_accounts_stage_address
  account_id       = var.cloudflare_account_id
  name             = "Lights staging accounts (protected host)"
  type             = "self_hosted"
  domain           = local.lights_accounts_stage_hostname
  session_duration = "24h"

  destinations = [
    { type = "public", uri = local.lights_accounts_stage_hostname },
  ]

  # The same as cloudflare_zero_trust_access_application.workers_stage, and the check's token. Declared here, never left
  # out: an application with no policy attached lets every request through.
  policies = [
    { id = cloudflare_zero_trust_access_policy.cc_games_allowed.id, precedence = 1 },
    { id = cloudflare_zero_trust_access_policy.cc_games_service.id, precedence = 2 },
    { id = cloudflare_zero_trust_access_policy.workers_stage_agents.id, precedence = 3 },
    { id = cloudflare_zero_trust_access_policy.lights_accounts_stage_check[each.key].id, precedence = 4 },
  ]

  lifecycle {
    # Without it the hostname would fall to the previews' wildcard application, whose policy is another list of people.
    prevent_destroy = true
  }
}

# The Worker's own URLs, workers.dev and previews, held off: Access covers the hostname above and not those.
import {
  for_each = local.lights_accounts_stage_address
  to       = cloudflare_workers_script_subdomain.lights_accounts_stage[each.key]
  id       = "${var.cloudflare_account_id}/${local.lights_accounts_stage_worker}"
}

resource "cloudflare_workers_script_subdomain" "lights_accounts_stage" {
  for_each         = local.lights_accounts_stage_address
  account_id       = var.cloudflare_account_id
  script_name      = local.lights_accounts_stage_worker
  enabled          = false
  previews_enabled = false
}

resource "cloudflare_workers_custom_domain" "lights_accounts_stage" {
  for_each   = local.lights_accounts_stage_address
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.lights_accounts_stage_hostname
  service    = local.lights_accounts_stage_worker
  # Protected, and with no other address, before it is routed.
  depends_on = [
    cloudflare_zero_trust_access_application.lights_accounts_stage_host,
    cloudflare_workers_script_subdomain.lights_accounts_stage,
  ]

  lifecycle {
    # Without it the zone's `*` record would send this name, its public paths included, to the previews' tunnel, and
    # whatever answered there could publish signing keys that AWS trusts.
    prevent_destroy = true
  }
}

resource "cloudflare_zero_trust_access_policy" "lights_accounts_stage_federation" {
  for_each   = local.lights_accounts_stage_address
  account_id = var.cloudflare_account_id
  name       = "Lights staging accounts: AWS federation documents (public)"
  decision   = "bypass"

  include = [{
    everyone = {}
  }]
}

resource "cloudflare_zero_trust_access_application" "lights_accounts_stage_federation" {
  for_each   = local.lights_accounts_stage_address
  account_id = var.cloudflare_account_id
  name       = "Lights staging accounts: AWS federation documents (public)"
  type       = "self_hosted"
  domain     = "${local.lights_accounts_stage_hostname}/${local.lights_accounts_stage_public_paths[0]}"

  destinations = [
    for path in local.lights_accounts_stage_public_paths : { type = "public", uri = "${local.lights_accounts_stage_hostname}/${path}" }
  ]

  policies = [
    { id = cloudflare_zero_trust_access_policy.lights_accounts_stage_federation[each.key].id, precedence = 1 },
  ]
  # The rest of the host is behind Access before any of it is not.
  depends_on = [cloudflare_workers_custom_domain.lights_accounts_stage]
}

# dolphin-labs' main-only `cloudflare-deploy` environment (dolphin-labs-ci-logs.tf), for its deploy and the check after it. The address is set
# last.
resource "github_actions_environment_secret" "lights_accounts_stage_check_id" {
  for_each        = local.lights_accounts_stage_address
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = "LIGHTS_ACCOUNTS_STAGE_ACCESS_CLIENT_ID"
  plaintext_value = cloudflare_zero_trust_access_service_token.lights_accounts_stage_check[each.key].client_id
  depends_on      = [github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main]
}

resource "github_actions_environment_secret" "lights_accounts_stage_check_secret" {
  for_each        = local.lights_accounts_stage_address
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = "LIGHTS_ACCOUNTS_STAGE_ACCESS_CLIENT_SECRET"
  plaintext_value = cloudflare_zero_trust_access_service_token.lights_accounts_stage_check[each.key].client_secret
  depends_on      = [github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main]
}

resource "github_actions_environment_variable" "lights_accounts_stage_url" {
  for_each      = local.lights_accounts_stage_address
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  variable_name = "LIGHTS_ACCOUNTS_STAGE_URL"
  value         = "https://${local.lights_accounts_stage_hostname}"

  depends_on = [
    cloudflare_zero_trust_access_application.lights_accounts_stage_federation,
    github_actions_environment_secret.lights_accounts_stage_check_id,
    github_actions_environment_secret.lights_accounts_stage_check_secret,
  ]
}

# ============================================================ the routes, behind lights_accounts_stage_routes_enabled

# What is beneath one of the app's addresses, or the site's, stays behind Access with the host's own policies alone: `<path>/*` is what is under the path and not
# the path itself, and the more specific application wins. The service has nothing there either and answers 404.
resource "cloudflare_zero_trust_access_application" "lights_accounts_stage_beneath" {
  for_each         = local.lights_accounts_stage_routes
  account_id       = var.cloudflare_account_id
  name             = "Lights staging accounts: beneath the app's and the site's addresses (protected)"
  type             = "self_hosted"
  domain           = "${local.lights_accounts_stage_hostname}/${local.lights_accounts_stage_app_paths[0]}/*"
  session_duration = "24h"

  destinations = [
    for path in concat(local.lights_accounts_stage_app_paths, local.lights_accounts_stage_site_paths, local.lights_accounts_stage_page_paths) : { type = "public", uri = "${local.lights_accounts_stage_hostname}/${path}/*" }
  ]

  policies = [
    { id = cloudflare_zero_trust_access_policy.cc_games_allowed.id, precedence = 1 },
    { id = cloudflare_zero_trust_access_policy.cc_games_service.id, precedence = 2 },
    { id = cloudflare_zero_trust_access_policy.workers_stage_agents.id, precedence = 3 },
    { id = cloudflare_zero_trust_access_policy.lights_accounts_stage_check[each.key].id, precedence = 4 },
  ]
  depends_on = [cloudflare_workers_custom_domain.lights_accounts_stage]
}

resource "cloudflare_zero_trust_access_policy" "lights_accounts_stage_app" {
  for_each   = local.lights_accounts_stage_routes
  account_id = var.cloudflare_account_id
  name       = "Lights staging accounts: the app's addresses (public)"
  decision   = "bypass"

  include = [{
    everyone = {}
  }]
}

# One application for each address, as Family's (family-identity-stage.tf). People sign in at the service itself.
resource "cloudflare_zero_trust_access_application" "lights_accounts_stage_app" {
  for_each   = toset(var.lights_accounts_stage_routes_enabled ? local.lights_accounts_stage_app_paths : [])
  account_id = var.cloudflare_account_id
  name       = "Lights staging accounts: /${each.value} (public)"
  type       = "self_hosted"
  domain     = "${local.lights_accounts_stage_hostname}/${each.value}"

  destinations = [
    { type = "public", uri = "${local.lights_accounts_stage_hostname}/${each.value}" },
  ]

  policies = [
    { id = cloudflare_zero_trust_access_policy.lights_accounts_stage_app["stage"].id, precedence = 1 },
  ]
  # The rest of the host, and what is beneath each, is behind Access before any of it is not.
  depends_on = [
    cloudflare_workers_custom_domain.lights_accounts_stage,
    cloudflare_zero_trust_access_application.lights_accounts_stage_beneath,
  ]
}

# The sign-in page's addresses, in the same way, behind lights_accounts_stage_page_enabled.
resource "cloudflare_zero_trust_access_policy" "lights_accounts_stage_page" {
  for_each   = toset(var.lights_accounts_stage_page_enabled ? ["stage"] : [])
  account_id = var.cloudflare_account_id
  name       = "Lights staging accounts: the sign-in page (public)"
  decision   = "bypass"

  include = [{
    everyone = {}
  }]
}

resource "cloudflare_zero_trust_access_application" "lights_accounts_stage_page" {
  for_each   = toset(var.lights_accounts_stage_page_enabled ? local.lights_accounts_stage_page_paths : [])
  account_id = var.cloudflare_account_id
  name       = "Lights staging accounts: /${each.value} (public)"
  type       = "self_hosted"
  domain     = "${local.lights_accounts_stage_hostname}/${each.value}"

  destinations = [
    { type = "public", uri = "${local.lights_accounts_stage_hostname}/${each.value}" },
  ]

  policies = [
    { id = cloudflare_zero_trust_access_policy.lights_accounts_stage_page["stage"].id, precedence = 1 },
  ]
  depends_on = [
    cloudflare_workers_custom_domain.lights_accounts_stage,
    cloudflare_zero_trust_access_application.lights_accounts_stage_beneath,
  ]
}

# The token with which Lights' staging site gets through Access to its three addresses here, and to no other. It ends a year after it is made, and
# from 60 days before, every plan warns (the check below). To renew it, raise `duration` and apply: both halves stay the same.
resource "cloudflare_zero_trust_access_service_token" "lights_accounts_stage_site" {
  for_each   = local.lights_accounts_stage_routes
  account_id = var.cloudflare_account_id
  name       = "lights-stage-site-accounts"
  duration   = "8760h"
}

check "lights_accounts_stage_site_token_lasts" {
  assert {
    condition     = alltrue([for token in cloudflare_zero_trust_access_service_token.lights_accounts_stage_site : timecmp(plantimestamp(), timeadd(token.expires_at, "-1440h")) < 0])
    error_message = "The token with which Lights' staging site reaches its accounts ends within 60 days: raise its duration (lights-accounts-stage.tf)."
  }
}

resource "cloudflare_zero_trust_access_policy" "lights_accounts_stage_site" {
  for_each         = local.lights_accounts_stage_routes
  account_id       = var.cloudflare_account_id
  name             = "Lights staging accounts: Lights' staging site"
  decision         = "non_identity"
  session_duration = "15m" # the site shows its token on every call, so nothing needs to outlast it

  include = [{
    service_token = {
      token_id = cloudflare_zero_trust_access_service_token.lights_accounts_stage_site[each.key].id
    }
  }]
}

# The host's own policies again, so that whoever gets there today still does, and the site's token.
resource "cloudflare_zero_trust_access_application" "lights_accounts_stage_site" {
  for_each         = local.lights_accounts_stage_routes
  account_id       = var.cloudflare_account_id
  name             = "Lights staging accounts: what Lights' staging site calls"
  type             = "self_hosted"
  domain           = "${local.lights_accounts_stage_hostname}/${local.lights_accounts_stage_site_paths[0]}"
  session_duration = "24h"

  destinations = [
    for path in local.lights_accounts_stage_site_paths : { type = "public", uri = "${local.lights_accounts_stage_hostname}/${path}" }
  ]

  policies = [
    { id = cloudflare_zero_trust_access_policy.cc_games_allowed.id, precedence = 1 },
    { id = cloudflare_zero_trust_access_policy.cc_games_service.id, precedence = 2 },
    { id = cloudflare_zero_trust_access_policy.workers_stage_agents.id, precedence = 3 },
    { id = cloudflare_zero_trust_access_policy.lights_accounts_stage_check[each.key].id, precedence = 4 },
    { id = cloudflare_zero_trust_access_policy.lights_accounts_stage_site[each.key].id, precedence = 5 },
  ]
  depends_on = [
    cloudflare_workers_custom_domain.lights_accounts_stage,
    cloudflare_zero_trust_access_application.lights_accounts_stage_beneath,
  ]
}

# ============================================================ the site's own key, behind no switch

# What Lights' staging site signs its own questions to the accounts service with, when nobody is signed in: 32 random bytes, made here ONCE.
# The service has only the public half, in dolphin-labs' settings (`APP_SERVER_KEYS` of `env.lights`), and
# `node scripts/lights-accounts-stage-key.mjs site-public` prints that half and nothing else.
#
# NEVER MADE ANEW BY ACCIDENT. With another key the service refuses every question that the site signs, until dolphin-labs has deployed the
# new public half. prevent_destroy refuses `-replace` and a destroy, but it goes with the block it is in: never take this block out. To
# change the key on purpose, add a second one beside it: the service takes two public halves at a time (README, "Lights' accounts on staging").
#
# It is in this repository's state, as every value in the site's container is that Terraform makes. It is not the service's APP_TOKEN_KEY,
# whose name has no `site` in it; the loader refuses either in the other's place.
resource "random_bytes" "lights_accounts_stage_site_key" {
  length = 32

  lifecycle {
    prevent_destroy = true
  }
}

# ============================================================ the agent server's own key, behind no switch

# What Lights' staging agent server shows the accounts service that it is that client (`private_key_jwt`): a P-256 key, made here ONCE. The service
# has only the public half, in dolphin-labs' services/identity/src/clients.ts, and the output below gives that half and nothing else.
# NEVER MADE ANEW BY ACCIDENT, as the site's key above: with another key nobody can connect an agent by email until dolphin-labs has deployed the
# new public half. To change it on purpose, add a second one beside it: a client may have two. It is in this repository's state.
resource "tls_private_key" "lights_accounts_stage_agents" {
  algorithm   = "ECDSA"
  ecdsa_curve = "P256"

  lifecycle {
    prevent_destroy = true
  }
}

output "lights_accounts_stage_agents_public_key" {
  description = "The public half of the key of Lights' staging agent server at the accounts service, for dolphin-labs services/identity/src/clients.ts. No secret."
  value       = { kid = local.lights_accounts_stage_agents_key_name, pem = tls_private_key.lights_accounts_stage_agents.public_key_pem }
}

# ============================================================ the shown address, behind no switch

# One made-up mailbox at Amazon's simulator, whose sign-in code the service answers with and doesn't mail (`REVIEW_ADDRESS`), so that signing in
# by a code can be tried. For whoever may already pass the staging Workers' sign-in with the agents' token (workers-stage.tf), and nobody else.
# scripts/lights-accounts-stage-key.mjs draws it (`review`) and writes it here: no value is in Terraform's state.
resource "aws_secretsmanager_secret" "lights_accounts_stage_review" {
  name        = "workers-stage-agents/lights-accounts-review"
  description = "The made-up address that our agents sign in with at Lights' accounts on staging (address)"
  tags        = { Name = "workers-stage-agents/lights-accounts-review", Managed = "terraform" }
}

resource "aws_secretsmanager_secret_policy" "lights_accounts_stage_review" {
  secret_arn = aws_secretsmanager_secret.lights_accounts_stage_review.arn
  # the same readers as the token's, word for word
  policy = replace(aws_secretsmanager_secret_policy.stage_workers_agent_access.policy,
  aws_secretsmanager_secret.stage_workers_agent_access.arn, aws_secretsmanager_secret.lights_accounts_stage_review.arn)
}
