# family-stage-files.tf
#
# Family's staging website: the scripts and styles of its releases, in one private place that every version of the site
# can reach (dolphin-labs-hq/dolphin-labs#8006).
#
# Why: Cloudflare gives each Worker version only its own files, and for a while after a deploy it answers from the old
# and the new version in turn (seen for 40 seconds on 2026-12-23). A page of one version that asks the other one for its
# script gets none and stays blank. With this bucket the Worker looks there when it does not have a file itself.
# https://developers.cloudflare.com/workers/versions-and-deployments/version-skew/
#
#   family-stage-files      R2 bucket in this Cloudflare account, the account of the Worker family-stage, which binds it
#                           as FILES (dolphin-labs apps/family/web/wrangler.jsonc) and only reads. Private: no r2.dev
#                           address and no custom domain. It holds the site's built files, about 3 MB a release: the
#                           same bytes the site hands to everybody who may open it, and nothing of a household.
#
#   FAMILY_FILES_R2_*       The bucket's S3 key pair, for the release (.github/workflows/family-deploy-web.yml), which
#                           writes a release's files before it deploys. Secrets of dolphin-labs' main-only
#                           `cloudflare-deploy` environment (dolphin-labs-ci-logs.tf). As dolphin-labs-media.tf: the key
#                           id is the token's id, the secret the SHA-256 of its value.
#   FAMILY_FILES_SIGNING_KEY  The release signs each file with this (Ed25519, PKCS#8), in the same environment. The Worker
#                           has the public half and serves nothing from the bucket that it did not sign. So writing to
#                           the bucket alone (another credential of this account with R2 rights) puts no script into a
#                           page.
#   FAMILY_FILES_PUBLIC_KEY   The public half, a variable there: the deploy hands it to the Worker.
#
# The token reads and writes objects in this one bucket and reaches no other. Reading is needed to compare: a name that
# is there is never written again, and the same name with other contents stops the release.
#
# No expiry rule here, on purpose: R2 counts an object's age from its upload, so a rule would also take the files of a
# version that is still live after a quiet month. The release removes what is older than 30 days and belongs neither to
# the live version nor to the one before it.
#
# Staging only. Production gets a bucket, a token and a signing key of its own, in its own file; none of these is shared.
#
# ROTATE the token: terraform apply -replace=cloudflare_account_token.family_stage_files_r2
# ROTATE the signing key: terraform apply -replace=tls_private_key.family_stage_files. The files signed before are then
# refused until the next release signs its own; a page open since before that shows its "didn't load" notice.

resource "cloudflare_r2_bucket" "family_stage_files" {
  account_id = var.cloudflare_account_id
  name       = "family-stage-files"
  location   = "wnam"
}

resource "cloudflare_r2_managed_domain" "family_stage_files" {
  account_id  = var.cloudflare_account_id
  bucket_name = cloudflare_r2_bucket.family_stage_files.name
  enabled     = false
}

resource "cloudflare_account_token" "family_stage_files_r2" {
  provider   = cloudflare.token_minter
  account_id = var.cloudflare_account_id
  name       = "family-stage-files-r2"
  policies = [{
    effect            = "allow"
    permission_groups = [{ id = local.r2_bucket_item_read }, { id = local.r2_bucket_item_write }] # dolphin-labs-podcasts.tf
    resources = jsonencode({
      "com.cloudflare.edge.r2.bucket.${var.cloudflare_account_id}_default_${cloudflare_r2_bucket.family_stage_files.name}" = "*"
    })
  }]
}

resource "tls_private_key" "family_stage_files" {
  algorithm = "ED25519"
}

resource "github_actions_environment_secret" "family_stage_files" {
  for_each = {
    FAMILY_FILES_R2_ACCESS_KEY_ID     = cloudflare_account_token.family_stage_files_r2.id
    FAMILY_FILES_R2_SECRET_ACCESS_KEY = sha256(cloudflare_account_token.family_stage_files_r2.value)
    FAMILY_FILES_SIGNING_KEY          = tls_private_key.family_stage_files.private_key_pem_pkcs8
  }
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = each.key
  plaintext_value = each.value
}

resource "github_actions_environment_variable" "family_stage_files_public_key" {
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  variable_name = "FAMILY_FILES_PUBLIC_KEY"
  value         = trimspace(tls_private_key.family_stage_files.public_key_pem)
}
