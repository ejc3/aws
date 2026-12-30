#!/usr/bin/env python3
"""dolphin-labs-stage-check.tf: dolphin-labs' staging check gets an Access service token that only the canonical Dolphin Labs staging
hostname admits, held as secrets of the main-only `cloudflare-deploy` environment, with no copy elsewhere."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "dolphin-labs-stage-check.tf").read_text()
STAGE = (ROOT / "workers-stage.tf").read_text()
EVERYTHING = "\n".join(path.read_text() for path in sorted(ROOT.glob("*.tf")))


def block(text, kind, name):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), text, re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


class AccessTests(unittest.TestCase):
    def test_a_service_token_of_its_own_admitted_by_a_non_identity_policy(self):
        block(TF, "cloudflare_zero_trust_access_service_token", "dolphin_labs_stage_check")
        policy = block(TF, "cloudflare_zero_trust_access_policy", "dolphin_labs_stage_check")
        self.assertIn('decision         = "non_identity"', policy)
        self.assertEqual(re.findall(r"token_id = (\S+)", policy),
                         ["cloudflare_zero_trust_access_service_token.dolphin_labs_stage_check.id"])

    def test_only_the_exact_dolphin_labs_hostname_admits_the_ci_token(self):
        policy_id = "cloudflare_zero_trust_access_policy.dolphin_labs_stage_check.id"
        app = block(TF, "cloudflare_zero_trust_access_application", "dolphin_labs_stage_check")
        self.assertRegex(app, r'(?m)^  domain\s*= "dolphin-labs-stage\.cc-games\.workers\.dev"$')
        self.assertNotRegex(app, r'\b(destinations|self_hosted_domains)\s*=')
        # The same staging Worker on its dolphin-labs.dev hostname (dolphin-labs-stage-zone.tf, dolphin-labs#3501), and the
        # Worker ahead of it (dolphin-front-stage, dolphin-labs#13103), are the only other applications that admit the CI
        # token, with the same four policies; nothing else may name it.
        self.assertEqual(EVERYTHING.count(policy_id), 3)
        stage_zone = (ROOT / "dolphin-labs-stage-zone.tf").read_text()
        front = block(stage_zone, "cloudflare_zero_trust_access_application", "dolphin_front_stage")
        self.assertIn("domain           = local.dolphin_front_stage_hostname", front)
        self.assertNotRegex(front, r'\b(destinations|self_hosted_domains)\s*=')
        self.assertIn('dolphin_front_stage_hostname     = "gww-front-stage.dolphin-labs.dev"', stage_zone)
        front_sub = block(stage_zone, "cloudflare_workers_script_subdomain", "dolphin_front_stage")
        self.assertIn('script_name      = "dolphin-front-stage"', front_sub)
        self.assertIn("enabled          = false", front_sub)
        self.assertIn("previews_enabled = false", front_sub)
        self.assertIn("to = cloudflare_workers_script_subdomain.dolphin_front_stage", stage_zone)
        self.assertIn('id = "${var.cloudflare_account_id}/dolphin-front-stage"', stage_zone)
        domain = block(stage_zone, "cloudflare_workers_custom_domain", "dolphin_front_stage")
        self.assertIn("zone_id    = var.dolphin_zone_id", domain)
        self.assertIn("hostname   = local.dolphin_front_stage_hostname", domain)
        self.assertIn('service    = "dolphin-front-stage"', domain)
        self.assertIn("cloudflare_zero_trust_access_application.dolphin_front_stage", domain)
        self.assertIn("cloudflare_workers_script_subdomain.dolphin_front_stage", domain)
        zone = block(stage_zone, "cloudflare_zero_trust_access_application", "dolphin_labs_stage_zone")
        self.assertIn("domain           = local.dolphin_labs_stage_zone_hostname", zone)
        self.assertNotRegex(zone, r'\b(destinations|self_hosted_domains)\s*=')
        self.assertIn('dolphin_labs_stage_zone_hostname = "gww-stage.dolphin-labs.dev"', stage_zone)
        self.assertIn('service    = "dolphin-labs-stage"', stage_zone)
        self.assertEqual(EVERYTHING.count("cloudflare_zero_trust_access_service_token.dolphin_labs_stage_check.id"), 1)
        shared = block(STAGE, "cloudflare_zero_trust_access_application", "workers_stage")
        policy = r"id\s*=\s*(cloudflare_zero_trust_access_policy\.\w+\.id),?\s+precedence\s*=\s*(\d+)"
        self.assertNotIn(policy_id, shared)
        self.assertEqual(re.findall(policy, app), re.findall(policy, shared) + [(policy_id, "4")])
        self.assertEqual(re.findall(policy, zone), re.findall(policy, app))
        self.assertEqual(re.findall(policy, front), re.findall(policy, app))
        self.assertIn('for name in local.workers_stage_names', shared)
        self.assertIn('"dolphin-labs-stage"', STAGE)


class GitHubTests(unittest.TestCase):
    def test_both_halves_are_secrets_of_the_main_only_deploy_environment(self):
        for name, secret, value in (("dolphin_labs_stage_check_id", "STAGE_ACCESS_CLIENT_ID", "client_id"),
                                    ("dolphin_labs_stage_check_secret", "STAGE_ACCESS_CLIENT_SECRET", "client_secret")):
            sec = block(TF, "github_actions_environment_secret", name)
            self.assertIn("provider        = github.dolphin_labs_ci", sec)
            self.assertIn('secret_name     = "%s"' % secret, sec)
            self.assertIn("environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment", sec)
            reference = f"cloudflare_zero_trust_access_service_token.dolphin_labs_stage_check.{value}"
            self.assertRegex(sec, rf"(?m)^  plaintext_value\s*= {re.escape(reference)}$")
            self.assertEqual(EVERYTHING.count(reference), 1)
            self.assertIn("depends_on = [cloudflare_zero_trust_access_application.dolphin_labs_stage_check]", sec)

    def test_no_copy_for_a_dev_box(self):
        self.assertNotIn("aws_secretsmanager_secret", TF)
        self.assertNotIn("aws_iam", TF)
        self.assertNotIn("output", TF)


if __name__ == "__main__":
    unittest.main(buffer=True)
