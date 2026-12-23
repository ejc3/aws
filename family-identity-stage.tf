# family-identity-stage.tf
#
# The hostname of Family's staging identity service (dolphin-labs-hq/dolphin-labs services/identity, K1.3 of its
# docs/family/ENCRYPTION.md; dolphin-labs#7664 is the switch-on list). The Worker `family-identity-stage` is that
# repository's: deploy-family-identity.yml deploys its code from main, with no URL. This file gives it its one address and
# decides who reaches it:
#
#   - https://family-identity-stage.dolphin-labs.dev, all of it behind Access, with the staging Workers' own policies
#     (workers-stage.tf), and a service token of its own for the deploy's check.
#   - Two documents with no sign-in: the federation issuer's OpenID configuration and its public signing keys. AWS reads
#     them to verify the broker's tokens (family-key-broker.tf, "The Family key broker" in AGENTS.md) and cannot sign in.
#     They hold public keys and URLs only. No other path is open, and opening one is another reviewed change: the rest of
#     the host waits for K2, once the service itself refuses every caller with no credential (decided 2026-12-21,
#     dolphin-labs#3859).
#
# The service is closed as well: it has no account, sign-in or key route until its own setting turns them on, so staging
# holds nobody's data.
#
# ORDER. The Worker exists first (dolphin-labs' first deploy), because a custom domain names it:
#   1. terraform apply                                       the hostname, protected before it is routed, then the two paths
#   2. node scripts/family-identity-stage-key.mjs           makes the signing key into workers-stage/family-identity, once
#   3. scripts/workers-stage-secrets.sh family-identity     loads it into the Worker; until then the two paths answer 503
#   4. re-run dolphin-labs' deploy-family-identity.yml      its check now runs against the hostname and fails closed
# Only then is staging's key broker switched on (family-key-broker.tf): IAM reads the two documents when it creates the
# federation provider.

locals {
  family_identity_stage_hostname = "family-identity-stage.dolphin-labs.dev"
  family_identity_stage_worker   = "family-identity-stage"
  # The issuer is https://<hostname>/aws-federation. Access matches a path and what is under it. The Worker answers these
  # two exactly, 404 below them, and refuses a path that its URL parser would turn into another one (a backslash or `..`
  # under a public path: src/worker.ts pathAsSent).
  family_identity_stage_public_paths = [
    "aws-federation/.well-known/jwks.json",
    "aws-federation/.well-known/openid-configuration",
  ]
  # The service's own addresses that answer without the Access sign-in, since a phone and Family's website can't sign in there:
  # people sign in at the service itself. Each is named here by itself, in a reviewed change, once dolphin-labs has it open and tested
  # behind the sign-in. None yet. The owner agreed on 2026-12-23 to this for staging only, for the few addresses that the app needs.
  # Any other use (production, an operator's or a key's address) is a new question to the owner, and is refused below.
  # Access matches a path and what is under it, so name the longest one that does.
  family_identity_stage_people_paths = []
}

# The deploy's check token, admitted to this hostname alone. It is not Family staging's (family-stage-check.tf), which only
# the family-stage hostname admits. Rotate between deploys with
# terraform apply -replace=cloudflare_zero_trust_access_service_token.family_identity_stage_check
resource "cloudflare_zero_trust_access_service_token" "family_identity_stage_check" {
  account_id = var.cloudflare_account_id
  name       = "dolphin-labs-family-identity-stage-check"
  duration   = "8760h"
}

resource "cloudflare_zero_trust_access_policy" "family_identity_stage_check" {
  account_id       = var.cloudflare_account_id
  name             = "Family staging identity check"
  decision         = "non_identity"
  session_duration = "24h"

  include = [{
    service_token = {
      token_id = cloudflare_zero_trust_access_service_token.family_identity_stage_check.id
    }
  }]
}

resource "cloudflare_zero_trust_access_application" "family_identity_stage_host" {
  account_id       = var.cloudflare_account_id
  name             = "Family staging identity (protected host)"
  type             = "self_hosted"
  domain           = local.family_identity_stage_hostname
  session_duration = "24h"

  destinations = [
    { type = "public", uri = local.family_identity_stage_hostname },
  ]

  # The same as cloudflare_zero_trust_access_application.workers_stage, and the check's token. Declared here, never left
  # out: an application with no policy attached lets every request through.
  policies = [
    { id = cloudflare_zero_trust_access_policy.cc_games_allowed.id, precedence = 1 },
    { id = cloudflare_zero_trust_access_policy.cc_games_service.id, precedence = 2 },
    { id = cloudflare_zero_trust_access_policy.workers_stage_agents.id, precedence = 3 },
    { id = cloudflare_zero_trust_access_policy.family_identity_stage_check.id, precedence = 4 },
  ]

  lifecycle {
    # Without it the hostname would fall to the previews' wildcard application, whose policy is another list of people.
    prevent_destroy = true
  }
}

# The Worker's own URLs, workers.dev and previews, held off: Access covers the hostname above and not those. dolphin-labs'
# deploy keeps them off as well; this puts back what a dashboard change or another holder of the deploy token turns on.
import {
  to = cloudflare_workers_script_subdomain.family_identity_stage
  id = "${var.cloudflare_account_id}/${local.family_identity_stage_worker}"
}

resource "cloudflare_workers_script_subdomain" "family_identity_stage" {
  account_id       = var.cloudflare_account_id
  script_name      = local.family_identity_stage_worker
  enabled          = false
  previews_enabled = false
}

resource "cloudflare_workers_custom_domain" "family_identity_stage" {
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.family_identity_stage_hostname
  service    = local.family_identity_stage_worker
  # Protected, and with no other address, before it is routed.
  depends_on = [
    cloudflare_zero_trust_access_application.family_identity_stage_host,
    cloudflare_workers_script_subdomain.family_identity_stage,
  ]

  lifecycle {
    # Without it the zone's `*` record would send this name, its two public paths included, to the previews' tunnel, and
    # whatever answered there could publish signing keys that AWS trusts.
    prevent_destroy = true
  }
}

resource "cloudflare_zero_trust_access_policy" "family_identity_stage_federation" {
  account_id = var.cloudflare_account_id
  name       = "Family staging identity: AWS federation documents (public)"
  decision   = "bypass"

  include = [{
    everyone = {}
  }]
}

resource "cloudflare_zero_trust_access_application" "family_identity_stage_federation" {
  account_id = var.cloudflare_account_id
  name       = "Family staging identity: AWS federation documents (public)"
  type       = "self_hosted"
  domain     = "${local.family_identity_stage_hostname}/${local.family_identity_stage_public_paths[0]}"

  destinations = [
    for path in local.family_identity_stage_public_paths : { type = "public", uri = "${local.family_identity_stage_hostname}/${path}" }
  ]

  policies = [
    { id = cloudflare_zero_trust_access_policy.family_identity_stage_federation.id, precedence = 1 },
  ]
  # The rest of the host is behind Access before any of it is not.
  depends_on = [cloudflare_workers_custom_domain.family_identity_stage]
}

# The service's own addresses for people's apps, one application each (local.family_identity_stage_people_paths).
resource "cloudflare_zero_trust_access_policy" "family_identity_stage_people" {
  count      = length(local.family_identity_stage_people_paths) > 0 ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "Family staging identity: people's apps (public)"
  decision   = "bypass"
  include = [{
    everyone = {}
  }]
}

resource "cloudflare_zero_trust_access_application" "family_identity_stage_people" {
  for_each   = toset(local.family_identity_stage_people_paths)
  account_id = var.cloudflare_account_id
  name       = "Family staging identity: /${each.value} (public)"
  type       = "self_hosted"
  domain     = "${local.family_identity_stage_hostname}/${each.value}"
  destinations = [
    { type = "public", uri = "${local.family_identity_stage_hostname}/${each.value}" },
  ]
  policies = [
    { id = cloudflare_zero_trust_access_policy.family_identity_stage_people[0].id, precedence = 1 },
  ]
  # The rest of the host is behind Access before any of it is not.
  depends_on = [cloudflare_workers_custom_domain.family_identity_stage]

  lifecycle {
    # Signing in and one's own account, by name. All others are refused, the ones added to the service later too: under v1/groups, for
    # one, lies destroying a household.
    precondition {
      condition     = can(regex("^v1/(signin|signup|refresh|signout|stepup|tokens|me|notices|sessions|birth|emails)(/[a-z-]+)*$", each.value))
      error_message = "Only an address for signing in or for one's own account may be named here. Another is a reviewed change of this rule."
    }
    # or taking one off the list would leave it open under the other
    precondition {
      condition     = !anytrue([for other in local.family_identity_stage_people_paths : startswith(each.value, "${other}/")])
      error_message = "This address lies under another one on the list, which opens it already."
    }
  }
}

# dolphin-labs' main-only `cloudflare-deploy` environment (dolphin-labs-ci-logs.tf). The address is set last: it is what
# turns the deploy's check from "the hostname is not open" into the whole check.
resource "github_actions_environment_secret" "family_identity_stage_check_id" {
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = "FAMILY_IDENTITY_STAGE_ACCESS_CLIENT_ID"
  plaintext_value = cloudflare_zero_trust_access_service_token.family_identity_stage_check.client_id
}

resource "github_actions_environment_secret" "family_identity_stage_check_secret" {
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = "FAMILY_IDENTITY_STAGE_ACCESS_CLIENT_SECRET"
  plaintext_value = cloudflare_zero_trust_access_service_token.family_identity_stage_check.client_secret
}

resource "github_actions_environment_variable" "family_identity_stage_url" {
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  variable_name = "FAMILY_IDENTITY_STAGE_URL"
  value         = "https://${local.family_identity_stage_hostname}"

  depends_on = [
    cloudflare_zero_trust_access_application.family_identity_stage_federation,
    github_actions_environment_secret.family_identity_stage_check_id,
    github_actions_environment_secret.family_identity_stage_check_secret,
  ]
}
