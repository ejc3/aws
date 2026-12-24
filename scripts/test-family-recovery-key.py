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
    if op == "ArnLike":
        return value is not None and any(fnmatchcase(value, e) for e in broker.as_list(expected))
    return known(op, key, expected, request)


broker.condition_holds = condition_holds
decide = broker.decide

KEY = f"arn:aws:kms:us-west-1:{ACCOUNT}:key/01234567-89ab-4cde-8123-456789abcdef"
RESTORE = f"arn:aws:iam::{ACCOUNT}:role/family-stage-key-copies-restore"
APPROVER, OPERATOR, KEY_END = (f"arn:aws:iam::{ACCOUNT}:role/family-stage-recovery-{r}" for r in ("approver", "operator", "key-end"))
FUNCTION = f"arn:aws:lambda:us-west-1:{ACCOUNT}:function:family-stage-recovery-approver"
TABLE = f"arn:aws:dynamodb:us-west-1:{ACCOUNT}:table/family-stage-recovery-approvals"
MANAGEMENT = "arn:aws:iam::444455556666:role/ExampleJumpboxRole"
MACHINE = "arn:aws:ec2:us-west-1:444455556666:instance/i-0123456789abcdef0"
ROLES = [RESTORE, APPROVER, OPERATOR, KEY_END]
HERE = [ADMIN, *ROLES, copies.COPIER, copies.PURGE, copies.WATCH, *IN_ACCOUNT]
ANYWHERE = [*HERE, MANAGEMENT, *[o for o in OTHERS if o not in IN_ACCOUNT]]
OAEP = {"kms:EncryptionAlgorithm": "RSAES_OAEP_SHA_256"}
WINDOW = "kms:ScheduleKeyDeletionPendingWindowInDays"
NEVER = ("kms:CreateGrant", "kms:DisableKey", "kms:PutKeyPolicy", "kms:ReEncryptFrom", "kms:ReEncryptTo", "kms:ReplicateKey", "kms:RevokeGrant")


def render():
    body = re.search(r"^locals \{\n(.*?)^\}", (ROOT / "modules/family-recovery-key/policies.tf").read_text(), re.M | re.S)[1]
    inputs = {
        "name": "family-stage", "account_id": ACCOUNT, "region": "us-west-1", "admin_role_arn": ADMIN,
        "copies": {"bucket": BUCKET.rsplit(":", 1)[1], "log_group": "/family/family-stage-key-copies"},
        "operator_role_arn": MANAGEMENT,
    }
    text = "".join(f"variable {json.dumps(k)} {{\n  default = {json.dumps(v)}\n}}\n" for k, v in inputs.items())
    names = ["key_policy", "restore_trust", "restore_policy", "approver_trust", "approver_policy", "person_trust", "operator_policy",
             "key_end_policy", "table_policy", "inside_rule", "outside_rule"]
    expression = ("jsonencode({ " + ", ".join(f"{n} = jsondecode(local.{n})" for n in names)
                  + ", inside_size = length(local.inside_rule), outside_size = length(local.outside_rule) })\n")
    with tempfile.TemporaryDirectory(prefix="family-recovery-key-test-") as tmp:
        Path(tmp, "main.tf").write_text(text + "locals {\n  key_arn = " + json.dumps(KEY) + "\n" + body + "}\n")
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
        for who in [w for w in ANYWHERE if w != ADMIN]:  # no path through the account's own policies either
            self.assertEqual(decide(self.r["key_policy"], who, "kms:EnableKey"), "NoGrant", who)

    def test_the_restores_session_comes_from_the_function_with_an_approvals_id(self):
        trust, named = self.r["restore_trust"], {"sts:SourceIdentity": "approval-x"}
        for call in ("sts:AssumeRole", "sts:SetSourceIdentity"):
            self.assertEqual(decide(trust, APPROVER, call, extra=named), "Allow")
            self.assertEqual(decide(trust, APPROVER, call), "NoGrant")
            self.assertEqual(decide(trust, APPROVER, call, extra={"sts:SourceIdentity": "someone"}), "NoGrant")
            for who in [w for w in ANYWHERE if w != APPROVER]:
                self.assertEqual(decide(trust, who, call, extra=named), "NoGrant", who)

    def test_another_function_with_the_same_role_gets_no_session(self):
        for call in ("sts:AssumeRole", "sts:SetSourceIdentity"):
            for policy in ("inside_rule", "approver_policy"):
                good = decide(self.r[policy], APPROVER, call, resource=RESTORE, extra={"lambda:SourceFunctionArn": FUNCTION})
                self.assertEqual(good, "Allow" if policy == "approver_policy" else "NoGrant")
                for elsewhere in ({"lambda:SourceFunctionArn": FUNCTION.replace("approver", "other")}, {}):
                    self.assertEqual(decide(self.r[policy], APPROVER, call, resource=RESTORE, extra=elsewhere), "NoGrant" if policy == "approver_policy" else "Deny")
            self.assertEqual(decide(self.r["inside_rule"], ADMIN, call, resource=ADMIN), "NoGrant")

    def test_a_restore_reads_the_copies_and_the_minutes_and_writes_nothing(self):
        mine, log = self.r["restore_policy"], copies.STREAM
        for name in copies.COPIES[:4]:
            self.assertEqual(decide(mine, RESTORE, "s3:GetObjectVersion", resource=name), "Allow")
            for action in ("s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion", "s3:PutObjectRetention"):
                self.assertEqual(decide(mine, RESTORE, action, resource=name, extra=copies.NEW), "Deny", action)
        self.assertEqual(decide(mine, RESTORE, "s3:GetObject", resource=copies.COPIES[4]), "NoGrant")  # deletion records are the watcher's
        self.assertEqual(decide(mine, RESTORE, "s3:ListBucketVersions", resource=BUCKET), "Allow")
        self.assertEqual(decide(mine, RESTORE, "logs:GetLogEvents", resource=log), "Allow")
        self.assertEqual(decide(mine, RESTORE, "kms:Decrypt", resource=KEY.replace("0123", "4567")), "NoGrant")
        for action in ("logs:PutLogEvents", "sts:AssumeRole", "lambda:InvokeFunction", "dynamodb:GetItem", "kms:ReEncryptFrom", "iam:PassRole"):
            self.assertEqual(decide(mine, RESTORE, action, resource="*"), "Deny", action)

    def test_the_function_does_nothing_but_approve(self):
        mine = self.r["approver_policy"]
        here = {"lambda:SourceFunctionArn": FUNCTION}
        for action, resource in (("dynamodb:PutItem", TABLE), ("dynamodb:UpdateItem", TABLE), ("sts:AssumeRole", RESTORE), ("sts:SetSourceIdentity", RESTORE)):
            self.assertEqual(decide(mine, APPROVER, action, resource=resource, extra=here), "Allow", action)
        self.assertEqual(decide(mine, APPROVER, "sts:AssumeRole", resource=KEY_END, extra=here), "NoGrant")
        for action in ("kms:Decrypt", "s3:GetObject", "dynamodb:DeleteItem", "dynamodb:Scan", "lambda:InvokeFunction", "iam:PassRole"):
            self.assertEqual(decide(mine, APPROVER, action, resource="*"), "Deny", action)
        self.assertEqual(decide(self.r["approver_trust"], "lambda.amazonaws.com", "sts:AssumeRole"), "Allow")
        for who in ANYWHERE:
            self.assertEqual(decide(self.r["approver_trust"], who, "sts:AssumeRole"), "NoGrant", who)

    def test_a_person_comes_only_from_an_administration_machine(self):
        trust, there = self.r["person_trust"], {"ec2:SourceInstanceARN": MACHINE}
        self.assertEqual(decide(trust, MANAGEMENT, "sts:AssumeRole", extra=there), "Allow")
        self.assertEqual(decide(trust, MANAGEMENT, "sts:AssumeRole"), "NoGrant")
        rebuilt, elsewhere = MACHINE[:-1] + "1", MACHINE.replace("444455556666", ACCOUNT)
        self.assertEqual(decide(trust, MANAGEMENT, "sts:AssumeRole", extra={"ec2:SourceInstanceARN": rebuilt}), "Allow")
        self.assertEqual(decide(trust, MANAGEMENT, "sts:AssumeRole", extra={"ec2:SourceInstanceARN": elsewhere}), "NoGrant")
        for who in [w for w in ANYWHERE if w != MANAGEMENT]:
            self.assertEqual(decide(trust, who, "sts:AssumeRole", extra=there), "NoGrant", who)
        self.assertEqual(decide(self.r["operator_policy"], OPERATOR, "lambda:InvokeFunction", resource=FUNCTION), "Allow")
        self.assertEqual(decide(self.r["operator_policy"], OPERATOR, "lambda:InvokeFunction", resource=FUNCTION + "x"), "NoGrant")
        for policy, who in (("operator_policy", OPERATOR), ("key_end_policy", KEY_END)):
            for action in ("kms:Decrypt", "sts:AssumeRole", "s3:GetObject", "lambda:UpdateFunctionCode", "dynamodb:PutItem", "kms:DisableKey"):
                self.assertEqual(decide(self.r[policy], who, action, resource="*"), "Deny", (who, action))

    def test_only_the_operator_calls_the_function_and_nobody_changes_it(self):
        rule = self.r["inside_rule"]
        for who in HERE:
            for function in (FUNCTION, FUNCTION + ":any"):
                for action in ("InvokeFunction", "InvokeFunctionUrl", "InvokeAsync"):
                    self.assertEqual(decide(rule, who, f"lambda:{action}", resource=function), "NoGrant" if who == OPERATOR else "Deny", (who, action))
                for action in ("UpdateFunctionCode", "UpdateFunctionConfiguration", "AddPermission", "RemovePermission", "DeleteFunction", "CreateFunctionUrlConfig",
                               "PutFunctionEventInvokeConfig", "UpdateFunctionEventInvokeConfig", "PublishVersion", "CreateAlias", "PutRuntimeManagementConfig"):
                    self.assertEqual(decide(rule, who, f"lambda:{action}", resource=function), "Deny", (who, action))
            for action in ("CreateEventSourceMapping", "UpdateEventSourceMapping"):
                self.assertEqual(decide(rule, who, f"lambda:{action}", extra={"lambda:FunctionArn": FUNCTION}), "Deny", (who, action))
                self.assertEqual(decide(rule, who, f"lambda:{action}", extra={"lambda:FunctionArn": FUNCTION.replace("recovery", "other")}), "NoGrant")
            self.assertEqual(decide(rule, who, "lambda:GetFunction", resource=FUNCTION), "NoGrant")  # Terraform reads it at each plan

    def test_nobody_changes_the_roles_or_lends_one_to_another_function(self):
        for who in HERE:
            for role in ROLES:
                for action in ("UpdateAssumeRolePolicy", "PutRolePolicy", "AttachRolePolicy", "DeleteRole", "DeleteRolePolicy", "PassRole", "CreateRole"):
                    self.assertEqual(decide(self.r["inside_rule"], who, f"iam:{action}", resource=role), "Deny", (who, action))
                self.assertEqual(decide(self.r["inside_rule"], who, "iam:GetRole", resource=role), "NoGrant")
            self.assertEqual(decide(self.r["inside_rule"], who, "iam:PassRole", resource=copies.PURGE), "NoGrant")

    def test_only_the_function_writes_an_approval(self):
        for who in HERE:
            for action in ("PutItem", "UpdateItem", "DeleteItem", "BatchWriteItem", "PartiQLInsert", "PartiQLUpdate"):
                want = "NoGrant" if who == APPROVER else "Deny"
                self.assertEqual(decide(self.r["inside_rule"], who, f"dynamodb:{action}", resource=TABLE), want, (who, action))
                self.assertEqual(decide(self.r["table_policy"], who, f"dynamodb:{action}", resource=TABLE), want, (who, action))
            for action in ("DeleteTable", "UpdateTable", "PutResourcePolicy", "DeleteResourcePolicy", "UpdateTimeToLive", "RestoreTableFromBackup"):
                self.assertEqual(decide(self.r["inside_rule"], who, f"dynamodb:{action}", resource=TABLE), "Deny", (who, action))
        self.assertEqual(decide(self.r["table_policy"], MANAGEMENT, "dynamodb:PutItem", resource=TABLE), "Deny")

    def test_the_functions_log_stays_and_only_it_writes_there(self):
        log = f"arn:aws:logs:us-west-1:{ACCOUNT}:log-group:/aws/lambda/family-stage-recovery-approver"
        for who in HERE:
            for action in ("DeleteLogGroup", "DeleteLogStream", "PutRetentionPolicy", "AssociateKmsKey", "PutDataProtectionPolicy", "PutTransformer"):
                self.assertEqual(decide(self.r["inside_rule"], who, f"logs:{action}", resource=f"{log}:*"), "Deny", (who, action))
                self.assertEqual(decide(self.r["inside_rule"], who, f"logs:{action}", resource=f"{log}2:*"), "NoGrant")
            self.assertEqual(decide(self.r["inside_rule"], who, "logs:PutLogEvents", resource=f"{log}:log-stream:x"), "NoGrant" if who == APPROVER else "Deny", who)
            self.assertEqual(decide(self.r["inside_rule"], who, "logs:FilterLogEvents", resource=f"{log}:*"), "NoGrant")

    def test_the_rules_reach_nothing_else_and_fit(self):
        other_key = KEY.replace("0123", "4567")
        for who in HERE:
            for action, resource in (("kms:Decrypt", other_key), ("kms:PutKeyPolicy", other_key), ("lambda:InvokeFunction", FUNCTION.replace("recovery", "other")),
                                     ("dynamodb:PutItem", TABLE + "2"), ("iam:PutRolePolicy", ADMIN), ("s3:GetObject", "arn:aws:s3:::example/x")):
                self.assertEqual(decide(self.r["inside_rule"], who, action, resource=resource), "NoGrant", (who, action))
                self.assertEqual(decide(self.r["outside_rule"], who, action, resource=resource), "NoGrant", (who, action))
        for rule in ("inside_rule", "outside_rule"):
            self.assertEqual({s["Effect"] for s in self.r[rule]["Statement"]}, {"Deny"})
        self.assertLessEqual(self.r["inside_size"], 5120)
        self.assertLessEqual(self.r["outside_size"], 5120)

    def test_the_rule_on_the_key_reaches_that_key_of_the_one_account(self):
        # A resource control policy binds callers from everywhere, so what it names has to be exact (scripts/test-dolphin-region-scp.py).
        policy, other = self.r["outside_rule"], "444455556666"
        self.assertEqual({s["Resource"] for s in policy["Statement"]}, {KEY})
        everyday = [("kms:Decrypt", KEY.replace(ACCOUNT, other)), ("kms:Decrypt", KEY[:-1] + "0"), ("kms:PutKeyPolicy", KEY.replace("us-west-1", "us-west-2")),
                    ("s3:GetObject", "arn:aws:s3:::example/key"), ("sts:AssumeRole", RESTORE), ("dynamodb:GetItem", TABLE)]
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

    def test_the_rules_come_last_and_the_key_is_never_destroyed(self):
        main = (ROOT / "modules/family-recovery-key/main.tf").read_text()
        # what names the key is unknown to a mocked plan, so it is read here
        for name, rule in (("guard", "inside_rule"), ("outsiders", "outside_rule")):
            body = re.search(r'resource "aws_organizations_policy" "%s" \{(.*?)\n\}' % name, main, re.S)[1]
            self.assertRegex(body, r"\n  content\s+= local\.%s\n" % rule)
        policies = re.search(r"\n  role_policies = \{(.*?)\n  \}", main, re.S)[1]
        self.assertEqual(dict(re.findall(r"(\w+)\s+= local\.(\w+)", policies)), {r: f"{r}_policy" for r in ("restore", "approver", "operator", "key_end")})
        attached = re.search(r'resource "aws_organizations_policy_attachment" "rule" \{(.*?)\n\}', main, re.S)[1]
        for first in ("aws_dynamodb_resource_policy.approvals", "aws_iam_role_policy.all", "aws_kms_alias.recovery", "aws_lambda_function.approver"):
            self.assertIn(first, attached)
        for kind, name in (("aws_kms_key", "recovery"), ("aws_dynamodb_table", "approvals"), ("aws_organizations_policy", "guard"), ("aws_organizations_policy", "outsiders"), ("terraform_data", "one_key")):
            self.assertIn("prevent_destroy = true", re.search(r'resource "%s" "%s" \{(.*?)\n\}' % (kind, name), main, re.S)[1], (kind, name))
        self.assertIn("triggers_replace = aws_kms_key.recovery.arn", main)  # a key that is ending can't be replaced by another in passing
        for word in ("aws_lambda_function_event_invoke_config", "aws_lambda_permission", "aws_kms_grant", "function_url"):
            self.assertNotIn(word, main)  # a result kept anywhere would hold a session


class Hold(unittest.TestCase):
    """Decided on 2026-12-24: no environment has this key before a person's approval names one run of a restore, and a second function hands
    the session to that run alone, once. And the two rules wait for a copy that was opened. What stands in family-recovery-key.tf is all there is:
    a local, which nobody can give by hand."""

    # AWS has to refuse these by itself, by who calls. So they are proved on the rules, here.
    BY_THE_RULES = ("test_aws_refuses_a_restores_task_an_approval", "test_aws_refuses_what_hands_out_a_new_approval", "test_aws_refuses_what_approves_the_restores_role")
    REFUSALS = ("test_without_an_approval_it_is_refused", "test_with_an_ended_approval_it_is_refused", "test_with_an_approval_for_another_run_it_is_refused", "test_a_second_use_is_refused")
    TOLD = "test_the_restore_s_role_and_what_guards_the_copies"
    OFF = {"enabled": False, "opened": None, "rules_on": False, "lifted": None}
    OPENED = {"on": "2026-12-24", "in": "#1234", "key": "0a1b2c3d-example"}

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
                r"^  rules_on\s+= local\.family_recovery_key\.%s\.rules_on$" % env, r"^  opened_key\s+= try\(local\.family_recovery_key\.%s\.opened\.key, null\)$" % env,
                r"^  depends_on\s+= \[.*\bterraform_data\.family_recovery_key_gate\b.*\]$"))
            says += [] if held else [f"{env}: not called as it has to be"]
        says += [] if calls == len(settings) else [f"the module is called {calls} times for {len(settings)} environments"]
        for env, key in settings.items():
            opened = key.get("opened")
            if set(key) != set(cls.OFF) or not all(isinstance(key[k], bool) for k in ("enabled", "rules_on")):
                says.append(f"{env}: not the four settings")
                continue
            if opened is not None:
                good = isinstance(opened, dict) and set(opened) == {"on", "in", "key"} and re.fullmatch(r"#\d{4,}", opened["in"]) and re.fullmatch(r"[0-9a-z-]{8,}", opened["key"])
                try:
                    good = good and date(2026, 12, 24) <= date.fromisoformat(opened["on"]) <= date.today()
                except (TypeError, ValueError):
                    good = False
                says += [] if good else [f"{env}: that is no record of an opened copy"]
            if key["rules_on"] and not (key["enabled"] and opened):
                says.append(f"{env}: the rules are on before a copy was opened")
            if opened and not key["rules_on"] and not re.fullmatch(r"#\d{4,}", key["lifted"] or ""):
                says.append(f"{env}: the rules are off and nothing says for which reviewed change")
            if key["rules_on"] and key["lifted"]:
                says.append(f"{env}: the rules are on and off at once")
        if any(key.get("enabled") or key.get("rules_on") or key.get("opened") for key in settings.values()):
            says += cls.missing(root)
        return says

    def test_what_stands_there_may_be_applied(self):
        self.assertEqual(self.problems(ROOT), [])

    def copy(self, tmp):
        root = Path(tmp)
        (root / "scripts").mkdir()
        shutil.copytree(ROOT / "modules/family-recovery-key", root / "modules/family-recovery-key", ignore=shutil.ignore_patterns(".terraform*"))
        shutil.copytree(ROOT / ".github/workflows", root / ".github/workflows")
        shutil.copy(ROOT / "family-recovery-key.tf", root)
        return root

    PROOFS = staticmethod(lambda names, how="pass", of="RecoveryKeyTests": f"import unittest\nclass {of}(unittest.TestCase):\n" + "".join(f"    def {n}(self): {how}\n" for n in names) + "unittest.main(verbosity=2, buffer=True)\n")

    def with_all_proofs(self, root):
        tests, ci = root / "modules/family-recovery-key/tests", root / ".github/workflows/drift.yml"
        (root / "modules/family-recovery-key/approver.py").write_text("")
        (tests / "test_approver.py").write_text(self.PROOFS(self.REFUSALS[:1]))
        (tests / "test_check.py").write_text(self.PROOFS([]))
        (tests / "test_handout.py").write_text(self.PROOFS(self.REFUSALS[1:]))
        (root / "scripts/test-family-recovery-key.py").write_text(self.PROOFS(self.BY_THE_RULES))
        (root / "scripts/test-family-watch-accounts.py").write_text(self.PROOFS([self.TOLD]))
        line = "          python3 -S -B modules/family-recovery-key/tests/test_check.py\n"
        ci.write_text(ci.read_text().replace(line, line + line.replace("test_check", "test_handout")))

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
            self.assertEqual(len(self.problems(root)), 1 + len(self.REFUSALS) + len(self.BY_THE_RULES) + 1)
            self.with_all_proofs(root)
            self.assertEqual(self.problems(root), [])
            for settings, says in (
                (dict(rules_on=True), "before a copy was opened"), (dict(enabled=True, rules_on=True), "before a copy was opened"), (dict(rules_on=True, opened=self.OPENED), "before a copy was opened"),
                (dict(enabled=True, opened=self.OPENED), "nothing says for which"), (dict(enabled=True, opened=self.OPENED, rules_on=True, lifted='"#1235"'), "on and off at once"),
                *((dict(enabled=True, rules_on=True, opened={**self.OPENED, **wrong}), "no record") for wrong in ({"on": "2099-01-01"}, {"on": "2027-99-99"}, {"on": "2026-12-01"}, {"in": "later"}, {"key": ""})),
                (dict(enabled=True, rules_on=True, opened="2027-01-05 #1234"), "no record")):
                self.set(root, **(settings if settings.get("opened") != "2027-01-05 #1234" else {**settings, "opened": '"2027-01-05 #1234"'}))
                found = self.problems(root)
                self.assertTrue(any(says in one for one in found), (settings, found))
            for settings in (dict(enabled=True, rules_on=True, opened=self.OPENED), dict(enabled=True, opened=self.OPENED, lifted='"#1235"')):
                self.set(root, **settings)
                self.assertEqual(self.problems(root), [], settings)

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
                              ("enabled  = false", "enabled  = var.example"), ("enabled  = false", 'enabled  = "false"'), ("opened_key        = try(local.family_recovery_key.stage.opened.key, null)", 'opened_key        = "x"')):
                self.assertEqual(now.count(was), 1, was)
                (root / "family-recovery-key.tf").write_text(now.replace(was, then))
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
            code = root / "modules/family-recovery-key/approver.py"
            here = root / "plan"
            (here / "modules/family-recovery-key").mkdir(parents=True)
            rules = dict(enabled=True, rules_on=True, opened=self.OPENED)
            for source, settings, fine in (("sts.assume_role()", {}, True), ("sts.assume_role()", dict(enabled=True), False), ("", dict(enabled=True), True), ("", dict(rules_on=True), False),
                                           ("", dict(enabled=True, rules_on=True), False), ("", rules, True), ("", dict(enabled=True, opened=self.OPENED), False), ("", dict(enabled=True, opened=self.OPENED, lifted='"#1235"'), True)):
                self.set(root, **settings)
                block = re.search(r"^locals \{\n(?:.*\n)*?^\}\n", (root / "family-recovery-key.tf").read_text(), re.M)[0]
                (here / "main.tf").write_text(block + gate)
                (here / "modules/family-recovery-key/approver.py").write_text(source)
                r = subprocess.run("terraform init -backend=false >/dev/null && terraform plan -input=false -no-color -lock=false", shell=True, cwd=here, capture_output=True, text=True, timeout=120)
                self.assertEqual(r.returncode == 0, fine, (source, settings, r.stderr[-500:]))
                self.assertTrue(fine or "Resource precondition failed" in r.stderr, r.stderr[-500:])
        main = (ROOT / "modules/family-recovery-key/main.tf").read_text()
        rule = re.search(r'^resource "aws_organizations_policy_attachment" "rule" \{\n.*?^\}', main, re.M | re.S)[0]
        self.assertIn("condition     = var.opened_key == aws_kms_key.recovery.key_id\n", rule)  # no rule for another key, or before there is one
        self.assertNotRegex(re.search(r'^variable "rules_on" \{\n.*?^\}', (ROOT / "modules/family-recovery-key/variables.tf").read_text(), re.M | re.S)[0], "default")


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
