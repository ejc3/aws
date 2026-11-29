#!/usr/bin/env python3
"""family-stage-check.tf: dolphin-labs' Family staging check gets an Access service token that only the exact
family-stage hostname admits, held as secrets of dolphin-labs' main-only `cloudflare-deploy` environment under names of
their own, with no copy elsewhere."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "family-stage-check.tf").read_text()
STAGE = (ROOT / "workers-stage.tf").read_text()
EVERYTHING = "\n".join(path.read_text() for path in sorted(ROOT.glob("*.tf")))
TOKEN = "cloudflare_zero_trust_access_service_token.family_stage_check"
POLICY = "cloudflare_zero_trust_access_policy.family_stage_check.id"
ENV = 'environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment'


def block(text, kind, name):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), text, re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


class AccessTests(unittest.TestCase):
    def test_a_service_token_of_its_own_admitted_by_a_non_identity_policy(self):
        block(TF, "cloudflare_zero_trust_access_service_token", "family_stage_check")
        policy = block(TF, "cloudflare_zero_trust_access_policy", "family_stage_check")
        self.assertIn('decision         = "non_identity"', policy)
        self.assertEqual(re.findall(r"token_id = (\S+)", policy), [TOKEN + ".id"])

    def test_only_the_exact_family_stage_hostname_admits_the_ci_token(self):
        app = block(TF, "cloudflare_zero_trust_access_application", "family_stage_check")
        self.assertIn("domain           = local.family_stage_hostname", app)
        self.assertRegex(TF, r'family_stage_hostname = "family-stage\.\$\{cloudflare_workers_subdomain\.cc_games\.subdomain\}\.workers\.dev"')
        self.assertNotRegex(app, r"\b(destinations|self_hosted_domains)\s*=")
        self.assertEqual(EVERYTHING.count(POLICY), 1)
        self.assertEqual(EVERYTHING.count(TOKEN + ".id"), 1)
        shared = block(STAGE, "cloudflare_zero_trust_access_application", "workers_stage")
        policy = r"id\s*=\s*(cloudflare_zero_trust_access_policy\.\w+\.id),?\s+precedence\s*=\s*(\d+)"
        self.assertNotIn(POLICY, shared)
        self.assertEqual(re.findall(policy, app), re.findall(policy, shared) + [(POLICY, "4")])
        self.assertIn('"family-stage"', STAGE)


class GitHubTests(unittest.TestCase):
    def test_both_halves_are_secrets_of_the_main_only_deploy_environment(self):
        for name, secret, value in (("family_stage_check_id", "FAMILY_STAGE_ACCESS_CLIENT_ID", "client_id"),
                                    ("family_stage_check_secret", "FAMILY_STAGE_ACCESS_CLIENT_SECRET", "client_secret")):
            sec = block(TF, "github_actions_environment_secret", name)
            self.assertIn("provider        = github.dolphin_labs_ci", sec)
            self.assertIn('repository      = local.dolphin_labs_ci_repository', sec)
            self.assertIn('secret_name     = "%s"' % secret, sec)
            self.assertIn(ENV, sec)
            reference = f"{TOKEN}.{value}"
            self.assertRegex(sec, rf"(?m)^  plaintext_value\s*= {re.escape(reference)}$")
            self.assertEqual(EVERYTHING.count(reference), 1)
            self.assertIn("depends_on = [cloudflare_zero_trust_access_application.family_stage_check]", sec)
        # The dolphin-labs-stage token keeps the environment's STAGE_ACCESS_* names; these never take them.
        self.assertNotRegex(TF, r'secret_name\s*= "STAGE_ACCESS_')

    def test_no_copy_for_a_dev_box(self):
        self.assertNotIn("aws_secretsmanager_secret", TF)
        self.assertNotIn("aws_iam", TF)
        self.assertNotIn("output", TF)


if __name__ == "__main__":
    unittest.main(buffer=True)
