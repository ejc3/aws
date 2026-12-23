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
PREFIX = f"arn:aws:iam::{DOLPHIN}"
ROLE = f"arn:aws:iam::{DOLPHIN}:role"
ADMIN, SETUP = f"{ROLE}/family-prod-app-terraform", f"{ROLE}/OrganizationAccountAccessRole"
TASK = f"{ROLE}/family-prod-task"
JUMPBOX = f"arn:aws:iam::{MANAGEMENT}:role/example-jumpbox"
DEV = [f"arn:aws:iam::{MANAGEMENT}:role/example-dev-one", f"arn:aws:iam::{MANAGEMENT}:role/example-dev-two"]
# An administrator there, a role one of them made a minute ago, names that only look right, the set-up role, a person, root.
INSIDE = [f"{ROLE}/dolphin-terraform", f"{ROLE}/example-made-just-now", f"{ROLE}/family-production", f"{ROLE}/family-stage-task",
          f"{ROLE}/example/family-prod-task", SETUP, f"{ROLE}/aws-reserved/sso.amazonaws.com/ExampleAdministrator",
          f"arn:aws:iam::{DOLPHIN}:root", f"{PREFIX}:user/family-prod-example", f"arn:aws:sts::{DOLPHIN}:federated-user/family-prod-example"]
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
    "logs:DeleteLogGroup": f"arn:aws:logs:us-west-1:{DOLPHIN}:log-group:family-prod-example",
    "cloudwatch:PutDashboard": f"arn:aws:cloudwatch::{DOLPHIN}:dashboard/family-prod",
    "lambda:InvokeFunction": f"arn:aws:lambda:us-west-1:{DOLPHIN}:web-function/family-prod-example",
    "s3:DeleteAccessPoint": f"arn:aws:s3:us-west-1:{DOLPHIN}:accesspoint/family-prod-example",
}
READS = ["iam:Get*", "iam:List*"]
ROLE_CHANGES = ("iam:CreateRole", "iam:UpdateAssumeRolePolicy", "iam:AttachRolePolicy", "iam:PutRolePolicy", "iam:DeleteRole",
                "iam:DeleteRolePolicy", "iam:DetachRolePolicy", "iam:UpdateRole", "iam:PutRolePermissionsBoundary", "iam:TagRole",
                "iam:AnActionAwsAddsLater")
TAKING = ("sts:AssumeRole", "sts:AssumeRoleWithWebIdentity", "sts:AssumeRoleWithSAML", "sts:TagSession", "sts:SetSourceIdentity")


def render():
    body = re.search(r"^locals \{\n(.*?)^\}", SOURCE, re.M | re.S)[1]
    inputs = {"account": DOLPHIN, "jumpbox_role": JUMPBOX}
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

    def test_every_place_a_name_can_be_is_needed_and_tried(self):
        names = self.r["names"]["Statement"][0]
        for i, place in enumerate(names["Resource"]):
            without = {"Statement": [{**names, "Resource": names["Resource"][:i] + names["Resource"][i + 1:]}]}
            missed = [a for a, thing in THINGS.items() if decide(without, INSIDE[0], a, resource=thing) != "Deny"]
            self.assertTrue(missed, f"no example of {place}")

    def test_what_acts_on_production_under_another_name(self):
        function, other = (f"arn:aws:lambda:us-west-1:{DOLPHIN}:function:{n}" for n in ("family-prod-api-release", "dolphin-example"))
        cluster, theirs = (f"arn:aws:ecs:us-west-1:{DOLPHIN}:cluster/{n}" for n in ("family-prod", "dolphin"))
        cases = [(a, "*", {"lambda:FunctionArn": function}, {"lambda:FunctionArn": other})
                 for a in ("lambda:CreateEventSourceMapping", "lambda:UpdateEventSourceMapping", "lambda:DeleteEventSourceMapping")]
        cases += [(a, f"arn:aws:ecs:us-west-1:{DOLPHIN}:task-definition/example:1", {"ecs:cluster": cluster}, {"ecs:cluster": theirs})
                  for a in ("ecs:RunTask", "ecs:StartTask")]
        # in a cluster and a service of the caller's own
        for key, actions in (("task-definition", ("ecs:CreateService", "ecs:UpdateService", "ecs:CreateTaskSet",
                                                  "ecs:CreateExpressGatewayService", "ecs:UpdateExpressGatewayService")),
                             ("daemon-task-definition", ("ecs:CreateDaemon", "ecs:UpdateDaemon"))):
            definition, theirs = (f"arn:aws:ecs:us-west-1:{DOLPHIN}:{key}/{n}:5" for n in ("family-prod", "dolphin-example"))
            cases += [(a, f"arn:aws:ecs:us-west-1:{DOLPHIN}:service/dolphin/example", {f"ecs:{key}": definition}, {f"ecs:{key}": theirs}) for a in actions]
        for action, thing, ours, not_ours in cases:
            for who in INSIDE:
                self.assertEqual(decide(self.r["names"], who, action, resource=thing, extra=ours), "Deny", (who, action))
                self.assertEqual(decide(self.r["names"], who, action, resource=thing, extra=not_ours), "NoGrant", (who, action))
            self.assertEqual(decide(self.r["names"], TASK, action, resource=thing, extra=ours), "NoGrant")
        path = f"arn:aws:ssm:us-west-1:{DOLPHIN}:parameter"
        self.assertEqual(decide(self.r["names"], INSIDE[0], "ssm:GetParametersByPath", resource=path + "/"), "Deny")
        self.assertEqual(decide(self.r["names"], INSIDE[0], "ssm:GetParametersByPath", resource=path + "/dolphin-labs"), "NoGrant")

    def test_the_exceptions_are_these_and_no_more(self):
        by = {s["Sid"]: s for s in self.r["names"]["Statement"]}
        self.assertEqual(by["RolesMadeByTheJumpboxsRoleAlone"]["NotAction"], [*READS, "iam:PassRole", "sts:*"])
        self.assertEqual(by["TheSetUpRoleStaysAsItIs"]["NotAction"], [*READS, "sts:*"])
        self.assertEqual([s["Sid"] for s in by.values() if "NotResource" in s or "Principal" in s], [])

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

    def test_the_set_up_role_is_taken_on_by_the_jumpbox_and_nobody_else(self):
        for action in TAKING:
            for who in [*INSIDE, ADMIN, TASK, *DEV, f"arn:aws:iam::{MANAGEMENT}:role/example-other", f"arn:aws:iam::{STRANGER}:root", "lambda.amazonaws.com"]:
                self.assertEqual(decide(self.r["roles"], who, action, resource=SETUP), "Deny", (who, action))
            self.assertEqual(decide(self.r["roles"], JUMPBOX, action, resource=SETUP), "NoGrant")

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

    def test_who_may_take_it_on_comes_before_the_role_and_the_names_close_last(self):
        block = lambda kind, name: re.search(rf'^resource "{kind}" "{name}" \{{\n(.*?)^\}}', SOURCE, re.M | re.S)[1]
        names, roles = (block("aws_organizations_policy_attachment", n) for n in ("dolphin_family_names", "dolphin_family_roles"))
        for attachment in (names, roles):
            self.assertRegex(attachment, r"target_id\s+= aws_organizations_account\.dolphin\.id")
        self.assertNotIn("aws_iam_role", roles + block("aws_organizations_policy", "dolphin_family_roles"))  # it waits for no role
        role = block("aws_iam_role", "dolphin_family_production")
        self.assertIn("depends_on = [aws_organizations_policy_attachment.dolphin_family_roles]", role)
        for last in ("aws_organizations_policy_attachment.dolphin_family_roles", "aws_iam_role_policies_exclusive.dolphin_family_production",
                     "aws_iam_role_policy_attachments_exclusive.dolphin_family_production"):
            self.assertIn(last, names)
        self.assertIn('"ec2:SourceInstanceARN" = local.family_admin_instances', role)
        self.assertIn("prevent_destroy = true", role)
        self.assertIn("jumpbox_role = aws_iam_role.jumpbox_admin[0].arn", SOURCE)

    def test_the_role_looks_after_productions_roles_and_has_no_other_right(self):
        policy = re.search(r'^resource "aws_iam_role_policy" "dolphin_family_production" \{\n(.*?)^\}', SOURCE, re.M | re.S)[1]
        self.assertEqual(re.findall(r'Action\s+= (.*)', policy), ['"iam:*"'])
        self.assertEqual(re.findall(r'Resource\s+= (.*)', policy), ['"arn:aws:iam::${local.dolphin_family_inputs.account}:*/family-prod*"'])
        self.assertIn("policy_arns = []", SOURCE)

    def test_each_rule_is_needed(self):
        """Taken out one at a time, something above is no longer refused."""
        probes = {
            "names": [(INSIDE[0], "rds:DeleteDBInstance", THINGS["rds:DeleteDBInstance"], {}),
                      (INSIDE[0], "ssm:GetParametersByPath", f"arn:aws:ssm:us-west-1:{DOLPHIN}:parameter/", {}),
                      (INSIDE[0], "lambda:CreateEventSourceMapping", "*", {"lambda:FunctionArn": THINGS["lambda:UpdateFunctionCode"]}),
                      (INSIDE[0], "ecs:RunTask", "*", {"ecs:cluster": THINGS["ecs:ExecuteCommand"]}),
                      (INSIDE[0], "ecs:CreateService", "*", {"ecs:task-definition": THINGS["ecs:RegisterTaskDefinition"]}),
                      (INSIDE[0], "ecs:CreateDaemon", "*",
                       {"ecs:daemon-task-definition": f"arn:aws:ecs:us-west-1:{DOLPHIN}:daemon-task-definition/family-prod:1"}), (TASK, "iam:PutRolePolicy", ADMIN, {}),
                      (INSIDE[0], "iam:PassRole", TASK, {}),
                      (INSIDE[0], "iam:UpdateAssumeRolePolicy", SETUP, {})],
            "roles": [(INSIDE[0], "sts:AssumeRole", TASK, {"aws:PrincipalAccount": DOLPHIN}),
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
