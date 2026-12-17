#!/usr/bin/env python3
"""Costume TestFlight trusts one main workflow and reads only its existing signing key."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def code(text):
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


class CostumeTestflightRoleTests(unittest.TestCase):
    def setUp(self):
        self.tf = code((ROOT / "dolphin-labs-costume-testflight.tf").read_text())

    def block(self, kind, name):
        return self.tf.split(f'resource "{kind}" "{name}" {{')[1].split("\n}")[0]

    def test_trust_pins_immutable_repository_main_workflow_and_environment(self):
        trust = self.block("aws_iam_role", "dolphin_labs_costume_testflight")
        conditions = dict(
            re.findall(
                r'"token\.actions\.githubusercontent\.com:(\w+)"\s*=\s*"([^"]+)"', trust
            )
        )
        self.assertEqual(
            conditions,
            {
                "aud": "sts.amazonaws.com",
                "sub": "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:testflight-costume",
                "ref": "refs/heads/main",
                "job_workflow_ref": "dolphin-labs-hq/dolphin-labs/.github/workflows/testflight-costume.yml@refs/heads/main",
            },
        )
        self.assertEqual(trust.count("StringEquals"), 1)
        self.assertEqual(trust.count("sts:AssumeRoleWithWebIdentity"), 1)
        self.assertNotIn("StringLike", self.tf)

    def test_role_reads_only_the_existing_key_and_its_resource_policy_admits_it(self):
        self.assertEqual(
            re.findall(r"policy_arn\s*=\s*(\S+)", self.tf),
            ["aws_iam_policy.app_store_connect_read.arn"],
        )
        self.assertNotIn('resource "aws_iam_role_policy"', self.tf)
        key = code((ROOT / "dev-ai-services.tf").read_text())
        policy = key.split(
            'resource "aws_secretsmanager_secret_policy" "app_store_connect" {'
        )[1].split("\n}")[0]
        self.assertIn("aws_iam_role.dolphin_labs_costume_testflight.arn", policy)
        self.assertNotIn("github_actions_environment_secret", self.tf)
        self.assertNotIn("aws_secretsmanager", self.tf)

    def test_environment_is_main_only_in_the_canonical_repository(self):
        environment = self.block(
            "github_repository_environment", "dolphin_labs_testflight_costume"
        )
        self.assertRegex(environment, r"provider\s*= github\.dolphin_labs_ci\n")
        self.assertRegex(
            environment, r"repository\s*= local\.dolphin_labs_ci_repository\n"
        )
        self.assertRegex(environment, r'environment\s*= "testflight-costume"')
        self.assertRegex(environment, r"protected_branches\s*= false")
        self.assertRegex(environment, r"custom_branch_policies\s*= true")
        policy = self.block(
            "github_repository_environment_deployment_policy",
            "dolphin_labs_testflight_costume_main",
        )
        self.assertRegex(policy, r'branch_pattern\s*= "main"')

    def test_stage_and_role_are_derived_and_the_app_identifiers_default_to_the_shipped_app(
        self,
    ):
        self.assertRegex(
            self.tf, r'COSTUME_API\s*= "https:\/\/\$\{local\.costume_stage\.hostname\}"'
        )
        self.assertRegex(
            self.tf,
            r"COSTUME_TESTFLIGHT_ROLE_ARN\s*= aws_iam_role\.dolphin_labs_costume_testflight\.arn",
        )
        for name, variable in (
            ("COSTUME_BUNDLE_ID", "costume_testflight_bundle_id"),
            ("SPOTIFY_CLIENT_ID", "costume_testflight_spotify_client_id"),
        ):
            declaration = self.tf.split(f'variable "{variable}" {{')[1].split("\n}")[0]
            # The shipped app's public identifiers (the bundle id; the Spotify PKCE client id, no secret).
            self.assertRegex(declaration, r'default\s*= "[^"]+"')
            self.assertRegex(declaration, r"type\s*= string")
            self.assertRegex(
                self.tf,
                rf"var\.{variable} == null \? \{{\}} : \{{ {name} = var\.{variable} \}}",
            )
        variables = self.block(
            "github_actions_environment_variable", "dolphin_labs_testflight_costume"
        )
        self.assertIn("local.costume_testflight_variables", variables)
        self.assertNotIn("AWS_TESTFLIGHT_ROLE_ARN", self.tf)

    def test_ci_runs_the_contract(self):
        workflow = (ROOT / ".github/workflows/lambda-tests.yml").read_text()
        self.assertIn(
            "python3 -S -B scripts/test-dolphin-labs-costume-testflight.py", workflow
        )


if __name__ == "__main__":
    unittest.main(buffer=True)
