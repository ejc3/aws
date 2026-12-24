#!/usr/bin/env python3
"""dolphin-labs-lights.tf: what Lights' workflows get in dolphin-labs-hq/dolphin-labs. Every credential sits in an
environment that admits main alone, the smoke tokens under names of Lights' own, the hub's key is the one the hubs in
the field already trust, and each AWS role trusts one workflow file, on main, in one environment."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "dolphin-labs-lights.tf").read_text()
CI = (ROOT / "dolphin-labs-ci-logs.tf").read_text()
REPO = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842"


def block(text, kind, name):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), text, re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


class Environments(unittest.TestCase):
    def test_every_new_environment_admits_main_alone(self):
        env = block(TF, "github_repository_environment", "dolphin_labs_lights")
        policy = block(TF, "github_repository_environment_deployment_policy", "dolphin_labs_lights_main")
        for b in (env, policy):
            self.assertIn("for_each", b)
            self.assertIn("local.lights_dolphin_environments", b)
            self.assertIn("provider", b)
            self.assertIn("github.dolphin_labs_ci", b)
        self.assertIn("custom_branch_policies = true", env)
        self.assertEqual(re.findall(r'branch_pattern\s*=\s*"([^"]+)"', TF), ["main"])

    def test_every_secret_is_an_environment_secret_never_a_repository_one(self):
        self.assertNotIn('resource "github_actions_secret"', TF)
        secrets = re.findall(r'^resource "github_actions_environment_secret" "(\w+)"', TF, re.M)
        self.assertEqual(secrets, ["dolphin_labs_lights_site", "dolphin_labs_lights_hub", "dolphin_labs_lights_songs"])
        want = {
            "dolphin_labs_lights_site": "github_repository_environment.dolphin_labs_cloudflare_deploy.environment",
            "dolphin_labs_lights_hub": 'github_repository_environment.dolphin_labs_lights["lights-hub-release"].environment',
            "dolphin_labs_lights_songs": 'github_repository_environment.dolphin_labs_lights["lights-songs"].environment',
        }
        for name, env in want.items():
            self.assertRegex(block(TF, "github_actions_environment_secret", name), r"environment\s*= " + re.escape(env))
        # The one environment this file does not make: main only as well.
        self.assertIn('branch_pattern = "main"', block(CI, "github_repository_environment_deployment_policy", "dolphin_labs_cloudflare_deploy_main"))

    def test_the_smoke_tokens_have_names_of_their_own(self):
        site = block(TF, "github_actions_environment_secret", "dolphin_labs_lights_site")
        names = re.findall(r"^    (\w+)\s+= cloudflare_zero_trust_access_service_token\.(\w+)\.(\w+)$", site, re.M)
        self.assertEqual(names, [
            ("LIGHTS_STAGE_ACCESS_CLIENT_ID", "lights_stage_smoke", "client_id"),
            ("LIGHTS_STAGE_ACCESS_CLIENT_SECRET", "lights_stage_smoke", "client_secret"),
            ("LIGHTS_PROD_ACCESS_CLIENT_ID", "lights_prod_smoke", "client_id"),
            ("LIGHTS_PROD_ACCESS_CLIENT_SECRET", "lights_prod_smoke", "client_secret"),
        ])

    def test_the_hub_keeps_its_one_key(self):
        # A hub installs only what the key it was built with signed: a second key strands every hub in the field.
        self.assertNotIn('resource "tls_private_key"', TF)
        self.assertIn("tls_private_key.lights_hub_release.private_key_pem", block(TF, "github_actions_environment_secret", "dolphin_labs_lights_hub"))
        public = block(TF, "github_actions_variable", "dolphin_labs_lights_hub")
        self.assertIn("tls_private_key.lights_hub_release.public_key_pem", public)
        self.assertNotIn("private_key_pem", public)

    def test_site_readiness_waits_for_production_storage_settings_and_access(self):
        site = block(TF, "github_actions_environment_variable", "dolphin_labs_lights_site")
        dependencies = re.search(r"depends_on\s*=\s*\[([^\]]*)\]", site)
        self.assertIsNotNone(dependencies)
        self.assertTrue({
            "cloudflare_r2_bucket.lights_prod",
            "cloudflare_r2_bucket_lifecycle.lights_prod_backups",
            "aws_secretsmanager_secret_version.lights_prod",
            "cloudflare_zero_trust_access_application.lights_prod_open_paths",
        }.issubset(item.strip() for item in dependencies.group(1).split(",")))


class Roles(unittest.TestCase):
    def test_each_role_trusts_one_workflow_on_main_in_one_environment(self):
        for role, env, workflow in (("dolphin_labs_lights_receipts", "lights-receipts", "lights-receipts.yml"),
                                    ("dolphin_labs_lights_testflight", "testflight-lights", "testflight-lights.yml")):
            b = block(TF, "aws_iam_role", role)
            self.assertIn("StringEquals", b)
            self.assertNotIn("StringLike", b)
            self.assertIn(':sub"              = "${local.lights_dolphin_repo_sub}:environment:%s"' % env, b)
            self.assertIn(':ref"              = "refs/heads/main"', b)
            self.assertIn(':job_workflow_ref" = "${local.lights_dolphin_workflow}/%s@refs/heads/main"' % workflow, b)
        self.assertIn(f'lights_dolphin_repo_sub = "{REPO}"', TF)

    def test_the_receipts_role_updates_the_two_parsers_code_and_nothing_else(self):
        b = block(TF, "aws_iam_role_policy", "dolphin_labs_lights_receipts")
        self.assertIn('["lambda:UpdateFunctionCode", "lambda:GetFunction", "lambda:GetFunctionConfiguration"]', b)
        self.assertIn("Resource = concat([aws_lambda_function.lights_receipts.arn], aws_lambda_function.lights_receipts_prod[*].arn)", b)
        self.assertEqual(TF.count('resource "aws_iam_role_policy"'), 1)

    def test_the_testflight_role_reads_the_app_store_connect_key_alone(self):
        self.assertIn("aws_iam_policy.app_store_connect_read.arn", block(TF, "aws_iam_role_policy_attachment", "dolphin_labs_lights_testflight_read"))
        self.assertEqual(TF.count('resource "aws_iam_role_policy_attachment"'), 1)
        policy = block((ROOT / "dev-ai-services.tf").read_text(), "aws_secretsmanager_secret_policy", "app_store_connect")
        exceptions = re.search(r'ArnNotLike\s*=\s*\{\s*"aws:PrincipalArn"\s*=\s*concat\([^,]+,\s*\[([^\]]*)\]', policy)
        self.assertIsNotNone(exceptions)
        self.assertIn("aws_iam_role.dolphin_labs_lights_testflight.arn", [line.strip().rstrip(",") for line in exceptions.group(1).splitlines()])


if __name__ == "__main__":
    unittest.main(buffer=True)
