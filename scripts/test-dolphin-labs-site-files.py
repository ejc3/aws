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
        for tf in ROOT.glob("*.tf"):
            for m in re.finditer(r'^resource "(cloudflare_r2_custom_domain|cloudflare_r2_bucket_cors)" .*?^\}', tf.read_text(), re.M | re.S):
                self.assertNotRegex(m.group(0), r"dolphin.labs.site.files", tf.name)

        lock = block("cloudflare_r2_bucket_lock")
        self.assertIn("bucket_name = cloudflare_r2_bucket.dolphin_labs_site_files.name", lock)
        self.assertRegex(lock, r"enabled\s+= true")
        self.assertRegex(lock, r'prefix\s+= ""')
        self.assertIn('type = "Age", max_age_seconds = 30 * 24 * 3600', lock)

        lc = block("cloudflare_r2_bucket_lifecycle")
        self.assertIn("bucket_name = cloudflare_r2_bucket.dolphin_labs_site_files.name", lc)
        self.assertRegex(lc, r"enabled\s+= true")
        self.assertRegex(lc, r'conditions\s+= \{ prefix = "" \}')
        self.assertIn('type = "Age", max_age = 31 * 24 * 3600', lc)
        self.assertIn("abort_multipart_uploads_transition", lc)
        self.assertIn('type = "Age", max_age = 7 * 24 * 3600', lc)

    def test_token_reads_and_writes_objects_in_this_bucket_only(self):
        tok = block("cloudflare_account_token", NAME + "_r2")
        self.assertIn("provider   = cloudflare.token_minter", tok)
        self.assertEqual(re.findall(r'effect\s+= "([^"]+)"', tok), ["allow"])
        self.assertEqual(re.findall(r"\{ id = local\.([a-z0-9_]+) \}", tok), ["r2_bucket_item_read", "r2_bucket_item_write"])
        self.assertEqual(
            re.findall(r'"(com\.cloudflare\.[^"]+)" = "\*"', tok),
            ["com.cloudflare.edge.r2.bucket.${var.cloudflare_account_id}_default_${cloudflare_r2_bucket.dolphin_labs_site_files.name}"],
        )

    def test_secrets_go_only_to_the_main_only_deploy_environment(self):
        self.assertIn('algorithm = "ED25519"', block("tls_private_key"))
        sec = block("github_actions_environment_secret")
        self.assertEqual(
            sorted(re.findall(r"^    ([A-Z0-9_]+) ", sec, re.M)),
            ["SITE_FILES_R2_ACCESS_KEY_ID", "SITE_FILES_R2_SECRET_ACCESS_KEY", "SITE_FILES_SIGNING_KEY"],
        )
        self.assertIn("provider        = github.dolphin_labs_ci", sec)
        self.assertIn("repository      = local.dolphin_labs_ci_repository", sec)
        self.assertIn("environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment", sec)
        self.assertIn("github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main", sec)

        var = block("github_actions_environment_variable", NAME + "_public_key")
        self.assertIn("provider      = github.dolphin_labs_ci", var)
        self.assertIn("repository    = local.dolphin_labs_ci_repository", var)
        self.assertIn("environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment", var)
        self.assertIn('variable_name = "SITE_FILES_PUBLIC_KEY"', var)
        self.assertIn("public_key_pem", var)
        self.assertIn("github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main", var)

        self.assertEqual(CODE.count("dolphin_labs_site_files_r2.value"), 1)
        self.assertEqual(CODE.count("private_key_pem"), 1)
        self.assertNotIn("output ", CODE)
        for tf in ROOT.glob("*.tf"):
            if tf.name != "dolphin-labs-site-files.tf":
                self.assertNotIn("tls_private_key." + NAME, tf.read_text(), tf.name)


if __name__ == "__main__":
    unittest.main(buffer=True)
