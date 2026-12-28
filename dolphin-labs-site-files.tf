# dolphin-labs-site-files.tf
#
# The sports site's built scripts and styles, release by release, in one private bucket that every version of the site can
# reach (dolphin-labs-hq/dolphin-labs#5851; web/site-files.mjs and web/scripts/site-files.mjs there). A page of one
# version asks another for scripts it does not have: for a while after a deploy, and for as long as a page stays open.
#
# What each grant can do:
#   dolphin_labs_site_files_r2   an R2 token that reads and writes objects in this one bucket. No other bucket, no bucket
#                                settings (so not the lock or the expiry rule below), no Workers. The lock refuses its
#                                changes and deletes of an object for 30 days.
#   SITE_FILES_SIGNING_KEY       an Ed25519 key, made here and used nowhere else. The site's Worker serves an object of
#                                this bucket only when this key signed its path, its bytes and the environment (staging
#                                or production). So it decides what script this bucket can put on the public site.
#   Both are secrets of dolphin-labs' main-only `cloudflare-deploy` environment. That environment's Workers deploy token
#   can replace the site's Worker itself, and can bind any bucket of the account to a Worker: the signature, not the
#   bucket token's scope, keeps a planted script out. The token's value and the private key are also in Terraform's state.
#
# Cost a month, estimated from R2's list prices at about 43 releases a day, each to staging and production (measured over
# 87 hours to 2026-12-28), 150 files and 9.5 MB a release: about 400,000 class A operations ($1.80), 420,000 class B
# ($0.15) and at most 25 GB kept ($0.38): under $2.50 with no free allowance, less with it.
#
# To take it back: delete the two github_actions_environment_* resources and the token from this file and apply. The next
# release builds and deploys the site without the bucket, as before it. The bucket can be emptied and removed once the
# lock has lapsed, 30 days after the last write. Rotate with -replace on the token or the key: files signed by an old key
# are then refused, and a page that needs one loads itself again.
#
# Both environments share the bucket: each signs for its own purpose, so one's files are nothing to the other. There is an
# expiry rule, unlike family-stage-files.tf, in place of a clean-up by the release: the site is released many times a
# day, so a file the current build still has is written again by the next release after the rule takes it.

resource "cloudflare_r2_bucket" "dolphin_labs_site_files" {
  account_id = var.cloudflare_account_id
  name       = "dolphin-labs-site-files"
  location   = "wnam"
}

resource "cloudflare_r2_managed_domain" "dolphin_labs_site_files" {
  account_id  = var.cloudflare_account_id
  bucket_name = cloudflare_r2_bucket.dolphin_labs_site_files.name
  enabled     = false
}

resource "cloudflare_r2_bucket_lock" "dolphin_labs_site_files" {
  account_id  = var.cloudflare_account_id
  bucket_name = cloudflare_r2_bucket.dolphin_labs_site_files.name
  rules = [{
    id        = "keep-as-written-30-days"
    enabled   = true
    prefix    = ""
    condition = { type = "Age", max_age_seconds = 30 * 24 * 3600 }
  }]
}

resource "cloudflare_r2_bucket_lifecycle" "dolphin_labs_site_files" {
  account_id  = var.cloudflare_account_id
  bucket_name = cloudflare_r2_bucket.dolphin_labs_site_files.name
  rules = [{
    id         = "expire-after-31-days"
    enabled    = true
    conditions = { prefix = "" }
    delete_objects_transition = {
      condition = { type = "Age", max_age = 31 * 24 * 3600 }
    }
    # R2's default rule for a new bucket, which a managed lifecycle would otherwise remove.
    abort_multipart_uploads_transition = {
      condition = { type = "Age", max_age = 7 * 24 * 3600 }
    }
  }]
}

resource "cloudflare_account_token" "dolphin_labs_site_files_r2" {
  provider   = cloudflare.token_minter
  account_id = var.cloudflare_account_id
  name       = "dolphin-labs-site-files-r2"
  policies = [{
    effect            = "allow"
    permission_groups = [{ id = local.r2_bucket_item_read }, { id = local.r2_bucket_item_write }]
    resources = jsonencode({
      "com.cloudflare.edge.r2.bucket.${var.cloudflare_account_id}_default_${cloudflare_r2_bucket.dolphin_labs_site_files.name}" = "*"
    })
  }]
}

resource "tls_private_key" "dolphin_labs_site_files" {
  algorithm = "ED25519"
}

resource "github_actions_environment_secret" "dolphin_labs_site_files" {
  for_each = {
    SITE_FILES_R2_ACCESS_KEY_ID     = cloudflare_account_token.dolphin_labs_site_files_r2.id
    SITE_FILES_R2_SECRET_ACCESS_KEY = sha256(cloudflare_account_token.dolphin_labs_site_files_r2.value)
    SITE_FILES_SIGNING_KEY          = tls_private_key.dolphin_labs_site_files.private_key_pem_pkcs8
  }
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = each.key
  plaintext_value = each.value
  depends_on      = [github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main]
}

resource "github_actions_environment_variable" "dolphin_labs_site_files_public_key" {
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  variable_name = "SITE_FILES_PUBLIC_KEY"
  value         = trimspace(tls_private_key.dolphin_labs_site_files.public_key_pem)
  depends_on    = [github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main]
}
