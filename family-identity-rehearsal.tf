# family-identity-rehearsal.tf
#
# The address of a second key directory for Family, on which a whole restore is tried: dolphin-labs' Worker `family-identity-rehearsal`
# (services/identity, `env.rehearsal`; docs/family/KEY-RESTORE.md, "The rehearsal on staging"). It holds made-up people only, and it goes
# afterwards. Nothing here is staging's: its own address, sign-in token, signing keys and secrets. Its AWS side, with the date by which all of
# it is to be gone and the daily reminder, is family-rehearsal.tf's.
#
#   - https://family-identity-rehearsal.dolphin-labs.dev, all of it behind Access: the owner, and one service token of its own. Our agents'
#     token (workers-stage.tf) isn't let in: more is open there than on staging.
#   - The two documents with no sign-in that AWS reads, as on staging: public keys and URLs only.
#
# OFF. The order is in README.md, "Family's rehearsal directory": the Worker exists first (dolphin-labs' first deploy), then this, then its secrets,
# then its AWS side. At the end its AWS side goes first, then the Worker (scripts/family-identity-rehearsal.mjs delete), then this is switched off.
locals {
  family_identity_rehearsal = {
    enabled = false
    # The Worker's name and the address: the script and dolphin-labs have both as they stand here.
    worker   = "family-identity-rehearsal"
    hostname = "family-identity-rehearsal.dolphin-labs.dev"
  }
  family_identity_rehearsal_on = local.family_identity_rehearsal.enabled ? 1 : 0
  family_identity_rehearsal_public_paths = [
    "aws-federation/.well-known/jwks.json",
    "aws-federation/.well-known/openid-configuration",
  ]
}

resource "cloudflare_zero_trust_access_service_token" "family_identity_rehearsal" {
  count      = local.family_identity_rehearsal_on
  account_id = var.cloudflare_account_id
  name       = "dolphin-labs-family-identity-rehearsal"
  # 41 days: longer than the rehearsal, and over by itself if somebody forgets it
  duration = "1000h"
}

resource "cloudflare_zero_trust_access_policy" "family_identity_rehearsal" {
  count            = local.family_identity_rehearsal_on
  account_id       = var.cloudflare_account_id
  name             = "Family rehearsal identity check"
  decision         = "non_identity"
  session_duration = "24h"

  include = [{
    service_token = {
      token_id = cloudflare_zero_trust_access_service_token.family_identity_rehearsal[0].id
    }
  }]
}

resource "cloudflare_zero_trust_access_application" "family_identity_rehearsal_host" {
  count            = local.family_identity_rehearsal_on
  account_id       = var.cloudflare_account_id
  name             = "Family rehearsal identity (protected host)"
  type             = "self_hosted"
  domain           = local.family_identity_rehearsal.hostname
  session_duration = "24h"

  destinations = [
    { type = "public", uri = local.family_identity_rehearsal.hostname },
  ]

  # Declared here, never left out: an application with no policy attached lets every request through.
  policies = [
    { id = cloudflare_zero_trust_access_policy.cc_games_allowed.id, precedence = 1 },
    { id = cloudflare_zero_trust_access_policy.family_identity_rehearsal[0].id, precedence = 2 },
  ]
}

# The Worker's own URLs, workers.dev and previews, held off, as staging's are. The script is dolphin-labs'.
resource "cloudflare_workers_script_subdomain" "family_identity_rehearsal" {
  count            = local.family_identity_rehearsal_on
  account_id       = var.cloudflare_account_id
  script_name      = local.family_identity_rehearsal.worker
  enabled          = false
  previews_enabled = false
}

resource "cloudflare_workers_custom_domain" "family_identity_rehearsal" {
  count      = local.family_identity_rehearsal_on
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.family_identity_rehearsal.hostname
  service    = local.family_identity_rehearsal.worker
  # Protected, and with no other address, before it is routed.
  depends_on = [
    cloudflare_zero_trust_access_application.family_identity_rehearsal_host,
    cloudflare_workers_script_subdomain.family_identity_rehearsal,
  ]
}

resource "cloudflare_zero_trust_access_policy" "family_identity_rehearsal_federation" {
  count      = local.family_identity_rehearsal_on
  account_id = var.cloudflare_account_id
  name       = "Family rehearsal identity: AWS federation documents (public)"
  decision   = "bypass"

  include = [{
    everyone = {}
  }]
}

resource "cloudflare_zero_trust_access_application" "family_identity_rehearsal_federation" {
  count      = local.family_identity_rehearsal_on
  account_id = var.cloudflare_account_id
  name       = "Family rehearsal identity: AWS federation documents (public)"
  type       = "self_hosted"
  domain     = "${local.family_identity_rehearsal.hostname}/${local.family_identity_rehearsal_public_paths[0]}"

  destinations = [
    for path in local.family_identity_rehearsal_public_paths : { type = "public", uri = "${local.family_identity_rehearsal.hostname}/${path}" }
  ]

  policies = [
    { id = cloudflare_zero_trust_access_policy.family_identity_rehearsal_federation[0].id, precedence = 1 },
  ]
  # The rest of the host is behind Access before any of it is not.
  depends_on = [cloudflare_workers_custom_domain.family_identity_rehearsal]
}

# What the Worker holds, and the signing keys that lie ready for the restores: one for each, since a used one is never used again.
# scripts/family-identity-rehearsal.mjs makes and loads them. No waiting time when it is deleted: it opens nothing but made-up households.
resource "aws_secretsmanager_secret" "family_identity_rehearsal" {
  count                   = local.family_identity_rehearsal_on
  name                    = "family-rehearsal/identity"
  description             = "The secrets of the Worker family-identity-rehearsal (made-up people; scripts/family-identity-rehearsal.mjs)"
  recovery_window_in_days = 0
  tags                    = { Name = "family-rehearsal/identity", Managed = "terraform" }
}

# What dolphin-labs' program needs that fills the directory and compares afterwards: the four made-up accounts, the made-up key with which it
# plays Family's part, and a test key for the rehearsal. In Family's staging account, where that repository's workflows sign in; one workflow on main reads it, and nobody else.
resource "aws_secretsmanager_secret" "family_identity_rehearsal_fill" {
  provider                = aws.family
  count                   = local.family_identity_rehearsal_on
  name                    = "family-rehearsal/fill"
  description             = "The made-up accounts and Family's made-up key of the rehearsal (read by dolphin-labs' family-identity-rehearsal.yml)"
  recovery_window_in_days = 0
  tags                    = { Name = "family-rehearsal/fill", Managed = "terraform" }
}

resource "github_repository_environment" "family_identity_rehearsal" {
  provider          = github.dolphin_labs_ci
  count             = local.family_identity_rehearsal_on
  repository        = local.dolphin_labs_ci_repository
  environment       = "family-identity-rehearsal"
  can_admins_bypass = true # as family-stage-github.tf: the branch policy is what holds
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "family_identity_rehearsal_main" {
  provider       = github.dolphin_labs_ci
  count          = local.family_identity_rehearsal_on
  repository     = local.dolphin_labs_ci_repository
  environment    = github_repository_environment.family_identity_rehearsal[0].environment
  branch_pattern = "main"
}

resource "aws_iam_role" "family_identity_rehearsal_fill" {
  provider             = aws.family
  count                = local.family_identity_rehearsal_on
  name                 = "family-stage-rehearsal-fill"
  description          = "dolphin-labs-hq/dolphin-labs family-identity-rehearsal.yml (main): reads the rehearsal's made-up accounts and key."
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.family_github.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud"              = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub"              = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:family-identity-rehearsal"
          "token.actions.githubusercontent.com:ref"              = "refs/heads/main"
          "token.actions.githubusercontent.com:job_workflow_ref" = "dolphin-labs-hq/dolphin-labs/.github/workflows/family-identity-rehearsal.yml@refs/heads/main"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "family_identity_rehearsal_fill" {
  provider = aws.family
  count    = local.family_identity_rehearsal_on
  name     = "read-one-secret"
  role     = aws_iam_role.family_identity_rehearsal_fill[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "secretsmanager:GetSecretValue"
      Resource = aws_secretsmanager_secret.family_identity_rehearsal_fill[0].arn
    }]
  })
}

resource "github_actions_environment_variable" "family_identity_rehearsal_role" {
  provider      = github.dolphin_labs_ci
  count         = local.family_identity_rehearsal_on
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.family_identity_rehearsal[0].environment
  variable_name = "FAMILY_IDENTITY_REHEARSAL_ROLE_ARN"
  value         = aws_iam_role.family_identity_rehearsal_fill[0].arn
}

# Its address and the token that opens it, for both of the workflow's environments: the deploy looks at the service from outside, and the
# filling goes there as people do. The address is set last: it turns the check from "the hostname is not open" into the whole check.
locals {
  family_identity_rehearsal_environments = local.family_identity_rehearsal.enabled ? {
    deploy = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
    fill   = github_repository_environment.family_identity_rehearsal[0].environment
  } : {}
}

resource "github_actions_environment_secret" "family_identity_rehearsal_id" {
  provider        = github.dolphin_labs_ci
  for_each        = local.family_identity_rehearsal_environments
  repository      = local.dolphin_labs_ci_repository
  environment     = each.value
  secret_name     = "FAMILY_IDENTITY_REHEARSAL_ACCESS_CLIENT_ID"
  plaintext_value = cloudflare_zero_trust_access_service_token.family_identity_rehearsal[0].client_id
}

resource "github_actions_environment_secret" "family_identity_rehearsal_secret" {
  provider        = github.dolphin_labs_ci
  for_each        = local.family_identity_rehearsal_environments
  repository      = local.dolphin_labs_ci_repository
  environment     = each.value
  secret_name     = "FAMILY_IDENTITY_REHEARSAL_ACCESS_CLIENT_SECRET"
  plaintext_value = cloudflare_zero_trust_access_service_token.family_identity_rehearsal[0].client_secret
}

resource "github_actions_environment_variable" "family_identity_rehearsal_url" {
  provider      = github.dolphin_labs_ci
  for_each      = local.family_identity_rehearsal_environments
  repository    = local.dolphin_labs_ci_repository
  environment   = each.value
  variable_name = "FAMILY_IDENTITY_REHEARSAL_URL"
  value         = "https://${local.family_identity_rehearsal.hostname}"

  depends_on = [
    cloudflare_zero_trust_access_application.family_identity_rehearsal_federation,
    github_actions_environment_secret.family_identity_rehearsal_id,
    github_actions_environment_secret.family_identity_rehearsal_secret,
  ]
}
