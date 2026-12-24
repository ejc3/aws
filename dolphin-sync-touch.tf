# dolphin-sync-touch.tf: production's writers' secret for the Dolphin site's sync (dolphin-labs docs/SYNC.md, section 7.2;
# dolphin-labs #5536 step 3).
#
# The sync's writers outside the app Worker (the news, X and breaking functions and the override projector, all in the
# Dolphin account) tell production a log has moved with `POST https://gamesworthwatching.com/internal/sync/touch` and this
# value as a bearer. The Worker checks it against its own `SYNC_TOUCH_SECRET`. dolphin-labs' "Sync production config" workflow
# sends the same bearer to set one of the sync's switches (dolphin-labs #9601). So one value goes to three places, all
# production's:
#   - dolphin-labs-prod, loaded by `scripts/workers-prod-secrets.sh dolphin-labs` (as the scorebook keys are);
#   - the Dolphin functions, which read this container by name (dolphin-labs-hq/dolphin-aws, `sync_touch_enabled`);
#   - that workflow, as PROD_SYNC_TOUCH_SECRET in dolphin-labs' main-only `cloudflare-deploy` environment (below). The
#     environment's deploy token can already replace production's Worker, so this lets nobody do more.
# Staging's value is its own (workers-stage/dolphin-labs) and is never this one; its workflow gets it from
# scripts/dolphin-sync-stage-key.sh, under a name of its own.
#
# Rotating: `terraform apply -replace=random_password.dolphin_sync_touch_prod` (which rewrites the workflow's copy too), then
# run the loader, then let the functions' next cold start read it. Until the loader has run no switch can be set, and until
# the functions have the new value their touches are refused with 401 and the reconciler's cadence covers their logs.

resource "random_password" "dolphin_sync_touch_prod" {
  length  = 48
  special = false
}

resource "aws_secretsmanager_secret" "dolphin_sync_touch_prod" {
  provider                = aws.dolphin
  name                    = "dolphin-labs/sync-touch"
  description             = "Dolphin site production: the sync's writers' bearer, JSON {SYNC_TOUCH_SECRET} (dolphin-sync-touch.tf in ejc3/aws)"
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret_version" "dolphin_sync_touch_prod" {
  provider      = aws.dolphin
  secret_id     = aws_secretsmanager_secret.dolphin_sync_touch_prod.id
  secret_string = jsonencode({ SYNC_TOUCH_SECRET = random_password.dolphin_sync_touch_prod.result })
}

resource "github_actions_environment_secret" "dolphin_sync_touch_prod" {
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = "PROD_SYNC_TOUCH_SECRET"
  plaintext_value = random_password.dolphin_sync_touch_prod.result

  # The environment only runs jobs from main; nothing goes in it before that rule holds.
  depends_on = [github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main]
}
