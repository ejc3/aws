#!/usr/bin/env python3
"""Offline contracts for the key that opens the copies of Family's keys (modules/family-recovery-key,
family-recovery-key.tf; dolphin-labs docs/family/KEY-COPIES.md, "The recovery key").

Renders the module's own policy locals with Terraform's console (no providers, no AWS, no network) and decides each
request with the evaluator scripts/test-family-key-broker.py uses. This is evidence about the policy text, not a live
refusal: the README's checks after an apply are that.

Run from the repo root:  python3 -S -B scripts/test-family-recovery-key.py
"""
from fnmatch import fnmatchcase
import importlib.util
import json
from pathlib import Path
import re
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

    def test_staging_is_off_by_default(self):
        wiring = (ROOT / "family-recovery-key.tf").read_text()
        self.assertRegex(wiring, r'variable "family_recovery_key_stage_enabled" \{\s+type\s+= bool\s+default\s+= false')
        self.assertRegex(wiring, r'variable "family_recovery_key_stage_rules_on" \{\s+type\s+= bool\s+default\s+= true')
        code = "\n".join(line for line in wiring.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotRegex(code, r"module\.family_(prod|backup)")



class SwitchedOn(unittest.TestCase):
    """Decided on 2026-12-24: no environment has this key before a person's approval names one run of a restore, and the function hands
    the session to that run alone, once. While that isn't here with its refusals proved, a switch that is on fails this."""

    # That a restore's task can't approve its own run is AWS's to refuse, by who calls. So it is proved on the rules themselves, here.
    BY_THE_RULES = "test_aws_refuses_a_restores_task_an_approval"
    REFUSALS = ("test_without_an_approval_it_is_refused", "test_with_an_ended_approval_it_is_refused", "test_with_an_approval_for_another_run_it_is_refused", "test_a_second_use_is_refused")

    @staticmethod
    def switches(root):
        """Each call of the module, by name, and whether it is on. A call without a plain switch of its own counts as on."""
        text = "\n".join(p.read_text() for p in sorted(root.glob("*.tf")))
        found = {}
        for name, body in re.findall(r'^module "(\w+)" \{\n(.*?)^\}', text, re.M | re.S):
            if re.search(r'^  source\s+= "\./modules/family-recovery-key"$', body, re.M):
                by = re.search(r"^  for_each = \{ for k, v in module\.\w+ : k => v if var\.(\w+) \}$", body, re.M)
                off = by and re.search(r'^variable "%s" \{\n  type\s+= bool\n  default\s+= false\b' % by[1], text, re.M)
                held = by and re.search(r'^variable "%s" \{\n(?:.*\n)*?    condition     = !var\.%s \|\| !strcontains\(file\("\$\{path\.root\}/modules/family-recovery-key/approver\.py"\), "def take\("\)$' % (by[1], by[1]), text, re.M)
                found[name] = not (off and held)
        return found

    @classmethod
    def missing(cls, root):
        """What is still to be built or proved before a switch may be on."""
        module, lacks = root / "modules/family-recovery-key", []
        code = (module / "approver.py").read_text()
        if "def take(" in code or '"take"' in code:
            lacks.append("the approval function no longer gives a session to whoever holds an approval's id")
        tests = module / "tests/test_approver.py"
        ran = subprocess.run([sys.executable, "-S", "-B", str(tests), "-v"], capture_output=True, text=True, timeout=120) if tests.exists() else None
        for name in cls.REFUSALS:
            if not (ran and ran.returncode == 0 and re.search(rf"^{name} .*\.\.\. ok$", ran.stderr, re.M)):
                lacks.append(f"tests/test_approver.py: {name}")
        rules = root / "scripts/test-family-recovery-key.py"
        ran = subprocess.run([sys.executable, "-S", "-B", str(rules), f"RecoveryKeyTests.{cls.BY_THE_RULES}"], capture_output=True, text=True, timeout=120) if rules.exists() else None
        if not (ran and ran.returncode == 0 and re.search(rf"^{cls.BY_THE_RULES} .*\.\.\. ok$", ran.stderr, re.M)):
            lacks.append(f"scripts/test-family-recovery-key.py: {cls.BY_THE_RULES}")
        if "modules/family-recovery-key/tests/test_approver.py" not in (root / ".github/workflows/drift.yml").read_text():
            lacks.append("CI runs those tests")
        return lacks

    def test_no_switch_is_on_before_a_session_goes_to_one_approved_run_alone(self):
        switches = self.switches(ROOT)
        self.assertIn("family_recovery_key_stage", switches)
        on = [name for name, is_on in switches.items() if is_on]
        self.assertFalse(on and self.missing(ROOT), f"{on} is on, and this is missing: {self.missing(ROOT)}")

    def test_that_test_goes_red_for_each_thing_that_is_missing(self):
        with tempfile.TemporaryDirectory(prefix="family-recovery-key-switch-") as tmp:
            root = Path(tmp)
            tests = root / "modules/family-recovery-key/tests"
            tests.mkdir(parents=True)
            (root / "scripts").mkdir()
            rules = root / "scripts/test-family-recovery-key.py"
            (root / ".github/workflows").mkdir(parents=True)
            workflow, approver = root / ".github/workflows/drift.yml", tests.parent / "approver.py"
            now = (ROOT / "family-recovery-key.tf").read_text()
            for text, on in ((now, "default     = true" in now.split("rules_on")[0]), (now.replace("default     = false", "default     = true", 1), True),
                             (now.replace(" if var.family_recovery_key_stage_enabled", "", 1), True), (now.replace("!strcontains(", "true || !strcontains(", 1), True)):
                (root / "family-recovery-key.tf").write_text(text)
                self.assertEqual(self.switches(root), {"family_recovery_key_stage": on})
            proofs = lambda names, how="pass": "import unittest\nclass RecoveryKeyTests(unittest.TestCase):\n" + "".join(f"    def {n}(self): {how}\n" for n in names) + "unittest.main(verbosity=2)\n"
            workflow.write_text("")
            for code in ("def take(table): pass", 'if op == "take": pass'):
                approver.write_text(code)
                self.assertEqual(len(self.missing(root)), 3 + len(self.REFUSALS))
            workflow.write_text("python3 modules/family-recovery-key/tests/test_approver.py")
            approver.write_text("")
            (tests / "test_approver.py").write_text(proofs(self.REFUSALS))
            for without in ("", proofs(["test_another"]), proofs([self.BY_THE_RULES], "self.fail()"), proofs([self.BY_THE_RULES], "self.skipTest('later')")):
                rules.write_text(without)
                self.assertEqual(self.missing(root), [f"scripts/test-family-recovery-key.py: {self.BY_THE_RULES}"])
            rules.write_text(proofs([self.BY_THE_RULES]))
            for left_out in self.REFUSALS:
                (tests / "test_approver.py").write_text(proofs(n for n in self.REFUSALS if n != left_out))
                self.assertEqual(self.missing(root), [f"tests/test_approver.py: {left_out}"])
            for how in ("self.fail()", "self.skipTest('later')"):
                (tests / "test_approver.py").write_text(proofs(self.REFUSALS, how))
                self.assertEqual(len(self.missing(root)), len(self.REFUSALS))
            (tests / "test_approver.py").write_text(proofs(self.REFUSALS))
            self.assertEqual(self.missing(root), [])


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
