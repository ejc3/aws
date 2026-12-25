# Every week the newest nightly copy is restored in the backup account and thrown away (modules/family-weekly-restore; README.md, "Family production's
# weekly test restore"). OFF. It needs the store for the copies, the way of the program's image, and a copy younger than 30 hours.
locals {
  family_weekly_restore_enabled     = false
  family_weekly_restore_disk_gib    = 80   # twice the production database's cap (max_allocated_storage in dolphin-labs' family-prod): the copy is compressed, and leaves room for the images
  family_weekly_restore_empty_until = null # "YYYY-MM-DD" only while there is no household yet
}

module "family_weekly_restore" {
  count  = local.family_weekly_restore_enabled ? 1 : 0
  source = "./modules/family-weekly-restore"
  providers = {
    aws    = aws.family_backup
    github = github.dolphin_labs_ci
  }
  region              = local.family_primary_region
  account_id          = module.family_backup_account.account_id
  copies              = one(module.family_backup[*].recovery.dumps)
  alarm_topic_arn     = one(module.family_backup_alerts[*].ingress_topic_arn)
  release_environment = one(module.family_prod_dump_image[*].release_environment)
  github_oidc_arn     = one(aws_iam_openid_connect_provider.family_backup_github[*].arn)
  disk_gib            = local.family_weekly_restore_disk_gib
  empty_until         = local.family_weekly_restore_empty_until
}
