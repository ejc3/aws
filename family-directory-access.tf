# family-directory-access.tf
#
# How Family's own server on staging gets through Access to the directory, Family's staging identity service
# (family-identity-stage.tf): a service token of its own, let in to the few addresses that the server calls and to no other
# (dolphin-labs-hq/dolphin-labs#9359, docs/family/ENCRYPTION-BUILD.md). The directory itself decides on every call, as for any caller.
#
#   made here            the token, and family-stage/directory-access (administration only), which holds its two halves
#   by a script          scripts/family-directory-access.sh puts them into constellation/nonprod/family-directory-access in the Family
#                        account, which dolphin-labs makes (README, "Family's server at the directory"). Until then nothing uses the token.
#
# WHEN IT ENDS: a year after it is made, and Family's server on staging then can't reach the directory. From 60 days before, every plan
# warns (the check below). To renew it, raise `duration` below and apply: Cloudflare counts the new time from that moment, both halves stay
# the same, and nothing has to be loaded. A new secret for it, after a leak say: README, "Family's server at the directory".

locals {
  # Access lets by a path and what is beneath it, and the more specific application wins over the host's. These are the addresses in
  # dolphin-labs apps/family/server/src/family (directory.ts, keys.ts), and services/identity/src/routes.ts has what each does.
  family_directory_server_paths = ["v1/family", "v1/keys/request"]
}

resource "cloudflare_zero_trust_access_service_token" "family_directory_server" {
  account_id = var.cloudflare_account_id
  name       = "family-stage-server-directory"
  duration   = "8760h"

  lifecycle {
    prevent_destroy = true
  }
}

check "family_directory_server_token_lasts" {
  assert {
    condition     = timecmp(plantimestamp(), timeadd(cloudflare_zero_trust_access_service_token.family_directory_server.expires_at, "-1440h")) < 0
    error_message = "The token with which Family's staging server reaches the directory ends within 60 days: raise its duration (family-directory-access.tf)."
  }
}

resource "cloudflare_zero_trust_access_policy" "family_directory_server" {
  account_id       = var.cloudflare_account_id
  name             = "Family staging identity: Family's own server"
  decision         = "non_identity"
  session_duration = "15m" # the server shows its token on every call, so nothing needs to outlast it

  include = [{
    service_token = {
      token_id = cloudflare_zero_trust_access_service_token.family_directory_server.id
    }
  }]
}

# The host's own policies again, so that whoever gets there today still does, and the server's token. Without this application these
# addresses are the host's, which doesn't know the token.
resource "cloudflare_zero_trust_access_application" "family_directory_server" {
  account_id       = var.cloudflare_account_id
  name             = "Family staging identity: what Family's own server calls"
  type             = "self_hosted"
  domain           = "${local.family_identity_stage_hostname}/${local.family_directory_server_paths[0]}"
  session_duration = "24h"

  destinations = [
    for path in local.family_directory_server_paths : { type = "public", uri = "${local.family_identity_stage_hostname}/${path}" }
  ]

  policies = [
    { id = cloudflare_zero_trust_access_policy.cc_games_allowed.id, precedence = 1 },
    { id = cloudflare_zero_trust_access_policy.cc_games_service.id, precedence = 2 },
    { id = cloudflare_zero_trust_access_policy.workers_stage_agents.id, precedence = 3 },
    { id = cloudflare_zero_trust_access_policy.family_identity_stage_check.id, precedence = 4 },
    { id = cloudflare_zero_trust_access_policy.family_directory_server.id, precedence = 5 },
  ]
  depends_on = [cloudflare_workers_custom_domain.family_identity_stage]
}

resource "aws_secretsmanager_secret" "family_directory_access" {
  name                    = "family-stage/directory-access"
  description             = "The Access token with which Family's staging server reaches the directory (JSON: FAMILY_DIRECTORY_ACCESS_ID, FAMILY_DIRECTORY_ACCESS_SECRET), written by family-directory-access.tf; loaded with scripts/family-directory-access.sh."
  recovery_window_in_days = 7
  tags                    = { Name = "family-stage/directory-access", Project = "family-stage" }
}

resource "aws_secretsmanager_secret_policy" "family_directory_access" {
  secret_arn = aws_secretsmanager_secret.family_directory_access.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]
      Resource  = aws_secretsmanager_secret.family_directory_access.arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
    }]
  })
  block_public_policy = true
}

resource "aws_secretsmanager_secret_version" "family_directory_access" {
  secret_id = aws_secretsmanager_secret.family_directory_access.id
  secret_string = jsonencode({
    FAMILY_DIRECTORY_ACCESS_ID     = cloudflare_zero_trust_access_service_token.family_directory_server.client_id
    FAMILY_DIRECTORY_ACCESS_SECRET = cloudflare_zero_trust_access_service_token.family_directory_server.client_secret
  })

  # Never in the container before it is closed to everyone but administration.
  depends_on = [aws_secretsmanager_secret_policy.family_directory_access]
}
