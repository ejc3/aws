#!/usr/bin/env python3
"""dolphin-family.tf: no deploy token, and nothing that holds or hands one out; the GitHub environment stays main-only;
runner-app.tf serves the repository behind its own token gate, starting closed."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "dolphin-family.tf").read_text()
RUNNER_APP = (ROOT / "runner-app.tf").read_text()
RUNNER_REPOS = (ROOT / "runner-repos.tf").read_text()


def code(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def block(kind, name, text=TF):
    m = re.search(r'^(?:resource|data|ephemeral|provider|variable) "%s"(?: "%s")? \{\n(.*?)^\}' % (kind, name), text, re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


class DeployEnvironmentTests(unittest.TestCase):
    def test_no_deploy_token_and_nothing_that_holds_or_hands_one_out(self):
        self.assertEqual(sorted(re.findall(r'^resource "([a-z0-9_]+)"', TF, re.M)),
                         ["github_actions_environment_variable", "github_repository_environment",
                          "github_repository_environment_deployment_policy"])
        for path in ROOT.glob("*.tf"):
            self.assertNotRegex(path.read_text(), r"dolphin_family_(deploy|cloudflare_token)|dolphin-family[-/]deploy", path.name)

    def test_environment_admits_main_only(self):
        env = block("github_repository_environment", "dolphin_family")
        self.assertIn("protected_branches     = false", env)
        self.assertIn("custom_branch_policies = true", env)
        self.assertIn('branch_pattern = "main"', block("github_repository_environment_deployment_policy", "dolphin_family_main"))


class RunnerTests(unittest.TestCase):
    def test_served_with_the_dolphin_label_and_its_own_throttled_cap(self):
        # Its throttled cap is 2 (runner-app.tf runner_budget_groups: it draws on the dolphin bucket); 64 is its backstop.
        self.assertIn('"dolphin-labs-hq/dolphin-family" = { label = "dolphin", max = 64, throttled_max = 2, alarm = "dolphin-family" }', RUNNER_APP)
        self.assertIn('"dolphin-labs-hq/dolphin-family"', RUNNER_REPOS)

    def test_its_token_gate_starts_closed(self):
        gate = re.search(r'^variable "dolphin_family_token_ready" \{\n(.*?)^\}', RUNNER_APP, re.M | re.S).group(1)
        self.assertIn("default     = false", gate)
        self.assertIn('"dolphin-labs-hq/dolphin-family" = var.dolphin_family_token_ready', RUNNER_APP)
        hook = re.search(r'resource "github_repository_webhook" "runner_app_dolphin_family" \{\n(.*?)^\}', RUNNER_APP, re.M | re.S).group(1)
        self.assertIn("count      = local.dolphin_family_webhook ? 1 : 0", hook)
        self.assertIn('repository = "dolphin-family"', hook)


if __name__ == "__main__":
    unittest.main(buffer=True)
