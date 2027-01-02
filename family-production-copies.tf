# Where a copy of Family's database may be, and for how long (dolphin-labs docs/family/PRODUCTION.md, "What can still hold a
# person's name, and until when"). Each copy holds what people have since deleted.

# No snapshot leaves its account or its Region, in either account. Region copies of the running database are RDS's own
# automated backups (family-production-backup.tf), which end by themselves after 7 days. In the production account a copy inside the
# primary Region keeps its first date, and family-prod-snapshot-expiry sees it there. Nothing looks in the backup account,
# so no snapshot is taken there at all (below), a final one included.
resource "aws_organizations_policy" "family_snapshots_stay" {
  name        = "family-snapshots-stay"
  description = "Family production and backup accounts: no database snapshot is shared, exported, or copied to another Region or to AWS Backup, and there are no clusters."
  type        = "SERVICE_CONTROL_POLICY"
  content = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "NoSnapshotSharedExportedOrVaulted"
        Effect = "Deny"
        Action = [
          "backup:CopyIntoBackupVault",
          "backup:CreateBackupPlan",
          "backup:CreateBackupSelection",
          "backup:StartBackupJob",
          "backup:StartCopyJob",
          "rds:ModifyDBClusterSnapshotAttribute",
          "rds:ModifyDBSnapshotAttribute",
          "rds:StartExportTask",
        ]
        Resource = "*"
      },
      {
        # Family's database is an instance. A cluster restored from it would take snapshots that nothing here looks for.
        Sid    = "NoDatabaseClusters"
        Effect = "Deny"
        Action = [
          "rds:CopyDBClusterSnapshot",
          "rds:CreateDBCluster",
          "rds:CreateDBClusterSnapshot",
          "rds:RestoreDBCluster*",
        ]
        Resource = "*"
      },
      {
        # The call goes to the Region that the copy would be in.
        Sid       = "NoSnapshotCopiedToAnotherRegion"
        Effect    = "Deny"
        Action    = "rds:CopyDBSnapshot"
        Resource  = "*"
        Condition = { StringNotEquals = { "aws:RequestedRegion" = local.family_primary_region } }
      },
    ]
  })
}

resource "aws_organizations_policy_attachment" "family_snapshots_stay" {
  for_each = {
    production = module.family_prod_account.account_id
    backup     = module.family_backup_account.account_id
  }
  policy_id = aws_organizations_policy.family_snapshots_stay.id
  target_id = each.value
}

resource "aws_organizations_policy" "family_backup_takes_no_snapshot" {
  name        = "family-backup-takes-no-snapshot"
  description = "Family backup account: a restore drill's database is deleted, never snapshotted or backed up to another Region. Its source is the dump."
  type        = "SERVICE_CONTROL_POLICY"
  content = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "NoDatabaseSnapshot"
      Effect   = "Deny"
      Action   = ["rds:CopyDBSnapshot", "rds:CreateDBSnapshot", "rds:StartDBInstanceAutomatedBackupsReplication"]
      Resource = "*"
    }]
  })
}

resource "aws_organizations_policy_attachment" "family_backup_takes_no_snapshot" {
  policy_id = aws_organizations_policy.family_backup_takes_no_snapshot.id
  target_id = module.family_backup_account.account_id
}

# A restore drill names its database family-scratch-<date> and deletes it at the end. These delete it a day after it was
# made if the drill did not. They come with each account's alarms, which is before either holds anyone's data.
module "family_prod_scratch_expiry" {
  count           = var.family_prod_alerts_enabled ? 1 : 0
  source          = "./modules/family-scratch-expiry"
  providers       = { aws = aws.family_prod }
  account_id      = module.family_prod_account.account_id
  regions         = [local.family_primary_region, local.family_recovery_region]
  production      = { (local.family_primary_region) = var.family_prod_database }
  alarm_topic_arn = one(module.family_prod_alerts[*].ingress_topic_arn)
}

module "family_backup_scratch_expiry" {
  count           = var.family_backup_alerts_enabled ? 1 : 0
  source          = "./modules/family-scratch-expiry"
  providers       = { aws = aws.family_backup }
  account_id      = module.family_backup_account.account_id
  regions         = [local.family_primary_region, local.family_recovery_region]
  alarm_topic_arn = one(module.family_backup_alerts[*].ingress_topic_arn)
}
