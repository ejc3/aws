# family-mcp-stage.tf
#
# Family's remote MCP server on staging (dolphin-labs-hq/dolphin-labs apps/family/mcp, cut from constellation's): a
# Cloudflare Worker, family-mcp-stage, that MCP clients reach over Streamable HTTP at
#
#   https://family-mcp-stage.dolphin-labs.dev/mcp  -> the Worker -> https://family-sync-stage.dolphin-labs.dev/family/v1/*
#
# The constellation-mcp-stage.tf pattern. The Worker is its own OAuth 2.1 authorization server and signs people in through
# an Access for SaaS (OIDC) application, which is who gets in: the family allowlist (cc_games_allowed), the same policy
# that guards Family's staging sign-in (family-account.tf) and its web Worker (family-stage-check.tf). A model's change
# request comes back as a /requests/ link on the Access-protected family-stage Worker, where the parent approves it with
# their own Family sign-in (FAMILY_SITE_URL, a var in the Worker's wrangler.jsonc, not a secret here).
#
# What lives where:
#   - here: the OIDC application, the Worker's OAuth KV namespace and its id in dolphin-labs' main-only cloudflare-deploy
#     environment (dolphin-labs-ci-logs.tf), the Worker's runtime secrets (workers-stage/family-mcp, administration only,
#     every value Terraform's), and, behind the second switch, its hostname.
#   - in dolphin-labs: the code and its deploy workflow (Wrangler, main only, through that environment), and the API's
#     side of the service secret: constellation/nonprod/family-service in the Family account (apps/family/config/
#     secrets.json, made by its admin-secret module, which lets only its admins and the task read it). The task must list
#     FAMILY_SERVICE_SECRET in its secrets (apps/family/infra/apps/family) for the API to see it.
#
# TWO SWITCHES, both false, flipped in this order:
#   1. family_mcp_stage_enabled: the OIDC application, the KV namespace and its deploy variable, the service secret and the
#      container. Nothing is routable: no hostname, no workers.dev (the Worker sets workers_dev and preview_urls false).
#      Then dolphin-labs deploys the Worker from main, `scripts/workers-stage-secrets.sh family-mcp` loads its secrets, and
#      the service secret is put on the API's side (README.md, "Family staging MCP").
#   2. family_mcp_stage_routed (needs 1; the output's precondition refuses it alone), once the stage operator has checked
#      the OAuth gate: the hostname goes to the Worker, then an exact-host bypass so MCP clients reach it without the
#      *.dolphin-labs.dev GitHub login. Setting it false again removes the bypass first, then the hostname.
# Once the Worker is deployed bound to the KV namespace, switch 1 stays on (prevent_destroy).

locals {
  family_mcp_stage_enabled = false
  family_mcp_stage_routed  = false

  family_mcp_stage_route    = local.family_mcp_stage_enabled && local.family_mcp_stage_routed
  family_mcp_stage_worker   = "family-mcp-stage" # dolphin-labs apps/family/mcp/wrangler.jsonc, top level
  family_mcp_stage_hostname = "family-mcp-stage.dolphin-labs.dev"
  family_mcp_stage_secrets  = "workers-stage/family-mcp"

  # Access for SaaS (OIDC) endpoints are per application, under the team domain and the application's client id.
  family_mcp_oidc_base = local.family_mcp_stage_enabled ? "${local.browser_manager_issuer}/cdn-cgi/access/sso/oidc/${cloudflare_zero_trust_access_application.family_mcp_stage_oidc[0].saas_app.client_id}" : "" # "" not null: the secret's templates below are checked even when count is 0
}

resource "cloudflare_zero_trust_access_application" "family_mcp_stage_oidc" {
  count      = local.family_mcp_stage_enabled ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "Family MCP staging sign-in"
  type       = "saas"
  allowed_idps = concat(
    cloudflare_zero_trust_access_identity_provider.github[*].id,
    cloudflare_zero_trust_access_identity_provider.google[*].id,
    [cloudflare_zero_trust_access_identity_provider.onetimepin.id],
  )
  app_launcher_visible = false

  saas_app = {
    auth_type = "oidc"
    # The Worker's /callback only (apps/family/mcp/src/worker.ts). It sends a PKCE verifier and its client secret.
    redirect_uris = ["https://${local.family_mcp_stage_hostname}/callback"]
    grant_types   = ["authorization_code_with_pkce"]
    scopes        = ["openid", "email", "profile"]
  }

  # The family allowlist and nothing else. The policy attachment MUST be declared here; see cc_games_dev in cloudflare.tf.
  policies = [
    {
      id         = cloudflare_zero_trust_access_policy.cc_games_allowed.id
      precedence = 1
    },
  ]
}

# The Worker's OAuth state (@cloudflare/workers-oauth-provider: clients, grants, tokens). Wrangler binds it by id
# (OAUTH_KV); the id is not a credential and reaches the deploy job as an environment variable below.
resource "cloudflare_workers_kv_namespace" "family_mcp_stage_oauth" {
  count      = local.family_mcp_stage_enabled ? 1 : 0
  account_id = var.cloudflare_account_id
  title      = "family-mcp-stage-oauth"

  lifecycle {
    # The deployed Worker's binding names this id; a replacement would leave it bound to a deleted namespace.
    prevent_destroy = true
  }
}

# The Worker presents it to the API's POST /family/v1/token for a Family token for the person it signed in
# (config/secrets.json family-service). Stage-only: it only has to be unguessable.
resource "random_password" "family_mcp_stage_service" {
  count   = local.family_mcp_stage_enabled ? 1 : 0
  length  = 48
  special = false
}

# The Worker's runtime secrets (JSON: variable name -> value), loaded with scripts/workers-stage-secrets.sh family-mcp.
# Every value comes from a resource in this file, so Terraform writes the version; administration only may read it.
resource "aws_secretsmanager_secret" "family_mcp_stage" {
  count                   = local.family_mcp_stage_enabled ? 1 : 0
  name                    = local.family_mcp_stage_secrets
  description             = "Runtime secrets of the family-mcp-stage Worker (JSON: variable name -> value), written by family-mcp-stage.tf; load with scripts/workers-stage-secrets.sh family-mcp."
  recovery_window_in_days = 7
  tags                    = { Name = local.family_mcp_stage_secrets, Project = "workers-stage" }
}

resource "aws_secretsmanager_secret_policy" "family_mcp_stage" {
  count      = local.family_mcp_stage_enabled ? 1 : 0
  secret_arn = aws_secretsmanager_secret.family_mcp_stage[0].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]
      Resource  = aws_secretsmanager_secret.family_mcp_stage[0].arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
    }]
  })
  block_public_policy = true
}

resource "aws_secretsmanager_secret_version" "family_mcp_stage" {
  count     = local.family_mcp_stage_enabled ? 1 : 0
  secret_id = aws_secretsmanager_secret.family_mcp_stage[0].id
  secret_string = jsonencode({
    ACCESS_CLIENT_ID         = cloudflare_zero_trust_access_application.family_mcp_stage_oidc[0].saas_app.client_id
    ACCESS_CLIENT_SECRET     = cloudflare_zero_trust_access_application.family_mcp_stage_oidc[0].saas_app.client_secret
    ACCESS_AUTHORIZATION_URL = "${local.family_mcp_oidc_base}/authorization"
    ACCESS_TOKEN_URL         = "${local.family_mcp_oidc_base}/token"
    ACCESS_JWKS_URL          = "${local.family_mcp_oidc_base}/jwks"
    ACCESS_ISSUER            = local.family_mcp_oidc_base
    ORBIT_API                = local.family_stage_url
    FAMILY_SERVICE_SECRET    = random_password.family_mcp_stage_service[0].result
  })
}

# The deploy job's KV namespace id, beside the Workers token in dolphin-labs' main-only cloudflare-deploy environment
# (dolphin-labs-ci-logs.tf). Named apart from constellation's MCP_STAGE_KV_ID: this environment serves several Workers.
resource "github_actions_environment_variable" "family_mcp_stage_kv" {
  count         = local.family_mcp_stage_enabled ? 1 : 0
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  variable_name = "FAMILY_MCP_STAGE_KV_ID"
  value         = cloudflare_workers_kv_namespace.family_mcp_stage_oauth[0].id
}

# Switch 2: the hostname, once the Worker exists and its OAuth gate is checked. Wrangler never routes it (the deploy
# token has no DNS or routes).
resource "cloudflare_workers_custom_domain" "family_mcp_stage" {
  count      = local.family_mcp_stage_route ? 1 : 0
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.family_mcp_stage_hostname
  service    = local.family_mcp_stage_worker
  depends_on = [
    cloudflare_zero_trust_access_application.family_mcp_stage_oidc,
    aws_secretsmanager_secret_version.family_mcp_stage,
  ]
}

# MCP clients reach the Worker with no Access session, so its host must not sit behind the *.dolphin-labs.dev GitHub
# login: an exact-host bypass, as constellation_mcp_stage_public. It is made after the hostname points at the Worker
# (before that the name is the wildcard's) and removed before it.
resource "cloudflare_zero_trust_access_policy" "family_mcp_stage_public" {
  count      = local.family_mcp_stage_route ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "Family MCP staging (public; the Worker's own OAuth)"
  decision   = "bypass"

  include = [{
    everyone = {}
  }]

  depends_on = [cloudflare_workers_custom_domain.family_mcp_stage]
}

resource "cloudflare_zero_trust_access_application" "family_mcp_stage_public" {
  count      = local.family_mcp_stage_route ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "Family MCP staging (public; the Worker's own OAuth)"
  type       = "self_hosted"
  domain     = local.family_mcp_stage_hostname

  destinations = [
    { type = "public", uri = local.family_mcp_stage_hostname },
  ]

  # Declared here, as on every application: an apply drops an attachment that is not.
  policies = [
    {
      id         = cloudflare_zero_trust_access_policy.family_mcp_stage_public[0].id
      precedence = 1
    },
  ]

  depends_on = [cloudflare_workers_custom_domain.family_mcp_stage]
}

output "family_mcp_stage" {
  description = "Family's staging MCP Worker (no credentials): its hostname, Worker, OAuth KV namespace and secrets container, null until family_mcp_stage_enabled"
  value = local.family_mcp_stage_enabled ? {
    hostname        = local.family_mcp_stage_hostname
    routed          = local.family_mcp_stage_route
    worker          = local.family_mcp_stage_worker
    kv_namespace_id = cloudflare_workers_kv_namespace.family_mcp_stage_oauth[0].id
    secrets         = aws_secretsmanager_secret.family_mcp_stage[0].name
  } : null

  # An output is evaluated on every plan, so this holds whatever the switches are.
  precondition {
    condition     = local.family_mcp_stage_enabled || !local.family_mcp_stage_routed
    error_message = "family_mcp_stage_routed needs family_mcp_stage_enabled: the hostname would point at a Worker with no OAuth application, KV namespace or secrets."
  }
}
