# lights-backups.tf
#
# The Lights site's nightly backup (ejc3/constellation docs/LIGHTS.md, "Backups" and "Restore steps"). Each night, per
# account, between 02:00 and 05:59 UTC, the Lights Worker (lights-stage, apps/lights-web) dumps the SQLite of each of the
# account's houses' and the account's Durable Objects, plus its receipts and tracking records, into the private R2 bucket
# lights-backups (this file), bound to the Worker as BACKUPS. Not in it: photos of gear (their own versioned S3 archive,
# lights-gear-photos.tf) and raw receipt mail (lights-receipts, lights-receipts.tf).
#
# R2 has no object versioning, so the days are the versions: the Worker writes each day's backup under its own key
#   backups/<account key>/<YYYY-MM-DD>/...
# and never overwrites an earlier day. A lifecycle rule deletes every object 31 days after it was created:
#   - a backup is never deleted inside 30 days, so the operator can restore any of the last 30 days;
#   - no copy outlives about a month, which is the bound for the privacy policy's "deleted within 30 days, backups
#     included": 30 days plus a day of lifecycle lag (R2 runs a rule about once a day, as S3 does for the gear-photo
#     archive).
# Delete My Data also removes an account's backups itself, on day 23 of the request (the app's undo window ends), so
# the lifecycle is the backstop, not the normal path.
#
# Access: the Worker's binding only. No public bucket domain, no custom domain, and no R2 token here (the Workers deploy
# token binds a bucket by name, as lights-receipts and lights-gear-photos are bound; neither has a grant of its own).
# The restore route is the Worker's /api/admin/..., guarded by LIGHTS_ADMIN_SECRET below, which only administration reads.
#
# The operator secret: lights/admin-secret in us-west-1, a random string Terraform generates (never in git; it is in
# state, as the other Workers' keys are). Its secret policy admits administration only: not the dev boxes' development
# role, not member containers. The same value goes into workers-stage/lights/terraform as LIGHTS_ADMIN_SECRET
# (lights-vision.tf), so scripts/workers-stage-secrets.sh lights puts it on the Worker, which refuses the backup and
# restore routes without it.
#   Rotate: terraform apply -replace='random_password.lights_admin_secret', then scripts/workers-stage-secrets.sh lights,
#   after a deploy has finished.
locals {
  lights_backups_bucket = "lights-backups"

  # A backup is kept 30 full days and deleted at 31; see the comment above.
  lights_backups_restore_days   = 30
  lights_backups_expire_days    = 31
  lights_backups_deletion_bound = 30
  lights_backups_lifecycle_lag  = 1
  lights_backups_account_delete = 23 # Delete My Data removes an account's backups itself on this day of the request

  # Staging's and production's (lights-prod.tf, lights-backups-prod) alike.
  lights_backups_lifecycle_rules = [
    {
      id         = "backups-expire-after-31-days"
      enabled    = true
      conditions = { prefix = "" }
      delete_objects_transition = {
        condition = { type = "Age", max_age = local.lights_backups_expire_days * 24 * 3600 }
      }
      abort_multipart_uploads_transition = {
        condition = { type = "Age", max_age = 7 * 24 * 3600 }
      }
    },
  ]
}

resource "cloudflare_r2_bucket" "lights_backups" {
  account_id    = var.cloudflare_account_id
  name          = local.lights_backups_bucket
  location      = "wnam"
  storage_class = "Standard"

  # People's data; never destroyed by a plan.
  lifecycle {
    prevent_destroy = true
  }
}

# No public bucket domain: the Worker's binding is the only way in.
resource "cloudflare_r2_managed_domain" "lights_backups" {
  account_id  = var.cloudflare_account_id
  bucket_name = cloudflare_r2_bucket.lights_backups.name
  enabled     = false
}

# R2's default abort-multipart rule is kept, as a managed lifecycle replaces it (lights-receipts.tf).
resource "cloudflare_r2_bucket_lifecycle" "lights_backups" {
  account_id  = var.cloudflare_account_id
  bucket_name = cloudflare_r2_bucket.lights_backups.name
  rules       = local.lights_backups_lifecycle_rules

  lifecycle {
    # The restore window is 30 days, so nothing goes earlier; the deletion promise is 30 days, so nothing stays
    # longer than that plus a day of lifecycle lag.
    precondition {
      condition = (
        local.lights_backups_expire_days >= local.lights_backups_restore_days &&
        local.lights_backups_expire_days <= local.lights_backups_deletion_bound + local.lights_backups_lifecycle_lag
      )
      error_message = "lights-backups must expire objects at 30 to 31 days: a 30-day restore window, and the 30-day deletion promise plus a day of lifecycle lag (lights-backups.tf)."
    }
    # Delete My Data removes an account's backups on day 23, well inside the bound even with the lifecycle as backstop.
    precondition {
      condition     = local.lights_backups_account_delete + local.lights_backups_lifecycle_lag <= local.lights_backups_deletion_bound
      error_message = "A deletion request's own backup removal (day 23) plus lifecycle lag must be at most 30 days (lights-backups.tf)."
    }
  }
}

# ------------------------------------------------------------------------------------------------ the operator secret
resource "random_password" "lights_admin_secret" {
  length  = 48
  special = false
}

resource "aws_secretsmanager_secret" "lights_admin_secret" {
  name                    = "lights/admin-secret"
  description             = "Lights backup and restore routes: the operator's secret (Worker secret LIGHTS_ADMIN_SECRET); generated by Terraform, never in git."
  recovery_window_in_days = 7
  tags                    = { Name = "lights/admin-secret", Project = "constellation" }
}

resource "aws_secretsmanager_secret_version" "lights_admin_secret" {
  secret_id     = aws_secretsmanager_secret.lights_admin_secret.id
  secret_string = random_password.lights_admin_secret.result
}

# Administration only, for read and write: the dev boxes' development role is refused, as every member container is.
resource "aws_secretsmanager_secret_policy" "lights_admin_secret" {
  secret_arn          = aws_secretsmanager_secret.lights_admin_secret.arn
  block_public_policy = true
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "OnlyAdministrationCanRead"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]
        Resource  = "*"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
      },
      {
        Sid       = "OnlyAdministrationCanChange"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["secretsmanager:PutSecretValue", "secretsmanager:UpdateSecret", "secretsmanager:UpdateSecretVersionStage", "secretsmanager:DeleteSecret"]
        Resource  = "*"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
      },
    ]
  })
}

output "lights_backups" {
  description = "Where Lights keeps its nightly backups: the R2 bucket (bound as BACKUPS), the days kept and deleted at, and the operator secret's name."
  value = {
    bucket       = cloudflare_r2_bucket.lights_backups.name
    keep_days    = local.lights_backups_restore_days
    expire_days  = local.lights_backups_expire_days
    admin_secret = aws_secretsmanager_secret.lights_admin_secret.name
  }
}
