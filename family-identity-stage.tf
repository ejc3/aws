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
#     They hold public keys and URLs only.
#   - The addresses that Family's iPhone app signs in with, each named by itself in `family_identity_stage_people_paths`. The
#     service itself refuses there whoever has no sign-in or code. No other path is open, and opening one is another reviewed
#     change (dolphin-labs#3859).
#
# Which routes the service answers at all is a setting of its own in dolphin-labs. On staging it lets in only made-up accounts,
# so it holds nobody's data.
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
  # The service's own addresses that answer without the Access sign-in, since a phone can't sign in there:
  # people sign in at the service itself. Each is named here by itself, in a reviewed change, once dolphin-labs has it open and tested
  # behind the sign-in and its refusals are seen there. The owner agreed to it for staging only, each once it is tested, on 2026-12-23
  # and 2026-12-24. Production and any other address are a new question to the owner. An address that is not on the second list is refused.
  # Access matches a path and what is under it, so each is one of the app's own, with nothing beneath it.
  # These six are what Family's iPhone app calls to sign in (#1600). Making a household and asking for its keys come later, once they are tried there too.
  family_identity_stage_people_paths = [
    "v1/app/signin-code-ask",
    "v1/app/signin-code-use",
    "v1/app/signup",
    "v1/app/refresh",
    "v1/app/tokens",
    "v1/app/signout",
  ]
  # What the owner's yes covers. Those who look after Family read this list before one is named above. A longer one needs the owner's
  # word first. What each does, who may call it and what it refuses: dolphin-labs-hq/dolphin-labs#7664, issuecomment-7999809552.
  family_identity_stage_agreed_paths = [for name in concat(
    # 2026-12-23: signing in, and one's own account
    ["signin-nonce", "signin-provider", "signin-code-ask", "signin-code-use", "signup", "refresh", "signout", "me", "tokens"],
    # 2026-12-24: the ways to sign in that wait, and where one is signed in
    ["change-list", "change-stop", "sign-in-list", "sign-in-name", "sign-in-end", "sign-in-others-end"],
    # 2026-12-24: an encrypted household for one person, and its keys
    ["household-new", "household-family", "household-read", "keys"],
  ) : "v1/app/${name}"]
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

# The two made-up addresses whose code the service shows, for our own agents: whoever may already pass its Access sign-in with the agents'
# token (workers-stage.tf), and nobody else. scripts/family-identity-stage-key.mjs draws them (`review`), and writes them here once the
# Worker has them (`load`).
resource "aws_secretsmanager_secret" "family_identity_stage_review" {
  name        = "workers-stage-agents/family-identity-review"
  description = "The two made-up addresses that our agents sign in with at Family's staging identity service (first, second)"
  tags        = { Name = "workers-stage-agents/family-identity-review", Managed = "terraform" }
}

resource "aws_secretsmanager_secret_policy" "family_identity_stage_review" {
  secret_arn = aws_secretsmanager_secret.family_identity_stage_review.arn
  # the same readers as the token's, word for word
  policy = replace(aws_secretsmanager_secret_policy.stage_workers_agent_access.policy,
  aws_secretsmanager_secret.stage_workers_agent_access.arn, aws_secretsmanager_secret.family_identity_stage_review.arn)
}

# The ten made-up addresses of a rehearsal, whose code the service really mails, to Family's test inbox (family-stage-test-inbox.tf). For the
# same readers, and made and written the same way (`tests`).
resource "aws_secretsmanager_secret" "family_identity_stage_tests" {
  name        = "workers-stage-agents/family-identity-tests"
  description = "The ten made-up addresses of a rehearsal at Family's staging identity service (addresses)"
  tags        = { Name = "workers-stage-agents/family-identity-tests", Managed = "terraform" }
}

resource "aws_secretsmanager_secret_policy" "family_identity_stage_tests" {
  secret_arn = aws_secretsmanager_secret.family_identity_stage_tests.arn
  policy = replace(aws_secretsmanager_secret_policy.stage_workers_agent_access.policy,
  aws_secretsmanager_secret.stage_workers_agent_access.arn, aws_secretsmanager_secret.family_identity_stage_tests.arn)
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
    # The addresses that dolphin-labs keeps for the app, each for one thing, with nothing beneath it (services/identity
    # src/routes.ts, APP; the six of the second list come there with pull requests of their own). It holds there that none is the beginning of
    # another. Only what the owner was asked may be named: signing in, one's own account, and a household for one person with its keys.
    precondition {
      condition     = contains(local.family_identity_stage_agreed_paths, each.value)
      error_message = "Only an address that the owner has agreed to may be named here (family_identity_stage_agreed_paths)."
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
