# family-mcp-stage.tf
#
# Family's remote MCP server on staging (dolphin-labs-hq/dolphin-labs apps/family/mcp, cut from constellation's): a
# Cloudflare Worker, family-mcp-stage, that MCP clients reach over Streamable HTTP at
#
#   https://family-mcp-stage.dolphin-labs.dev/mcp  -> the Worker -> https://family-sync-stage.dolphin-labs.dev/family/v1/*
#
# Its address is public, because assistants call it from their makers' own servers, which cannot pass an Access login. The
# lock is its own: the Worker is an OAuth 2.1 authorization server, people sign in at it with Family's own email code, and
# Family's API answers it for nobody who is not on a private list (dolphin-labs docs/family/MCP.md, "The gate on the
# remote server"). There is no Access application for sign-in here. A model's change request comes back as a /requests/
# link on the Access-protected family-stage Worker, where the parent approves it with their own Family sign-in
# (FAMILY_SITE_URL, a var in the Worker's wrangler.jsonc, not a secret here).
#
# What lives where:
#   - here: the Worker's OAuth KV namespace and its id in dolphin-labs' main-only cloudflare-deploy environment
#     (dolphin-labs-ci-logs.tf), the Worker's one secret (workers-stage/family-mcp), and, behind the second switch, its hostname.
#     Each deploy is checked with staging's checking account, which is made elsewhere (family-stage-check-account.tf).
#   - in dolphin-labs: the code and its deploy workflow (Wrangler, main only, through that environment), and the API's
#     settings: constellation/nonprod/family-service in the Family account (apps/family/config/secrets.json), which holds
#     the same service secret and THE LIST of who may use the server. The API reads it while the server is used, once
#     remote_mcp is on in apps/family/infra/apps/family. scripts/family-mcp-stage-list.py keeps the list here
#     (workers-stage/family-mcp-people) and writes it there whole. It is in no file, here or there.
#
# TWO SWITCHES, both false, flipped in this order:
#   1. family_mcp_stage_enabled: everything but routing. Nothing is reachable: no hostname, no workers.dev (the Worker sets
#      workers_dev and preview_urls false).
#   2. family_mcp_stage_routed (needs 1; the output's precondition refuses it alone): the hostname goes to the Worker, then
#      an exact-host bypass so MCP clients reach it without the *.dolphin-labs.dev GitHub login, and the deploy workflow is
#      told the address, so from then on each run ends by checking the server from outside. Setting it false again removes
#      the bypass first, then the hostname.
# README.md, "Family staging MCP", has every step: only the checking account is on the list until that check has passed.
# Once the Worker is deployed bound to the KV namespace, switch 1 stays on (prevent_destroy).

locals {
  family_mcp_stage_enabled = false
  family_mcp_stage_routed  = false

  family_mcp_stage_route    = local.family_mcp_stage_enabled && local.family_mcp_stage_routed
  family_mcp_stage_worker   = "family-mcp-stage" # dolphin-labs apps/family/mcp/wrangler.jsonc, top level
  family_mcp_stage_hostname = "family-mcp-stage.dolphin-labs.dev"
  family_mcp_stage_secrets  = "workers-stage/family-mcp"
  family_mcp_stage_people   = "workers-stage/family-mcp-people"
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

# The Worker presents it to Family's API, which answers its questions about who may use the server only with it (config/
# secrets.json family-service). Stage-only: it only has to be unguessable.
resource "random_password" "family_mcp_stage_service" {
  count   = local.family_mcp_stage_enabled ? 1 : 0
  length  = 48
  special = false
}

# The Worker's one runtime secret (JSON: variable name -> value), loaded with scripts/workers-stage-secrets.sh family-mcp.
# Its value is Terraform's; administration only may read it.
resource "aws_secretsmanager_secret" "family_mcp_stage" {
  count                   = local.family_mcp_stage_enabled ? 1 : 0
  name                    = local.family_mcp_stage_secrets
  description             = "Runtime secret of the family-mcp-stage Worker (JSON: variable name -> value), written by family-mcp-stage.tf; load with scripts/workers-stage-secrets.sh family-mcp."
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
    FAMILY_SERVICE_SECRET = random_password.family_mcp_stage_service[0].result
  })

  # Never in the container before it is closed to everyone but administration.
  depends_on = [aws_secretsmanager_secret_policy.family_mcp_stage]
}

# Who may use the server, beside the Worker's secret as Family's API needs it: scripts/family-mcp-stage-list.py keeps it and
# writes it whole to the Family account, where nothing here may read a secret. Terraform makes the container alone, never a value.
resource "aws_secretsmanager_secret" "family_mcp_stage_people" {
  count                   = local.family_mcp_stage_enabled ? 1 : 0
  name                    = local.family_mcp_stage_people
  description             = "Who may use Family's remote MCP server on staging, and the secret its Worker proves itself with; kept by scripts/family-mcp-stage-list.py, never by Terraform."
  recovery_window_in_days = 7
  tags                    = { Name = local.family_mcp_stage_people, Project = "workers-stage" }
}

resource "aws_secretsmanager_secret_policy" "family_mcp_stage_people" {
  count      = local.family_mcp_stage_enabled ? 1 : 0
  secret_arn = aws_secretsmanager_secret.family_mcp_stage_people[0].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]
      Resource  = aws_secretsmanager_secret.family_mcp_stage_people[0].arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
    }]
  })
  block_public_policy = true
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

# Switch 2: the hostname, once the Worker exists. Wrangler never routes it (the deploy
# token has no DNS or routes).
resource "cloudflare_workers_custom_domain" "family_mcp_stage" {
  count      = local.family_mcp_stage_route ? 1 : 0
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.family_mcp_stage_hostname
  service    = local.family_mcp_stage_worker
  depends_on = [aws_secretsmanager_secret_version.family_mcp_stage]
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

# Its address, for the deploy workflow, once the bypass lets anyone reach it: from then on each run ends with the check from
# outside.
resource "github_actions_environment_variable" "family_mcp_stage_url" {
  count         = local.family_mcp_stage_route ? 1 : 0
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  variable_name = "FAMILY_MCP_STAGE_URL"
  value         = "https://${local.family_mcp_stage_hostname}"
  depends_on    = [cloudflare_zero_trust_access_application.family_mcp_stage_public]
}

output "family_mcp_stage" {
  description = "Family's staging MCP Worker (no credentials): its hostname, Worker, OAuth KV namespace and secrets container, null until family_mcp_stage_enabled"
  value = local.family_mcp_stage_enabled ? {
    hostname        = local.family_mcp_stage_hostname
    routed          = local.family_mcp_stage_route
    worker          = local.family_mcp_stage_worker
    kv_namespace_id = cloudflare_workers_kv_namespace.family_mcp_stage_oauth[0].id
    secrets         = local.family_mcp_stage_secrets
  } : null

  # An output is evaluated on every plan, so this holds whatever the switches are.
  precondition {
    condition     = local.family_mcp_stage_enabled || !local.family_mcp_stage_routed
    error_message = "family_mcp_stage_routed needs family_mcp_stage_enabled: the hostname would point at a Worker with no KV namespace or secret."
  }
}
