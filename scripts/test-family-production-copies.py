#!/usr/bin/env python3
"""Where a copy of Family's database may go (family-production-copies.tf): the organization policy's text, offline.

Run from the repo root:  python3 -S -B scripts/test-family-production-copies.py
"""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
COPIES = (ROOT / "family-production-copies.tf").read_text()
POLICY = re.search(r'resource "aws_organizations_policy" "family_snapshots_stay" \{\n(.*?)^\}', COPIES, re.M | re.S)[1]


def statement(sid):
    return re.search(r'Sid\s+= "' + sid + r'"\n(.*?)^      \},?$', POLICY, re.M | re.S)[1]


class CopyTests(unittest.TestCase):
    def test_no_snapshot_is_shared_exported_or_vaulted_by_anyone(self):
        body = statement("NoSnapshotSharedExportedOrVaulted")
        for action in ("rds:ModifyDBSnapshotAttribute", "rds:StartExportTask", "backup:StartBackupJob", "backup:CreateBackupPlan"):
            self.assertIn(f'"{action}"', body)
        self.assertRegex(body, r'Effect\s+= "Deny"')
        self.assertRegex(body, r'Resource\s+= "\*"')
        self.assertNotIn("Condition", body)

    def test_a_snapshot_is_copied_only_inside_the_primary_region(self):
        body = statement("NoSnapshotCopiedToAnotherRegion")
        self.assertRegex(body, r'Effect\s+= "Deny"')
        self.assertIn('"rds:CopyDBSnapshot"', body)
        self.assertRegex(body, r'StringNotEquals = \{ "aws:RequestedRegion" = local\.family_primary_region \}')

    def test_there_are_no_clusters_whose_snapshots_nothing_would_end(self):
        body = statement("NoDatabaseClusters")
        self.assertEqual(set(re.findall(r'"(rds:[^"]+)"', body)),
                         {"rds:CopyDBClusterSnapshot", "rds:CreateDBCluster", "rds:CreateDBClusterSnapshot", "rds:RestoreDBCluster*"})
        self.assertNotIn("Condition", body)

    def test_it_is_on_both_accounts(self):
        attached = re.search(r'"aws_organizations_policy_attachment" "family_snapshots_stay" \{(.*?)^\}', COPIES, re.M | re.S)[1]
        for account in ("module.family_prod_account.account_id", "module.family_backup_account.account_id"):
            self.assertIn(account, attached)

    def test_the_backup_account_takes_none(self):
        policy = re.search(r'"aws_organizations_policy" "family_backup_takes_no_snapshot" \{(.*?)^\}', COPIES, re.M | re.S)[1]
        self.assertRegex(policy, r'Effect\s+= "Deny"')
        denied = set(re.search(r'Action\s+= \[(.*?)\]', policy)[1].replace('"', "").split(", "))
        self.assertEqual(denied, {"rds:CreateDBSnapshot", "rds:CopyDBSnapshot", "rds:StartDBInstanceAutomatedBackupsReplication"})
        self.assertNotIn("Condition", policy)
        attached = re.search(r'"aws_organizations_policy_attachment" "family_backup_takes_no_snapshot" \{(.*?)^\}', COPIES, re.M | re.S)[1]
        self.assertIn("module.family_backup_account.account_id", attached)

    def test_production_is_known_in_its_own_region_only(self):
        self.assertRegex(COPIES, r'production\s+= \{ \(local\.family_primary_region\) = var\.family_prod_database \}')
        names = (ROOT / "family-database-names.tf").read_text()
        self.assertIn('default = "family-prod"', " ".join(names.split()))
        self.assertIn('regex("^family-prod(-r[0-9]{8}-[0-9]{4})?$"', names)

    def test_each_accounts_drill_databases_end_wherever_its_alarms_are_on(self):
        for account in ("prod", "backup"):
            call = re.search(rf'module "family_{account}_scratch_expiry" \{{(.*?)^\}}', COPIES, re.M | re.S)[1]
            self.assertRegex(call, rf"count\s+= var\.family_{account}_alerts_enabled \? 1 : 0")
            self.assertRegex(call, r"regions\s+= \[local\.family_primary_region, local\.family_recovery_region\]")


if __name__ == "__main__":
    unittest.main(buffer=True)
