# The program of production's nightly copy follows each release (modules/family-dump-image; README.md, "Family production's nightly copy: its
# image"). OFF. It needs the release controls (runbook, step 5) and the store for the copies (step 6), and is of use once dolphin-labs' stack
# has the schedule (step 9).
locals {
  family_prod_dump_image_enabled = false
}

module "family_prod_dump_image" {
  count  = local.family_prod_dump_image_enabled ? 1 : 0
  source = "./modules/family-dump-image"
  providers = {
    aws       = aws.family_prod
    aws.stage = aws.family
    github    = github.dolphin_labs_ci
  }
  region             = local.family_primary_region
  account_id         = module.family_prod_account.account_id
  staging_account_id = module.family_account.account_id
  release            = one(module.family_prod_api_release[*].release)
  staging_oidc_arn   = aws_iam_openid_connect_provider.family_github.arn
  alarm_topic_arn    = one(module.family_prod_alerts[*].ingress_topic_arn)
  writer_role_arn    = one(module.family_backup[*].recovery.dumps.writer_role_arn)
}
