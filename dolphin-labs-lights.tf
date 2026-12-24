# dolphin-labs-lights.tf
#
# Lights moves from ejc3/constellation into dolphin-labs-hq/dolphin-labs (the owner, 2026-12-21: "Please do the move,
# make sure it's all working"): what its workflows there need, beside constellation's own copies. Every Worker, bucket,
# function, key and hostname stays exactly as it is; only who may deploy to them grows.
#
# Both repositories hold these during the cutover, so a problem in the new one is undone by turning the old workflow
# back on. Once dolphin-labs has deployed staging and production, published a hub release, uploaded a song and built for
# TestFlight, constellation's copies come out (constellation-stage-smoke.tf, constellation-lights-hub-release*.tf,
# constellation-lights-songs.tf, and the GitHub parts of lights-prod.tf and lights-receipts.tf).
#
#   cloudflare-deploy    (exists, dolphin-labs-ci-logs.tf, with the same Workers deploy token constellation uses): the
#                        site's staging and production smokes. LIGHTS_ names, because dolphin-labs' own staging token is
#                        already STAGE_ACCESS_CLIENT_ID there and must not reach Lights, nor Lights' reach dolphin-labs.
#   lights-hub-release   the hub's signing key and the release bucket's token.
#   lights-songs         the song bucket's token.
#   lights-receipts      the receipt parsers' deploy role (a role of its own, trusting only that workflow on main):
#                        staging's function and, while local.lights_prod_receipts_enabled, production's.
#   testflight-lights    the App Store Connect key's read role, as testflight-family and testflight-costume.
#
# Every environment admits main alone. GitHub stores can_admins_bypass = true for a private repository whatever is sent
# (dolphin-relay.tf); the branch policy is what holds.

locals {
  lights_dolphin_repo_sub = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842"
  lights_dolphin_workflow = "dolphin-labs-hq/dolphin-labs/.github/workflows"
  lights_dolphin_environments = toset([
    "lights-hub-release",
    "lights-songs",
    "lights-receipts",
    "testflight-lights",
  ])
  lights_testflight_variables = {
    LIGHTS_TESTFLIGHT_ROLE_ARN = aws_iam_role.dolphin_labs_lights_testflight.arn
    LIGHTS_BUNDLE_ID           = "dev.dolphinlabs.lights"
    # Staging until the owner's launch: config/lights-launch.json's "live" decides, and the script refuses production
    # before it.
    LIGHTS_SITE = "https://${local.lights_stage_hostname}/"
  }
}

resource "github_repository_environment" "dolphin_labs_lights" {
  provider          = github.dolphin_labs_ci
  for_each          = local.lights_dolphin_environments
  repository        = local.dolphin_labs_ci_repository
  environment       = each.key
  can_admins_bypass = true
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "dolphin_labs_lights_main" {
  provider       = github.dolphin_labs_ci
  for_each       = local.lights_dolphin_environments
  repository     = local.dolphin_labs_ci_repository
  environment    = github_repository_environment.dolphin_labs_lights[each.key].environment
  branch_pattern = "main"
}

# -------------------------------------------------------------------------------------------------------- the site
resource "github_actions_environment_secret" "dolphin_labs_lights_site" {
  for_each = {
    LIGHTS_STAGE_ACCESS_CLIENT_ID     = cloudflare_zero_trust_access_service_token.lights_stage_smoke.client_id
    LIGHTS_STAGE_ACCESS_CLIENT_SECRET = cloudflare_zero_trust_access_service_token.lights_stage_smoke.client_secret
    LIGHTS_PROD_ACCESS_CLIENT_ID      = cloudflare_zero_trust_access_service_token.lights_prod_smoke.client_id
    LIGHTS_PROD_ACCESS_CLIENT_SECRET  = cloudflare_zero_trust_access_service_token.lights_prod_smoke.client_secret
  }
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = each.key
  plaintext_value = each.value

  depends_on = [
    github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main,
    cloudflare_zero_trust_access_application.lights_stage_smoke,
  ]
}

# Not credentials: the pages the smokes walk (the account id is dolphin-labs' repository variable already).
resource "github_actions_environment_variable" "dolphin_labs_lights_site" {
  for_each = merge(
    {
      LIGHTS_STAGE_URL    = "https://${local.lights_stage_hostname}/"
      LIGHTS_PROD_ENABLED = "true"
    },
    local.lights_prod_bypass ? { LIGHTS_PROD_URL = "https://${local.lights_prod_hostname}/" } : {},
  )
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  variable_name = each.key
  value         = each.value

  # The deploy workflow may consume these flags as soon as GitHub publishes them.
  depends_on = [
    cloudflare_r2_bucket.lights_prod,
    cloudflare_r2_bucket_lifecycle.lights_prod_backups,
    aws_secretsmanager_secret_version.lights_prod,
    cloudflare_zero_trust_access_application.lights_prod_open_paths,
  ]
}

# --------------------------------------------------------------------------------------------------------- the hub
# The same signing key as constellation's (tls_private_key.lights_hub_release): a hub in the field takes only what it
# signed, so a new key here would strand every hub already built.
resource "github_actions_environment_secret" "dolphin_labs_lights_hub" {
  for_each = nonsensitive(toset(concat(["LIGHTS_HUB_SIGNING_KEY"], keys(local.lights_hub_releases_credentials))))

  provider    = github.dolphin_labs_ci
  repository  = local.dolphin_labs_ci_repository
  environment = github_repository_environment.dolphin_labs_lights["lights-hub-release"].environment
  secret_name = each.key
  plaintext_value = (each.key == "LIGHTS_HUB_SIGNING_KEY"
    ? tls_private_key.lights_hub_release.private_key_pem
    : local.lights_hub_releases_credentials[each.key]
  )

  depends_on = [github_repository_environment_deployment_policy.dolphin_labs_lights_main]
}

# Not credentials: repository variables, because pull requests build the hub too (with no environment).
resource "github_actions_variable" "dolphin_labs_lights_hub" {
  for_each = {
    LIGHTS_HUB_UPDATE_KEY_PEM = tls_private_key.lights_hub_release.public_key_pem
    LIGHTS_HUB_SITE           = "https://${local.lights_stage_hostname}/"
    LIGHTS_HUB_UPDATES        = "https://${local.lights_stage_hostname}/api/v1/hub/releases/"
  }
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  variable_name = each.key
  value         = each.value
}

# ------------------------------------------------------------------------------------------------------- the songs
resource "github_actions_environment_secret" "dolphin_labs_lights_songs" {
  for_each = nonsensitive(toset(keys(local.lights_songs_credentials)))

  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_lights["lights-songs"].environment
  secret_name     = each.key
  plaintext_value = local.lights_songs_credentials[each.key]

  depends_on = [github_repository_environment_deployment_policy.dolphin_labs_lights_main]
}

# ------------------------------------------------------------------------------------------------- receipts by email
# As aws_iam_role.lights_receipts_deploy (lights-receipts.tf), for the workflow in its new repository.
resource "aws_iam_role" "dolphin_labs_lights_receipts" {
  name                 = "dolphin-labs-lights-receipts"
  description          = "Assumed by dolphin-labs-hq/dolphin-labs lights-receipts.yml (main, environment lights-receipts) via GitHub OIDC: update the receipt parser's code"
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.github.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud"              = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub"              = "${local.lights_dolphin_repo_sub}:environment:lights-receipts"
          "token.actions.githubusercontent.com:ref"              = "refs/heads/main"
          "token.actions.githubusercontent.com:job_workflow_ref" = "${local.lights_dolphin_workflow}/lights-receipts.yml@refs/heads/main"
        }
      }
    }]
  })
  tags = { Name = "dolphin-labs-lights-receipts", Project = "dolphin-labs" }
}

resource "aws_iam_role_policy" "dolphin_labs_lights_receipts" {
  name = "deploy-receipts-parser"
  role = aws_iam_role.dolphin_labs_lights_receipts.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid    = "UpdateTheFunctionsCode"
      Effect = "Allow"
      # GetFunction and GetFunctionConfiguration to wait for the update and check the handler. No
      # UpdateFunctionConfiguration: it cannot be narrowed to the handler.
      Action   = ["lambda:UpdateFunctionCode", "lambda:GetFunction", "lambda:GetFunctionConfiguration"]
      Resource = concat([aws_lambda_function.lights_receipts.arn], aws_lambda_function.lights_receipts_prod[*].arn)
    }]
  })
}

resource "github_actions_environment_variable" "dolphin_labs_lights_receipts" {
  for_each = {
    LIGHTS_RECEIPTS_DEPLOY_ROLE_ARN = aws_iam_role.dolphin_labs_lights_receipts.arn
    LIGHTS_RECEIPTS_FUNCTION        = aws_lambda_function.lights_receipts.function_name
    LIGHTS_RECEIPTS_REGION          = var.aws_region
  }
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_lights["lights-receipts"].environment
  variable_name = each.key
  value         = each.value
}

# Production's parser (lights-receipts-prod.tf), updated by the same workflow and role. A name of its own, so a workflow
# that does not know it goes on updating staging's alone.
resource "github_actions_environment_variable" "dolphin_labs_lights_receipts_prod" {
  count         = local.lights_prod_receipts_enabled ? 1 : 0
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_lights["lights-receipts"].environment
  variable_name = "LIGHTS_RECEIPTS_FUNCTION_PROD"
  value         = aws_lambda_function.lights_receipts_prod[0].function_name

  # Published once the role may update it.
  depends_on = [aws_iam_role_policy.dolphin_labs_lights_receipts]
}

# ------------------------------------------------------------------------------------------------------- TestFlight
resource "aws_iam_role" "dolphin_labs_lights_testflight" {
  name                 = "dolphin-labs-lights-testflight"
  description          = "Assumed by dolphin-labs-hq/dolphin-labs testflight-lights.yml (main, environment testflight-lights) via GitHub OIDC: read the App Store Connect key"
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.github.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud"              = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub"              = "${local.lights_dolphin_repo_sub}:environment:testflight-lights"
          "token.actions.githubusercontent.com:ref"              = "refs/heads/main"
          "token.actions.githubusercontent.com:job_workflow_ref" = "${local.lights_dolphin_workflow}/testflight-lights.yml@refs/heads/main"
        }
      }
    }]
  })
  tags = { Name = "dolphin-labs-lights-testflight", Project = "dolphin-labs" }
}

resource "aws_iam_role_policy_attachment" "dolphin_labs_lights_testflight_read" {
  role       = aws_iam_role.dolphin_labs_lights_testflight.name
  policy_arn = aws_iam_policy.app_store_connect_read.arn
}

resource "github_actions_environment_variable" "dolphin_labs_lights_testflight" {
  for_each      = local.lights_testflight_variables
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_lights["testflight-lights"].environment
  variable_name = each.key
  value         = each.value
}

output "dolphin_labs_lights" {
  description = "Lights' environments in dolphin-labs-hq/dolphin-labs (names only, no credentials)"
  value = {
    environments = sort(tolist(local.lights_dolphin_environments))
    testflight   = local.lights_testflight_variables
  }
}
