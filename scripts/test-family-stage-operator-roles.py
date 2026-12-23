#!/usr/bin/env python3
"""family-stage-operator-roles.tf: one role looks at Family's staging service, one registers its task definitions and points
that service at them, and everything else is refused.

Terraform's console renders the file's own policies in an empty module (no providers, credentials or network), and a small
evaluator of exactly the operators they use decides each request. That is evidence about the policy text, not a live refusal.

Run from the repo root:  python3 -S -B scripts/test-family-stage-operator-roles.py
"""
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TF = (ROOT / "family-stage-operator-roles.tf").read_text()
PARITY = (ROOT / "nextjs-dev-fcvm-parity.tf").read_text()
MEMBERS = (ROOT / "nextjs-ct-user-data.tf").read_text()

STAGE, OTHER = "111122223333", "444455556666"  # the Family account, and any other (production's, this repository's)
REGION = "us-west-1"
DEV = f"arn:aws:iam::{OTHER}:role/example-dev-role"
HERE = {"aws:RequestedRegion": REGION}
ELSEWHERE = {"aws:RequestedRegion": "us-west-2"}


def ecs(what, account=STAGE, region=REGION):
    return f"arn:aws:ecs:{region}:{account}:{what}"


def role(name, account=STAGE):
    return f"arn:aws:iam::{account}:role/{name}"


SERVICE = ecs("service/family/family")
CLUSTER = {"ecs:cluster": ecs("cluster/family")}
TO_A_TASK = {"iam:PassedToService": "ecs-tasks.amazonaws.com"}
LOGS = f"arn:aws:logs:{REGION}:{STAGE}:log-group:"
API_IMAGES = f"arn:aws:ecr:{REGION}:{STAGE}:repository/family/api"


def render():
    blocks = re.findall(r"^locals \{\n(.*?)^\}", TF, re.M | re.S)
    assert len(blocks) == 2, "the inputs, then the policies"
    given = json.dumps({"account_id": STAGE, "region": REGION, "trusted": DEV})
    text = f"locals {{\n  family_stage_operator = {given}\n}}\nlocals {{\n{blocks[1]}}}\n"
    wanted = ("jsonencode({ trust = jsondecode(local.family_stage_operator_trust), read = jsondecode(local.family_stage_read_policy),"
              " release = jsondecode(local.family_stage_release_policy) })\n")
    with tempfile.TemporaryDirectory(prefix="family-stage-operator-") as tmp:
        Path(tmp, "main.tf").write_text(text)
        out = subprocess.run(["terraform", "console", "-no-color"], input=wanted, capture_output=True, text=True, cwd=tmp, timeout=60)
    assert out.returncode == 0 and not out.stderr.strip(), out.stderr
    return json.loads(json.loads(out.stdout))


POLICIES = render()


def as_list(value):
    return [value] if isinstance(value, str) else list(value)


def holds(op, key, expected, request):
    """Only the operators these policies use. An absent key fails a plain operator and passes an IfExists one."""
    actual = request.get(key)
    if actual is None:
        assert op in ("StringEquals", "ArnEquals", "ArnLikeIfExists", "StringEqualsIfExists"), f"unmodelled operator {op}"
        return op.endswith("IfExists")
    if op in ("StringEquals", "StringEqualsIfExists"):
        return actual in as_list(expected)
    if op in ("ArnEquals", "ArnLikeIfExists"):  # IAM treats both as ArnLike
        return any(fnmatchcase(actual, e) for e in as_list(expected))
    raise AssertionError(f"unmodelled operator {op}")


def allowed(name, action, resource="*", request=None):
    for s in POLICIES[name]["Statement"]:
        assert set(s) <= {"Sid", "Effect", "Action", "Resource", "Condition"} and s["Effect"] == "Allow", s
        if (any(fnmatchcase(action.lower(), a.lower()) for a in as_list(s["Action"]))
                and any(fnmatchcase(resource, r) for r in as_list(s["Resource"]))
                and all(holds(op, k, v, request or {}) for op, kv in s.get("Condition", {}).items() for k, v in kv.items())):
            return True
    return False


LOOKING = [
    ("ecs:DescribeServices", SERVICE), ("ecs:ListServiceDeployments", SERVICE),
    ("ecs:DescribeServiceDeployments", ecs("service-deployment/family/family/abc")),
    ("ecs:DescribeServiceRevisions", ecs("service-revision/family/family/123")),
    ("ecs:DescribeTasks", ecs("task/family/abc")), ("ecs:ListTasks", "*", CLUSTER),
    ("ecs:DescribeTaskDefinition", "*", HERE), ("ecs:ListTaskDefinitions", "*", HERE),
    ("ecr:DescribeImages", API_IMAGES),
]
# GetLogEvents is decided on the stream, the other two on the group.
READING_LOGS = [(action, LOGS + group + end)
                for group in ("/family/nonprod", "/aws/lambda/family-stage-api-release")
                for action, end in (("logs:FilterLogEvents", ":*"), ("logs:DescribeLogStreams", ":*"),
                                    ("logs:GetLogEvents", ":log-stream:api/api/abc"))]
ALARMS = f"arn:aws:cloudwatch:{REGION}:{STAGE}:alarm:"
NUMBERS = [("cloudwatch:GetMetricData", "*", HERE), ("cloudwatch:DescribeAlarms", ALARMS + "*")]
RELEASING = [
    ("ecs:RegisterTaskDefinition", ecs("task-definition/family:12")),
    ("ecs:DeregisterTaskDefinition", "*", HERE),
    ("ecs:UpdateService", SERVICE, {"ecs:task-definition": ecs("task-definition/family:12")}),
    ("ecs:UpdateService", SERVICE, {"ecs:enable-execute-command": "false"}),
    ("ecs:UpdateService", SERVICE),
    ("iam:PassRole", role("family-task"), TO_A_TASK),
    ("iam:PassRole", role("family-task-execution"), TO_A_TASK),
]
# What neither role may do.
REFUSED = [
    # Another service, cluster, task family, Region or account.
    ("ecs:UpdateService", ecs("service/family/other")), ("ecs:UpdateService", ecs("service/other/family")),
    ("ecs:UpdateService", ecs("service/family/family", OTHER)), ("ecs:UpdateService", ecs("service/family/family", region="us-west-2")),
    ("ecs:UpdateService", SERVICE, {"ecs:task-definition": ecs("task-definition/family-prod:3")}),
    ("ecs:UpdateService", SERVICE, {"ecs:task-definition": ecs("task-definition/family:3", OTHER)}),
    ("ecs:RegisterTaskDefinition", ecs("task-definition/family-prod:1")), ("ecs:RegisterTaskDefinition", ecs("task-definition/other:1")),
    ("ecs:RegisterTaskDefinition", ecs("task-definition/family:1", OTHER)),
    ("ecs:DeregisterTaskDefinition", "*", ELSEWHERE), ("ecs:DescribeTaskDefinition", "*", ELSEWHERE),
    ("ecs:DescribeServices", ecs("service/family/family", OTHER)), ("ecs:DescribeServices", ecs("service/other/other")),
    ("ecs:ListTasks", "*", {"ecs:cluster": ecs("cluster/other")}), ("ecs:ListTasks", "*"),
    ("ecs:DescribeTasks", ecs("task/other/abc")), ("ecs:DescribeTasks", ecs("task/family/abc", OTHER)),
    ("ecs:DescribeServiceDeployments", ecs("service-deployment/other/other/abc")),
    ("ecs:DescribeServiceRevisions", ecs("service-revision/other/other/123")),
    ("ecr:DescribeImages", API_IMAGES.replace("family/api", "other/api")), ("ecr:DescribeImages", API_IMAGES.replace(STAGE, OTHER)),
    # A shell into the task, a task outside the service, the service or its cluster gone.
    ("ecs:UpdateService", SERVICE, {"ecs:enable-execute-command": "true"}), ("ecs:ExecuteCommand", ecs("task/family/abc")),
    ("ecs:RunTask", ecs("task-definition/family:12")), ("ecs:StartTask", ecs("task-definition/family:12")),
    ("ecs:StopTask", ecs("task/family/abc")), ("ecs:CreateService", SERVICE), ("ecs:DeleteService", SERVICE),
    ("ecs:DeleteTaskDefinitions", ecs("task-definition/family:12")), ("ecs:DeleteCluster", ecs("cluster/family")),
    ("ecs:TagResource", ecs("task-definition/family:12")),
    # Any other role, or those two to anything but a task.
    ("iam:PassRole", role("family-terraform"), TO_A_TASK), ("iam:PassRole", role("OrganizationAccountAccessRole"), TO_A_TASK),
    ("iam:PassRole", role("family-stage-key-broker"), TO_A_TASK), ("iam:PassRole", role("family-stage-release"), TO_A_TASK),
    ("iam:PassRole", role("family-task", OTHER), TO_A_TASK), ("iam:PassRole", role("family-task")),
    ("iam:PassRole", role("family-task"), {"iam:PassedToService": "lambda.amazonaws.com"}),
    ("sts:AssumeRole", role("family-terraform")), ("sts:AssumeRole", role("family-task")),
    ("iam:PutRolePolicy", role("family-stage-release")), ("iam:UpdateAssumeRolePolicy", role("family-task")),
    ("iam:CreateRole", role("example")), ("iam:AttachRolePolicy", role("family-task")),
    # Secrets, Terraform's state, the database, keys.
    ("secretsmanager:GetSecretValue", f"arn:aws:secretsmanager:{REGION}:{STAGE}:secret:family/nonprod/example"),
    ("secretsmanager:ListSecrets", "*"), ("ssm:GetParameter", f"arn:aws:ssm:{REGION}:{STAGE}:parameter/example"),
    ("s3:GetObject", f"arn:aws:s3:::family-terraform-state-{STAGE}/family.tfstate"),
    ("s3:ListBucket", f"arn:aws:s3:::family-terraform-state-{STAGE}"),
    ("rds:DescribeDBInstances", "*"), ("rds-data:ExecuteStatement", "*"),
    ("rds-db:connect", f"arn:aws:rds-db:{REGION}:{STAGE}:dbuser:example/example"),
    ("kms:Decrypt", f"arn:aws:kms:{REGION}:{STAGE}:key/example"), ("dynamodb:GetItem", f"arn:aws:dynamodb:{REGION}:{STAGE}:table/example"),
    # The images (the release tag is the deploy workflow's), and the release function itself.
    ("ecr:PutImage", API_IMAGES), ("ecr:BatchDeleteImage", API_IMAGES), ("ecr:BatchGetImage", API_IMAGES),
    ("ecr:GetAuthorizationToken", "*"), ("lambda:InvokeFunction", f"arn:aws:lambda:{REGION}:{STAGE}:function:family-stage-api-release"),
    # Numbers of another Region, and anything with an alarm or a metric but reading its values.
    ("cloudwatch:GetMetricData", "*", ELSEWHERE), ("cloudwatch:PutMetricData", "*", HERE), ("cloudwatch:SetAlarmState", "*", HERE),
    ("cloudwatch:DisableAlarmActions", "*", HERE), ("cloudwatch:DeleteAlarms", "*", HERE), ("cloudwatch:DescribeAlarms", ALARMS.replace(REGION, "us-east-1") + "*"),
    ("cloudwatch:DescribeAlarms", ALARMS.replace(STAGE, OTHER) + "*"), ("cloudwatch:PutMetricAlarm", ALARMS + "family-staging-memory"),
    ("cloudwatch:DeleteAlarms", ALARMS + "family-staging-memory"),
    # Other logs, and changing any.
    ("logs:GetLogEvents", LOGS + "/aws/rds/instance/family/postgresql:log-stream:a"),
    ("logs:GetLogEvents", LOGS.replace(STAGE, OTHER) + "/family/nonprod:log-stream:a"),
    ("logs:GetLogEvents", LOGS.replace(REGION, "us-west-2") + "/family/nonprod:log-stream:a"),
    ("logs:FilterLogEvents", LOGS + "/family/nonprod-other:*"), ("logs:DeleteLogGroup", LOGS + "/family/nonprod:*"),
    ("logs:PutLogEvents", LOGS + "/family/nonprod:log-stream:a"), ("logs:DeleteLogStream", LOGS + "/family/nonprod:log-stream:a"),
]


class Decisions(unittest.TestCase):
    def each(self, name, requests, expected):
        for r in requests:
            with self.subTest(role=name, request=r):
                self.assertEqual(allowed(name, *r), expected)

    def test_the_reader_sees_the_service_its_logs_and_its_numbers(self):
        self.each("read", LOOKING + READING_LOGS + NUMBERS, True)

    def test_the_reader_changes_nothing(self):
        self.each("read", RELEASING, False)
        verbs = {a.split(":")[1] for s in POLICIES["read"]["Statement"] for a in as_list(s["Action"])}
        self.assertEqual([v for v in verbs if not re.match(r"(Describe|List|Get|Filter)[A-Z]", v)], [])

    def test_the_releaser_does_its_one_job_and_reads_no_logs(self):
        self.each("release", LOOKING + RELEASING, True)
        self.each("release", READING_LOGS + NUMBERS, False)

    def test_everything_else_is_refused_to_both(self):
        self.each("read", REFUSED, False)
        self.each("release", REFUSED, False)

    def test_no_action_is_a_pattern_and_every_grant_is_known(self):
        known = {r[0] for r in LOOKING + READING_LOGS + NUMBERS + RELEASING}
        for name in ("read", "release"):
            granted = {a for s in POLICIES[name]["Statement"] for a in as_list(s["Action"])}
            self.assertLessEqual(granted, known, name)

    def test_a_grant_on_everything_has_a_condition(self):
        for name in ("read", "release"):
            for s in POLICIES[name]["Statement"]:
                if s["Resource"] == "*":
                    self.assertTrue(s.get("Condition"), s["Sid"])


class Wiring(unittest.TestCase):
    def test_only_the_owners_dev_role_takes_them(self):
        self.assertEqual(POLICIES["trust"]["Statement"], [
            {"Sid": "OwnersNextjsContainer", "Effect": "Allow", "Principal": {"AWS": DEV}, "Action": "sts:AssumeRole"}])
        self.assertIn("trusted    = aws_iam_role.nextjs_dev.arn", TF)
        self.assertRegex(PARITY, r'Sid      = "FamilyStageOperator"\n\s+Effect   = "Allow"\n\s+Action   = "sts:AssumeRole"\n'
                                 r"\s+Resource = \[aws_iam_role\.family_stage_read\.arn, aws_iam_role\.family_stage_release\.arn\]")

    def test_members_are_denied_every_role(self):
        self.assertRegex(MEMBERS, r'Sid      = "OwnerOnlyRoles"\n\s+Effect   = "Deny"\n\s+Action   = \["sts:AssumeRole",[^\n]*\n\s+Resource = "\*"')

    def test_each_role_is_in_the_staging_account_with_its_one_policy(self):
        for name in ("read", "release"):
            made = re.search(r'^resource "aws_iam_role" "family_stage_%s" \{\n(.*?)^\}' % name, TF, re.M | re.S)[1]
            given = re.search(r'^resource "aws_iam_role_policy" "family_stage_%s" \{\n(.*?)^\}' % name, TF, re.M | re.S)[1]
            self.assertRegex(made, r"provider\s+= aws\.family\n")
            self.assertRegex(made, r"assume_role_policy\s+= local\.family_stage_operator_trust\n")
            self.assertRegex(given, r"provider\s+= aws\.family\n")
            self.assertRegex(given, r"role\s+= aws_iam_role\.family_stage_%s\.id\n" % name)
            self.assertRegex(given, r"policy\s+= local\.family_stage_%s_policy\n" % name)
        self.assertEqual(sorted(re.findall(r'^resource "(\w+)"', TF, re.M)), ["aws_iam_role"] * 2 + ["aws_iam_role_policy"] * 2)


if __name__ == "__main__":
    unittest.main(buffer=True)
