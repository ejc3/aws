#!/usr/bin/env python3
"""lights-backups.tf: the Lights Worker's nightly backup bucket. A private R2 bucket, never destroyed, with no public
domain; a lifecycle that deletes at 31 days (kept 30 full days, gone inside the 30-day deletion promise plus a day of
lag), with a precondition for it; and an operator secret only administration can read or change."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "lights-backups.tf").read_text()
VISION = (ROOT / "lights-vision.tf").read_text()
PROD = (ROOT / "lights-prod.tf").read_text()


def code(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def block(kind, name, text=TF):
    m = re.search(r'^%s "%s" \{\n.*?^\}\n' % (re.escape(kind), re.escape(name)), code(text) + "\n", re.M | re.S)
    assert m, (kind, name)
    return m.group()


class BucketTests(unittest.TestCase):
    def test_private_and_never_destroyed(self):
        b = block('resource "cloudflare_r2_bucket"', "lights_backups")
        self.assertIn("prevent_destroy = true", b)
        self.assertIn('location      = "wnam"', b)
        self.assertRegex(TF, r'lights_backups_bucket\s+= "lights-backups"')
        self.assertIn("enabled     = false", block('resource "cloudflare_r2_managed_domain"', "lights_backups"))
        for kind in ("cloudflare_r2_custom_domain", "cloudflare_account_token"):
            self.assertNotIn('resource "%s"' % kind, TF)

    def test_expiry_is_30_to_31_days_and_checked(self):
        days = int(re.search(r"lights_backups_expire_days\s+= (\d+)", TF).group(1))
        self.assertTrue(30 <= days <= 31, days)
        life = block('resource "cloudflare_r2_bucket_lifecycle"', "lights_backups")
        self.assertIn("rules       = local.lights_backups_lifecycle_rules", life)
        rules = re.search(r"lights_backups_lifecycle_rules = \[\n(.*?)\n  \]", TF, re.S).group(1)
        self.assertIn('conditions = { prefix = "" }', rules)
        self.assertIn('max_age = local.lights_backups_expire_days * 24 * 3600', rules)
        self.assertEqual(rules.count("delete_objects_transition"), 1)
        self.assertIn("precondition {", life)
        self.assertIn("local.lights_backups_expire_days >= local.lights_backups_restore_days", life)
        self.assertEqual(int(re.search(r"lights_backups_restore_days\s+= (\d+)", TF).group(1)), 30)
        self.assertEqual(int(re.search(r"lights_backups_deletion_bound\s+= (\d+)", TF).group(1)), 30)
        self.assertTrue(23 + int(re.search(r"lights_backups_lifecycle_lag\s+= (\d+)", TF).group(1)) <= 30)


    def test_production_backups_expire_by_the_same_rules(self):
        life = block('resource "cloudflare_r2_bucket_lifecycle"', "lights_prod_backups", PROD)
        self.assertIn('bucket_name = cloudflare_r2_bucket.lights_prod["lights-backups-prod"].name', life)
        self.assertIn("rules       = local.lights_backups_lifecycle_rules", life)


class SecretTests(unittest.TestCase):
    def test_only_administration_reads_or_changes_it(self):
        self.assertIn('name                    = "lights/admin-secret"', block('resource "aws_secretsmanager_secret"', "lights_admin_secret"))
        pol = block('resource "aws_secretsmanager_secret_policy"', "lights_admin_secret")
        self.assertEqual(pol.count('Effect    = "Deny"'), 2)
        self.assertEqual(pol.count('ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals }'), 2)
        self.assertNotIn("Allow", pol)
        self.assertNotIn("nextjs_dev", pol)
        self.assertNotIn("dev_server", pol)

    def test_generated_never_written_in_git(self):
        self.assertIn("random_password", block('resource "random_password"', "lights_admin_secret"))
        self.assertIn("random_password.lights_admin_secret.result",
                      block('resource "aws_secretsmanager_secret_version"', "lights_admin_secret"))
        self.assertRegex(VISION, r"LIGHTS_ADMIN_SECRET\s+= random_password\.lights_admin_secret\.result")


if __name__ == "__main__":
    unittest.main(buffer=True)
