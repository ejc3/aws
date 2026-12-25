#!/usr/bin/env python3
"""family-prod-environments.tf: each environment lets in main alone and comes empty, and one that only looks never gets a deploy token. Offline: python3 -S -B scripts/test-family-prod-environments.py"""

from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parent.parent
TF = "\n".join(line for line in (ROOT / "family-prod-environments.tf").read_text().splitlines() if not line.lstrip().startswith("#"))
EVERYTHING = "\n".join(file.read_text() for file in ROOT.glob("*.tf"))


class Environments(unittest.TestCase):
    def test_each_lets_in_main_alone_and_comes_empty(self):
        names = re.search(r"family_prod_environments = toset\(\[(.*)\]\)", TF)[1]
        self.assertEqual(re.findall(r'"([^"]+)"', names), ["family-identity-prod", "family-identity-prod-look", "family-prod", "family-prod-smoke", "family-web-prod", "family-web-prod-look"])
        self.assertEqual(len(re.findall(r"for_each\s+= local\.family_prod_environments\n", TF)), 2)
        self.assertRegex(TF, r"protected_branches\s+= false\n\s+custom_branch_policies\s+= true\n")
        self.assertEqual(re.findall(r'branch_pattern = "(.*)"', TF), ["main"])
        self.assertNotRegex(TF, "_secret|_variable|reviewers")

    def test_dolphin_labs_release_finds_exactly_one_rule_on_each_that_it_reads(self):
        """One branch, main, and no second rule for the same environment, a tag called main included."""
        module = (ROOT / "modules/family-api-release/main.tf").read_text()
        for text, name in ((TF, "family_prod_main"), (module, "stage_proof_main")):
            rule = re.search(r'^resource "github_repository_environment_deployment_policy" "%s" \{\n(.*?)^\}' % name, text, re.M | re.S)[1]
            self.assertIn('branch_pattern = "main"', rule)
            self.assertNotIn("tag_pattern", rule)
        self.assertEqual(module.count('resource "github_repository_environment" '), 1)  # family-prod isn't made twice
        self.assertEqual(module.count('resource "github_repository_environment_deployment_policy" '), 1)

    def test_it_begins_off_and_no_apply_overrules_whoever_switches_it(self):
        made = re.search(r'^resource "github_actions_variable" "releases" \{\n(.*?)^\}', (ROOT / "modules/family-api-release/main.tf").read_text(), re.M | re.S)[1]
        self.assertIn("ignore_changes = [value]", made)
        self.assertRegex(made, r'value\s+= "off"\n')

    def test_one_that_looks_never_gets_a_deploy_token(self):
        for block in re.findall(r'^resource "github_actions_environment_secret" "[^"]+" \{\n.*?^\}', EVERYTHING, re.M | re.S):
            if re.search(r"-prod-look", block):
                self.assertNotIn("DEPLOY", block)


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
