# family-stage-check-account.tf
#
# The one account Family's staging is checked with, signing in the way a person does (dolphin-labs-hq/dolphin-labs
# docs/family/PRODUCTION.md, "Staging's checking account"). Its address is at family-smoke.invalid, where nobody can receive
# mail, so its one code never changes and is never sent. dolphin-labs keeps it in one synthetic household and out of every
# other (apps/family/packages/family-schema/src/smoke.ts). Staging holds synthetic households only.
#
# The address is as much of the secret as the code. Both are made here, by Terraform, on the jumpbox, and are in no file, pull
# request, log or chat:
#   - family-stage/check, administration only: what README.md ("Family staging's checking account") pipes into the
#     Family account, where the staging API reads it, and into the script that makes its household;
#   - FAMILY_STAGE_CHECK_ADDRESS and FAMILY_STAGE_CHECK_CODE in dolphin-labs' `cloudflare-deploy` environment, which admits
#     `main` only. They are two secrets because GitHub masks a whole secret and not a part of one in a log. Both checks that sign in
#     run there (the web deploy's and the smoke test), and a job has one environment. Other deploys use that environment too,
#     and it holds the review address already (family-stage-check.tf).
#
# Nothing about the remote MCP server is here, and nothing gets an address.

resource "random_password" "family_stage_check_name" {
  length  = 32
  upper   = false
  special = false
}

resource "random_password" "family_stage_check_code" {
  length  = 8
  upper   = false
  lower   = false
  special = false
}

resource "random_password" "family_stage_check_teen_name" {
  length  = 32
  upper   = false
  special = false
}

resource "random_password" "family_stage_check_teen_code" {
  length  = 8
  upper   = false
  lower   = false
  special = false
}

locals {
  family_stage_check_address      = "check-${random_password.family_stage_check_name.result}@family-smoke.invalid"
  family_stage_check_code         = random_password.family_stage_check_code.result
  family_stage_check_teen_address = "teen-${random_password.family_stage_check_teen_name.result}@family-smoke.invalid"
  family_stage_check_teen_code    = random_password.family_stage_check_teen_code.result
}

resource "aws_secretsmanager_secret" "family_stage_check" {
  name                    = "family-stage/check"
  description             = "The accounts Family's staging is checked with (JSON: FAMILY_CHECK, parent and teen lines of address and code), written by family-stage-check-account.tf. README.md, Family staging's checking account."
  recovery_window_in_days = 7
  tags                    = { Name = "family-stage/check", Project = "family-stage" }
}

resource "aws_secretsmanager_secret_policy" "family_stage_check" {
  secret_arn = aws_secretsmanager_secret.family_stage_check.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]
      Resource  = aws_secretsmanager_secret.family_stage_check.arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
    }]
  })
  block_public_policy = true
}

resource "aws_secretsmanager_secret_version" "family_stage_check" {
  secret_id = aws_secretsmanager_secret.family_stage_check.id
  secret_string = jsonencode({
    FAMILY_CHECK = "${local.family_stage_check_address} ${local.family_stage_check_code}\n${local.family_stage_check_teen_address} ${local.family_stage_check_teen_code}"
  })

  # Never in the container before it is closed to everyone but administration.
  depends_on = [aws_secretsmanager_secret_policy.family_stage_check]
}

resource "github_actions_environment_secret" "family_stage_check_address" {
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = "FAMILY_STAGE_CHECK_ADDRESS"
  plaintext_value = local.family_stage_check_address

  # The environment only runs jobs from main; nothing goes in it before that rule holds.
  depends_on = [github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main]
}

resource "github_actions_environment_secret" "family_stage_check_code" {
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = "FAMILY_STAGE_CHECK_CODE"
  plaintext_value = local.family_stage_check_code

  # The environment only runs jobs from main; nothing goes in it before that rule holds.
  depends_on = [github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main]
}

resource "github_actions_environment_secret" "family_stage_check_teen_address" {
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = "FAMILY_STAGE_CHECK_TEEN_ADDRESS"
  plaintext_value = local.family_stage_check_teen_address

  # The environment only runs jobs from main; nothing goes in it before that rule holds.
  depends_on = [github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main]
}

resource "github_actions_environment_secret" "family_stage_check_teen_code" {
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = "FAMILY_STAGE_CHECK_TEEN_CODE"
  plaintext_value = local.family_stage_check_teen_code

  # The environment only runs jobs from main; nothing goes in it before that rule holds.
  depends_on = [github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main]
}
