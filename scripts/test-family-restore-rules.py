#!/usr/bin/env python3
"""Offline contracts for who may start a restore of a Family environment (modules/family-restore-rules, family-restore-rules.tf; dolphin-labs
docs/family/RESTORE-RUNNER.md, "The record of a run, and the alarm").

Renders the module's own rule with Terraform's console (no providers, no AWS, no network) and decides each request with the evaluator
scripts/test-family-key-broker.py uses. This is evidence about the policy text, not a live refusal.

Run from the repo root:  python3 -S -B scripts/test-family-restore-rules.py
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
decide, ACCOUNT = broker.decide, broker.ACCOUNT

MODULE = (ROOT / "modules/family-restore-rules/main.tf").read_text()
HERE = f"us-west-1:{ACCOUNT}"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/"
APPLY, PERSON, ADMIN, ROOT_USER = ROLE + "ExampleApply", ROLE + "example-person", ROLE + "example-admin", f"arn:aws:iam::{ACCOUNT}:root"
TASK_ROLES = [ROLE + "example-keys-task", ROLE + "example-data-task"]
EVERYONE = [APPLY, PERSON, ADMIN, ROOT_USER, *TASK_ROLES]
DEFINITIONS = [f"arn:aws:ecs:{HERE}:task-definition/{f}:3" for f in ("example-keys", "example-data")]
CLUSTER = f"arn:aws:ecs:{HERE}:cluster/example-restores"
TOPIC = f"arn:aws:sns:{HERE}:example-restores"
INPUTS = {
    "name": "family-stage", "account_id": ACCOUNT, "region": "us-west-1", "apply_role": "ExampleApply", "person_role": "example-person", "cluster": "example-restores",
    "tasks": {"example-keys": "example-keys-task", "example-data": "example-data-task"}, "image_parameter": "example/image",
    "alarm": {"rules": ["example-used"], "topic": "example-restores"},
}


def render():
    body = re.search(r"^locals \{\n(.*?)^\}", MODULE, re.M | re.S)[1]
    text = "".join(f"variable {json.dumps(k)} {{\n  default = {json.dumps(v)}\n}}\n" for k, v in INPUTS.items())
    with tempfile.TemporaryDirectory(prefix="family-restore-rules-test-") as tmp:
        Path(tmp, "main.tf").write_text(text + "locals {\n" + body + "}\n")
        out = subprocess.run(["terraform", "console", "-no-color"], input="local.rule\n", capture_output=True, text=True, cwd=tmp, check=True, timeout=60)
    return json.loads(json.loads(out.stdout.strip()))


class Rules(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rule = render()

    def refused(self, who, action, resource, **extra):
        answer = decide(self.rule, who, action, resource=resource, extra={k.replace("__", ":").replace("_", "-") if "__" in k else k: v for k, v in extra.items()})
        self.assertIn(answer, ("Deny", "NoGrant"))  # it gives nobody a right
        return answer == "Deny"

    def only(self, may, action, resource, **extra):
        for who in EVERYONE:
            self.assertEqual(self.refused(who, action, resource, **extra), who not in may, (who, action, resource))

    def test_it_only_refuses(self):
        self.assertEqual({s["Effect"] for s in self.rule["Statement"]}, {"Deny"})
        self.assertEqual(len({s["Sid"] for s in self.rule["Statement"]}), len(self.rule["Statement"]))

    def test_whoever_says_what_runs_never_starts_it(self):
        for definition in DEFINITIONS:
            self.only([APPLY], "ecs:RegisterTaskDefinition", definition)
            for start in ("ecs:RunTask", "ecs:StartTask"):
                self.only([PERSON], start, definition, ecs__cluster=CLUSTER)
                self.only([], start, definition, ecs__cluster=CLUSTER + "-other")
                self.only([], start, definition)  # the account's default one
        for change in ("ssm:PutParameter", "ssm:DeleteParameter", "ssm:DeleteParameters", "ssm:LabelParameterVersion"):
            self.only([APPLY], change, f"arn:aws:ssm:{HERE}:parameter/example/image")

    def test_nothing_starts_one_by_itself(self):
        for service in ("ecs:CreateService", "ecs:UpdateService", "ecs:CreateTaskSet", "ecs:CreateExpressGatewayService"):
            for definition in DEFINITIONS:
                self.only([], service, f"arn:aws:ecs:{HERE}:service/example/example", ecs__task_definition=definition)
            self.only(EVERYONE, service, f"arn:aws:ecs:{HERE}:service/example/example", ecs__task_definition=f"arn:aws:ecs:{HERE}:task-definition/example-other:1")

    def test_only_the_person_attaches_and_nobody_changes_what_is_recorded(self):
        for thing in (CLUSTER, f"arn:aws:ecs:{HERE}:task/example-restores/0123"):
            self.only([PERSON], "ecs:ExecuteCommand", thing)
        for change in ("ecs:UpdateCluster", "ecs:UpdateClusterSettings", "ecs:DeleteCluster", "ecs:PutClusterCapacityProviders"):
            self.only([], change, CLUSTER)

    def test_the_roles_go_to_a_task_alone_and_stay_as_they_are(self):
        for role in TASK_ROLES:
            self.only([APPLY, PERSON], "iam:PassRole", role, iam__PassedToService="ecs-tasks.amazonaws.com")
            for service in ("lambda.amazonaws.com", "ec2.amazonaws.com", "scheduler.amazonaws.com"):
                self.only([], "iam:PassRole", role, iam__PassedToService=service)
        for role in (*TASK_ROLES, PERSON):
            for change in ("iam:UpdateAssumeRolePolicy", "iam:PutRolePolicy", "iam:AttachRolePolicy", "iam:DetachRolePolicy", "iam:DeleteRolePolicy", "iam:DeleteRole", "iam:UpdateRole",
                           "iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary"):
                self.only([], change, role)

    def test_the_alarm_and_its_way_to_the_owner_stay(self):
        for change in ("events:DeleteRule", "events:DisableRule", "events:PutRule", "events:PutTargets", "events:RemoveTargets"):
            self.only([], change, f"arn:aws:events:{HERE}:rule/example-used")
        for change in ("sns:Unsubscribe", "sns:SetSubscriptionAttributes", "sns:SetTopicAttributes", "sns:DeleteTopic", "sns:AddPermission", "sns:RemovePermission", "sns:PutDataProtectionPolicy"):
            self.only([], change, TOPIC)
            self.only([], change, TOPIC + ":0123")
        self.only(EVERYONE, "sns:Publish", TOPIC)

    def test_everything_else_in_the_account_goes_on(self):
        other = f"arn:aws:ecs:{HERE}:"
        for action, thing, extra in (
            ("ecs:RegisterTaskDefinition", other + "task-definition/example-keys-other:1", {}), ("ecs:RunTask", other + "task-definition/family-weekly-restore:1", {"ecs__cluster": other + "cluster/x"}),
            ("ecs:ExecuteCommand", other + "cluster/example-restores-other", {}), ("ecs:UpdateCluster", other + "cluster/x", {}), ("ecs:DescribeTasks", other + "task/example-restores/1", {}),
            ("iam:PassRole", ROLE + "example-other", {"iam__PassedToService": "lambda.amazonaws.com"}), ("events:PutRule", f"arn:aws:events:{HERE}:rule/example-other", {}),
            ("sns:SetTopicAttributes", TOPIC + "-other", {}), ("ssm:PutParameter", f"arn:aws:ssm:{HERE}:parameter/example/other", {})):
            self.only(EVERYONE, action, thing, **extra)


class Root(unittest.TestCase):
    TF = (ROOT / "family-restore-rules.tf").read_text()

    def test_it_is_off(self):
        self.assertRegex(self.TF, r"family_restores\s+= \{\}\n")
        self.assertRegex(self.TF, r"family_restore_records\s+= \[\]\n")

    def test_the_trail_takes_the_records_once_they_are_named_and_keeps_what_it_takes(self):
        trail = re.search(r'^resource "aws_cloudtrail" "security" \{\n(.*?)^\}', (ROOT / "security-monitoring.tf").read_text(), re.M | re.S)[1]
        self.assertIn('for_each = length(local.family_restore_records) > 0 ? [local.family_restore_records] : []', trail)
        for name in ("All management events", "Sensitive S3 object access", "Family key locks", "Family restores: the copies and the records"):
            self.assertEqual(trail.count(f'name = "{name}"'), 1)

    def test_no_container_runs_in_the_second_region(self):
        # production's and the backup account's rule there lets through what is named, and nothing of the container service is
        accounts = (ROOT / "family-production-accounts.tf").read_text()
        self.assertGreater(len(re.findall(r'^\s+"(?:s3|kms|rds):', accounts, re.M)), 20)
        self.assertNotRegex(accounts, r'"(?:ecs:|\*)')
        shared = re.search(r"dolphin_region_scp_global_actions\s*=\s*\[(.*?)\]", "\n".join(p.read_text() for p in ROOT.glob("*.tf")), re.S)[1]
        self.assertNotRegex(shared, r'"(?:ecs|\*)[:"]')


if __name__ == "__main__":
    unittest.main(buffer=True)
