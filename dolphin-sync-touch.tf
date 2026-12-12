# dolphin-sync-touch.tf: production's writers' secret for the Dolphin site's sync (dolphin-labs docs/SYNC.md, section 7.2;
# dolphin-labs #5536 step 3).
#
# The sync's writers outside the app Worker (the news, X and breaking functions and the override projector, all in the
# Dolphin account) tell production a log has moved with `POST https://gamesworthwatching.com/internal/sync/touch` and this
# value as a bearer. The Worker checks it against its own `SYNC_TOUCH_SECRET`. So one value goes to two places, both
# production's:
#   - dolphin-labs-prod, loaded by `scripts/workers-prod-secrets.sh dolphin-labs` (as the scorebook keys are);
#   - the Dolphin functions, which read this container by name (dolphin-labs-hq/dolphin-aws, `sync_touch_enabled`).
# Staging's value is its own (workers-stage/dolphin-labs) and is never this one.
#
# Nothing reads it until the site's PROD_SYNC switch is on: with the sync off every sync route is not found, the touch route
# included. Rotating: `terraform apply -replace=random_password.dolphin_sync_touch_prod`, then run the loader, then let the
# functions' next cold start read it (until then their touches are refused with 401 and the reconciler's cadence covers
# their logs).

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
