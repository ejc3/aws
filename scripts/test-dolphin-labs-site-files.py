#!/usr/bin/env python3
"""dolphin-labs-site-files.tf: a private R2 bucket for the sports site's built files, a token that reaches that bucket's
objects and nothing else, and its key pair and signing key only in the main-only deploy environment."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CODE = "\n".join(l for l in (ROOT / "dolphin-labs-site-files.tf").read_text().splitlines() if not l.lstrip().startswith("#"))
NAME = "dolphin_labs_site_files"


def block(kind, name=NAME):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), CODE, re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


class FilesTests(unittest.TestCase):
    def test_private_kept_30_days_then_expired(self):
        self.assertIn("enabled     = false", block("cloudflare_r2_managed_domain"))
        self.assertIn('type = "Age", max_age_seconds = 30 * 24 * 3600', block("cloudflare_r2_bucket_lock"))
        self.assertIn('type = "Age", max_age = 31 * 24 * 3600', block("cloudflare_r2_bucket_lifecycle"))

    def test_token_reads_and_writes_objects_in_this_bucket_only(self):
        tok = block("cloudflare_account_token", NAME + "_r2")
        self.assertEqual(re.findall(r"\{ id = local\.([a-z0-9_]+) \}", tok), ["r2_bucket_item_read", "r2_bucket_item_write"])
        self.assertEqual(
            re.findall(r'"(com\.cloudflare\.[^"]+)" = "\*"', tok),
            ["com.cloudflare.edge.r2.bucket.${var.cloudflare_account_id}_default_${cloudflare_r2_bucket.dolphin_labs_site_files.name}"],
        )

    def test_secrets_go_only_to_the_main_only_deploy_environment(self):
        sec = block("github_actions_environment_secret")
        self.assertEqual(
            sorted(re.findall(r"^    ([A-Z0-9_]+) ", sec, re.M)),
            ["SITE_FILES_R2_ACCESS_KEY_ID", "SITE_FILES_R2_SECRET_ACCESS_KEY", "SITE_FILES_SIGNING_KEY"],
        )
        self.assertIn("environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment", sec)
        self.assertEqual(CODE.count("dolphin_labs_site_files_r2.value"), 1)
        self.assertEqual(CODE.count("private_key_pem"), 1)
        self.assertNotIn("output ", CODE)
        for tf in ROOT.glob("*.tf"):
            if tf.name != "dolphin-labs-site-files.tf":
                self.assertNotIn("tls_private_key." + NAME, tf.read_text(), tf.name)


if __name__ == "__main__":
    unittest.main()
