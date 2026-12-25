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
DEFINITIONS = [f"arn:aws:ecs:{HERE}:task-definition/{f}{end}" for f in ("example-keys", "example-data") for end in (":3", "")]
CLUSTER = f"arn:aws:ecs:{HERE}:cluster/example-restores"
TOPIC = f"arn:aws:sns:{HERE}:example-restores"
INPUTS = {
    "name": "family-stage", "account_id": ACCOUNT, "region": "us-west-1", "apply_role": "ExampleApply", "person_role": "example-person", "cluster": "example-restores",
    "tasks": {"example-keys": "example-keys-task", "example-data": "example-data-task"}, "execution_role": "example-execution", "buckets": ["example-records", "example-evidence"],
    "alarm": {"rules": ["example-used"], "topic": "example-restores", "publishers": ["example-approver", "example-handout"]},
}


def render(**more):
    body = re.search(r"^locals \{\n(.*?)^\}", MODULE, re.M | re.S)[1]
    text = "".join(f"variable {json.dumps(k)} {{\n  default = {json.dumps(v)}\n}}\n" for k, v in {"starter": None, **INPUTS, **more}.items())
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

    def test_the_rules_of_the_records_and_the_evidence_stay(self):
        """When AWS deletes a record, and who may write one, is said once, when the bucket is made."""
        for bucket in ("arn:aws:s3:::example-records", "arn:aws:s3:::example-evidence"):
            for action in ("PutBucketPolicy", "DeleteBucketPolicy", "PutLifecycleConfiguration", "PutBucketObjectLockConfiguration", "PutBucketVersioning", "PutBucketPublicAccessBlock", "PutReplicationConfiguration", "DeleteBucket", "PutBucketAcl"):
                self.only([], f"s3:{action}", bucket)
            for action, resource in (("GetBucketPolicy", bucket), ("GetLifecycleConfiguration", bucket), ("ListBucket", bucket), ("PutObject", bucket + "/x"), ("GetObject", bucket + "/x")):
                self.only(EVERYONE, f"s3:{action}", resource)  # that is the bucket's own to say
        self.only(EVERYONE, "s3:PutBucketPolicy", "arn:aws:s3:::example-other")

    def test_a_machine_starts_the_rehearsals_task_alone_and_only_while_it_is_named(self):
        """For the days of a rehearsal, beside the owner's own sign-in. The rule is asked, so whatever the role's own policy says by then."""
        starter, rehearsal = ROLE + "example-starter", f"arn:aws:ecs:{HERE}:task-definition/example-rehearsal"
        tasks = {**INPUTS["tasks"], "example-rehearsal": "example-rehearsal-task"}
        there = render(tasks=tasks, starter={"role": "example-starter", "task": "example-rehearsal", "container": "rehearsal"})
        without = render(tasks=tasks)
        self.assertEqual(self.rule, render())
        inside, task = {"ecs:cluster": CLUSTER}, CLUSTER.replace(":cluster/", ":task/") + "/x"
        ask = lambda rule, who, action, resource, **extra: decide(rule, who, action, resource=resource, extra=extra) == "Deny"
        to_a_task = {"iam:PassedToService": "ecs-tasks.amazonaws.com"}
        for end in ("", ":3"):
            self.assertFalse(ask(there, starter, "ecs:RunTask", rehearsal + end, **inside))
            self.assertTrue(ask(without, starter, "ecs:RunTask", rehearsal + end, **inside))
            self.assertFalse(ask(there, PERSON, "ecs:RunTask", rehearsal + end, **inside))
        for other in (*DEFINITIONS, f"arn:aws:ecs:{HERE}:task-definition/anything:1"):
            self.assertTrue(ask(there, starter, "ecs:RunTask", other, **inside), other)
        self.assertFalse(ask(there, starter, "ecs:ExecuteCommand", task, **{"ecs:container-name": "rehearsal"}))
        for named in ({"ecs:container-name": "restore"}, {}):
            self.assertTrue(ask(there, starter, "ecs:ExecuteCommand", task, **named), named)
        self.assertFalse(ask(there, PERSON, "ecs:ExecuteCommand", task, **{"ecs:container-name": "restore"}))
        for role in ("example-rehearsal-task", "example-execution"):
            self.assertFalse(ask(there, starter, "iam:PassRole", ROLE + role, **to_a_task), role)
        for role in (*TASK_ROLES, ROLE + "anything"):
            self.assertTrue(ask(there, starter, "iam:PassRole", role, **to_a_task), role)
        for who in (APPLY, ADMIN, ROOT_USER, *TASK_ROLES):  # nobody else gains by it
            for action, resource, extra in (("ecs:RunTask", rehearsal, inside), ("ecs:ExecuteCommand", task, {"ecs:container-name": "rehearsal"})):
                self.assertTrue(ask(there, who, action, resource, **extra), (who, action))
        self.assertTrue(ask(there, APPLY, "sts:AssumeRole", starter))
        self.assertTrue(ask(there, starter, "ecs:RegisterTaskDefinition", rehearsal))

    def test_whoever_says_what_runs_never_starts_it(self):
        for definition in DEFINITIONS:
            self.only([APPLY], "ecs:RegisterTaskDefinition", definition)
            for start in ("ecs:RunTask", "ecs:StartTask"):
                self.only([PERSON], start, definition, ecs__cluster=CLUSTER)
                self.only([], start, definition, ecs__cluster=CLUSTER + "-other")
                self.only([], start, definition)  # the account's default one
            self.only([APPLY], "ecs:DeleteTaskDefinitions", definition)

    def test_whoever_says_what_runs_starts_nothing_under_another_name_either(self):
        other = f"arn:aws:ecs:{HERE}:task-definition/example-other:1"
        for start in ("ecs:RunTask", "ecs:StartTask"):
            self.only([PERSON], start, other, ecs__cluster=CLUSTER)
            self.only([who for who in EVERYONE if who != APPLY], start, other, ecs__cluster=CLUSTER + "-other")
            self.only([who for who in EVERYONE if who != APPLY], start, other.replace("us-west-1", "us-west-2"), ecs__cluster=CLUSTER.replace("us-west-1", "us-west-2"))
        self.only([who for who in EVERYONE if who != APPLY], "sts:AssumeRole", PERSON)
        for change in ("iam:UpdateAssumeRolePolicy", "iam:PutRolePolicy", "iam:AttachRolePolicy", "iam:DeleteRole", "iam:CreateRole"):
            self.only([APPLY], change, APPLY)

    def test_nothing_starts_one_by_itself(self):
        for service in ("ecs:CreateService", "ecs:UpdateService", "ecs:CreateTaskSet", "ecs:CreateExpressGatewayService", "ecs:UpdateExpressGatewayService"):
            for definition in (*DEFINITIONS, "example-keys", "example-keys:3"):
                self.only([], service, f"arn:aws:ecs:{HERE}:service/example/example", ecs__task_definition=definition)
            # Under a name that isn't a restore's: whoever may register one with a restore's role, the applying role, has nothing started for it
            for more in ({"ecs__task_definition": f"arn:aws:ecs:{HERE}:task-definition/example-other:1"}, {}):
                self.only([who for who in EVERYONE if who != APPLY], service, f"arn:aws:ecs:{HERE}:service/example/example", **more)
            for thing in ("service/example-restores/example", "task-set/example-restores/example/1"):  # nothing else runs in that cluster
                self.only([], service, f"arn:aws:ecs:{HERE}:{thing}", ecs__task_definition=f"arn:aws:ecs:{HERE}:task-definition/example-other:1")
        for action, thing in (("batch:RegisterJobDefinition", "batch:%s:job-definition/example"), ("batch:SubmitJob", "batch:%s:job-definition/example"), ("ecs:RegisterDaemonTaskDefinition", "ecs:%s:daemon-task-definition/example:1"),
                              ("ecs:CreateDaemon", "ecs:%s:daemon/example/example"), ("ecs:UpdateDaemon", "ecs:%s:daemon/example/example")):
            self.only([], action, "arn:aws:" + thing % HERE)

    def test_only_the_person_attaches_and_nobody_changes_what_is_recorded(self):
        for thing in (CLUSTER, f"arn:aws:ecs:{HERE}:task/example-restores/0123"):
            self.only([PERSON], "ecs:ExecuteCommand", thing)
        for task in ("example-restores/0123", "example-other/0123", "0123"):
            self.only([], "ssm:StartSession", f"arn:aws:ecs:{HERE}:task/{task}")
        self.only(EVERYONE, "ssm:StartSession", f"arn:aws:ec2:{HERE}:instance/i-0123456789abcdef0")
        for change in ("ecs:UpdateCluster", "ecs:UpdateClusterSettings", "ecs:DeleteCluster", "ecs:PutClusterCapacityProviders", "ecs:RegisterContainerInstance"):
            self.only([], change, CLUSTER)

    def test_the_roles_go_to_a_task_alone_and_stay_as_they_are(self):
        for role in TASK_ROLES:
            self.only([APPLY, PERSON], "iam:PassRole", role, iam__PassedToService="ecs-tasks.amazonaws.com")
            for service in ("lambda.amazonaws.com", "ec2.amazonaws.com", "scheduler.amazonaws.com"):
                self.only([], "iam:PassRole", role, iam__PassedToService=service)
            self.only([], "iam:PassRole", role)
        for role in (*TASK_ROLES, PERSON, ROLE + "example-execution"):
            for change in ("iam:UpdateAssumeRolePolicy", "iam:PutRolePolicy", "iam:AttachRolePolicy", "iam:DetachRolePolicy", "iam:DeleteRolePolicy", "iam:DeleteRole", "iam:UpdateRole", "iam:UpdateRoleDescription", "iam:CreateRole", "iam:TagRole", "iam:UntagRole",
                           "iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary"):
                self.only([], change, role)

    def test_the_alarm_and_its_way_to_the_owner_stay(self):
        for change in ("events:DeleteRule", "events:DisableRule", "events:PutRule", "events:PutTargets", "events:RemoveTargets"):
            self.only([], change, f"arn:aws:events:{HERE}:rule/example-used")
        for change in ("sns:Unsubscribe", "sns:SetSubscriptionAttributes", "sns:SetTopicAttributes", "sns:DeleteTopic", "sns:AddPermission", "sns:RemovePermission", "sns:PutDataProtectionPolicy"):
            self.only([], change, TOPIC)
            self.only([], change, TOPIC + ":0123")
        for change in ("sns:Subscribe", "sns:ConfirmSubscription"):  # nobody else reads the codes
            self.only([], change, TOPIC)

    def test_only_the_two_functions_tell_the_owner_of_an_approval(self):
        function = lambda name: f"arn:aws:lambda:{HERE}:function:{name}"
        for role in ("example-approver", "example-handout"):
            self.assertFalse(self.refused(ROLE + role, "sns:Publish", TOPIC, **{"lambda:SourceFunctionArn": function(role)}))
            for elsewhere in ({}, {"lambda:SourceFunctionArn": function("example-other")}):  # a session of its role is not the function
                self.assertTrue(self.refused(ROLE + role, "sns:Publish", TOPIC, **elsewhere))
        for elsewhere in ({}, {"lambda:SourceFunctionArn": function("example-approver")}):
            self.only([], "sns:Publish", TOPIC, **elsewhere)
        self.only(EVERYONE, "sns:Publish", TOPIC + "-other")

    def test_the_weekly_test_goes_on_and_the_person_may_start_it(self):
        weekly, cluster = f"arn:aws:ecs:{HERE}:task-definition/family-weekly-restore:4", f"arn:aws:ecs:{HERE}:cluster/family-weekly-restore"
        for who, refused in ((PERSON, False), (ROLE + "family-weekly-restore-schedule", False), (APPLY, True)):
            self.assertEqual(self.refused(who, "ecs:RunTask", weekly, ecs__cluster=cluster), refused, who)
            for role in ("family-weekly-restore", "family-weekly-restore-execution"):
                self.assertFalse(self.refused(who, "iam:PassRole", ROLE + role, iam__PassedToService="ecs-tasks.amazonaws.com"))

    def test_everything_else_in_the_account_goes_on(self):
        other = f"arn:aws:ecs:{HERE}:"
        for action, thing, extra in (
            ("ecs:RegisterTaskDefinition", other + "task-definition/example-keys-other:1", {}), ("ecs:RunTask", other + "task-definition/family-weekly-restore:1", {"ecs__cluster": other + "cluster/x"}),
            ("ecs:ExecuteCommand", other + "cluster/example-restores-other", {}), ("ecs:UpdateCluster", other + "cluster/x", {}), ("ecs:DescribeTasks", other + "task/example-restores/1", {}),
            ("iam:PassRole", ROLE + "example-other", {"iam__PassedToService": "lambda.amazonaws.com"}), ("events:PutRule", f"arn:aws:events:{HERE}:rule/example-other", {}),
            ("sns:SetTopicAttributes", TOPIC + "-other", {}), ("ssm:PutParameter", f"arn:aws:ssm:{HERE}:parameter/example/other", {})):
            self.only([who for who in EVERYONE if (action, who) != ("ecs:RunTask", APPLY)], action, thing, **extra)

    def test_a_name_in_another_form_is_refused_before_it_protects_nothing(self):
        checks = {name: re.findall(r'regex\("(.*?)", ', body) for name, body in re.findall(r'^variable "(\w+)" \{\n(.*?)^\}', MODULE, re.M | re.S)}
        for name, good, bad in (("apply_role", "ExampleApply", APPLY), ("person_role", "example-person", "path/example-person"), ("execution_role", "example-execution", ROLE + "x"),
                                ("cluster", "example-restores", CLUSTER)):
            self.assertEqual([bool(re.search(checks[name][0], value)) for value in (good, bad)], [True, False], name)
        for pattern in checks["tasks"]:
            self.assertFalse(re.search(pattern, "example:3") or re.search(pattern, ROLE + "x"))
        self.assertFalse(re.search(checks["alarm"][0], TOPIC))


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
