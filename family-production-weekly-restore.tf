# Every week the newest nightly copy is restored in the backup account and thrown away (modules/family-weekly-restore; README.md, "Family production's
# weekly test restore"). OFF. It needs the store for the copies, the program's image, and a copy younger than 30 hours.
locals {
  family_weekly_restore_enabled  = true
  family_weekly_restore_disk_gib = 80 # twice the production database's cap (max_allocated_storage in dolphin-labs' family-prod): the copy is compressed, and leaves room for the images
  # Until family_prod_dump_image_enabled: the image that production makes its copies with, as `dump.image_digest` in dolphin-labs' production
  # stack has it. Both change together, or a copy with a new table is one that the older program refuses.
  family_weekly_restore_image_digest = "sha256:79d1ed077658972f47d2e1661c502f76f10b1b5992cc53cae0cba85805ae649a"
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
  program = local.family_prod_dump_image_enabled ? null : {
    repository_arn = "arn:aws:ecr:${local.family_primary_region}:${module.family_prod_account.account_id}:repository/family-prod/dump"
    repository_url = "${module.family_prod_account.account_id}.dkr.ecr.${local.family_primary_region}.amazonaws.com/family-prod/dump"
    digest         = local.family_weekly_restore_image_digest
  }
  disk_gib = local.family_weekly_restore_disk_gib
}
