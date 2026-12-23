#!/usr/bin/env python3
"""Offline contracts for dolphin-family-names.tf: in the Dolphin account, what is named family-prod* is for Family's production
roles alone, and only the jumpbox takes one on.

Renders the file's own policy locals with Terraform's console (no providers, no AWS, no network) and decides each request with
the evaluator scripts/test-family-key-broker.py uses. Evidence about the policy text, not a live refusal: the checks after an
apply are in AGENTS.md, "Family's production in the Dolphin account".

Run from the repo root:  python3 -S -B scripts/test-dolphin-family-names.py
"""
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("family_key_broker_test", ROOT / "scripts" / "test-family-key-broker.py")
broker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(broker)
decide = broker.decide

SOURCE = (ROOT / "dolphin-family-names.tf").read_text()
DOLPHIN, MANAGEMENT, STRANGER = "111122223333", "444455556666", "777788889999"
ROLE = f"arn:aws:iam::{DOLPHIN}:role"
ADMIN, SETUP = f"{ROLE}/family-prod-app-terraform", f"{ROLE}/OrganizationAccountAccessRole"
TASK = f"{ROLE}/family-prod-task"
JUMPBOX = f"arn:aws:iam::{MANAGEMENT}:role/example-jumpbox"
DEV = [f"arn:aws:iam::{MANAGEMENT}:role/example-dev-one", f"arn:aws:iam::{MANAGEMENT}:role/example-dev-two"]
# An administrator there, a role one of them made a minute ago, names that only look right, the set-up role, a person, root.
INSIDE = [f"{ROLE}/dolphin-terraform", f"{ROLE}/example-made-just-now", f"{ROLE}/family-production", f"{ROLE}/family-stage-task",
          f"{ROLE}/example/family-prod-task", SETUP, f"{ROLE}/aws-reserved/sso.amazonaws.com/ExampleAdministrator",
          f"arn:aws:iam::{DOLPHIN}:root"]
THINGS = {
    "rds:DeleteDBInstance": f"arn:aws:rds:us-west-1:{DOLPHIN}:db:family-prod",
    "rds:CopyDBSnapshot": f"arn:aws:rds:us-west-2:{DOLPHIN}:snapshot:family-prod-example",
    "ecs:UpdateService": f"arn:aws:ecs:us-west-1:{DOLPHIN}:service/family-prod/family-prod",
    "ecs:RegisterTaskDefinition": f"arn:aws:ecs:us-west-1:{DOLPHIN}:task-definition/family-prod:1",
    "ecs:ExecuteCommand": f"arn:aws:ecs:us-west-1:{DOLPHIN}:cluster/family-prod",
    "ecr:PutImage": f"arn:aws:ecr:us-west-1:{DOLPHIN}:repository/family-prod/api",
    "secretsmanager:GetSecretValue": f"arn:aws:secretsmanager:us-west-1:{DOLPHIN}:secret:family-prod/token-AbCdEf",
    "s3:GetObject": "arn:aws:s3:::family-prod-example-state/key",
    "s3:CreateBucket": "arn:aws:s3:::family-prod-example-state",
    "logs:GetLogEvents": f"arn:aws:logs:us-west-1:{DOLPHIN}:log-group:/family-prod/api:log-stream:one",
    "logs:PutSubscriptionFilter": f"arn:aws:logs:us-west-1:{DOLPHIN}:log-group:/aws/rds/instance/family-prod/postgresql:*",
    "dynamodb:Scan": f"arn:aws:dynamodb:us-west-1:{DOLPHIN}:table/family-prod-releases",
    "lambda:UpdateFunctionCode": f"arn:aws:lambda:us-west-1:{DOLPHIN}:function:family-prod-api-release",
    "events:DisableRule": f"arn:aws:events:us-west-1:{DOLPHIN}:rule/family-prod-example",
    "scheduler:UpdateSchedule": f"arn:aws:scheduler:us-west-1:{DOLPHIN}:schedule/default/family-prod-example",
    "cloudwatch:DeleteAlarms": f"arn:aws:cloudwatch:us-west-1:{DOLPHIN}:alarm:family-prod-example",
    "sns:Subscribe": f"arn:aws:sns:us-west-1:{DOLPHIN}:family-prod-alerts",
    "sqs:ReceiveMessage": f"arn:aws:sqs:us-west-1:{DOLPHIN}:family-prod-example",
    "kms:UpdateAlias": f"arn:aws:kms:us-west-1:{DOLPHIN}:alias/family-prod-storage",
    "ses:PutConfigurationSetArchivingOptions": f"arn:aws:ses:us-west-1:{DOLPHIN}:configuration-set/family-prod",
    "ssm:GetParameter": f"arn:aws:ssm:us-west-1:{DOLPHIN}:parameter/family-prod/example",
    "backup:DeleteBackupVault": f"arn:aws:backup:us-west-1:{DOLPHIN}:backup-vault:family-prod-example",
}
ROLE_CHANGES = ("iam:CreateRole", "iam:UpdateAssumeRolePolicy", "iam:AttachRolePolicy", "iam:PutRolePolicy", "iam:DeleteRole",
                "iam:DeleteRolePolicy", "iam:PutRolePermissionsBoundary", "iam:TagRole", "iam:AnActionAwsAddsLater")
TAKING = ("sts:AssumeRole", "sts:AssumeRoleWithWebIdentity", "sts:AssumeRoleWithSAML", "sts:TagSession", "sts:SetSourceIdentity")


def render(source=SOURCE):
    body = re.search(r"^locals \{\n(.*?)^\}", source, re.M | re.S)[1]
    inputs = {"account": DOLPHIN, "management_account": MANAGEMENT, "jumpbox_role": JUMPBOX, "dev_roles": DEV}
    expression = ("jsonencode({ names = jsondecode(local.dolphin_family_names_policy), roles = jsondecode(local.dolphin_family_roles_policy),"
                  " sizes = [length(local.dolphin_family_names_policy), length(local.dolphin_family_roles_policy)] })\n")
    with tempfile.TemporaryDirectory(prefix="dolphin-family-names-test-") as tmp:
        Path(tmp, "main.tf").write_text(f"locals {{\n  dolphin_family_inputs = {json.dumps(inputs)}\n{body}}}\n")
        out = subprocess.run(["terraform", "console", "-no-color"], input=expression, capture_output=True, text=True, cwd=tmp,
                             check=True, timeout=60)
    return json.loads(json.loads(out.stdout.strip()))


class NamesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = render()

    def test_nobody_but_productions_roles_touches_what_has_its_name(self):
        for action, thing in THINGS.items():
            for who in INSIDE:
                self.assertEqual(decide(self.r["names"], who, action, resource=thing), "Deny", (who, action))
                self.assertEqual(decide(self.r["names"], who, action.split(":")[0] + ":AnActionAwsAddsLater", resource=thing), "Deny")
            for who in (ADMIN, TASK):
                self.assertEqual(decide(self.r["names"], who, action, resource=thing), "NoGrant", (who, action))

    def test_only_the_jumpboxs_role_makes_or_changes_a_production_role(self):
        for kind in ("role/family-prod-task", "role/family-prod-example/deeper", "policy/family-prod-example",
                     "instance-profile/family-prod-example", "role/family-prod-app-terraform"):
            thing = f"arn:aws:iam::{DOLPHIN}:{kind}"
            for action in ROLE_CHANGES:
                for who in [*INSIDE, TASK]:
                    self.assertEqual(decide(self.r["names"], who, action, resource=thing), "Deny", (who, action, kind))
                self.assertEqual(decide(self.r["names"], ADMIN, action, resource=thing), "NoGrant", (action, kind))
            for who in INSIDE:
                self.assertEqual(decide(self.r["names"], who, "iam:PassRole", resource=thing), "Deny", who)
                for action in ("iam:GetRole", "iam:ListRolePolicies", "iam:GetPolicyVersion"):  # the set-up role's plans read them
                    self.assertEqual(decide(self.r["names"], who, action, resource=thing), "NoGrant", (who, action))
            self.assertEqual(decide(self.r["names"], TASK, "iam:PassRole", resource=thing), "NoGrant")

    def test_nobody_there_changes_the_set_up_role_itself_included(self):
        for action in ROLE_CHANGES:
            for who in [*INSIDE, TASK]:
                self.assertEqual(decide(self.r["names"], who, action, resource=SETUP), "Deny", (who, action))
            self.assertEqual(decide(self.r["names"], ADMIN, action, resource=SETUP), "NoGrant")
        self.assertEqual(decide(self.r["names"], INSIDE[0], "iam:GetRole", resource=SETUP), "NoGrant")

    def test_only_the_jumpbox_takes_on_a_production_role_whatever_the_role_trusts(self):
        policy = self.r["roles"]
        accounts = {**{w: DOLPHIN for w in [*INSIDE, ADMIN, TASK]}, **{w: MANAGEMENT for w in DEV},
                    f"arn:aws:iam::{MANAGEMENT}:role/example-other": MANAGEMENT, f"arn:aws:iam::{STRANGER}:root": STRANGER}
        for role in (ADMIN, TASK, f"{ROLE}/family-prod-made-later"):
            for action in TAKING:
                for who, account in accounts.items():
                    self.assertEqual(decide(policy, who, action, resource=role, extra={"aws:PrincipalAccount": account}), "Deny", (who, role))
                # someone signed in elsewhere, and an AWS service, have no aws:PrincipalArn
                for who in ("ecs-tasks.amazonaws.com", "lambda.amazonaws.com"):
                    self.assertEqual(decide(policy, who, action, resource=role), "Deny", (who, role))
            self.assertEqual(decide(policy, JUMPBOX, "sts:AssumeRole", resource=role, extra={"aws:PrincipalAccount": MANAGEMENT}), "NoGrant")

    def test_the_set_up_role_is_taken_on_from_this_account_and_not_by_a_dev_box(self):
        policy = self.r["roles"]
        for action in TAKING:
            for who in [*INSIDE, ADMIN, TASK]:
                self.assertEqual(decide(policy, who, action, resource=SETUP, extra={"aws:PrincipalAccount": DOLPHIN}), "Deny", who)
            self.assertEqual(decide(policy, f"arn:aws:iam::{STRANGER}:root", action, resource=SETUP, extra={"aws:PrincipalAccount": STRANGER}), "Deny")
            self.assertEqual(decide(policy, "lambda.amazonaws.com", action, resource=SETUP), "Deny")
            for who in DEV:
                self.assertEqual(decide(policy, who, action, resource=SETUP, extra={"aws:PrincipalAccount": MANAGEMENT}), "Deny", who)
            for who in (JUMPBOX, f"arn:aws:iam::{MANAGEMENT}:role/example-other"):
                self.assertEqual(decide(policy, who, action, resource=SETUP, extra={"aws:PrincipalAccount": MANAGEMENT}), "NoGrant", who)

    def test_everything_else_in_the_account_is_left_alone(self):
        site = f"{ROLE}/dolphin-terraform"
        for action, thing in {
            "ecs:UpdateService": f"arn:aws:ecs:us-west-1:{DOLPHIN}:service/dolphin/redis",
            "rds:CreateDBInstance": f"arn:aws:rds:us-west-1:{DOLPHIN}:db:family-stage",
            "secretsmanager:GetSecretValue": f"arn:aws:secretsmanager:us-west-1:{DOLPHIN}:secret:dolphin-labs/example",
            "iam:CreateRole": f"{ROLE}/dolphin-labs-example", "iam:PassRole": f"{ROLE}/family-stage-task",
            "s3:PutObject": "arn:aws:s3:::dolphin-example/family-prod-notes", "dynamodb:PutItem": f"arn:aws:dynamodb:us-west-1:{DOLPHIN}:table/dolphin-landing",
            "ec2:RunInstances": "*", "rds:DescribeDBInstances": "*", "iam:ListRoles": "*",
        }.items():
            self.assertEqual(decide(self.r["names"], site, action, resource=thing), "NoGrant", (action, thing))
        for role in (site, f"{ROLE}/dolphin-labs-news-deploy", f"{ROLE}/family-stage-task"):
            for who, extra in ((DEV[0], {"aws:PrincipalAccount": MANAGEMENT}), ("lambda.amazonaws.com", {}), (site, {"aws:PrincipalAccount": DOLPHIN})):
                self.assertEqual(decide(self.r["roles"], who, "sts:AssumeRole", resource=role, extra=extra), "NoGrant", (who, role))

    def test_the_policy_that_binds_every_caller_names_only_roles_of_this_one_account(self):
        # README, "Organization policy types": one of that kind is for one account, and only for that account's resources.
        for s in self.r["roles"]["Statement"]:
            self.assertTrue(s["Resource"].startswith(f"{ROLE}/"), s["Resource"])
            self.assertEqual(s["Action"], "sts:*")

    def test_both_only_refuse_and_fit(self):
        for name, limit, size in (("names", 10240, self.r["sizes"][0]), ("roles", 5120, self.r["sizes"][1])):
            self.assertEqual({s["Effect"] for s in self.r[name]["Statement"]}, {"Deny"})
            self.assertLessEqual(size, limit, name)

    def test_the_role_comes_first_and_the_names_close_last(self):
        block = lambda kind, name: re.search(rf'^resource "{kind}" "{name}" \{{\n(.*?)^\}}', SOURCE, re.M | re.S)[1]
        names, roles = (block("aws_organizations_policy_attachment", n) for n in ("dolphin_family_names", "dolphin_family_roles"))
        for attachment in (names, roles):
            self.assertIn("aws_iam_role.dolphin_family_production", attachment)
            self.assertRegex(attachment, r"target_id\s+= aws_organizations_account\.dolphin\.id")
        self.assertIn("aws_organizations_policy_attachment.dolphin_family_roles", names)
        role = block("aws_iam_role", "dolphin_family_production")
        self.assertIn('"ec2:SourceInstanceARN" = local.family_admin_instances', role)
        self.assertIn("prevent_destroy = true", role)
        self.assertNotIn("dolphin_family_production.name", SOURCE)  # it has no rights yet
        self.assertIn("jumpbox_role       = aws_iam_role.jumpbox_admin[0].arn", SOURCE)
        self.assertIn("dev_roles          = [aws_iam_role.nextjs_dev.arn, aws_iam_role.dev_server.arn]", SOURCE)

    def test_each_rule_is_needed(self):
        """Taken out one at a time, something above is no longer refused."""
        probes = {
            "names": [(INSIDE[0], "rds:DeleteDBInstance", THINGS["rds:DeleteDBInstance"], {}), (TASK, "iam:PutRolePolicy", ADMIN, {}),
                      (INSIDE[0], "iam:PassRole", TASK, {}),
                      (INSIDE[0], "iam:UpdateAssumeRolePolicy", SETUP, {})],
            "roles": [(INSIDE[0], "sts:AssumeRole", TASK, {"aws:PrincipalAccount": DOLPHIN}),
                      (INSIDE[0], "sts:AssumeRole", SETUP, {"aws:PrincipalAccount": DOLPHIN}),
                      (DEV[0], "sts:AssumeRole", SETUP, {"aws:PrincipalAccount": MANAGEMENT})],
        }
        for name, cases in probes.items():
            statements = self.r[name]["Statement"]
            self.assertEqual(len(statements), len(cases))
            for i, (who, action, thing, extra) in enumerate(cases):
                without = {"Statement": statements[:i] + statements[i + 1:]}
                self.assertEqual(decide(self.r[name], who, action, resource=thing, extra=extra), "Deny")
                self.assertEqual(decide(without, who, action, resource=thing, extra=extra), "NoGrant", statements[i]["Sid"])


if __name__ == "__main__":
    unittest.main()
