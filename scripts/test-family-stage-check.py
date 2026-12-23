#!/usr/bin/env python3
"""family-stage-check.tf: dolphin-labs' Family staging check gets an Access service token that only the exact
family-stage hostname admits, held as secrets of dolphin-labs' main-only `cloudflare-deploy` environment under names of
their own, and in `family-stage-check`, also main-only, with no copy elsewhere."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "family-stage-check.tf").read_text()
STAGE = (ROOT / "workers-stage.tf").read_text()
FAMILY = (ROOT / "family-account.tf").read_text()
PEOPLE = (ROOT / "people.tf").read_text()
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

    def test_the_api_pointer_uses_the_exact_hostname_audience(self):
        self.assertRegex(FAMILY, r"(?m)^\s+site_access_aud\s*= cloudflare_zero_trust_access_application\.family_stage_check\.aud$")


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
            self.assertEqual(EVERYTHING.count(reference), 2)  # here, and in family-stage-check (below)
            self.assertIn("depends_on = [cloudflare_zero_trust_access_application.family_stage_check]", sec)
        # The dolphin-labs-stage token keeps the environment's STAGE_ACCESS_* names; these never take them.
        self.assertNotRegex(TF, r'secret_name\s*= "STAGE_ACCESS_')

    def test_the_stage_sync_origin_is_the_same_as_testflight(self):
        var = block(TF, "github_actions_environment_variable", "family_stage_sync_url")
        self.assertIn('variable_name = "FAMILY_STAGE_SYNC_URL"', var)
        self.assertIn("value         = local.family_stage_url", var)
        self.assertIn("github_repository_environment.dolphin_labs_cloudflare_deploy.environment", var)

    def test_the_two_calling_jobs_get_the_address_and_the_token_in_an_environment_with_nothing_else(self):
        var = block(TF, "github_actions_environment_variable", "family_stage_web_url")
        self.assertIn('variable_name = "FAMILY_STAGE_WEB_URL"', var)
        self.assertIn('value         = "https://${local.family_stage_hostname}"', var)  # the host the token opens, and no path
        secret = block(TF, "github_actions_environment_secret", "family_stage_web_check")
        self.assertEqual(re.findall(r'(\w+)\s+= "(id|secret)"', secret), [("FAMILY_STAGE_ACCESS_CLIENT_ID", "id"), ("FAMILY_STAGE_ACCESS_CLIENT_SECRET", "secret")])
        self.assertIn('each.value == "id" ? cloudflare_zero_trust_access_service_token.family_stage_check.client_id : cloudflare_zero_trust_access_service_token.family_stage_check.client_secret', secret)
        self.assertIn("github_repository_environment_deployment_policy.family_stage_web_check_main", secret)
        self.assertIn('branch_pattern = "main"', block(TF, "github_repository_environment_deployment_policy", "family_stage_web_check_main"))
        self.assertIn("custom_branch_policies = true", block(TF, "github_repository_environment", "family_stage_web_check"))
        everything = "\n".join(p.read_text() for p in ROOT.glob("*.tf"))
        self.assertEqual(everything.count("= github_repository_environment.family_stage_web_check.environment"), 3)

    def test_only_the_deploy_environment_receives_the_private_fixture(self):
        source_policy = block(PEOPLE, "aws_secretsmanager_secret_policy", "people")
        self.assertIn('Action    = "secretsmanager:GetSecretValue"', source_policy)
        self.assertIn('Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }', source_policy)
        self.assertRegex(TF, r"try\(local\.people\.family_stage_smoke, null\)")
        for kind, resource, field, name in (
            ("secret", "family_stage_smoke_email", "secret_name", "FAMILY_STAGE_REVIEW_EMAIL"),
            ("variable", "family_stage_smoke_household", "variable_name", "FAMILY_STAGE_SMOKE_HOUSEHOLD"),
        ):
            setting = block(TF, f"github_actions_environment_{kind}", resource)
            self.assertRegex(setting, r"provider\s*= github\.dolphin_labs_ci")
            self.assertRegex(setting, r"repository\s*= local\.dolphin_labs_ci_repository")
            self.assertRegex(setting, r"environment\s*= github_repository_environment\.dolphin_labs_cloudflare_deploy\.environment")
            self.assertRegex(setting, rf'{field}\s*= "{name}"')
            self.assertRegex(setting, r"count\s*= local\.family_stage_smoke == null \? 0 : 1")
            self.assertEqual(EVERYTHING.count(f'"{name}"'), 1)
        email = block(TF, "github_actions_environment_secret", "family_stage_smoke_email")
        self.assertIn('value       = try(local.family_stage_smoke.review_email, "")', email)
        household = block(TF, "github_actions_environment_variable", "family_stage_smoke_household")
        self.assertIn('value         = try(local.family_stage_smoke.household_id, "")', household)
        self.assertIn("local.family_stage_smoke.household_id == tostring(local.family_stage_smoke.household_id)", household)

    def test_no_copy_for_a_dev_box(self):
        self.assertNotIn("aws_secretsmanager_secret", TF)
        self.assertNotIn("aws_iam", TF)
        self.assertNotIn("output", TF)


if __name__ == "__main__":
    unittest.main(buffer=True)
