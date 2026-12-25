#!/usr/bin/env python3
"""Offline contracts for the key that opens the copies of Family's keys (modules/family-recovery-key,
family-recovery-key.tf; dolphin-labs docs/family/KEY-COPIES.md, "The recovery key").

Renders the module's own policy locals with Terraform's console (no providers, no AWS, no network) and decides each
request with the evaluator scripts/test-family-key-broker.py uses. This is evidence about the policy text, not a live
refusal: the README's checks after an apply are that.

Run from the repo root:  python3 -S -B scripts/test-family-recovery-key.py
"""
from datetime import date
from fnmatch import fnmatchcase
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("family_key_copies_test", ROOT / "scripts" / "test-family-key-copies.py")
copies = importlib.util.module_from_spec(spec)
spec.loader.exec_module(copies)
broker, ACCOUNT, ADMIN, OTHERS, IN_ACCOUNT, BUCKET = copies.broker, copies.ACCOUNT, copies.ADMIN, copies.OTHERS, copies.IN_ACCOUNT, copies.BUCKET

known = broker.condition_holds


def condition_holds(op, key, expected, request):
    value = request.get(key)
    if op == "NumericEquals":
        return value is not None and float(value) == float(expected)
    if op == "NumericNotEquals":  # true when the request doesn't say
        return value is None or float(value) != float(expected)
    if op == "DateGreaterThanEquals":  # both written the same way, to the second, in UTC
        return value is not None and value >= expected
    if op == "ArnLike":
        return value is not None and any(fnmatchcase(value, e) for e in broker.as_list(expected))
    return known(op, key, expected, request)


broker.condition_holds = condition_holds
decide = broker.decide

KEY = f"arn:aws:kms:us-west-1:{ACCOUNT}:key/01234567-89ab-4cde-8123-456789abcdef"
RESTORE = f"arn:aws:iam::{ACCOUNT}:role/family-stage-key-copies-restore"
APPROVER, HANDOUT, CHECK, PHONE, PRACTICE, OPERATOR, KEY_END = (f"arn:aws:iam::{ACCOUNT}:role/family-stage-recovery-{r}" for r in ("approver", "handout", "check", "phone", "practice", "operator", "key-end"))
RUNNER = f"arn:aws:iam::{ACCOUNT}:role/family-stage-restore-keys"  # the restore's task
APPROVES, HANDS_OUT, LOOKS, SENDS = (f"arn:aws:lambda:us-west-1:{ACCOUNT}:function:family-stage-recovery-{f}" for f in ("approver", "handout", "check", "phone"))
BOT = f"arn:aws:secretsmanager:us-west-1:{ACCOUNT}:secret:family-stage-recovery/telegram-AbCdEf"
APPROVALS, USES = (f"arn:aws:dynamodb:us-west-1:{ACCOUNT}:table/family-stage-recovery-{t}" for t in ("approvals", "uses"))
RULES = f"arn:aws:ssm:us-west-1:{ACCOUNT}:parameter/family/family-stage-recovery/rules"
READY = RULES.replace("/rules", "/ready")
OPENED_SET = RULES.replace("/rules", "/opened-set")  # read by modules/family-key-copies
TOPIC = f"arn:aws:sns:us-west-1:{ACCOUNT}:family-stage-restore-uses"
MADE_UP_KEY, MADE_UP = KEY.replace("0123", "7777"), f"arn:aws:s3:::family-stage-recovery-practice-{ACCOUNT}"
A_TASK = f"arn:aws:ecs:us-west-1:{ACCOUNT}:task/family-stage-restores/" + "a" * 32
RESTORES = {"cluster": "family-stage-restores", "vpc": "vpc-0123456789abcdef0", "subnets": ["subnet-0123456789abcdef0"], "security_groups": ["sg-0123456789abcdef0"],
            "topic": "family-stage-restore-uses", "runner": {"family": "family-stage-restore-keys", "role": "family-stage-restore-keys", "containers": ["restore"]}}
MANAGEMENT = "arn:aws:iam::444455556666:role/ExampleJumpboxRole"
MACHINE = "arn:aws:ec2:us-west-1:444455556666:instance/i-0123456789abcdef0"
ROLES = [RESTORE, APPROVER, HANDOUT, CHECK, PHONE, PRACTICE, OPERATOR, KEY_END]
HERE = [ADMIN, *ROLES, RUNNER, copies.COPIER, copies.PURGE, copies.WATCH, *IN_ACCOUNT]
ANYWHERE = [*HERE, MANAGEMENT, *[o for o in OTHERS if o not in IN_ACCOUNT]]
OAEP = {"kms:EncryptionAlgorithm": "RSAES_OAEP_SHA_256"}
WINDOW = "kms:ScheduleKeyDeletionPendingWindowInDays"
NEVER = ("kms:CreateGrant", "kms:DisableKey", "kms:PutKeyPolicy", "kms:ReEncryptFrom", "kms:ReEncryptTo", "kms:ReplicateKey", "kms:RevokeGrant")


def render(rehearsal=None, people=(), serves=None):
    body = re.search(r"^locals \{\n(.*?)^\}", (ROOT / "modules/family-recovery-key/policies.tf").read_text(), re.M | re.S)[1]
    inputs = {
        "name": "family-stage", "account_id": ACCOUNT, "region": "us-west-1", "admin_role_arn": ADMIN,
        "copies": {"bucket": BUCKET.rsplit(":", 1)[1], "log_group": "/family/family-stage-key-copies"},
        "operator_role_arn": MANAGEMENT, "restores": RESTORES, "rehearsal": rehearsal, "people": list(people), "serves": serves,
    }
    text = "".join(f"variable {json.dumps(k)} {{\n  default = {json.dumps(v)}\n}}\n" for k, v in inputs.items())
    names = ["key_policy", "restore_trust", "restore_policy", "function_trust", "approver_policy", "handout_policy", "check_policy", "phone_policy", "secret_policy", "practice_policy", "practice_key_policy", "person_trust", "operator_policy",
             "key_end_policy", "inside_rule", "outside_rule"]
    expression = ("jsonencode({ " + ", ".join(f"{n} = jsondecode(local.{n})" for n in names)
                  + ", tables = { for name, policy in local.table_policy : name => jsondecode(policy) }, sessions = local.sessions, purposes = keys(local.sessions)"
                  + ", inside_size = length(local.inside_rule), outside_size = length(local.outside_rule) })\n")
    with tempfile.TemporaryDirectory(prefix="family-recovery-key-test-") as tmp:
        Path(tmp, "main.tf").write_text(text + "locals {\n  key_arn = " + json.dumps(KEY) + "\n  practice_key_arn = " + json.dumps(MADE_UP_KEY) + "\n" + body + "}\n")
        out = subprocess.run(["terraform", "console", "-no-color"], input=expression, capture_output=True, text=True,
                             cwd=tmp, check=True, timeout=60)
    return json.loads(json.loads(out.stdout.strip()))


class RecoveryKeyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = render()

    def each(self, who, action, resource="*", **extra):
        """The key's policy and the two rules, for one request."""
        inside = decide(self.r["inside_rule"], who, action, resource=resource, extra=extra) if who in HERE else "not bound"
        return decide(self.r["key_policy"], who, action, extra=extra), inside, decide(self.r["outside_rule"], who, action, resource=resource, extra=extra)

    def test_only_a_restore_opens_a_copy(self):
        self.assertEqual(self.each(RESTORE, "kms:Decrypt", KEY, **OAEP), ("Allow", "NoGrant", "NoGrant"))
        self.assertEqual(decide(self.r["restore_policy"], RESTORE, "kms:Decrypt", resource=KEY), "Allow")
        self.assertEqual(self.each(RESTORE, "kms:Decrypt", KEY, **{"kms:EncryptionAlgorithm": "RSAES_OAEP_SHA_1"})[0], "NoGrant")
        for who in [w for w in ANYWHERE if w != RESTORE]:
            key, inside, outside = self.each(who, "kms:Decrypt", KEY, **OAEP)
            self.assertEqual((key, outside), ("Deny", "Deny"), who)
            self.assertIn(inside, ("Deny", "not bound"), who)

    def test_nobody_loosens_the_key_the_role_we_apply_with_included(self):
        for who in ANYWHERE:
            for action in NEVER:
                key, inside, outside = self.each(who, action, KEY)
                self.assertEqual(outside, "Deny", (who, action))
                self.assertIn(inside, ("Deny", "not bound"), (who, action))
                # KMS takes no key policy that its writer couldn't change again, so there the two rules alone refuse
                self.assertEqual(key, "Allow" if (who, action) == (ADMIN, "kms:PutKeyPolicy") else "NoGrant" if action in ("kms:PutKeyPolicy", "kms:RevokeGrant") else "Deny", (who, action))

    def test_the_keys_end_is_one_roles_to_ask_for_and_thirty_days_away(self):
        self.assertEqual(self.each(KEY_END, "kms:ScheduleKeyDeletion", KEY, **{WINDOW: "30"}), ("Allow", "NoGrant", "NoGrant"))
        self.assertEqual(decide(self.r["key_end_policy"], KEY_END, "kms:ScheduleKeyDeletion", resource=KEY), "Allow")
        for window in ({WINDOW: "7"}, {WINDOW: "29"}, {}):
            self.assertEqual(self.each(KEY_END, "kms:ScheduleKeyDeletion", KEY, **window)[0], "Deny", window)
        for who in [w for w in ANYWHERE if w != KEY_END]:
            key, inside, outside = self.each(who, "kms:ScheduleKeyDeletion", KEY, **{WINDOW: "30"})
            self.assertEqual((key, outside), ("Deny", "Deny"), who)
            self.assertIn(inside, ("Deny", "not bound"), who)

    def test_its_end_can_be_called_off_and_terraform_can_read_it(self):
        for action in ("CancelKeyDeletion", "EnableKey", "DescribeKey", "GetKeyPolicy", "GetPublicKey", "ListResourceTags"):
            self.assertEqual(self.each(ADMIN, f"kms:{action}", KEY), ("Allow", "NoGrant", "NoGrant"), action)
        for action in ("CancelKeyDeletion", "EnableKey"):  # whoever may ask for the end may take that back, also without the management account's apply
            self.assertEqual(self.each(KEY_END, f"kms:{action}", KEY), ("Allow", "NoGrant", "NoGrant"), action)
            self.assertEqual(decide(self.r["key_end_policy"], KEY_END, f"kms:{action}", resource=KEY), "Allow")
        for who in [w for w in ANYWHERE if w not in (ADMIN, KEY_END)]:  # no path through the account's own policies either
            self.assertEqual(decide(self.r["key_policy"], who, "kms:EnableKey"), "NoGrant", who)

    def test_the_restores_session_comes_from_the_hand_out_with_an_approvals_id(self):
        trust, named = self.r["restore_trust"], {"sts:SourceIdentity": "approval-x"}
        for call in ("sts:AssumeRole", "sts:SetSourceIdentity"):
            self.assertEqual(decide(trust, HANDOUT, call, extra=named), "Allow")
            self.assertEqual(decide(trust, HANDOUT, call), "NoGrant")
            self.assertEqual(decide(trust, HANDOUT, call, extra={"sts:SourceIdentity": "someone"}), "NoGrant")
            for who in [w for w in ANYWHERE if w != HANDOUT]:
                self.assertEqual(decide(trust, who, call, extra=named), "NoGrant", who)

    def test_another_function_with_the_same_role_gets_no_session(self):
        for call in ("sts:AssumeRole", "sts:SetSourceIdentity"):
            for policy in ("inside_rule", "handout_policy"):
                good = decide(self.r[policy], HANDOUT, call, resource=RESTORE, extra={"lambda:SourceFunctionArn": HANDS_OUT})
                self.assertEqual(good, "Allow" if policy == "handout_policy" else "NoGrant")
                for elsewhere in ({"lambda:SourceFunctionArn": APPROVES}, {"lambda:SourceFunctionArn": HANDS_OUT + "2"}, {}):
                    for taken in (RESTORE, PRACTICE):
                        self.assertEqual(decide(self.r[policy], HANDOUT, call, resource=taken, extra=elsewhere), "NoGrant" if policy == "handout_policy" else "Deny")
            self.assertEqual(decide(self.r["inside_rule"], ADMIN, call, resource=ADMIN), "NoGrant")

    # The next three are what the switch waits for (Hold): AWS itself keeps the two halves apart, whatever the functions' code does.
    def test_aws_refuses_a_restores_task_an_approval(self):
        rule = self.r["inside_rule"]
        for who in (RUNNER, HANDOUT, RESTORE):
            for function in (APPROVES, APPROVES + ":$LATEST"):
                self.assertEqual(decide(rule, who, "lambda:InvokeFunction", resource=function), "Deny", who)
            for action in ("PutItem", "UpdateItem", "BatchWriteItem", "PartiQLInsert"):
                self.assertEqual(decide(rule, who, f"dynamodb:{action}", resource=APPROVALS), "Deny", (who, action))
                self.assertEqual(decide(self.r["tables"]["approvals"], who, f"dynamodb:{action}", resource=APPROVALS), "Deny", (who, action))
        self.assertEqual(decide(rule, RUNNER, "lambda:InvokeFunction", resource=HANDS_OUT), "NoGrant")  # what it may ask

    def test_aws_refuses_what_hands_out_a_new_approval(self):
        for action in ("dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem"):
            self.assertNotEqual(decide(self.r["handout_policy"], HANDOUT, action, resource=APPROVALS), "Allow", action)
            self.assertEqual(decide(self.r["tables"]["approvals"], HANDOUT, action, resource=APPROVALS), "Deny", action)
            self.assertEqual(decide(self.r["inside_rule"], HANDOUT, action, resource=APPROVALS), "Deny", action)
        self.assertEqual(decide(self.r["handout_policy"], HANDOUT, "dynamodb:PutItem", resource=USES), "Allow")
        self.assertEqual(decide(self.r["handout_policy"], HANDOUT, "lambda:InvokeFunction", resource=APPROVES), "Deny")

    def test_aws_refuses_what_approves_the_restores_role(self):
        for call in ("sts:AssumeRole", "sts:SetSourceIdentity"):
            for here in (APPROVES, HANDS_OUT):
                extra = {"lambda:SourceFunctionArn": here, "sts:SourceIdentity": "approval-x"}
                self.assertEqual(decide(self.r["approver_policy"], APPROVER, call, resource=RESTORE, extra=extra), "Deny")
                self.assertEqual(decide(self.r["restore_trust"], APPROVER, call, extra=extra), "NoGrant")
            self.assertEqual(decide(self.r["inside_rule"], APPROVER, call, resource=RESTORE, extra={"lambda:SourceFunctionArn": APPROVES}), "Deny")
        for action in ("PutItem", "GetItem"):  # nor may it touch what was used
            self.assertNotEqual(decide(self.r["approver_policy"], APPROVER, f"dynamodb:{action}", resource=USES), "Allow")
        self.assertEqual(decide(self.r["inside_rule"], APPROVER, "dynamodb:PutItem", resource=USES), "Deny")

    def test_a_session_reads_and_opens_only_from_the_restores_network_until_its_end(self):
        self.assertEqual(self.r["purposes"], ["practice", "trial"])
        end = "2027-01-05T13:00:00Z"
        real = [("kms:Decrypt", KEY), ("s3:GetObjectVersion", copies.COPIES[0]), ("s3:ListBucketVersions", BUCKET), ("logs:GetLogEvents", copies.STREAM)]
        made_up = [("kms:Decrypt", MADE_UP_KEY), ("s3:GetObjectVersion", MADE_UP + "/copies/x"), ("s3:ListBucketVersions", MADE_UP)]
        for purpose, who, role_policy, opens, never in (("trial", RESTORE, "restore_policy", real, made_up), ("practice", PRACTICE, "practice_policy", made_up, real)):
            text = self.r["sessions"][purpose]
            self.assertEqual(text.count("@END@"), 1)
            text = text.replace("@END@", end)
            self.assertLessEqual(len(text), 2048)
            policy, there = json.loads(text), {"aws:SourceVpc": RESTORES["vpc"], "aws:CurrentTime": "2027-01-05T12:59:59Z"}
            for action, resource in opens:
                self.assertEqual(decide(policy, who, action, resource=resource, extra=there), "Allow", action)
                self.assertEqual(decide(self.r[role_policy], who, action, resource=resource), "Allow", action)  # a session never has more than its role
                for wrong in ({"aws:SourceVpc": "vpc-other"}, {"aws:CurrentTime": end}, {"aws:CurrentTime": "2027-01-06T00:00:00Z"}):
                    self.assertEqual(decide(policy, who, action, resource=resource, extra={**there, **wrong}), "Deny", wrong)
                self.assertEqual(decide(policy, who, action, resource=resource, extra={"aws:CurrentTime": there["aws:CurrentTime"]}), "Deny")
            for action, resource in (*never, ("s3:PutObject", copies.COPIES[0]), ("kms:Encrypt", KEY), ("dynamodb:PutItem", APPROVALS), ("sts:AssumeRole", RESTORE)):
                self.assertEqual(decide(policy, who, action, resource=resource, extra=there), "NoGrant", action)
                self.assertNotEqual(decide(self.r[role_policy], who, action, resource=resource), "Allow", (purpose, action))

    def test_aws_refuses_practice_everything_real(self):
        # Practice is handed out while the rules are off. So it has no right to the real key or copies, and neither lets it in.
        self.assertEqual(self.each(PRACTICE, "kms:Decrypt", KEY, **OAEP), ("Deny", "Deny", "Deny"))
        for action, resource in (("s3:GetObjectVersion", copies.COPIES[0]), ("s3:ListBucket", BUCKET), ("logs:GetLogEvents", copies.STREAM), ("sts:AssumeRole", RESTORE), ("lambda:InvokeFunction", HANDS_OUT), ("dynamodb:GetItem", APPROVALS)):
            self.assertNotEqual(decide(self.r["practice_policy"], PRACTICE, action, resource=resource), "Allow", action)
        self.assertEqual(decide(self.r["practice_key_policy"], PRACTICE, "kms:Decrypt", extra=OAEP), "Allow")
        for who in [w for w in ANYWHERE if w not in (PRACTICE, ADMIN)]:
            self.assertEqual(decide(self.r["practice_key_policy"], who, "kms:Decrypt", extra=OAEP), "NoGrant", who)

    def test_each_function_does_its_own_part_and_nothing_else(self):
        here = {"lambda:SourceFunctionArn": HANDS_OUT, "aws:RequestedRegion": "us-west-1"}
        log = "arn:aws:logs:us-west-1:%s:log-group:/aws/lambda/family-stage-recovery-%s:log-stream:x"
        may = {
            APPROVER: ("approver", [*((f"dynamodb:{a}", APPROVALS) for a in ("GetItem", "PutItem", "Query")), ("ecs:DescribeTasks", A_TASK), ("ecs:DescribeTaskDefinition", "*"), ("sns:Publish", TOPIC)]),
            HANDOUT: ("handout", [*((f"dynamodb:{a}", APPROVALS) for a in ("ConditionCheckItem", "GetItem", "Query")), ("dynamodb:GetItem", USES), ("dynamodb:PutItem", USES),
                                  ("ecs:DescribeTasks", A_TASK), ("ecs:DescribeTaskDefinition", "*"), ("ec2:DescribeNetworkInterfaces", "*"), ("ssm:GetParameter", RULES), ("sns:Publish", TOPIC),
                                  ("logs:PutRetentionPolicy", (log % (ACCOUNT, "handout")).split(":log-stream")[0] + ":*"),
                                  *((call, taken) for call in ("sts:AssumeRole", "sts:SetSourceIdentity") for taken in (RESTORE, PRACTICE))]),
            PHONE: ("phone", [("secretsmanager:GetSecretValue", BOT)]),
            CHECK: ("check", [("dynamodb:Scan", APPROVALS), ("dynamodb:Scan", USES), ("ssm:GetParameter", RULES), ("ssm:GetParameter", READY), ("ssm:PutParameter", READY), ("logs:PutRetentionPolicy", (log % (ACCOUNT, "handout")).split(":log-stream")[0] + ":*")]),
        }
        asked = {pair for _, pairs in may.values() for pair in pairs} | {("ssm:PutParameter", RULES), ("sts:AssumeRole", KEY_END), ("sns:Publish", TOPIC + "2"), ("ecs:DescribeTasks", A_TASK.replace("stage", "prod"))}
        for who, (name, pairs) in may.items():
            mine = self.r[f"{name}_policy"]
            for action, resource in sorted(asked):
                got = decide(mine, who, action, resource=resource, extra=here)
                self.assertEqual(got == "Allow", (action, resource) in pairs, (name, action, resource, got))
            for other in ("approver", "handout", "check", "phone"):
                self.assertEqual(decide(mine, who, "logs:PutLogEvents", resource=log % (ACCOUNT, other)) == "Allow", other == name)
            for action in ("kms:Decrypt", "s3:GetObject", "dynamodb:DeleteItem", "dynamodb:UpdateItem", "lambda:InvokeFunction", "iam:PassRole", "ssm:DeleteParameter", "sns:Subscribe"):
                self.assertEqual(decide(mine, who, action, resource="*"), "Deny", (name, action))
            # what AWS can't limit to one resource is limited to the functions' own Region
            for statement in self.r[f"{name}_policy"]["Statement"]:
                if statement["Effect"] == "Allow" and "*" in broker.as_list(statement["Resource"]):
                    self.assertEqual(statement["Condition"], {"StringEquals": {"aws:RequestedRegion": "us-west-1"}}, statement["Sid"])
                    for action in broker.as_list(statement["Action"]):
                        for elsewhere in ({"aws:RequestedRegion": "us-west-2"}, {}):
                            self.assertEqual(decide(mine, who, action, extra=elsewhere), "NoGrant", (name, action))
        self.assertEqual(decide(self.r["function_trust"], "lambda.amazonaws.com", "sts:AssumeRole"), "Allow")
        for who in ANYWHERE:
            self.assertEqual(decide(self.r["function_trust"], who, "sts:AssumeRole"), "NoGrant", who)

    def test_a_person_comes_only_from_an_administration_machine(self):
        trust, there = self.r["person_trust"], {"ec2:SourceInstanceARN": MACHINE}
        self.assertEqual(decide(trust, MANAGEMENT, "sts:AssumeRole", extra=there), "Allow")
        self.assertEqual(decide(trust, MANAGEMENT, "sts:AssumeRole"), "NoGrant")
        rebuilt, elsewhere = MACHINE[:-1] + "1", MACHINE.replace("444455556666", ACCOUNT)
        self.assertEqual(decide(trust, MANAGEMENT, "sts:AssumeRole", extra={"ec2:SourceInstanceARN": rebuilt}), "Allow")
        self.assertEqual(decide(trust, MANAGEMENT, "sts:AssumeRole", extra={"ec2:SourceInstanceARN": elsewhere}), "NoGrant")
        for who in [w for w in ANYWHERE if w != MANAGEMENT]:
            self.assertEqual(decide(trust, who, "sts:AssumeRole", extra=there), "NoGrant", who)
        self.assertEqual(decide(self.r["operator_policy"], OPERATOR, "lambda:InvokeFunction", resource=APPROVES), "Allow")
        self.assertEqual(decide(self.r["operator_policy"], OPERATOR, "lambda:InvokeFunction", resource=HANDS_OUT), "NoGrant")
        for policy, who in (("operator_policy", OPERATOR), ("key_end_policy", KEY_END)):
            for action in ("kms:Decrypt", "sts:AssumeRole", "s3:GetObject", "lambda:UpdateFunctionCode", "dynamodb:PutItem", "kms:DisableKey"):
                self.assertEqual(decide(self.r[policy], who, action, resource="*"), "Deny", (who, action))

    def test_a_person_calls_one_function_and_a_restores_task_the_other_and_nobody_changes_them(self):
        rule = self.r["inside_rule"]
        for who in HERE:
            for function, caller in ((APPROVES, OPERATOR), (HANDS_OUT, RUNNER)):
                for form in (function, function + ":any"):
                    for action in ("InvokeFunction", "InvokeFunctionUrl", "InvokeAsync"):
                        self.assertEqual(decide(rule, who, f"lambda:{action}", resource=form), "NoGrant" if who == caller else "Deny", (who, action))
            for function in (APPROVES, HANDS_OUT, LOOKS, SENDS):
                for form in (function, function + ":any"):
                    for action in ("UpdateFunctionCode", "UpdateFunctionConfiguration", "AddPermission", "RemovePermission", "DeleteFunction", "CreateFunctionUrlConfig",
                                   "PutFunctionEventInvokeConfig", "UpdateFunctionEventInvokeConfig", "PublishVersion", "CreateAlias", "PutRuntimeManagementConfig", "PutFunctionConcurrency"):
                        self.assertEqual(decide(rule, who, f"lambda:{action}", resource=form), "Deny", (who, action))
                for action in ("CreateEventSourceMapping", "UpdateEventSourceMapping"):
                    self.assertEqual(decide(rule, who, f"lambda:{action}", extra={"lambda:FunctionArn": function}), "Deny", (who, action))
                    self.assertEqual(decide(rule, who, f"lambda:{action}", extra={"lambda:FunctionArn": function.replace("recovery", "other")}), "NoGrant")
                self.assertEqual(decide(rule, who, "lambda:GetFunction", resource=function), "NoGrant")  # Terraform reads it at each plan

    def test_nobody_changes_the_roles_or_lends_one_to_another_function(self):
        for who in HERE:
            for role in ROLES:
                for action in ("UpdateAssumeRolePolicy", "PutRolePolicy", "AttachRolePolicy", "DeleteRole", "DeleteRolePolicy", "PassRole", "CreateRole"):
                    self.assertEqual(decide(self.r["inside_rule"], who, f"iam:{action}", resource=role), "Deny", (who, action))
                self.assertEqual(decide(self.r["inside_rule"], who, "iam:GetRole", resource=role), "NoGrant")
            self.assertEqual(decide(self.r["inside_rule"], who, "iam:PassRole", resource=copies.PURGE), "NoGrant")

    def test_each_table_has_one_writer_and_no_other_readers(self):
        rule = self.r["inside_rule"]
        for name, table, writer, function in (("approvals", APPROVALS, APPROVER, APPROVES), ("uses", USES, HANDOUT, HANDS_OUT)):
            for who in HERE:
                for action in ("PutItem", "UpdateItem", "DeleteItem", "BatchWriteItem", "PartiQLInsert", "PartiQLUpdate"):
                    want = "NoGrant" if who == writer else "Deny"
                    self.assertEqual(decide(rule, who, f"dynamodb:{action}", resource=table, extra={"lambda:SourceFunctionArn": function}), want, (who, action))
                    # a session of the writer's own role, taken while the rules were off, isn't the function
                    for elsewhere in ({}, {"lambda:SourceFunctionArn": LOOKS}, {"lambda:SourceFunctionArn": function + "2"}):
                        self.assertEqual(decide(rule, who, f"dynamodb:{action}", resource=table, extra=elsewhere), "Deny", (who, action))
                    self.assertEqual(decide(self.r["tables"][name], who, f"dynamodb:{action}", resource=table), want, (who, action))
                for action in ("GetItem", "Query", "Scan", "BatchGetItem", "ExportTableToPointInTime", "CreateBackup"):
                    self.assertEqual(decide(rule, who, f"dynamodb:{action}", resource=table), "NoGrant" if who in (APPROVER, HANDOUT, CHECK) else "Deny", (who, action))
                for action in ("DeleteTable", "UpdateTable", "PutResourcePolicy", "DeleteResourcePolicy", "UpdateTimeToLive", "RestoreTableFromBackup", "EnableKinesisStreamingDestination", "UpdateKinesisStreamingDestination"):
                    self.assertEqual(decide(rule, who, f"dynamodb:{action}", resource=table), "Deny", (who, action))
                self.assertEqual(decide(rule, who, "dynamodb:DescribeTable", resource=table), "NoGrant")  # Terraform's
            self.assertEqual(decide(self.r["tables"][name], MANAGEMENT, "dynamodb:PutItem", resource=table), "Deny")

    def test_only_the_apply_says_since_when_the_rules_are_on(self):
        ready = f"arn:aws:ssm:us-west-1:{ACCOUNT}:parameter/family/family-stage-recovery/ready"  # as family-recovery-key-ready.tf reads it
        self.assertIn(':parameter/family/family-stage-recovery/ready"', (ROOT / "family-recovery-key-ready.tf").read_text())
        for who in HERE:
            for action in ("PutParameter", "DeleteParameter", "DeleteParameters", "LabelParameterVersion"):
                for statement in (RULES, ready, OPENED_SET):
                    self.assertEqual(decide(self.r["inside_rule"], who, f"ssm:{action}", resource=statement), "NoGrant" if who == ADMIN else "Deny", (who, action))
                    self.assertEqual(decide(self.r["inside_rule"], who, f"ssm:{action}", resource=statement + "2"), "NoGrant")

    def test_the_functions_logs_stay_and_only_they_write_there(self):
        for name in ("approver", "handout", "check", "phone"):
            log = f"arn:aws:logs:us-west-1:{ACCOUNT}:log-group:/aws/lambda/family-stage-recovery-{name}"
            for who in HERE:
                for action in ("DeleteLogGroup", "DeleteLogStream", "PutRetentionPolicy", "AssociateKmsKey", "PutDataProtectionPolicy", "PutTransformer"):
                    for form in (log, f"{log}:*"):
                        self.assertEqual(decide(self.r["inside_rule"], who, f"logs:{action}", resource=form), "Deny", (who, action))
                    self.assertEqual(decide(self.r["inside_rule"], who, f"logs:{action}", resource=f"{log.replace('recovery', 'other')}:*"), "NoGrant")
                self.assertEqual(decide(self.r["inside_rule"], who, "logs:PutLogEvents", resource=f"{log}:log-stream:x"), "NoGrant" if who in (APPROVER, HANDOUT, CHECK, PHONE) else "Deny", who)
                self.assertEqual(decide(self.r["inside_rule"], who, "logs:FilterLogEvents", resource=f"{log}:*"), "NoGrant")

    def test_the_way_to_the_owners_phone_is_the_topics_alone_and_nobody_turns_it(self):
        rule = self.r["inside_rule"]
        for who in HERE:
            for form in (SENDS, SENDS + ":$LATEST"):
                for action in ("InvokeFunction", "InvokeAsync", "InvokeFunctionUrl"):
                    self.assertEqual(decide(rule, who, f"lambda:{action}", resource=form), "Deny", (who, action))
            for action in ("PutSecretValue", "UpdateSecret", "UpdateSecretVersionStage", "DeleteSecret", "PutResourcePolicy", "DeleteResourcePolicy", "RotateSecret", "CancelRotateSecret", "ReplicateSecretToRegions", "RemoveRegionsFromReplication", "StopReplicationToReplica"):
                self.assertEqual(decide(rule, who, f"secretsmanager:{action}", resource=BOT), "Deny", (who, action))  # the role that applies included
                self.assertEqual(decide(rule, who, f"secretsmanager:{action}", resource=BOT.replace("family-stage-recovery", "family-alerts")), "NoGrant")
            for policy in (rule, self.r["secret_policy"]):
                self.assertEqual(decide(policy, who, "secretsmanager:GetSecretValue", resource=BOT), "NoGrant" if who == PHONE else "Deny", who)
            self.assertEqual(decide(rule, who, "secretsmanager:DescribeSecret", resource=BOT), "NoGrant")  # Terraform's
        # who calls it is AWS's topic, which an organization rule doesn't bind: its permission names that one topic
        main = (ROOT / "modules/family-recovery-key/main.tf").read_text()
        self.assertRegex(re.search(r'resource "aws_lambda_permission" "phone" \{(.*?)\n\}', main, re.S)[1], r"source_arn\s+= local\.topic_arn\n\s+source_account = var\.account_id")

    def test_the_hourly_look_stays_and_the_change_it_asks_for_is_the_rules_to_refuse(self):
        rule = self.r["inside_rule"]
        alarm, started = f"arn:aws:cloudwatch:us-west-1:{ACCOUNT}:alarm:family-stage-recovery-check-found", f"arn:aws:events:us-west-1:{ACCOUNT}:rule/family-stage-recovery-check"
        for who in HERE:
            for action, resource in (("cloudwatch:DeleteAlarms", alarm), ("cloudwatch:DisableAlarmActions", alarm), ("cloudwatch:PutMetricAlarm", alarm), ("cloudwatch:SetAlarmState", alarm),
                                     ("events:DisableRule", started), ("events:DeleteRule", started), ("events:PutRule", started), ("events:RemoveTargets", started)):
                self.assertEqual(decide(rule, who, action, resource=resource), "Deny", (who, action))
                self.assertEqual(decide(rule, who, action, resource=resource.replace("recovery", "other")), "NoGrant")
        self.assertEqual(decide(rule, CHECK, "ssm:PutParameter", resource=READY), "Deny")  # its right to take the statement away works only without the rules
        log = f"arn:aws:logs:us-west-1:{ACCOUNT}:log-group:/aws/lambda/family-stage-recovery-handout:*"
        self.assertEqual((decide(self.r["check_policy"], CHECK, "logs:PutRetentionPolicy", resource=log), decide(rule, CHECK, "logs:PutRetentionPolicy", resource=log)), ("Allow", "Deny"))

    def test_the_rules_reach_nothing_else_and_fit(self):
        other_key = KEY.replace("0123", "4567")
        for who in HERE:
            for action, resource in (("kms:Decrypt", other_key), ("kms:PutKeyPolicy", other_key), ("lambda:InvokeFunction", APPROVES.replace("recovery", "other")),
                                     ("dynamodb:PutItem", APPROVALS + "2"), ("iam:PutRolePolicy", ADMIN), ("s3:GetObject", "arn:aws:s3:::example/x")):
                self.assertEqual(decide(self.r["inside_rule"], who, action, resource=resource), "NoGrant", (who, action))
                self.assertEqual(decide(self.r["outside_rule"], who, action, resource=resource), "NoGrant", (who, action))
        for rule in ("inside_rule", "outside_rule"):
            self.assertEqual({s["Effect"] for s in self.r[rule]["Statement"]}, {"Deny"})
        self.assertLessEqual(self.r["inside_size"], 9728)  # AWS allows 10,240
        self.assertLessEqual(self.r["outside_size"], 5120)

    def test_the_rule_on_the_key_reaches_that_key_of_the_one_account(self):
        # A resource control policy binds callers from everywhere, so what it names has to be exact (scripts/test-dolphin-region-scp.py).
        policy, other = self.r["outside_rule"], "444455556666"
        self.assertEqual({s["Resource"] for s in policy["Statement"]}, {KEY})
        everyday = [("kms:Decrypt", KEY.replace(ACCOUNT, other)), ("kms:Decrypt", KEY[:-1] + "0"), ("kms:PutKeyPolicy", KEY.replace("us-west-1", "us-west-2")),
                    ("s3:GetObject", "arn:aws:s3:::example/key"), ("sts:AssumeRole", RESTORE), ("dynamodb:GetItem", APPROVALS)]
        for account in (ACCOUNT, other):
            for action, resource in everyday:
                self.assertEqual(decide(policy, f"arn:aws:iam::{account}:role/example-ordinary", action, resource=resource,
                                        extra={"aws:PrincipalAccount": account}), "NoGrant", (account, action, resource))
        # and both rules are attached to that account, once
        main = (ROOT / "modules/family-recovery-key/main.tf").read_text()
        self.assertEqual(re.findall(r"target_id\s+= (\S+)", main), ["var.account_id"])
        self.assertEqual(main.count("aws_organizations_policy.outsiders.id"), 1)
        self.assertRegex(main, r"\n  key_arn\s+= aws_kms_key\.recovery\.arn\n")  # the test's own ARN stands for this one
        # its id leaves the module only for the watcher's list, and no attachment in the root takes one from there
        for path in ROOT.glob("*.tf"):
            for attachment in re.findall(r'^resource "aws_organizations_policy_attachment" "\w+" \{\n(.*?)^\}', path.read_text(), re.M | re.S):
                self.assertNotRegex(attachment, r"organization_policies|family_watch_rules|family_recovery_key", path.name)

    def test_each_alarm_has_its_words(self):
        spec = importlib.util.spec_from_file_location("family_alerts_delivery", ROOT / "modules/family-alerts/delivery.py")
        delivery = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(delivery)
        text = (ROOT / "modules/family-recovery-key/alarms.tf").read_text()
        self.assertEqual(sorted(re.findall(r'^  alarm_name\s+= "(.*)"$', text, re.M)), ["${local.roles.check}-${each.key}", "${local.roles.check}-silent", "${local.roles.phone}-held-back", "${local.roles[each.key]}-${each.value}"])
        alarms = {"check-silent", "phone-held-back", *(f"{kind}-{end}" for kind, end in re.findall(r'(\w+) = "(\w+)"', re.search(r"for_each\s+= \{ approver.*\}", text)[0])), *(f"check-{key}" for key in re.findall(r"^    (\w+)\s+= \{ metric = ", text, re.M))}
        self.assertEqual(alarms, set(delivery.RECOVERY_KEY))
        # that nobody looks is told by Lambda's own numbers, which nobody else can write
        silent = text[text.index('"check_silent"'):]
        self.assertIn('namespace   = "AWS/Lambda"', silent)
        self.assertNotIn("Family/RecoveryKey", silent)
        for environment in ("stage", "prod"):
            self.assertLessEqual({f"family-{environment}-recovery-{name}" for name in alarms}, set(delivery.CATEGORIES))

    def test_the_rules_come_last_and_the_key_is_never_destroyed(self):
        main = (ROOT / "modules/family-recovery-key/main.tf").read_text()
        # what names the key is unknown to a mocked plan, so it is read here
        for name, rule in (("guard", "inside_rule"), ("outsiders", "outside_rule")):
            body = re.search(r'resource "aws_organizations_policy" "%s" \{(.*?)\n\}' % name, main, re.S)[1]
            self.assertRegex(body, r"\n  content\s+= local\.%s\n" % rule)
        policies = re.search(r"\n  role_policies = \{(.*?)\n  \}", main, re.S)[1]
        self.assertEqual(dict(re.findall(r"(\w+)\s+= local\.(\w+)", policies)), {r: f"{r}_policy" for r in ("restore", "approver", "handout", "check", "phone", "practice", "operator", "key_end")})
        attached = re.search(r'resource "aws_organizations_policy_attachment" "rule" \{(.*?)\n\}', main, re.S)[1]
        for first in ("aws_dynamodb_resource_policy.table", "aws_iam_role_policy.all", "aws_kms_alias.recovery", "aws_lambda_function.function",
                      "aws_cloudwatch_metric_alarm.refused", "aws_cloudwatch_metric_alarm.held_back", "aws_cloudwatch_metric_alarm.check", "aws_cloudwatch_event_target.check", "aws_lambda_permission.check", "aws_ssm_parameter.statement", "aws_sns_topic_subscription.phone", "aws_secretsmanager_secret_policy.phone"):
            self.assertIn(first, attached)
        for kind, name in (("aws_kms_key", "recovery"), ("aws_dynamodb_table", "table"), ("aws_organizations_policy", "guard"), ("aws_organizations_policy", "outsiders"), ("terraform_data", "one_key")):
            self.assertIn("prevent_destroy = true", re.search(r'resource "%s" "%s" \{(.*?)\n\}' % (kind, name), main, re.S)[1], (kind, name))
        # both statements begin anew, as something no reader takes, whenever the rules go on or off
        said = re.search(r'resource "aws_ssm_parameter" "statement" \{(.*?)\n\}', main, re.S)[1]
        self.assertRegex(said, r"ignore_changes\s+= \[value\]\n\s+replace_triggered_by = \[terraform_data\.rules\]")
        self.assertIn('resource "terraform_data" "rules" {\n  triggers_replace = var.rules_on\n}', main)
        self.assertRegex(said, r'value\s+= jsonencode\(\{ v = 1, being = "looked at" \}\)')
        self.assertIn("triggers_replace = aws_kms_key.recovery.arn", main)  # a key that is ending can't be replaced by another in passing
        whole = main + (ROOT / "modules/family-recovery-key/alarms.tf").read_text()
        for word in ("aws_lambda_function_event_invoke_config", "aws_kms_grant", "function_url", "dead_letter_config"):
            self.assertNotIn(word, whole)  # a result kept anywhere would hold a session
        self.assertEqual(whole.count('resource "aws_lambda_permission"'), 2)  # the schedule's for the hourly look, and the topic's for the phone
        self.assertIn('function_name = aws_lambda_function.function["check"].function_name\n  principal     = "events.amazonaws.com"', whole)


class WholeRestoreTests(unittest.TestCase):
    """What a restore for real may do in the account of the key service. That account's own policies say the same (test-family-key-locks.py, test-family-key-broker.py)."""

    THERE = "777788889999"
    TABLES = [f"arn:aws:dynamodb:{region}:777788889999:table/family-stage-key-locks" for region in ("us-west-1", "us-west-2")]
    WRAPS = "arn:aws:kms:us-west-1:777788889999:key/mrk-0123456789abcdef0123456789abcdef"
    ROOT_KEY = {"dolphin-identity": "root/7/group/g1"}
    READS = [("kms:Decrypt", KEY), ("s3:GetObjectVersion", copies.COPIES[0]), ("s3:ListBucketVersions", BUCKET), ("logs:GetLogEvents", copies.STREAM)]

    @classmethod
    def setUpClass(cls):
        cls.off, cls.on = render(), render(serves={"wrapping_key": cls.WRAPS, "lock_tables": cls.TABLES})
        cls.sessions = {name: json.loads(cls.on["sessions"][name].replace("@END@", "2027-01-05T13:00:00Z").replace("@PAIR@", "3")) for name in ("restore", "way", "trial")}

    def both(self, action, resource, session="restore", context=None, **extra):
        """By the role and by the session: a request has to pass both."""
        where = {"aws:SourceVpc": RESTORES["vpc"], "aws:CurrentTime": "2027-01-05T12:59:59Z"}
        return tuple(decide(policy, RESTORE, action, resource=resource, context=context, extra=extra | more) for policy, more in ((self.on["restore_policy"], {}), (self.sessions[session], where)))

    def test_until_it_is_said_what_it_serves_there_is_no_such_session(self):
        self.assertEqual((self.off["purposes"], self.on["purposes"]), (["practice", "trial"], ["practice", "restore", "trial", "way"]))
        for action, resource in (("dynamodb:PutItem", self.TABLES[0]), ("dynamodb:GetItem", self.TABLES[1]), ("kms:Encrypt", self.WRAPS)):
            self.assertEqual(decide(self.off["restore_policy"], RESTORE, action, resource=resource, context=self.ROOT_KEY, extra={"dynamodb:LeadingKeys": ["lr3_x"]}), "Deny")
        changed = {name for name in self.on if self.on[name] != self.off[name]}
        self.assertEqual(changed, {"restore_policy", "sessions", "purposes"})
        self.assertEqual({k: self.on["sessions"][k] for k in ("practice", "trial")}, self.off["sessions"])
        main = (ROOT / "modules/family-recovery-key/main.tf").read_text()
        self.assertIn('purposes                               = [for purpose in keys(local.sessions) : purpose if !contains(["rehearsal", "way"], purpose)]', main)

    def test_it_writes_and_reads_the_approved_pairs_own_locks(self):
        for table in self.TABLES:
            for action in ("dynamodb:GetItem", "dynamodb:PutItem"):
                self.assertEqual(self.both(action, table, **{"dynamodb:LeadingKeys": ["lr3_x"]}), ("Allow", "Allow"))
                for other in ("lr2_x", "lr30_x", "lr33_x", "lr_x"):  # another pair's, which may be in use
                    self.assertEqual(self.both(action, table, **{"dynamodb:LeadingKeys": [other]})[1], "NoGrant", other)
                self.assertEqual(self.both(action, table, **{"dynamodb:LeadingKeys": ["l_x"]}), ("NoGrant", "NoGrant"))
                self.assertEqual(self.both(action, table), ("NoGrant", "NoGrant"), "a request that names none")
                self.assertEqual(self.both(action, table, session="trial", **{"dynamodb:LeadingKeys": ["lr3_x"]})[1], "NoGrant", "a trial has none of it")
            for action in ("dynamodb:Scan", "dynamodb:Query", "dynamodb:BatchWriteItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:PartiQLUpdate"):
                self.assertEqual(self.both(action, table, **{"dynamodb:LeadingKeys": ["lr3_x"]}), ("Deny", "NoGrant"), action)
        self.assertEqual(self.both("dynamodb:PutItem", APPROVALS, **{"dynamodb:LeadingKeys": ["lr3_x"]}), ("Deny", "NoGrant"))

    def test_of_an_old_lock_it_sees_only_whether_it_was_wiped(self):
        for fields, there in ((["id", "wipedAt"], "Allow"), (["wipedAt"], "Allow"), (["id", "wipedAt", "lock"], "NoGrant"), (["lock"], "NoGrant")):
            self.assertEqual(self.both("dynamodb:GetItem", self.TABLES[0], **{"dynamodb:LeadingKeys": ["l_x"], "dynamodb:Attributes": fields, "dynamodb:Select": "SPECIFIC_ATTRIBUTES"}), (there, there), fields)
        for counted in ({}, {"dynamodb:Attributes": ["id"]}):  # a request that names nothing gets the whole row, whether or not AWS counts the row's own id as named
            for said in ({"dynamodb:Select": "ALL_ATTRIBUTES"}, {}):
                self.assertEqual(self.both("dynamodb:GetItem", self.TABLES[0], **{"dynamodb:LeadingKeys": ["l_x"], **counted, **said}), ("NoGrant", "NoGrant"), (counted, said))
        self.assertEqual(self.both("dynamodb:PutItem", self.TABLES[0], **{"dynamodb:LeadingKeys": ["l_x"], "dynamodb:Attributes": ["id", "wipedAt"]}), ("NoGrant", "NoGrant"))

    def test_it_wraps_and_unwraps_root_keys_with_that_one_key(self):
        for action in ("kms:Encrypt", "kms:Decrypt"):
            self.assertEqual(self.both(action, self.WRAPS, context=self.ROOT_KEY), ("Allow", "Allow"))
            for context in ({}, {"dolphin-identity": "app/x"}, {**self.ROOT_KEY, "more": "x"}):
                self.assertEqual(self.both(action, self.WRAPS, context=context), ("NoGrant", "NoGrant"), context)
            self.assertEqual(self.both(action, self.WRAPS.replace("0123", "4567"), context=self.ROOT_KEY), ("Deny", "NoGrant"))
            self.assertEqual(self.both(action, self.WRAPS, session="trial", context=self.ROOT_KEY)[1], "NoGrant")
        self.assertEqual(self.both("kms:Encrypt", KEY, context=self.ROOT_KEY)[1], "NoGrant")
        self.assertEqual(self.both("kms:GenerateMac", self.WRAPS, context=self.ROOT_KEY), ("Deny", "NoGrant"))

    def test_it_opens_copies_and_a_try_of_the_way_does_not(self):
        for action, resource in self.READS:
            self.assertEqual(self.both(action, resource), ("Allow", "Allow"), action)
            self.assertEqual(self.both(action, resource, session="way")[1], "NoGrant", action)
        self.assertEqual(self.both("dynamodb:PutItem", self.TABLES[1], session="way", **{"dynamodb:LeadingKeys": ["lr3_x"]}), ("Allow", "Allow"))
        self.assertEqual(self.both("kms:Encrypt", self.WRAPS, session="way", context=self.ROOT_KEY), ("Allow", "Allow"))

    def test_it_ends_with_the_hour_and_outside_its_network(self):
        for name in ("restore", "way"):
            text = self.on["sessions"][name]
            self.assertEqual((text.count("@END@"), text.count("@PAIR@")), (1, 1))
            # with production's longer names, and the longest number
            longest = text.replace("family-stage", "family-prod").replace("@END@", "2027-01-05T13:00:00Z").replace("@PAIR@", "999999")
            self.assertLessEqual(len(longest), 2048, name)
            for wrong in ({"aws:SourceVpc": "vpc-other"}, {"aws:CurrentTime": "2027-01-05T13:00:00Z"}):
                there = {"aws:SourceVpc": RESTORES["vpc"], "aws:CurrentTime": "2027-01-05T12:59:59Z", "dynamodb:LeadingKeys": ["lr3_x"], **wrong}
                self.assertEqual(decide(self.sessions[name], RESTORE, "dynamodb:PutItem", resource=self.TABLES[0], extra=there), "Deny")


class RehearsalTests(unittest.TestCase):
    """A whole restore, tried on a key service of its own: the made-up role writes that one's locks, and nothing of anybody else's."""

    TABLES = [f"arn:aws:dynamodb:{region}:{ACCOUNT}:table/family-stage-rehearsal-key-locks" for region in ("us-west-1", "us-west-2")]
    WRAPS, SEALS = f"arn:aws:kms:us-west-1:{ACCOUNT}:key/mrk-0123456789abcdef0123456789abcdef", f"arn:aws:kms:us-west-1:{ACCOUNT}:key/01234567-0000-4000-8000-0123456789ab"
    TASK_ROLE = f"arn:aws:iam::{ACCOUNT}:role/family-stage-restore-rehearsal"
    BUCKET, LOG = f"arn:aws:s3:::family-stage-rehearsal-copies-{ACCOUNT}", f"arn:aws:logs:us-west-1:{ACCOUNT}:log-group:/family/family-stage-rehearsal-copies:log-stream:directory"
    ITS = {"kms:ResourceAliases": ["alias/family-stage-rehearsal-key-broker"]}
    ROOT_KEY = {"dolphin-identity": "root/7/group/g1"}
    # what people use, or what a real restore would write
    REAL = [("dynamodb:PutItem", f"arn:aws:dynamodb:us-west-1:{ACCOUNT}:table/family-stage-key-locks"), ("dynamodb:PutItem", f"arn:aws:dynamodb:us-west-2:{ACCOUNT}:table/family-stage-key-locks"),
            ("dynamodb:PutItem", "arn:aws:dynamodb:us-west-1:777788889999:table/family-prod-key-locks"), ("dynamodb:PutItem", APPROVALS), ("dynamodb:PutItem", USES), ("kms:Encrypt", KEY), ("kms:Decrypt", KEY),
            ("kms:Encrypt", f"arn:aws:kms:us-west-1:{ACCOUNT}:key/mrk-ffffffffffffffffffffffffffffffff"), ("s3:GetObjectVersion", copies.COPIES[0]), ("s3:PutObject", copies.COPIES[0]), ("s3:ListBucket", copies.BUCKET),
            ("logs:GetLogEvents", copies.STREAM), ("s3:PutObject", MADE_UP + "/copies/x"), ("s3:PutObject", f"arn:aws:s3:::family-stage-rehearsal-copies-{ACCOUNT}/copies/x"), ("s3:DeleteObjectVersion", f"arn:aws:s3:::family-stage-rehearsal-copies-{ACCOUNT}/copies/x"), ("sts:AssumeRole", RESTORE), ("lambda:InvokeFunction", HANDS_OUT)]

    @classmethod
    def setUpClass(cls):
        cls.off, cls.on = render(), render({"bucket": cls.BUCKET.rsplit(":", 1)[1], "log_group": "/family/family-stage-rehearsal-copies", "lock_tables": cls.TABLES, "wrapping_key": cls.WRAPS, "sealing_key": cls.SEALS,
                                          "runner": {"family": "family-stage-restore-rehearsal", "role": "family-stage-restore-rehearsal", "containers": ["rehearsal"]}})
        cls.session = json.loads(cls.on["sessions"]["rehearsal"].replace("@END@", "2027-01-05T13:00:00Z").replace("@PAIR@", "2"))
        cls.there = {"aws:SourceVpc": RESTORES["vpc"], "aws:CurrentTime": "2027-01-05T12:59:59Z"}

    def both(self, action, resource, context=None, **extra):
        """By the role and by the session: a request has to pass both."""
        role = decide(self.on["practice_policy"], PRACTICE, action, resource=resource, context=context, extra={**self.ITS, **extra})
        return role, decide(self.session, PRACTICE, action, resource=resource, context=context, extra={**self.there, **self.ITS, **extra})

    def test_while_there_is_none_nobody_writes_a_lock_and_nothing_is_named(self):
        self.assertEqual(self.off["purposes"], ["practice", "trial"])
        self.assertEqual(self.on["purposes"], ["practice", "rehearsal", "trial"])
        self.assertNotIn("rehearsal", json.dumps(self.off))
        for action, resource in (*(("dynamodb:PutItem", table) for table in self.TABLES), ("kms:Encrypt", self.WRAPS), ("kms:Decrypt", self.SEALS)):
            self.assertEqual(decide(self.off["practice_policy"], PRACTICE, action, resource=resource, context=self.ROOT_KEY, extra=self.ITS), "NoGrant" if action == "kms:Decrypt" else "Deny", action)

    def test_it_opens_the_copies_and_writes_the_locks_of_its_own_service(self):
        for action, resource in (("kms:Decrypt", self.SEALS), ("s3:GetObjectVersion", self.BUCKET + "/copies/x"), ("s3:ListBucketVersions", self.BUCKET), ("logs:GetLogEvents", self.LOG),
                                 *((f"dynamodb:{one}", table) for one in ("GetItem", "PutItem") for table in self.TABLES)):
            self.assertEqual(self.both(action, resource, **({"dynamodb:LeadingKeys": ["lr2_x"]} if "dynamodb" in action else {})), ("Allow", "Allow"), (action, resource))
        # the made-up copies of the practice have another signer and the same numbers: they aren't this service's
        for action, resource in (("s3:GetObjectVersion", MADE_UP + "/copies/x"), ("s3:ListBucketVersions", MADE_UP), ("kms:Decrypt", MADE_UP_KEY)):
            self.assertEqual(self.both(action, resource)[1], "NoGrant")
        for action in ("kms:Encrypt", "kms:Decrypt"):
            self.assertEqual(self.both(action, self.WRAPS, self.ROOT_KEY), ("Allow", "Allow"))
            for context in ({}, {"dolphin-identity": "app/7/1/family"}, {"other": "root/7/group/g1"}, {**self.ROOT_KEY, "other": "x"}):
                self.assertNotIn("Allow", self.both(action, self.WRAPS, context), context)

    def test_of_an_old_lock_it_sees_only_whether_it_was_wiped_as_a_real_restore(self):
        old, named = {"dynamodb:LeadingKeys": ["l_x"]}, {"dynamodb:Attributes": ["id", "wipedAt"], "dynamodb:Select": "SPECIFIC_ATTRIBUTES"}
        for table in self.TABLES:
            self.assertEqual(self.both("dynamodb:GetItem", table, **old, **named), ("Allow", "Allow"))
            for given in ({}, {"dynamodb:Select": "ALL_ATTRIBUTES"}, {"dynamodb:Attributes": ["id"], "dynamodb:Select": "ALL_ATTRIBUTES"}, {**named, "dynamodb:Attributes": ["id", "lock"]}):
                self.assertEqual(self.both("dynamodb:GetItem", table, **old, **given), ("NoGrant", "NoGrant"), given)
            self.assertEqual(self.both("dynamodb:PutItem", table, **old, **named), ("NoGrant", "NoGrant"))
            for action in ("dynamodb:GetItem", "dynamodb:PutItem"):  # the second try: what the first one made is in use by then
                for other in ("lr3_x", "lr1_x", "lr20_x", "lr_x"):
                    self.assertEqual(self.both(action, table, **{"dynamodb:LeadingKeys": [other]})[1], "NoGrant", other)
            for action in ("dynamodb:GetItem", "dynamodb:PutItem"):
                self.assertEqual(self.both(action, table), ("NoGrant", "NoGrant"), "a request that names no lock")

    def test_it_takes_nothing_away_and_reads_one_item_at_a_time(self):
        for action in ("DeleteItem", "UpdateItem", "Scan", "Query", "BatchGetItem", "BatchWriteItem", "TransactWriteItems", "PartiQLInsert", "DeleteTable", "UpdateTable", "PutResourcePolicy"):
            for table in self.TABLES:
                role, session = self.both(f"dynamodb:{action}", table)
                self.assertEqual((role, session), ("Deny", "NoGrant"), action)
        for action in ("GenerateDataKey", "ReEncryptFrom", "CreateGrant", "ScheduleKeyDeletion", "PutKeyPolicy", "DisableKey"):
            self.assertEqual(self.both(f"kms:{action}", self.WRAPS, self.ROOT_KEY)[0], "Deny", action)

    def test_aws_refuses_a_rehearsal_everything_that_people_use(self):
        for action, resource in self.REAL:
            for context in (None, self.ROOT_KEY):
                self.assertNotIn("Allow", self.both(action, resource, context), (action, resource))
        # refused outright, and not only never allowed: somebody's later right beside these wouldn't help
        for resource in (KEY, f"arn:aws:kms:us-west-1:{ACCOUNT}:key/mrk-ffffffffffffffffffffffffffffffff"):
            for action in ("kms:Encrypt", "kms:Decrypt"):
                self.assertEqual(self.both(action, resource, self.ROOT_KEY)[0], "Deny", (action, resource))
        # and the real key's own policy and rules, whatever the role may
        self.assertEqual([decide(self.on["key_policy"], PRACTICE, "kms:Decrypt", extra=OAEP), decide(self.on["inside_rule"], PRACTICE, "kms:Decrypt", resource=KEY), decide(self.on["outside_rule"], PRACTICE, "kms:Decrypt", resource=KEY)], ["Deny"] * 3)

    def test_only_the_two_restores_tasks_ask_for_a_session(self):
        for who in (*HERE, self.TASK_ROLE):
            self.assertEqual(decide(self.off["inside_rule"], who, "lambda:InvokeFunction", resource=HANDS_OUT), "NoGrant" if who == RUNNER else "Deny", who)
            self.assertEqual(decide(self.on["inside_rule"], who, "lambda:InvokeFunction", resource=HANDS_OUT), "NoGrant" if who in (RUNNER, self.TASK_ROLE) else "Deny", who)

    def test_another_services_key_given_by_mistake_is_refused(self):
        for aliases in (["alias/family-stage-key-broker"], ["alias/family-prod-key-broker"], ["alias/family-stage-rehearsals"], []):
            for action, key in (("kms:Encrypt", self.WRAPS), ("kms:Decrypt", self.WRAPS), ("kms:Decrypt", self.SEALS)):
                self.assertEqual(decide(self.on["practice_policy"], PRACTICE, action, resource=key, context=self.ROOT_KEY, extra={"kms:ResourceAliases": aliases}), "Deny", aliases)
        self.assertEqual(decide(self.on["practice_policy"], PRACTICE, "kms:Encrypt", resource=self.WRAPS, context=self.ROOT_KEY), "Deny")

    def test_the_session_ends_and_works_only_from_the_restores_network(self):
        text = self.on["sessions"]["rehearsal"]
        self.assertEqual((text.count("@END@"), text.count("@PAIR@")), (1, 1))
        self.assertLessEqual(len(text.replace("@END@", "2027-01-05T13:00:00Z").replace("@PAIR@", "999999")), 2048)
        for wrong in ({"aws:SourceVpc": "vpc-other"}, {"aws:SourceVpc": None}, {"aws:CurrentTime": "2027-01-05T13:00:00Z"}):
            for action, resource, context in (("dynamodb:PutItem", self.TABLES[0], None), ("dynamodb:PutItem", self.TABLES[1], None), ("kms:Encrypt", self.WRAPS, self.ROOT_KEY), ("kms:Decrypt", self.SEALS, None)):
                self.assertEqual(self.both(action, resource, context, **wrong)[1], "Deny", (action, wrong))

    def test_the_other_sessions_and_the_restores_role_stay_as_they_are(self):
        self.assertEqual({k: v for k, v in self.on["sessions"].items() if k != "rehearsal"}, self.off["sessions"])
        changed = {name for name in self.off if self.off[name] != self.on[name]}
        self.assertEqual(changed, {"practice_policy", "sessions", "purposes", "inside_rule", "inside_size"})  # the rule: who may call the hand-out
        for action, resource in (*(("dynamodb:PutItem", table) for table in self.TABLES), ("kms:Encrypt", self.WRAPS), ("kms:Decrypt", self.SEALS)):
            self.assertEqual(decide(self.on["restore_policy"], RESTORE, action, resource=resource, context=self.ROOT_KEY, extra=self.ITS), "NoGrant" if action == "kms:Decrypt" else "Deny")
            self.assertEqual(decide(json.loads(self.on["sessions"]["practice"].replace("@END@", "2027-01-05T13:00:00Z")), PRACTICE, action, resource=resource, context=self.ROOT_KEY, extra={**self.there, **self.ITS}), "NoGrant")


class Hold(unittest.TestCase):
    """Decided on 2026-12-24: no environment has this key before a person's approval names one run of a restore, and a second function hands
    the session to that run alone, once. And the two rules wait until all of it was practised on made-up copies. What stands in family-recovery-key.tf is all there is:
    a local, which nobody can give by hand."""

    # AWS has to refuse these by itself, by who calls. So they are proved on the rules, here.
    BY_THE_RULES = ("test_aws_refuses_practice_everything_real", "test_aws_refuses_a_restores_task_an_approval", "test_aws_refuses_what_hands_out_a_new_approval", "test_aws_refuses_what_approves_the_restores_role")
    REFUSALS = ("test_without_an_approval_it_is_refused", "test_with_an_ended_approval_it_is_refused", "test_with_an_approval_for_another_run_it_is_refused", "test_a_second_use_is_refused",
                "test_practice_takes_the_role_that_opens_made_up_copies_only", "test_while_the_rules_do_not_hold_no_real_copy_is_opened", "test_a_program_accepted_again_after_the_rules_went_on_counts",
                "test_a_definition_that_is_not_the_reviewed_one_is_refused", "test_the_request_has_to_be_among_what_was_signed", "test_the_real_caller_check_names_the_task",
                "test_a_runner_s_role_that_somebody_else_may_take_is_found", "test_whoever_else_gets_the_codes_or_writes_there_is_found", "test_a_code_that_comes_after_its_end_is_not_shown")
    TOLD = "test_the_restore_s_role_and_what_guards_the_copies"
    OFF = {"enabled": False, "practised": None, "rules_on": False, "rules_with_a_rehearsal": False, "lifted": None}
    PRACTISED = {"on": "2026-12-24", "in": "#1234"}

    @staticmethod
    def runs(root, path):
        """Whether CI really runs that file: a line of its own, in a step that nothing skips and whose failure counts."""
        steps = [step for name in ("drift.yml", "lambda-tests.yml") for step in re.split(r"\n(?= {6}- )", (root / ".github/workflows" / name).read_text())]
        return any(re.search(r"^\s+(?:run: )?python3 -S -B %s$" % re.escape(path), step, re.M) and not re.search(r"^\s+(?:- )?(?:if|continue-on-error):", step, re.M) for step in steps)

    @classmethod
    def proved(cls, root, path, *only):
        """The tests of a file that really ran and passed. A file with a failure proves nothing."""
        if not (root / path).exists() or not cls.runs(root, path):
            return set()
        ran = subprocess.run([sys.executable, "-S", "-B", str(root / path), "-v", *only], capture_output=True, text=True, timeout=120)
        return set(re.findall(r"^(\w+) .*\.\.\. ok$", ran.stderr, re.M)) if ran.returncode == 0 else set()

    @classmethod
    def missing(cls, root):
        """What is still to be built or proved before the key may be on."""
        module, rules, watch_ = "modules/family-recovery-key", "scripts/test-family-recovery-key.py", "scripts/test-family-watch-accounts.py"
        lacks = ["what approves can't take the restore's role itself"] if "assume_role" in (root / module / "approver.py").read_text() else []
        lacks += ["nothing can tell yet which task is asking"] if "not decided yet" in (root / module / "caller.py").read_text() else []
        have = set().union(*(cls.proved(root, f"{module}/tests/{file.name}") for file in sorted((root / module / "tests").glob("test_*.py"))))
        lacks += [f"{module}/tests: {name}" for name in cls.REFUSALS if name not in have]
        lacks += [f"{rules}: {name}" for name in cls.BY_THE_RULES if name not in cls.proved(root, rules, f"RecoveryKeyTests.{name}")]
        return lacks + ([] if cls.TOLD in cls.proved(root, watch_) else [f"{watch_}: {cls.TOLD}"])

    @staticmethod
    def settings(text):
        """The block as Terraform reads it."""
        block = re.search(r"^locals \{\n(?:.*\n)*?^\}\n", text, re.M)[0]
        with tempfile.TemporaryDirectory(prefix="family-recovery-key-settings-") as tmp:
            Path(tmp, "main.tf").write_text(block)
            out = subprocess.run(["terraform", "console", "-no-color"], input="jsonencode(local.family_recovery_key)\n", capture_output=True, text=True, cwd=tmp, timeout=60)
        # anything that isn't written out there, such as a variable or a file, is no answer
        return json.loads(json.loads(out.stdout.strip())) if out.returncode == 0 and "(known after" not in out.stdout else None

    @classmethod
    def problems(cls, root):
        text, says = (root / "family-recovery-key.tf").read_text(), []
        files = [f for pattern in ("*.tf", "*.tf.json", "modules/**/*.tf", "modules/**/*.tf.json") for f in root.glob(pattern) if ".terraform" not in f.parts]
        says += [f"an override file: {f.name}" for f in files if f.name.split(".")[0] in ("override",) or f.name.split(".")[0].endswith("_override")]
        code = lambda f: "\n".join(line for line in f.read_text().splitlines() if not line.lstrip().startswith(("#", "//")))
        settings = cls.settings(text)
        if settings is None:
            return says + ["the block has something that isn't written out in it"]
        # every way to call the module, and the one form that is held
        calls = sum(len(re.findall(r'"?source"?\s*[=:]\s*"[^"]*family-recovery-key', code(f))) for f in files)
        for env in settings:
            call = re.search(r'^module "family_recovery_key_%s" \{\n(.*?)^\}' % env, text, re.M | re.S)
            held = call and all(re.search(line, call[1], re.M) for line in (
                r'^  source\s+= "\./modules/family-recovery-key"$', r"^  for_each = \{ for k, v in module\.\w+ : k => v if local\.family_recovery_key\.%s\.enabled \}$" % env,
                r"^  rules_on\s+= local\.family_recovery_key\.%s\.rules_on$" % env, r"^  practised\s+= local\.family_recovery_key\.%s\.practised != null$" % env,
                r"^  depends_on\s+= \[.*\bterraform_data\.family_recovery_key_gate\b.*\]$"))
            says += [] if held else [f"{env}: not called as it has to be"]
        says += [] if calls == len(settings) else [f"the module is called {calls} times for {len(settings)} environments"]
        for env, key in settings.items():
            practised = key.get("practised")
            if set(key) != set(cls.OFF) or not all(isinstance(key[k], bool) for k in ("enabled", "rules_on", "rules_with_a_rehearsal")):
                says.append(f"{env}: not the five settings")
                continue
            if practised is not None:
                good = isinstance(practised, dict) and set(practised) == {"on", "in"} and re.fullmatch(r"#\d{4,}", practised["in"])
                try:
                    good = good and date(2026, 12, 24) <= date.fromisoformat(practised["on"]) <= date.today()
                except (TypeError, ValueError):
                    good = False
                says += [] if good else [f"{env}: that is no record of practice"]
            if key["rules_on"] and not (key["enabled"] and practised):
                says.append(f"{env}: the rules are on before it was practised")
            if practised and not key["rules_on"] and not re.fullmatch(r"#\d{4,}", key["lifted"] or ""):
                says.append(f"{env}: the rules are off and nothing says for which reviewed change")
            if key["rules_on"] and key["lifted"]:
                says.append(f"{env}: the rules are on and off at once")
        # Staging may be built and practised while a machine's role accepts and approves. Everywhere else only the owner's own sign-in does (README): the module refuses
        # an environment without one, and the call hands over that environment's own.
        people = re.search(r'^variable "people" \{\n.*?^\}', code(root / "modules/family-recovery-key/variables.tf"), re.M | re.S)
        refuses = people and 'condition     = var.name == "family-stage" || length(var.people) > 0\n' in people[0]
        for env in settings:
            given = re.search(r'^module "family_recovery_key_%s" \{\n.*?^  people\s+= local\.family_owner_people\.%s$.*?^\}' % (env, env), text, re.M | re.S)
            says += [] if env == "stage" or (refuses and given) else [f"{env}: not before the owner's own sign-in approves"]
        if any(key.get("enabled") or key.get("rules_on") or key.get("practised") for key in settings.values()):
            says += cls.missing(root)
        return says

    def test_what_stands_there_may_be_applied(self):
        self.assertEqual(self.problems(ROOT), [])

    def test_a_rehearsal_neither_comes_nor_goes_while_the_rules_are_on(self):
        """The rules refuse what it changes, and an apply would stop half way. So the plan does."""
        gate = (ROOT / "family-recovery-key.tf").read_text().split('resource "terraform_data" "family_recovery_key_gate"')[1]
        condition, = re.findall(r"^\s+precondition \{\n\s+condition\s+= (.*rules_with_a_rehearsal.*)\n", gate, re.M)
        for on, known, tried, good in ((False, False, True, True), (False, True, False, True), (True, False, False, True), (True, True, True, True), (True, False, True, False), (True, True, False, False)):
            with tempfile.TemporaryDirectory(prefix="family-recovery-key-gate-") as tmp:
                Path(tmp, "main.tf").write_text("locals {\n  family_recovery_key = { stage = { rules_on = %s, rules_with_a_rehearsal = %s } }\n  family_rehearsal_tried = %s\n}\n" % (
                    json.dumps(on), json.dumps(known), '{ stage = "x" }' if tried else "{}")
                    + "output \"good\" {\n  value = [for env, key in local.family_recovery_key : (" + condition.replace("each.value", "key").replace("each.key", "env") + ")][0]\n}\n")
                ran = subprocess.run(["terraform", "plan", "-no-color", "-input=false"], capture_output=True, text=True, cwd=tmp, timeout=60)
                self.assertIn(f"good = {json.dumps(good)}", ran.stdout, (on, known, tried, ran.stderr))

    def copy(self, tmp):
        root = Path(tmp)
        (root / "scripts").mkdir()
        shutil.copytree(ROOT / "modules/family-recovery-key", root / "modules/family-recovery-key", ignore=shutil.ignore_patterns(".terraform*"))
        shutil.copytree(ROOT / ".github/workflows", root / ".github/workflows")
        shutil.copy(ROOT / "family-recovery-key.tf", root)
        for script in ("check", "say"):  # which the module's tests load
            shutil.copy(ROOT / f"scripts/family-recovery-key-{script}.py", root / "scripts")
        return root

    PROOFS = staticmethod(lambda names, how="pass", of="RecoveryKeyTests": f"import unittest\nclass {of}(unittest.TestCase):\n" + "".join(f"    def {n}(self): {how}\n" for n in names) + "unittest.main(verbosity=2, buffer=True)\n")

    def with_all_proofs(self, root):
        tests, ci = root / "modules/family-recovery-key/tests", root / ".github/workflows/drift.yml"
        for name in ("approver.py", "caller.py"):
            (root / "modules/family-recovery-key" / name).write_text("")
        (tests / "test_approver.py").write_text(self.PROOFS(self.REFUSALS[:1]))
        (tests / "test_check.py").write_text(self.PROOFS([]))
        (tests / "test_handout.py").write_text(self.PROOFS(self.REFUSALS[1:]))
        (root / "scripts/test-family-recovery-key.py").write_text(self.PROOFS(self.BY_THE_RULES))
        (root / "scripts/test-family-watch-accounts.py").write_text(self.PROOFS([self.TOLD]))
        line = "          python3 -S -B modules/family-recovery-key/tests/test_check.py\n"
        self.assertIn(line.replace("test_check", "test_handout"), ci.read_text())

    def set(self, root, **settings):
        """The block with other values, as somebody would write them."""
        file = root / "family-recovery-key.tf"
        text = (ROOT / "family-recovery-key.tf").read_text()
        for name, value in settings.items():
            text, n = re.subn(r"^(      %s\s+= )(?:true|false|null|\{.*\}|\"#\d+\")(.*)$" % name, lambda m: m[1] + (value if isinstance(value, str) else re.sub(r'"(\w+)": ', r"\1 = ", json.dumps(value))) + m[2], text, count=1, flags=re.M)
            self.assertEqual(n, 1, name)
        file.write_text(text)

    def test_each_step_too_early_is_refused(self):
        with tempfile.TemporaryDirectory(prefix="family-recovery-key-hold-") as tmp:
            root = self.copy(tmp)
            self.set(root)
            self.assertEqual(self.problems(root), [])
            self.set(root, enabled=True)
            # the functions' refusals are proved already; the rules' tests and the watcher's are not in this copy
            self.assertEqual(self.problems(root), [*(f"scripts/test-family-recovery-key.py: {name}" for name in self.BY_THE_RULES), f"scripts/test-family-watch-accounts.py: {self.TOLD}"])
            self.with_all_proofs(root)
            self.assertEqual(self.problems(root), [])
            for settings, says in (
                (dict(rules_on=True), "before it was practised"), (dict(enabled=True, rules_on=True), "before it was practised"), (dict(rules_on=True, practised=self.PRACTISED), "before it was practised"),
                (dict(enabled=True, practised=self.PRACTISED), "nothing says for which"), (dict(enabled=True, practised=self.PRACTISED, rules_on=True, lifted='"#1235"'), "on and off at once"),
                *((dict(enabled=True, rules_on=True, practised={**self.PRACTISED, **wrong}), "no record") for wrong in ({"on": "2099-01-01"}, {"on": "2027-99-99"}, {"on": "2026-12-01"}, {"in": "later"})),
                (dict(enabled=True, rules_on=True, practised="2027-01-05 #1234"), "no record")):
                self.set(root, **(settings if settings.get("practised") != "2027-01-05 #1234" else {**settings, "practised": '"2027-01-05 #1234"'}))
                found = self.problems(root)
                self.assertTrue(any(says in one for one in found), (settings, found))
            for settings in (dict(enabled=True, rules_on=True, practised=self.PRACTISED), dict(enabled=True, practised=self.PRACTISED, lifted='"#1235"')):
                self.set(root, **settings)
                self.assertEqual(self.problems(root), [], settings)

    def test_production_waits_for_the_owners_own_sign_in(self):
        with tempfile.TemporaryDirectory(prefix="family-recovery-key-hold-") as tmp:
            root = self.copy(tmp)
            self.with_all_proofs(root)
            file, variables = root / "family-recovery-key.tf", root / "modules/family-recovery-key/variables.tf"
            text, module = re.sub(r"^(      enabled\s+= )false", r"\1true", file.read_text(), flags=re.M), variables.read_text()
            file.write_text(text)
            self.assertEqual(self.problems(root), [])
            says = ["prod: not before the owner's own sign-in approves"]
            for worse in ("local.family_owner_people.stage", "[]", "local.family_owner_people.prod != [] ? local.family_owner_people.prod : []"):
                file.write_text(text.replace("= local.family_owner_people.prod\n", f"= {worse}\n"))
                self.assertEqual(self.problems(root), says, worse)
            file.write_text(text)
            for worse in (module.replace('var.name == "family-stage" || length(var.people) > 0', "true"), module.replace('    condition     = var.name == "family-stage" ||', '    # condition     = var.name == "family-stage" ||')):
                variables.write_text(worse)
                self.assertEqual(self.problems(root), says)

    def test_each_proof_that_is_missing_holds_it(self):
        with tempfile.TemporaryDirectory(prefix="family-recovery-key-hold-") as tmp:
            root = self.copy(tmp)
            self.set(root, enabled=True)
            self.with_all_proofs(root)
            files = {root / "modules/family-recovery-key/tests/test_handout.py": self.REFUSALS[1:], root / "scripts/test-family-recovery-key.py": self.BY_THE_RULES, root / "scripts/test-family-watch-accounts.py": (self.TOLD,)}
            for file, names in files.items():
                whole = file.read_text()
                for left_out in names:
                    file.write_text(self.PROOFS([n for n in names if n != left_out]))
                    self.assertEqual([one.split(": ")[1] for one in self.problems(root)], [left_out])
                for how in ("self.fail()", "self.skipTest('later')"):
                    file.write_text(self.PROOFS(names, how))
                    self.assertEqual(len(self.problems(root)), len(names))
                file.write_text(whole)
                path = file.relative_to(root).as_posix()
                for ci in ((root / ".github/workflows" / name) for name in ("drift.yml", "lambda-tests.yml")):
                    said = ci.read_text()
                    if f"python3 -S -B {path}\n" not in said:
                        continue
                    step = next(part for part in re.split(r"\n(?= {6}- )", said) if f"python3 -S -B {path}\n" in part + "\n")
                    for worse in (step.replace(f"python3 -S -B {path}", f"# python3 -S -B {path}"), step.replace(f"python3 -S -B {path}", f"python3 -S -B {path} || true"), step + "\n        if: false", step + "\n        continue-on-error: true"):
                        ci.write_text(said.replace(step, worse))
                        self.assertEqual(len(self.problems(root)), len(names) if "if:" not in worse and "continue" not in worse else len(self.problems(root)), worse)
                        self.assertNotEqual(self.problems(root), [], worse)
                    ci.write_text(said)
            self.assertEqual(self.problems(root), [])

    def test_no_other_way_to_the_key_is_overlooked(self):
        with tempfile.TemporaryDirectory(prefix="family-recovery-key-hold-") as tmp:
            root = self.copy(tmp)
            now = (root / "family-recovery-key.tf").read_text()
            for was, then in (("if local.family_recovery_key.stage.enabled }", "}"), ("rules_on          = local.family_recovery_key.stage.rules_on", "rules_on          = true"), (", terraform_data.family_recovery_key_gate]", "]"),
                              ("enabled   = false", "enabled   = var.example"), ("enabled   = false", 'enabled   = "false"'), ("practised         = local.family_recovery_key.stage.practised != null", "practised         = true")):
                self.assertGreaterEqual(now.count(was), 1, was)
                (root / "family-recovery-key.tf").write_text(now.replace(was, then, 1))
                self.assertNotEqual(self.problems(root), [], then)
            (root / "family-recovery-key.tf").write_text(now)
            for name, text in (("a.tf", 'module "family-recovery-key-prod" {\n  source = "./modules/family-recovery-key" # another\n}\n'), ("a.tf", 'module "a" {\n  source = "./modules/family-recovery-key/"\n}\n'),
                               ("a.tf.json", '{"module": {"a": {"source": "./modules/family-recovery-key"}}}'), ("modules/a/main.tf", 'module "a" {\n  source = "../family-recovery-key"\n}\n'),
                               ("override.tf", ""), ("family_override.tf", "")):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text)
                self.assertNotEqual(self.problems(root), [], name)
                (root / name).unlink()
            self.assertEqual(self.problems(root), [])

    def test_the_plan_refuses_a_step_too_early_as_well(self):
        text = (ROOT / "family-recovery-key.tf").read_text()
        gate = re.search(r'^resource "terraform_data" "family_recovery_key_gate" \{\n.*?^\}\n', text, re.M | re.S)[0]
        with tempfile.TemporaryDirectory(prefix="family-recovery-key-plan-") as tmp:
            root = self.copy(tmp)
            here = root / "plan"
            (here / "modules/family-recovery-key").mkdir(parents=True)
            rules = dict(enabled=True, rules_on=True, practised=self.PRACTISED)
            places = re.search(r"^locals \{\n  family_recovery_key_restores .*\n\}\n", text, re.M)[0]
            self.assertIn("stage = null", places)
            places = re.sub(r", prod = try\(module.*\) \}", " }", places)  # production's has no place in this plan
            self.assertNotIn("module.", places)
            # the rule on who may start a restore, as family-restore-rules.tf has it: not there, off, or on
            starts = lambda what: "locals {\n  family_restores = { %s }\n  family_rehearsal_tried = {}\n}\n" % what
            places += starts("")
            somewhere, open_caller = places.replace("null", '{ cluster = "x" }'), "raise Refused('not decided yet')"
            ruled, unruled = (somewhere.replace(starts(""), starts("stage = { rules_on = %s }" % on)) for on in ("true", "false"))
            for source, caller, place, settings, fine in (
                    ("sts.assume_role()", open_caller, places, {}, True), ("sts.assume_role()", "", somewhere, dict(enabled=True), False),
                    ("", open_caller, somewhere, dict(enabled=True), False), ("", "", places, dict(enabled=True), False), ("", "", somewhere, dict(enabled=True), True),
                    ("", "", somewhere, dict(rules_on=True), False), ("", "", somewhere, dict(enabled=True, rules_on=True), False), ("", "", ruled, rules, True), ("", "", unruled, rules, False), ("", "", somewhere, rules, False),
                    ("", "", somewhere, dict(enabled=True, practised=self.PRACTISED), False), ("", "", somewhere, dict(enabled=True, practised=self.PRACTISED, lifted='"#1235"'), True)):
                self.set(root, **settings)
                block = re.search(r"^locals \{\n(?:.*\n)*?^\}\n", (root / "family-recovery-key.tf").read_text(), re.M)[0]
                (here / "main.tf").write_text(block + place + gate)
                (here / "modules/family-recovery-key/approver.py").write_text(source)
                (here / "modules/family-recovery-key/caller.py").write_text(caller)
                r = subprocess.run("terraform init -backend=false >/dev/null && terraform plan -input=false -no-color -lock=false", shell=True, cwd=here, capture_output=True, text=True, timeout=120)
                self.assertEqual(r.returncode == 0, fine, (source, caller, place, settings, r.stderr[-500:]))
                self.assertTrue(fine or "Resource precondition failed" in r.stderr, r.stderr[-500:])
        main = (ROOT / "modules/family-recovery-key/main.tf").read_text()
        rule = re.search(r'^resource "aws_organizations_policy_attachment" "rule" \{\n.*?^\}', main, re.M | re.S)[0]
        self.assertIn("condition     = var.practised\n", rule)
        self.assertNotRegex(re.search(r'^variable "rules_on" \{\n.*?^\}', (ROOT / "modules/family-recovery-key/variables.tf").read_text(), re.M | re.S)[0], "default")


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
