#!/usr/bin/env python3
"""family-identity-prod-environments.tf: both environments let in main alone, are off, and hold nothing yet. Offline: python3 -S -B scripts/test-family-identity-prod-environments.py"""

from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parent.parent
TF = "\n".join(line for line in (ROOT / "family-identity-prod-environments.tf").read_text().splitlines() if not line.lstrip().startswith("#"))
EVERYTHING = "\n".join(file.read_text() for file in ROOT.glob("*.tf"))


class Environments(unittest.TestCase):
    def test_both_let_in_main_alone_and_are_off(self):
        self.assertIn("family_identity_prod_environments = false\n", TF)
        self.assertEqual(re.findall(r'(\w+) = "(family-identity-prod[a-z-]*)"', TF), [("deploy", "family-identity-prod"), ("look", "family-identity-prod-look")])
        self.assertEqual(TF.count("for_each       = local.family_identity_prod_names") + TF.count("for_each          = local.family_identity_prod_names"), 2)
        self.assertRegex(TF, r"protected_branches\s+= false\n\s+custom_branch_policies\s+= true\n")
        self.assertEqual(re.findall(r'branch_pattern = "(.*)"', TF), ["main"])

    def test_the_one_that_looks_never_gets_a_deploy_token(self):
        for block in re.findall(r'^resource "github_actions_environment_secret" "[^"]+" \{\n.*?^\}', EVERYTHING, re.M | re.S):
            if re.search(r'family_identity_prod\["look"\]|family-identity-prod-look', block):
                self.assertNotIn("DEPLOY", block)
        self.assertNotIn("_secret", TF)


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
