# family-directory-site.tf
#
# How Family's staging website gets through Access to the directory (family-identity-stage.tf): its Worker signs people in there
# (dolphin-labs-hq/dolphin-labs#9134), with a service token of its own, let in to the directory's addresses for the app and to no other. As
# family-directory-access.tf has it for Family's server; that file also says how such a token is renewed.
#
#   made here            the token, and workers-stage/family/terraform (administration only), which holds its two halves
#   by a script          scripts/workers-stage-secrets.sh family gives them to the Worker, beside the visitor key if there is one
#                        (README, "Family's website at the directory"). Until then nothing uses the token.

locals {
  # One place with all that is beneath it, and not each address: an address that is ever named in family-identity-stage.tf to answer
  # without the sign-in gets an application of its own, which wins there, and two may not have the same address.
  family_directory_site_path = "v1/app"
}

resource "cloudflare_zero_trust_access_service_token" "family_directory_site" {
  account_id = var.cloudflare_account_id
  name       = "family-stage-website-directory"
  duration   = "8760h"

  lifecycle {
    prevent_destroy = true
  }
}

check "family_directory_site_token_lasts" {
  assert {
    condition     = timecmp(plantimestamp(), timeadd(cloudflare_zero_trust_access_service_token.family_directory_site.expires_at, "-1440h")) < 0
    error_message = "The token with which Family's staging website reaches the directory ends within 60 days: raise its duration (family-directory-site.tf)."
  }
}

resource "cloudflare_zero_trust_access_policy" "family_directory_site" {
  account_id       = var.cloudflare_account_id
  name             = "Family staging identity: Family's website"
  decision         = "non_identity"
  session_duration = "15m" # the Worker shows its token on every call, so nothing needs to outlast it

  include = [{
    service_token = {
      token_id = cloudflare_zero_trust_access_service_token.family_directory_site.id
    }
  }]
}

# The host's own policies again, so that whoever gets there today still does, and the website's token.
resource "cloudflare_zero_trust_access_application" "family_directory_site" {
  account_id       = var.cloudflare_account_id
  name             = "Family staging identity: what the app and the website call"
  type             = "self_hosted"
  domain           = "${local.family_identity_stage_hostname}/${local.family_directory_site_path}"
  session_duration = "24h"

  destinations = [
    { type = "public", uri = "${local.family_identity_stage_hostname}/${local.family_directory_site_path}" },
  ]

  policies = [
    { id = cloudflare_zero_trust_access_policy.cc_games_allowed.id, precedence = 1 },
    { id = cloudflare_zero_trust_access_policy.cc_games_service.id, precedence = 2 },
    { id = cloudflare_zero_trust_access_policy.workers_stage_agents.id, precedence = 3 },
    { id = cloudflare_zero_trust_access_policy.family_identity_stage_check.id, precedence = 4 },
    { id = cloudflare_zero_trust_access_policy.family_directory_site.id, precedence = 5 },
  ]
  depends_on = [cloudflare_workers_custom_domain.family_identity_stage]
}

resource "aws_secretsmanager_secret" "family_directory_site" {
  name                    = "workers-stage/family/terraform"
  description             = "What Terraform makes for the family-stage Worker (JSON: FAMILY_DIRECTORY_ACCESS_ID, FAMILY_DIRECTORY_ACCESS_SECRET), written by family-directory-site.tf; load with scripts/workers-stage-secrets.sh family."
  recovery_window_in_days = 7
  tags                    = { Name = "workers-stage/family/terraform", Project = "workers-stage" }
}

resource "aws_secretsmanager_secret_policy" "family_directory_site" {
  secret_arn = aws_secretsmanager_secret.family_directory_site.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]
      Resource  = aws_secretsmanager_secret.family_directory_site.arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
    }]
  })
  block_public_policy = true
}

resource "aws_secretsmanager_secret_version" "family_directory_site" {
  secret_id = aws_secretsmanager_secret.family_directory_site.id
  secret_string = jsonencode({
    FAMILY_DIRECTORY_ACCESS_ID     = cloudflare_zero_trust_access_service_token.family_directory_site.client_id
    FAMILY_DIRECTORY_ACCESS_SECRET = cloudflare_zero_trust_access_service_token.family_directory_site.client_secret
  })

  # Never in the container before it is closed to everyone but administration.
  depends_on = [aws_secretsmanager_secret_policy.family_directory_site]
}
