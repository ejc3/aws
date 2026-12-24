#!/usr/bin/env python3
"""dolphin-sync-config.tf: the sync's switches have a key of their own in each environment (dolphin-labs#9449), which goes to
that environment's Worker and to its switch workflow, and to nothing that writes the site's data. How the loaders carry it
is tested with them (test-dolphin-maps-prod.py for production's, test-workers-stage-secrets.py for staging's)."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def code(text):
    """Without comment lines."""
    return re.sub(r"(?m)^\s*#.*$", "", text)


FILES = {p.name: code(p.read_text()) for p in ROOT.glob("*.tf")}
TF = FILES["dolphin-sync-config.tf"]
TOUCH = FILES["dolphin-sync-touch.tf"]
ALL = "\n".join(FILES.values())


def block(kind, name, text=TF):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), text, re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


class KeyTests(unittest.TestCase):
    def test_each_environments_workflow_gets_its_own_generated_key_under_its_own_name(self):
        names = dict(re.findall(r'^    (\w+)\s+= "(\w+)"$', TF, re.M))
        self.assertEqual(names, {"production": "PROD_SYNC_CONFIG_SECRET", "staging": "SYNC_CONFIG_SECRET"})
        key = block("random_password", "dolphin_sync_config")
        self.assertIn("for_each = local.dolphin_sync_config_github_names", key)
        self.assertRegex(key, r"length\s+= 48\n")
        secret = block("github_actions_environment_secret", "dolphin_sync_config")
        for line in ("for_each        = local.dolphin_sync_config_github_names",
                     "provider        = github.dolphin_labs_ci",
                     "repository      = local.dolphin_labs_ci_repository",
                     "environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment",
                     "secret_name     = each.value",
                     "plaintext_value = random_password.dolphin_sync_config[each.key].result",
                     "depends_on = [github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main]"):
            self.assertIn(line, secret)

    def test_productions_is_in_a_container_of_its_own_that_only_administration_reads(self):
        for kind in ("aws_secretsmanager_secret", "aws_secretsmanager_secret_policy", "aws_secretsmanager_secret_version"):
            self.assertRegex(block(kind, "dolphin_sync_config_prod"), r"(?m)^  provider\s+= aws\.dolphin$", kind)
        self.assertRegex(block("aws_secretsmanager_secret", "dolphin_sync_config_prod"), r'name\s+= "dolphin-labs/sync-config"')
        policy = block("aws_secretsmanager_secret_policy", "dolphin_sync_config_prod")
        for line in ('Effect    = "Deny"', 'Principal = "*"',
                     'Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]',
                     'Condition = { ArnNotLike = { "aws:PrincipalArn" = local.dolphin_maps_moderation_admins } }'):
            self.assertIn(line, policy)
        version = block("aws_secretsmanager_secret_version", "dolphin_sync_config_prod")
        self.assertIn('jsonencode({ SYNC_CONFIG_SECRET = random_password.dolphin_sync_config["production"].result })', version)
        self.assertIn("depends_on = [aws_secretsmanager_secret_policy.dolphin_sync_config_prod]", version)

    def test_the_key_goes_nowhere_else(self):
        # Production's container and staging's, once each, and the workflows' copies. No output, no other file.
        self.assertEqual(ALL.count('random_password.dolphin_sync_config["production"]'), 1)
        self.assertEqual(ALL.count('random_password.dolphin_sync_config["staging"]'), 1)
        self.assertEqual(ALL.count("random_password.dolphin_sync_config["), 3)
        self.assertIn('random_password.dolphin_sync_config["staging"]', FILES["dolphin-labs-stage-fantasy.tf"])
        self.assertEqual(ALL.count('"dolphin-labs/sync-config"'), 1)

    def test_the_writers_bearer_is_not_the_switches_key(self):
        # The functions hold the touch route's bearer. No workflow touches a log, so GitHub gets no copy of it.
        self.assertNotIn("sync_config", TOUCH)
        self.assertNotIn("github_", TOUCH)
        self.assertNotRegex(ALL, r'secret_name\s+= "(PROD_)?SYNC_TOUCH_SECRET"')
        self.assertNotIn("dolphin_sync_touch", TF)

    def test_the_writers_bearer_has_no_policy_that_would_refuse_a_function(self):
        # The functions read it by a grant on their own roles (dolphin-labs-hq/dolphin-aws, sync-touch.tf). A policy here that
        # denies every reader it does not name would refuse all of them; whoever adds one names their roles in it.
        self.assertNotIn('"aws_secretsmanager_secret_policy"', TOUCH)
        self.assertNotIn("aws_secretsmanager_secret.dolphin_sync_touch_prod.arn", ALL)


if __name__ == "__main__":
    unittest.main(buffer=True)
