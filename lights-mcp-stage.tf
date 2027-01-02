# lights-mcp-stage.tf
#
# Lights' remote MCP server on staging (dolphin-labs-hq/dolphin-labs apps/lights/mcp): a Cloudflare Worker,
# lights-mcp-stage, that AI agents reach over Streamable HTTP at
#
#   https://lights-mcp-stage.dolphin-labs.dev/mcp  -> the Worker -> the staging site's /api/v1/*
#
# The family-mcp-stage.tf pattern. The Worker is its own OAuth 2.1 authorization server and signs people in through an
# Access for SaaS (OIDC) application, which is who gets in: the family allowlist (cc_games_allowed), as the staging site, and
# made-up test people (lights-test-people.tf).
# For the person it signed in, it asks the site for a token to their own houses only (POST /api/v1/token), presenting the
# shared secret both sides already have: random_password.constellation_lights_service (constellation-mcp-stage.tf), which
# lights-vision.tf writes into the site's container.
#
# It replaces what constellation-mcp-stage was to offer. That Worker's container names the site LIGHTS_API, which its code
# never read, so no agent has reached Lights on staging; ejc3/constellation#668 took Lights' tools out of it.
#
# What lives where:
#   - here: the OIDC application, the Worker's OAuth KV namespace and its id in dolphin-labs' main-only cloudflare-deploy
#     environment, the Worker's runtime secrets (workers-stage/lights-mcp, administration only, every value Terraform's),
#     and, behind the second switch, its hostname and the site's LIGHTS_MCP_URL.
#   - in dolphin-labs: the code and its deploy workflow (Wrangler, main only, through that environment).
#
# THREE SWITCHES, in this order:
#   1. lights_mcp_stage_enabled, on: the application, the KV namespace and its deploy variable, and the container. Nothing
#      is routable: no hostname, no workers.dev. Then dolphin-labs deploys the Worker from main, and
#      `scripts/workers-stage-secrets.sh lights-mcp` loads its secrets.
#   2. lights_mcp_stage_routed, on: the hostname, then an exact-host bypass so MCP clients reach it without the
#      *.dolphin-labs.dev GitHub login, and LIGHTS_MCP_URL in the site's container, which `scripts/workers-stage-secrets.sh
#      lights` then loads. It waited for the Worker to exist and to limit what strangers can store (dolphin-labs #8950,
#      #9237); its OAuth gate is checked before the first apply (README.md, "Lights staging MCP").
#      Before setting it false again, delete the site's LIGHTS_MCP_URL by hand (README.md), since the loader only adds and
#      updates names. The apply then removes the bypass first, then the hostname.
#   3. lights_mcp_stage_accounts, on: writes LIGHTS_ACCOUNTS_ISSUER and LIGHTS_ACCOUNTS_KEY into workers-stage/lights-mcp so
#      "Continue with email" uses Lights' Dolphin accounts (README.md, "Lights' accounts on staging", step 11). Off until the
#      sign-in page is open. Delete both names from the Worker before setting it false again.
# Once the Worker is deployed bound to the KV namespace, switch 1 stays on (prevent_destroy).

locals {
  # The Services ID (Apple developer portal) under which the agent server offers Sign in with Apple: public, no secret.
  # Its primary App ID is the Lights app's, so Apple names a person the same way in both. It admits any Apple Account,
  # each to an account of its own, as the app does; the allowlist below covers only the email way in.
  lights_apple_services_id = "dev.dolphinlabs.lights.web"

  lights_mcp_stage_enabled = true
  lights_mcp_stage_routed  = true
  # Whether "Continue with email" on its page is the person's Dolphin account, the one of the Lights app, in place of Access
  # (lights-accounts-stage.tf has the key). THE LAST SWITCH of README, "Lights' accounts on staging", step 9 on. Before setting it false
  # again, delete both names from the Worker by hand, since the loader only adds and updates names.
  lights_mcp_stage_accounts = false

  lights_mcp_stage_route    = local.lights_mcp_stage_enabled && local.lights_mcp_stage_routed
  lights_mcp_stage_worker   = "lights-mcp-stage" # dolphin-labs apps/lights/mcp/wrangler.jsonc, top level
  lights_mcp_stage_hostname = "lights-mcp-stage.dolphin-labs.dev"
  lights_mcp_stage_secrets  = "workers-stage/lights-mcp"

  # What the site is told once agents can reach the server: "Connect an Agent" gives this address (lights-vision.tf merges
  # it into the staging Worker's container). Empty until then, and the page says there is no agent server. Read from the bypass, which
  # follows the hostname, so an apply that could not make either tells the site nothing.
  lights_mcp_stage_site_secrets = local.lights_mcp_stage_route ? { LIGHTS_MCP_URL = "https://${cloudflare_zero_trust_access_application.lights_mcp_stage_public[0].domain}/mcp" } : {}

  # Access for SaaS (OIDC) endpoints are per application, under the team domain and the application's client id.
  lights_mcp_oidc_base = local.lights_mcp_stage_enabled ? "${local.browser_manager_issuer}/cdn-cgi/access/sso/oidc/${cloudflare_zero_trust_access_application.lights_mcp_stage_oidc[0].saas_app.client_id}" : "" # "" not null: the secret's templates below are checked even when count is 0
}

resource "cloudflare_zero_trust_access_application" "lights_mcp_stage_oidc" {
  count      = local.lights_mcp_stage_enabled ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "Lights MCP staging sign-in"
  type       = "saas"
  allowed_idps = concat(
    cloudflare_zero_trust_access_identity_provider.github[*].id,
    cloudflare_zero_trust_access_identity_provider.google[*].id,
    [cloudflare_zero_trust_access_identity_provider.onetimepin.id],
  )
  app_launcher_visible = false

  saas_app = {
    auth_type = "oidc"
    # The Worker's /callback only (apps/lights/mcp/src/worker.ts). It sends a PKCE verifier and its client secret.
    redirect_uris = ["https://${local.lights_mcp_stage_hostname}/callback"]
    grant_types   = ["authorization_code_with_pkce"]
    scopes        = ["openid", "email", "profile"]
  }

  # The family allowlist, and the made-up test people by the code they are mailed (lights-test-people.tf), as the staging site
  # itself (constellation-stage-smoke.tf). The policy attachment MUST be declared here; see cc_games_dev in cloudflare.tf.
  policies = concat(
    [{ id = cloudflare_zero_trust_access_policy.cc_games_allowed.id, precedence = 1 }],
    [for p in cloudflare_zero_trust_access_policy.lights_test_people : { id = p.id, precedence = 2 }],
  )
}

# The Worker's OAuth state (@cloudflare/workers-oauth-provider: clients, grants, tokens). Wrangler binds it by id
# (OAUTH_KV); the id is not a credential and reaches the deploy job as an environment variable below.
resource "cloudflare_workers_kv_namespace" "lights_mcp_stage_oauth" {
  count      = local.lights_mcp_stage_enabled ? 1 : 0
  account_id = var.cloudflare_account_id
  title      = "lights-mcp-stage-oauth"

  lifecycle {
    # The deployed Worker's binding names this id; a replacement would leave it bound to a deleted namespace.
    prevent_destroy = true
  }
}

# The Worker's runtime secrets (JSON: variable name -> value), loaded with scripts/workers-stage-secrets.sh lights-mcp.
# Every value comes from a resource in this file, so Terraform writes the version; administration only may read it.
resource "aws_secretsmanager_secret" "lights_mcp_stage" {
  count                   = local.lights_mcp_stage_enabled ? 1 : 0
  name                    = local.lights_mcp_stage_secrets
  description             = "Runtime secrets of the lights-mcp-stage Worker (JSON: variable name -> value), written by lights-mcp-stage.tf; load with scripts/workers-stage-secrets.sh lights-mcp."
  recovery_window_in_days = 7
  tags                    = { Name = local.lights_mcp_stage_secrets, Project = "workers-stage" }
}

resource "aws_secretsmanager_secret_policy" "lights_mcp_stage" {
  count      = local.lights_mcp_stage_enabled ? 1 : 0
  secret_arn = aws_secretsmanager_secret.lights_mcp_stage[0].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]
      Resource  = aws_secretsmanager_secret.lights_mcp_stage[0].arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
    }]
  })
  block_public_policy = true
}

resource "aws_secretsmanager_secret_version" "lights_mcp_stage" {
  count     = local.lights_mcp_stage_enabled ? 1 : 0
  secret_id = aws_secretsmanager_secret.lights_mcp_stage[0].id
  secret_string = jsonencode(merge(local.lights_mcp_stage_accounts ? local.lights_accounts_stage_agents_secrets : {}, {
    ACCESS_CLIENT_ID         = cloudflare_zero_trust_access_application.lights_mcp_stage_oidc[0].saas_app.client_id
    ACCESS_CLIENT_SECRET     = cloudflare_zero_trust_access_application.lights_mcp_stage_oidc[0].saas_app.client_secret
    ACCESS_AUTHORIZATION_URL = "${local.lights_mcp_oidc_base}/authorization"
    ACCESS_TOKEN_URL         = "${local.lights_mcp_oidc_base}/token"
    ACCESS_JWKS_URL          = "${local.lights_mcp_oidc_base}/jwks"
    ACCESS_ISSUER            = local.lights_mcp_oidc_base
    LIGHTS_SITE              = "https://${local.lights_stage_hostname}"
    LIGHTS_SERVICE_SECRET    = random_password.constellation_lights_service.result
    APPLE_SERVICES_ID        = local.lights_apple_services_id
  }))
}

# The deploy job's KV namespace id, beside the Workers token in dolphin-labs' main-only cloudflare-deploy environment
# (dolphin-labs-ci-logs.tf), which serves several Workers.
resource "github_actions_environment_variable" "lights_mcp_stage_kv" {
  count         = local.lights_mcp_stage_enabled ? 1 : 0
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  variable_name = "LIGHTS_MCP_STAGE_KV_ID"
  value         = cloudflare_workers_kv_namespace.lights_mcp_stage_oauth[0].id
}

# Its address, once it has one: from then on every deploy checks the server from outside.
resource "github_actions_environment_variable" "lights_mcp_stage_url" {
  count         = local.lights_mcp_stage_route ? 1 : 0
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  variable_name = "LIGHTS_MCP_STAGE_URL"
  value         = "https://${local.lights_mcp_stage_hostname}"
  depends_on    = [cloudflare_zero_trust_access_application.lights_mcp_stage_public]
}

# Switch 2: the hostname, once the Worker exists and its OAuth gate is checked. Wrangler never routes it (the deploy
# token has no DNS or routes).
resource "cloudflare_workers_custom_domain" "lights_mcp_stage" {
  count      = local.lights_mcp_stage_route ? 1 : 0
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.lights_mcp_stage_hostname
  service    = local.lights_mcp_stage_worker
  depends_on = [
    cloudflare_zero_trust_access_application.lights_mcp_stage_oidc,
    aws_secretsmanager_secret_version.lights_mcp_stage,
  ]
}

# MCP clients reach the Worker with no Access session, so its host must not sit behind the *.dolphin-labs.dev GitHub
# login: an exact-host bypass, as constellation_mcp_stage_public. It is made after the hostname points at the Worker
# (before that the name is the wildcard's) and removed before it.
resource "cloudflare_zero_trust_access_policy" "lights_mcp_stage_public" {
  count      = local.lights_mcp_stage_route ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "Lights MCP staging (public; the Worker's own OAuth)"
  decision   = "bypass"

  include = [{
    everyone = {}
  }]

  depends_on = [cloudflare_workers_custom_domain.lights_mcp_stage]
}

resource "cloudflare_zero_trust_access_application" "lights_mcp_stage_public" {
  count      = local.lights_mcp_stage_route ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "Lights MCP staging (public; the Worker's own OAuth)"
  type       = "self_hosted"
  domain     = local.lights_mcp_stage_hostname

  destinations = [
    { type = "public", uri = local.lights_mcp_stage_hostname },
  ]

  # Declared here, as on every application: an apply drops an attachment that is not.
  policies = [
    {
      id         = cloudflare_zero_trust_access_policy.lights_mcp_stage_public[0].id
      precedence = 1
    },
  ]

  depends_on = [cloudflare_workers_custom_domain.lights_mcp_stage]
}

output "lights_mcp_stage" {
  description = "Lights' staging MCP Worker (no credentials): its hostname, Worker, OAuth KV namespace and secrets container, null until lights_mcp_stage_enabled"
  value = local.lights_mcp_stage_enabled ? {
    hostname        = local.lights_mcp_stage_hostname
    routed          = local.lights_mcp_stage_route
    worker          = local.lights_mcp_stage_worker
    kv_namespace_id = cloudflare_workers_kv_namespace.lights_mcp_stage_oauth[0].id
    secrets         = aws_secretsmanager_secret.lights_mcp_stage[0].name
  } : null

  # An output is evaluated on every plan, so this holds whatever the switches are.
  precondition {
    condition     = local.lights_mcp_stage_enabled || !local.lights_mcp_stage_routed
    error_message = "lights_mcp_stage_routed needs lights_mcp_stage_enabled: the hostname would point at a Worker with no OAuth application, KV namespace or secrets."
  }
  precondition {
    condition     = !local.lights_mcp_stage_accounts || var.lights_accounts_stage_page_enabled
    error_message = "lights_mcp_stage_accounts needs lights_accounts_stage_page_enabled: the agent server would send people to a page behind Access."
  }
}
