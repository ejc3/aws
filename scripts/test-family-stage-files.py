#!/usr/bin/env python3
"""family-stage-files.tf: a private R2 bucket for the staging website's built files, a token that reaches that bucket's
objects and nothing else, and its key pair and signing key only in the main-only deploy environment."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "family-stage-files.tf").read_text()
CODE = "\n".join(l for l in TF.splitlines() if not l.lstrip().startswith("#"))


def block(kind, name):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), CODE, re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


class FilesTests(unittest.TestCase):
    def test_bucket_has_no_public_address(self):
        self.assertIn("enabled     = false", block("cloudflare_r2_managed_domain", "family_stage_files"))
        # Nor from another file: no custom domain and no CORS rule names this bucket anywhere.
        for tf in ROOT.glob("*.tf"):
            for m in re.finditer(r'^resource "(cloudflare_r2_custom_domain|cloudflare_r2_bucket_cors)" .*?^\}', tf.read_text(), re.M | re.S):
                self.assertNotRegex(m.group(0), r"family.stage.files", tf.name)

    def test_nothing_is_changed_or_deleted_for_30_days(self):
        lock = block("cloudflare_r2_bucket_lock", "family_stage_files")
        self.assertIn("bucket_name = cloudflare_r2_bucket.family_stage_files.name", lock)
        self.assertRegex(lock, r"enabled\s+= true")
        self.assertRegex(lock, r'prefix\s+= ""')
        self.assertIn('type = "Age", max_age_seconds = 30 * 24 * 3600', lock)

    def test_no_expiry_rule_that_would_take_a_live_versions_files(self):
        self.assertNotIn("cloudflare_r2_bucket_lifecycle", CODE)

    def test_token_reads_and_writes_objects_in_this_bucket_only(self):
        tok = block("cloudflare_account_token", "family_stage_files_r2")
        self.assertEqual(re.findall(r"\{ id = local\.([a-z0-9_]+) \}", tok), ["r2_bucket_item_read", "r2_bucket_item_write"])
        self.assertEqual(
            re.findall(r'"(com\.cloudflare\.[^"]+)" = "\*"', tok),
            ["com.cloudflare.edge.r2.bucket.${var.cloudflare_account_id}_default_${cloudflare_r2_bucket.family_stage_files.name}"],
        )

    def test_secrets_go_only_to_the_main_only_deploy_environment(self):
        sec = block("github_actions_environment_secret", "family_stage_files")
        self.assertEqual(
            sorted(re.findall(r"^    ([A-Z0-9_]+) ", sec, re.M)),
            ["FAMILY_FILES_R2_ACCESS_KEY_ID", "FAMILY_FILES_R2_SECRET_ACCESS_KEY", "FAMILY_FILES_SIGNING_KEY"],
        )
        self.assertIn("environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment", sec)
        # The token's value and the private key are used there and nowhere else; the variable is the public half.
        self.assertEqual(CODE.count("family_stage_files_r2.value"), 1)
        self.assertEqual(CODE.count("private_key_pem"), 1)
        self.assertIn("public_key_pem", block("github_actions_environment_variable", "family_stage_files_public_key"))
        self.assertNotIn("output ", CODE)

    def test_the_signing_key_is_used_in_this_file_only(self):
        for tf in ROOT.glob("*.tf"):
            if tf.name != "family-stage-files.tf":
                self.assertNotIn("tls_private_key.family_stage_files", tf.read_text(), tf.name)


if __name__ == "__main__":
    unittest.main(buffer=True)
