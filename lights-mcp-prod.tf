# lights-mcp-prod.tf
#
# Lights' remote MCP server in PRODUCTION (dolphin-labs-hq/dolphin-labs apps/lights/mcp, env.production): the Worker
# lights-mcp-prod, that AI agents reach over Streamable HTTP at
#
#   https://lights-mcp.dolphin-labs.dev/mcp  -> the Worker -> the production site's /api/v1/* (lights-prod.tf)
#
# lights-mcp-stage.tf's pattern, with nothing of staging's in it: its own sign-in application, OAuth storage, container
# and shared secret (random_password.lights_mcp_prod_service). A staging token, secret or registration is worth nothing here.
#
# WHO GETS IN. The Worker is its own OAuth 2.1 authorization server, and signs people in through the Access for SaaS
# (OIDC) application below. Until the public launch that application admits the family allowlist alone, as the production
# site's own page does; lights_prod_public (lights-prod.tf, the owner's call) opens both together, by the same policy. The
# hostname itself skips Access, since an MCP client has no Access session: a stranger who reaches it finds a sign-in they
# cannot pass, /healthz and the OAuth discovery documents, and may register a client within the Worker's own limits.
#
# TWO SWITCHES, in this order (README.md, "Lights production MCP"):
#   1. lights_mcp_prod_enabled, on: the application, the KV namespace and its deploy variable, the Worker's container, and
#      LIGHTS_SERVICE_SECRET in the site's. No hostname and no workers.dev, so nothing is routable. dolphin-labs then
#      deploys the Worker from main, and `scripts/workers-prod-secrets.sh lights-mcp` loads its secrets.
#   2. lights_mcp_prod_routed, off: once the Worker exists and has its secrets. The hostname, then an exact-host bypass, then
#      LIGHTS_MCP_URL in the site's container, which `scripts/workers-prod-secrets.sh lights` loads.
#      Before setting it false again, delete the site's LIGHTS_MCP_URL by hand (README.md): the loader only adds and
#      updates names. The apply then removes the bypass first, then the hostname.
# Once the Worker is deployed bound to the KV namespace, switch 1 stays on (prevent_destroy).

locals {
  lights_mcp_prod_enabled = true
  lights_mcp_prod_routed  = false

  lights_mcp_prod_route    = local.lights_mcp_prod_enabled && local.lights_mcp_prod_routed
  lights_mcp_prod_worker   = "lights-mcp-prod" # dolphin-labs apps/lights/mcp/wrangler.jsonc, env.production
  lights_mcp_prod_hostname = "lights-mcp.dolphin-labs.dev"

  # What the production site is told (lights-prod.tf merges it into its container). The shared secret from switch 1: the
  # site then takes the Worker's requests for a person's token (/api/health `mcpTokens`). The address from switch 2, read
  # from the bypass, which follows the hostname, so an apply that could not make either tells the site nothing.
  lights_mcp_prod_site_secrets = merge(
    local.lights_mcp_prod_enabled ? { LIGHTS_SERVICE_SECRET = random_password.lights_mcp_prod_service[0].result } : {},
    local.lights_mcp_prod_route ? { LIGHTS_MCP_URL = "https://${cloudflare_zero_trust_access_application.lights_mcp_prod_public[0].domain}/mcp" } : {},
  )

  # Access for SaaS (OIDC) endpoints are per application, under the team domain and the application's client id.
  lights_mcp_prod_oidc_base = local.lights_mcp_prod_enabled ? "${local.browser_manager_issuer}/cdn-cgi/access/sso/oidc/${cloudflare_zero_trust_access_application.lights_mcp_prod_oidc[0].saas_app.client_id}" : "" # "" not null: the secret's templates below are checked even when count is 0
}

# Production's own, never staging's (random_password.constellation_lights_service). Whoever holds it can ask the site for a
# token for any person, so it is in the two production containers and nowhere else.
resource "random_password" "lights_mcp_prod_service" {
  count   = local.lights_mcp_prod_enabled ? 1 : 0
  length  = 48
  special = false
}

resource "cloudflare_zero_trust_access_application" "lights_mcp_prod_oidc" {
  count      = local.lights_mcp_prod_enabled ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "Lights MCP sign-in"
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
    redirect_uris = ["https://${local.lights_mcp_prod_hostname}/callback"]
    grant_types   = ["authorization_code_with_pkce"]
    scopes        = ["openid", "email", "profile"]
  }

  # The production site's own two (lights-prod.tf): the family allowlist and, only at the public launch, anyone signed in.
  # Not its service tokens: an agent acts for a person. The attachments MUST be declared here; see cc_games_dev in
  # cloudflare.tf.
  policies = concat(
    [{ id = cloudflare_zero_trust_access_policy.cc_games_allowed.id, precedence = 1 }],
    [for p in cloudflare_zero_trust_access_policy.lights_prod_public : { id = p.id, precedence = 2 }],
  )
}

# The Worker's OAuth state (@cloudflare/workers-oauth-provider: clients, grants, tokens) and the photos an agent was given.
# Wrangler binds it by id (OAUTH_KV); the id is not a credential and reaches the deploy job as a variable below.
resource "cloudflare_workers_kv_namespace" "lights_mcp_prod_oauth" {
  count      = local.lights_mcp_prod_enabled ? 1 : 0
  account_id = var.cloudflare_account_id
  title      = "lights-mcp-prod-oauth"

  lifecycle {
    # The deployed Worker's binding names this id; a replacement would leave it bound to a deleted namespace.
    prevent_destroy = true
  }
}

# The Worker's runtime secrets, loaded with scripts/workers-prod-secrets.sh lights-mcp. The container is
# workers-prod-secrets.tf's (local.workers_prod_secret_containers["lights-mcp/terraform"], administration only), and every
# value is a resource's, so Terraform writes the version.
resource "aws_secretsmanager_secret_version" "lights_mcp_prod" {
  count     = local.lights_mcp_prod_enabled ? 1 : 0
  secret_id = aws_secretsmanager_secret.workers_prod["lights-mcp/terraform"].id
  secret_string = jsonencode({
    ACCESS_CLIENT_ID         = cloudflare_zero_trust_access_application.lights_mcp_prod_oidc[0].saas_app.client_id
    ACCESS_CLIENT_SECRET     = cloudflare_zero_trust_access_application.lights_mcp_prod_oidc[0].saas_app.client_secret
    ACCESS_AUTHORIZATION_URL = "${local.lights_mcp_prod_oidc_base}/authorization"
    ACCESS_TOKEN_URL         = "${local.lights_mcp_prod_oidc_base}/token"
    ACCESS_JWKS_URL          = "${local.lights_mcp_prod_oidc_base}/jwks"
    ACCESS_ISSUER            = local.lights_mcp_prod_oidc_base
    LIGHTS_SITE              = "https://${local.lights_prod_hostname}"
    LIGHTS_SERVICE_SECRET    = random_password.lights_mcp_prod_service[0].result
  })
  depends_on = [aws_secretsmanager_secret_policy.workers_prod]
}

# The deploy job's KV namespace id, beside staging's in dolphin-labs' main-only cloudflare-deploy environment
# (dolphin-labs-ci-logs.tf). While it is unset, deploy-lights-mcp.yml deploys staging alone and says so.
resource "github_actions_environment_variable" "lights_mcp_prod_kv" {
  count         = local.lights_mcp_prod_enabled ? 1 : 0
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  variable_name = "LIGHTS_MCP_PROD_KV_ID"
  value         = cloudflare_workers_kv_namespace.lights_mcp_prod_oauth[0].id
}

# Its address, once it has one: from then on every deploy checks the server from outside.
resource "github_actions_environment_variable" "lights_mcp_prod_url" {
  count         = local.lights_mcp_prod_route ? 1 : 0
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  variable_name = "LIGHTS_MCP_PROD_URL"
  value         = "https://${local.lights_mcp_prod_hostname}"
  depends_on    = [cloudflare_zero_trust_access_application.lights_mcp_prod_public]
}

# Switch 2: the hostname. Wrangler never routes it (the deploy token has no DNS or routes).
resource "cloudflare_workers_custom_domain" "lights_mcp_prod" {
  count      = local.lights_mcp_prod_route ? 1 : 0
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.lights_mcp_prod_hostname
  service    = local.lights_mcp_prod_worker
  depends_on = [
    cloudflare_zero_trust_access_application.lights_mcp_prod_oidc,
    aws_secretsmanager_secret_version.lights_mcp_prod,
  ]
}

# MCP clients reach the Worker with no Access session, so its host must not sit behind the *.dolphin-labs.dev GitHub
# login: an exact-host bypass, made after the hostname points at the Worker (before that the name is the wildcard's) and
# removed before it.
resource "cloudflare_zero_trust_access_policy" "lights_mcp_prod_public" {
  count      = local.lights_mcp_prod_route ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "Lights MCP production (public; the Worker's own OAuth)"
  decision   = "bypass"

  include = [{
    everyone = {}
  }]

  depends_on = [cloudflare_workers_custom_domain.lights_mcp_prod]
}

resource "cloudflare_zero_trust_access_application" "lights_mcp_prod_public" {
  count      = local.lights_mcp_prod_route ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "Lights MCP production (public; the Worker's own OAuth)"
  type       = "self_hosted"
  domain     = local.lights_mcp_prod_hostname

  destinations = [
    { type = "public", uri = local.lights_mcp_prod_hostname },
  ]

  # Declared here, as on every application: an apply drops an attachment that is not.
  policies = [
    {
      id         = cloudflare_zero_trust_access_policy.lights_mcp_prod_public[0].id
      precedence = 1
    },
  ]

  depends_on = [cloudflare_workers_custom_domain.lights_mcp_prod]
}

output "lights_mcp_prod" {
  description = "Lights' production MCP Worker (no credentials): its hostname, Worker, OAuth KV namespace and secrets container, null until lights_mcp_prod_enabled"
  value = local.lights_mcp_prod_enabled ? {
    hostname        = local.lights_mcp_prod_hostname
    routed          = local.lights_mcp_prod_route
    worker          = local.lights_mcp_prod_worker
    kv_namespace_id = cloudflare_workers_kv_namespace.lights_mcp_prod_oauth[0].id
    secrets         = aws_secretsmanager_secret.workers_prod["lights-mcp/terraform"].name
  } : null

  # An output is evaluated on every plan, so these hold whatever the switches are.
  precondition {
    condition     = local.lights_mcp_prod_enabled || !local.lights_mcp_prod_routed
    error_message = "lights_mcp_prod_routed needs lights_mcp_prod_enabled: the hostname would point at a Worker with no OAuth application, KV namespace or secrets."
  }
  precondition {
    condition     = !local.lights_mcp_prod_routed || local.lights_prod_bypass
    error_message = "lights_mcp_prod_routed needs lights_prod_bypass (lights-prod.tf): the Worker reaches the site on /api/v1/*, which must skip Access."
  }
}
