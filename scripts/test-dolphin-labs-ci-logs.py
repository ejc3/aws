#!/usr/bin/env python3
"""dolphin-labs-ci-logs.tf: dolphin-labs' post-deploy check gets a token that can only read Workers Logs, and a main-only
environment holds the Workers deploy token for its deploy jobs. Until those jobs name the environment and the old
repository secret is deleted (dolphin-labs#643), the repository secret still gives the deploy token to any branch."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "dolphin-labs-ci-logs.tf").read_text()
OBSERVABILITY = (ROOT / "cloudflare-observability.tf").read_text()
WORKERS_OBSERVABILITY_READ = "66c1ed49f4ed46098b75696a6d4ee3c9"


def block(kind, name):
    m = re.search(r'^(?:resource|provider) "%s"(?: "%s")? \{\n(.*?)^\}' % (kind, name), TF, re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


class TokenTests(unittest.TestCase):
    def test_the_pinning_token_reads_worker_scripts_and_nothing_else_from_main_only(self):
        tok = block("cloudflare_account_token", "dolphin_labs_scripts_read")
        self.assertEqual(re.findall(r"\{ id = ([^ ]+) \}", tok),
                         ["local.cloudflare_observability_account_groups.workers_scripts_read"])
        self.assertIn('workers_scripts_read       = "1a71c399035b4950a1bd1466bbe4f420"', OBSERVABILITY)
        self.assertEqual(tok.count("effect"), 1)
        self.assertIn("provider   = cloudflare.token_minter", tok)
        sec = block("github_actions_environment_secret", "dolphin_labs_scripts_read")
        self.assertIn('secret_name     = "CF_WORKERS_SCRIPTS_API_TOKEN"', sec)
        self.assertIn("environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment", sec)
        self.assertIn("cloudflare_account_token.dolphin_labs_scripts_read.value", sec)

    def test_token_reads_workers_logs_and_nothing_else(self):
        tok = block("cloudflare_account_token", "dolphin_labs_ci_logs")
        self.assertIn("provider   = cloudflare.token_minter", tok)
        self.assertEqual(re.findall(r"\{ id = ([^ ]+) \}", tok),
                         ["local.cloudflare_observability_account_groups.workers_observability_read"])
        self.assertIn('workers_observability_read = "%s"' % WORKERS_OBSERVABILITY_READ, OBSERVABILITY)
        self.assertEqual(tok.count("effect"), 1)
        self.assertIn('"com.cloudflare.api.account.${var.cloudflare_account_id}" = "*"', tok)
        self.assertNotIn("zone", tok)

    def test_no_copy_for_a_dev_box(self):
        self.assertNotIn("aws_secretsmanager_secret", TF)
        self.assertNotIn("aws_iam", TF)


class GitHubTests(unittest.TestCase):
    def test_secret_lives_in_a_main_only_environment(self):
        env = block("github_repository_environment", "dolphin_labs_production_check")
        self.assertIn("custom_branch_policies = true", env)
        self.assertIn("protected_branches     = false", env)
        policy = block("github_repository_environment_deployment_policy", "dolphin_labs_production_check_main")
        self.assertIn('branch_pattern = "main"', policy)
        sec = block("github_actions_environment_secret", "dolphin_labs_ci_logs")
        self.assertIn('secret_name     = "CLOUDFLARE_OBSERVABILITY_TOKEN"', sec)
        self.assertIn("environment     = github_repository_environment.dolphin_labs_production_check.environment", sec)
        self.assertIn("cloudflare_account_token.dolphin_labs_ci_logs.value", sec)
        self.assertNotIn("github_actions_secret", re.sub(r"github_actions_environment_secret", "", TF))

    def test_deploy_token_lives_in_a_main_only_environment(self):
        # Workers Scripts Write reaches every Worker, production included: only main may hold it.
        env = block("github_repository_environment", "dolphin_labs_cloudflare_deploy")
        self.assertIn('environment       = "cloudflare-deploy"', env)
        self.assertIn("custom_branch_policies = true", env)
        self.assertIn("protected_branches     = false", env)
        policy = block("github_repository_environment_deployment_policy", "dolphin_labs_cloudflare_deploy_main")
        self.assertIn('branch_pattern = "main"', policy)
        self.assertIn("github_repository_environment.dolphin_labs_cloudflare_deploy.environment", policy)
        sec = block("github_actions_environment_secret", "dolphin_labs_cloudflare_deploy")
        self.assertIn('secret_name     = "CLOUDFLARE_API_TOKEN"', sec)
        self.assertIn("environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment", sec)
        self.assertIn("cloudflare_account_token.workers_deploy.value", sec)

    def test_dolphin_films_deploy_token_lives_only_in_main_only_environments(self):
        env = block("github_repository_environment", "dolphin_films_cloudflare_deploy")
        self.assertIn('repository        = "dolphin-films"', env)
        self.assertIn('environment       = "cloudflare-deploy"', env)
        self.assertIn("custom_branch_policies = true", env)
        policy = block("github_repository_environment_deployment_policy", "dolphin_films_cloudflare_deploy_main")
        self.assertIn('branch_pattern = "main"', policy)
        for name, environment in (("dolphin_films_cloudflare_deploy",
                                   "github_repository_environment.dolphin_films_cloudflare_deploy.environment"),
                                  ("dolphin_films_cloudflare_production", '"cloudflare-production"')):
            sec = block("github_actions_environment_secret", name)
            self.assertIn('repository      = "dolphin-films"', sec)
            self.assertIn("environment     = %s" % environment, sec)
            self.assertIn('secret_name     = "CLOUDFLARE_API_TOKEN"', sec)
            self.assertIn("cloudflare_account_token.workers_deploy.value", sec)

    def test_og_fonts_r2_s3_pair_is_the_media_bucket_token_in_the_main_only_environment(self):
        sec = block("github_actions_environment_secret", "dolphin_labs_og_fonts_r2")
        # Bucket-scoped item permissions work only on R2's S3 API, so CI gets the S3 pair, never the raw token.
        self.assertIn("OG_FONTS_R2_ACCESS_KEY_ID     = cloudflare_account_token.dolphin_labs_media_r2.id", sec)
        self.assertIn("OG_FONTS_R2_SECRET_ACCESS_KEY = sha256(cloudflare_account_token.dolphin_labs_media_r2.value)", sec)
        self.assertIn("secret_name     = each.key", sec)
        self.assertIn("environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment", sec)
        self.assertNotIn("OG_FONTS_R2_TOKEN", TF)

    def test_every_github_resource_uses_the_app_provider(self):
        resources = re.findall(r'^resource "github_[a-z_]+" "[^"]+" \{\n(.*?)^\}', TF, re.M | re.S)
        self.assertEqual(len(resources), 12)
        for body in resources:
            self.assertIn("provider", body)
            self.assertIn("github.dolphin_labs_ci", body)
        self.assertIn('repository  = local.dolphin_labs_ci_repository', block("github_repository_environment", "dolphin_labs_production_check"))
        self.assertIn('dolphin_labs_ci_repository  = "dolphin-labs"', TF)
        provider = re.search(r'^provider "github" \{\n(.*?)^\}', TF, re.M | re.S).group(1)
        self.assertIn('alias = "dolphin_labs_ci"', provider)
        self.assertIn('owner = "dolphin-labs-hq"', provider)


if __name__ == "__main__":
    unittest.main(buffer=True)
