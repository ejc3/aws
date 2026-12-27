#!/usr/bin/env python3
"""dolphin-labs-family-testflight.tf: only dolphin-labs' testflight-family.yml on main, in its own environment, can
assume the role; the role reads the App Store Connect key and nothing else; the key's own policy admits it; the
environment is main-only with Family's variables (not GWW's AWS_TESTFLIGHT_ROLE_ARN), and holds no secrets."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "dolphin-labs-family-testflight.tf").read_text()
PROD = (ROOT / "dolphin-labs-family-testflight-prod.tf").read_text()
KEY = (ROOT / "dev-ai-services.tf").read_text()
ACCOUNT = (ROOT / "family-account.tf").read_text()


def code(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def block(kind, name, text=TF):
    return code(text).split(f'resource "{kind}" "{name}" {{')[1].split("\n}")[0]


class FamilyTestflightRoleTests(unittest.TestCase):
    def test_trust_is_the_one_workflow_on_main_in_its_environment(self):
        trust = block("aws_iam_role", "dolphin_labs_family_testflight")
        conditions = dict(re.findall(r'"token\.actions\.githubusercontent\.com:(\w+)"\s*=\s*"([^"]+)"', trust))
        self.assertEqual(conditions, {
            "aud": "sts.amazonaws.com",
            "sub": "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:testflight-family",
            "ref": "refs/heads/main",
            "job_workflow_ref": "dolphin-labs-hq/dolphin-labs/.github/workflows/testflight-family.yml@refs/heads/main",
        })
        self.assertEqual(trust.count("StringEquals"), 1)
        self.assertEqual(trust.count("sts:AssumeRoleWithWebIdentity"), 1)
        self.assertNotIn("StringLike", code(TF))
        self.assertNotIn("constellation", code(TF))

    def test_role_only_reads_the_key(self):
        c = code(TF)
        self.assertEqual(re.findall(r"policy_arn\s*=\s*(\S+)", c), ["aws_iam_policy.app_store_connect_read.arn"])
        self.assertNotIn("aws_iam_role_policy ", c)

    def test_the_keys_policy_admits_the_role(self):
        self.assertIn("aws_iam_role.dolphin_labs_family_testflight.arn", code(KEY))
        self.assertNotIn("constellation_family_testflight", code(KEY))

    def test_environment_is_main_only_in_dolphin_labs(self):
        env = block("github_repository_environment", "dolphin_labs_testflight_family")
        self.assertRegex(env, r"provider\s*= github\.dolphin_labs_ci\n")
        self.assertRegex(env, r"repository\s*= local\.dolphin_labs_ci_repository\n")
        self.assertRegex(env, r'environment\s*= "testflight-family"')
        self.assertRegex(env, r"protected_branches\s*= false")
        self.assertRegex(env, r"custom_branch_policies\s*= true")
        policy = block("github_repository_environment_deployment_policy", "dolphin_labs_testflight_family_main")
        self.assertRegex(policy, r'branch_pattern\s*= "main"')

    def test_variables_are_familys_own_names_and_point_at_the_staging_host(self):
        variables = code(TF).split("family_testflight_variables = {")[1].split("}")[0]
        names = re.findall(r"^\s*(\w+)\s*=", variables, re.M)
        self.assertEqual(names, ["FAMILY_TESTFLIGHT_ROLE_ARN", "FAMILY_BUNDLE_ID", "FAMILY_API", "FAMILY_ZERO_URL"])
        self.assertNotIn("AWS_TESTFLIGHT_ROLE_ARN", code(TF))
        self.assertRegex(variables, r"FAMILY_TESTFLIGHT_ROLE_ARN\s*= aws_iam_role\.dolphin_labs_family_testflight\.arn")
        host = re.search(r'hostname\s*= "([^"]+)"', ACCOUNT).group(1)
        self.assertIn(f'family_stage_url = "https://{host}"', code(TF))
        for name in ("FAMILY_API", "FAMILY_ZERO_URL"):
            self.assertRegex(variables, rf"{name}\s*= local\.family_stage_url")
        var = block("github_actions_environment_variable", "dolphin_labs_testflight_family")
        self.assertIn("for_each      = local.family_testflight_variables", var)
        self.assertIn("github_repository_environment.dolphin_labs_testflight_family.environment", var)

    def test_the_environment_holds_no_secrets_and_the_role_reads_no_other_secret(self):
        # The beta review contact is kept in App Store Connect, not here.
        self.assertNotIn("github_actions_environment_secret", code(TF))
        self.assertNotIn("aws_secretsmanager", code(TF))
        self.assertNotIn("REVIEW_CONTACT", TF)


class FamilyProductionTestflightTests(unittest.TestCase):
    """dolphin-labs-family-testflight-prod.tf: production's build has the same narrow role in an environment of its own."""

    def test_the_role_is_stagings_but_for_its_environment(self):
        mine = block("aws_iam_role", "dolphin_labs_family_testflight_prod", PROD)
        self.assertIn(':environment:testflight-family-prod"', mine)
        self.assertEqual(mine.replace("testflight-family-prod", "testflight-family").replace("family-testflight-prod", "family-testflight"),
                         block("aws_iam_role", "dolphin_labs_family_testflight"))

    def test_it_reads_the_one_key_whose_policy_admits_it_and_holds_no_secret(self):
        c = code(PROD)
        self.assertEqual(re.findall(r"policy_arn\s*=\s*(\S+)", c), ["aws_iam_policy.app_store_connect_read.arn"])
        self.assertIn("aws_iam_role.dolphin_labs_family_testflight_prod.arn", code(KEY))
        for other in ("aws_iam_role_policy ", "github_actions_environment_secret", "aws_secretsmanager", "StringLike"):
            self.assertNotIn(other, c)

    def test_the_environment_is_main_only(self):
        env = block("github_repository_environment", "dolphin_labs_testflight_family_prod", PROD)
        self.assertRegex(env, r'environment\s*= "testflight-family-prod"')
        self.assertRegex(env, r"custom_branch_policies\s*= true")
        policy = block("github_repository_environment_deployment_policy", "dolphin_labs_testflight_family_prod_main", PROD)
        self.assertRegex(policy, r'branch_pattern\s*= "main"')

    def test_its_addresses_are_productions_and_never_stagings(self):
        variables = code(PROD).split("family_testflight_prod_variables = {")[1].split("}")[0]
        said = dict(re.findall(r'^\s*(\w+)\s*= "([^"]+)"', variables, re.M))
        self.assertEqual(said, {
            "FAMILY_BUNDLE_ID": "dev.dolphinlabs.family",
            "FAMILY_API": "https://family-api.dolphin-labs.dev",
            "FAMILY_ZERO_URL": "https://family-live.dolphin-labs.dev",
            "FAMILY_DIRECTORY": "https://family-identity.dolphin-labs.dev",
            "FAMILY_FIRST_SYSTEM": "test",
        })
        # The testers' build has the test system too, under names of its own: nothing else here is staging's.
        self.assertEqual(re.findall(r"(\w+)\s*= local\.family_stage_url", code(PROD)), ["FAMILY_TEST_API", "FAMILY_TEST_ZERO_URL"])
        self.assertNotIn("-stage", code(PROD))
        self.assertNotIn("FAMILY_DIRECTORY", code(TF))

    def test_the_switch_is_a_word_of_its_own_and_comes_last(self):
        self.assertRegex(code(PROD), r'(?m)^  family_production_build = "(on|off)"$')
        switch = block("github_actions_variable", "dolphin_labs_family_production_build", PROD)
        self.assertRegex(switch, r'variable_name = "FAMILY_PRODUCTION_BUILD"')
        self.assertRegex(switch, r"value\s*= local\.family_production_build")
        for needed in ("github_actions_environment_variable.", "deployment_policy.", "aws_iam_role_policy_attachment."):
            self.assertIn(needed, switch)


if __name__ == "__main__":
    unittest.main(buffer=True)
