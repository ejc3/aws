# dolphin-sync-config.tf: the keys that set the switches of the Dolphin site's sync, one for production and one for staging
# (dolphin-labs docs/SYNC.md, section 7.2; dolphin-labs #9449, #9601).
#
# `POST /internal/sync/config` turns a feed of the sync on or off for everybody. It took the same bearer as
# `POST /internal/sync/touch`, which every function that writes the site's data holds (dolphin-sync-touch.tf). So the
# switches have a key of their own, SYNC_CONFIG_SECRET, and the functions never get it. Each environment's goes to two places:
#
#   production   dolphin-labs-prod, loaded by `scripts/workers-prod-secrets.sh dolphin-labs` from dolphin-labs/sync-config;
#                dolphin-labs' "Sync production config" workflow, as PROD_SYNC_CONFIG_SECRET.
#   staging      dolphin-labs-stage, loaded by `scripts/workers-stage-secrets.sh dolphin-labs` from
#                workers-stage/dolphin-labs/terraform (dolphin-labs-stage-fantasy.tf writes that container);
#                dolphin-labs' "Sync staging config" workflow, as SYNC_CONFIG_SECRET.
#
# Both workflows run in dolphin-labs' `cloudflare-deploy` environment, which admits `main` only (dolphin-labs-ci-logs.tf). Its
# deploy token can already replace either Worker, so these let nobody do more.
#
# Order: apply, then both loaders after the site's own deploy has finished, then the dolphin-labs change that asks for this
# key. Until that change is live the Workers ignore it. Rotating: `terraform apply -replace=random_password.dolphin_sync_config`
# with `["production"]` or `["staging"]`, which rewrites the workflow's copy, then that environment's loader. In between
# no switch can be set.

locals {
  # The name of each environment's key in dolphin-labs' cloudflare-deploy environment. Two names, so that neither workflow can
  # send its key to the other's Worker.
  dolphin_sync_config_github_names = {
    production = "PROD_SYNC_CONFIG_SECRET"
    staging    = "SYNC_CONFIG_SECRET"
  }
}

resource "random_password" "dolphin_sync_config" {
  for_each = local.dolphin_sync_config_github_names
  length   = 48
  special  = false
}

resource "aws_secretsmanager_secret" "dolphin_sync_config_prod" {
  provider                = aws.dolphin
  name                    = "dolphin-labs/sync-config"
  description             = "Dolphin site production: the key that sets the sync's switches, JSON {SYNC_CONFIG_SECRET} (dolphin-sync-config.tf in ejc3/aws)"
  recovery_window_in_days = 7
}

# Administration of the Dolphin account only, whatever a function's role may read later.
resource "aws_secretsmanager_secret_policy" "dolphin_sync_config_prod" {
  provider            = aws.dolphin
  secret_arn          = aws_secretsmanager_secret.dolphin_sync_config_prod.arn
  block_public_policy = true
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]
      Resource  = "*"
      Condition = { ArnNotLike = { "aws:PrincipalArn" = local.dolphin_maps_moderation_admins } }
    }]
  })
}

resource "aws_secretsmanager_secret_version" "dolphin_sync_config_prod" {
  provider      = aws.dolphin
  secret_id     = aws_secretsmanager_secret.dolphin_sync_config_prod.id
  secret_string = jsonencode({ SYNC_CONFIG_SECRET = random_password.dolphin_sync_config["production"].result })

  # Never in the container before it is closed to everyone but administration.
  depends_on = [aws_secretsmanager_secret_policy.dolphin_sync_config_prod]
}

resource "github_actions_environment_secret" "dolphin_sync_config" {
  for_each        = local.dolphin_sync_config_github_names
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = each.value
  plaintext_value = random_password.dolphin_sync_config[each.key].result

  # The environment only runs jobs from main; nothing goes in it before that rule holds.
  depends_on = [github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main]
}
