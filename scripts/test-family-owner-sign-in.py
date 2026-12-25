#!/usr/bin/env python3
"""Offline contracts for the owner's own sign-in for restores (modules/family-owner-sign-in, family-owner-sign-in.tf).

Renders the policies with Terraform's console and decides each request with the evaluator scripts/test-family-key-broker.py uses. This is
evidence about the policies' text. What AWS does with it is tried on staging, by the steps at the top of family-owner-sign-in.tf.

Run from the repo root:  python3 -S -B scripts/test-family-owner-sign-in.py
"""
import contextlib
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import pty
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


recovery, look = load("test-family-recovery-key"), load("family-owner-sign-in-look")
broker = recovery.broker
ACCOUNT, ADMIN = broker.ACCOUNT, broker.ADMIN
known = broker.condition_holds


def condition_holds(op, key, expected, request):
    if op == "NumericLessThan":  # a request that doesn't say it doesn't meet it
        return key in request and float(request[key]) < float(expected)
    if op == "DateGreaterThan":
        return key in request and request[key] > expected
    return known(op, key, expected, request)


broker.condition_holds = condition_holds
decide = broker.decide
ROLES = ["family-stage-recovery-operator", "family-stage-recovery-key-end", "family-stage-restore-person"]
TAKEN = [f"arn:aws:iam::{ACCOUNT}:role/{role}" for role in ROLES]
OWNER, SPARE = (f"arn:aws:iam::{ACCOUNT}:user/family-stage-owner{end}" for end in ("", "-spare"))
ACCOUNT_ROOT = f"arn:aws:iam::{ACCOUNT}:root"
EVERYBODY = [ADMIN, OWNER, SPARE, ACCOUNT_ROOT, *recovery.HERE]
FRESH = {"aws:MultiFactorAuthPresent": "true", "aws:MultiFactorAuthAge": "60", "aws:RequestedRegion": "us-west-1"}


def terraform(body, inputs, expression):
    with tempfile.TemporaryDirectory(prefix="family-owner-sign-in-test-") as tmp:
        Path(tmp, "main.tf").write_text("".join(f"variable {json.dumps(k)} {{\n  default = {json.dumps(v)}\n}}\n" for k, v in inputs.items()) + "locals {\n" + body + "}\n")
        out = subprocess.run(["terraform", "console", "-no-color"], input=expression + "\n", capture_output=True, text=True, cwd=tmp, check=True, timeout=60)
    return json.loads(json.loads(out.stdout.strip()))


def render(any_level=None):
    body = re.search(r"^locals \{\n(.*?)^\}", (ROOT / "modules/family-owner-sign-in/policies.tf").read_text(), re.M | re.S)[1]
    r = terraform(body, {"name": "family-stage", "account_id": ACCOUNT, "management_account_id": "444455556666", "roles": ROLES, "keys": {"everyday": [], "spare": []}}, "jsonencode({ user = jsondecode(local.user_policy), rule = jsondecode(local.rule), mend_trust = jsondecode(local.mend_trust), mend = jsondecode(local.mend_policy), size = length(local.rule) })")
    # the account's basic limits, as they are once these users are named
    limits = re.search(r'resource "aws_organizations_policy" "guardrails" \{.*?content = (jsonencode\(.*?\n  \}\))', (ROOT / "modules/app-account/account.tf").read_text(), re.S)[1]
    inputs = {"person_users": ["family-stage-owner", "family-stage-owner-spare"], "global_actions": ["iam:*", "sts:*", "organizations:*"], "second_region_tables": None, "region": "us-west-1", "person_keys_of_any_level_until": any_level}
    r["registration"] = terraform('  allowed_regions = ["us-west-1"]\n  bucket_regions = ["us-west-1"]\n  second_region = "none"\n  limits = ' + limits + "\n", inputs, "local.limits")
    return r


class PolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = render()

    def test_the_user_chooses_its_roles_and_does_nothing_else(self):
        for role in TAKEN:
            self.assertEqual(decide(self.r["user"], OWNER, "sts:AssumeRole", resource=role), "Allow")
        for action, resource in (("sts:AssumeRole", ADMIN), ("sts:AssumeRole", recovery.RESTORE), ("lambda:InvokeFunction", recovery.APPROVES), ("iam:ChangePassword", OWNER), ("iam:EnableMFADevice", OWNER), ("iam:CreateAccessKey", OWNER),
                                 ("cloudshell:CreateSession", "*"), ("signin:CreateOAuth2Token", "*"), ("s3:GetObject", "*"), ("ecs:RunTask", "*")):
            self.assertEqual(decide(self.r["user"], OWNER, action, resource=resource), "Deny", action)

    def test_nobody_changes_the_users_once_the_rule_is_on(self):
        for who in EVERYBODY:
            for user in (OWNER, SPARE):
                for action in ("CreateLoginProfile", "UpdateLoginProfile", "DeleteLoginProfile", "ChangePassword", "EnableMFADevice", "DeactivateMFADevice", "ResyncMFADevice", "CreateAccessKey", "UpdateAccessKey", "DeleteUser", "UpdateUser",
                               "PutUserPolicy", "DeleteUserPolicy", "AttachUserPolicy", "DetachUserPolicy", "AddUserToGroup", "PutUserPermissionsBoundary", "DeleteUserPermissionsBoundary", "UploadSSHPublicKey", "UploadSigningCertificate",
                               "CreateServiceSpecificCredential", "TagUser", "ACallThatAwsAddsLater"):
                    self.assertEqual(decide(self.r["rule"], who, f"iam:{action}", resource=user), "Deny", (who, action))
                for action in ("GetUser", "ListMFADevices", "GetLoginProfile"):  # the daily look
                    self.assertEqual(decide(self.r["rule"], who, f"iam:{action}", resource=user), "NoGrant", action)
            self.assertEqual(decide(self.r["rule"], who, "iam:CreateVirtualMFADevice", resource=f"arn:aws:iam::{ACCOUNT}:mfa/x"), "Deny")
            self.assertEqual(decide(self.r["rule"], who, "iam:EnableMFADevice", resource=f"arn:aws:iam::{ACCOUNT}:user/other"), "Deny")
        for role in TAKEN:  # and the user can still do its one thing
            self.assertEqual(decide(self.r["rule"], OWNER, "sts:AssumeRole", resource=role), "NoGrant")
            for who in EVERYBODY:
                for action in ("UpdateAssumeRolePolicy", "PutRolePolicy", "DeleteRolePolicy", "AttachRolePolicy", "DeleteRole", "UpdateRole", "PutRolePermissionsBoundary", "PassRole", "ACallThatAwsAddsLater"):
                    self.assertEqual(decide(self.r["rule"], who, f"iam:{action}", resource=role), "Deny", (who, action))
                self.assertEqual(decide(self.r["rule"], who, "iam:GetRole", resource=role), "NoGrant")
        self.assertEqual(decide(self.r["rule"], ADMIN, "iam:PutRolePolicy", resource=recovery.APPROVER), "NoGrant")  # nothing else is held by it
        for action in ("UpdateAccountPasswordPolicy", "DeleteAccountPasswordPolicy"):
            self.assertEqual(decide(self.r["rule"], ADMIN, f"iam:{action}"), "Deny")
        self.assertLessEqual(self.r["size"], 5120)

    def test_the_owner_alone_gets_in_to_set_and_mend_them_and_only_while_the_rule_is_off(self):
        portal = "arn:aws:iam::444455556666:role/aws-reserved/sso.amazonaws.com/%sAWSReservedSSO_AdministratorAccess_0123456789abcdef"
        root = "arn:aws:iam::444455556666:root"
        for who, good in ((portal % "", True), (portal % "us-west-1/", True), (recovery.MANAGEMENT, False), ("arn:aws:iam::444455556666:role/AWSReservedSSO_AdministratorAccess_x", False),
                          (portal.replace("Administrator", "ReadOnly") % "", False), (portal.replace("444455556666", "777788889999") % "", False)):
            self.assertEqual(decide(self.r["mend_trust"], root, "sts:AssumeRole", extra={"aws:PrincipalArn": who}) == "Allow", good, who)
        mend = f"arn:aws:iam::{ACCOUNT}:role/family-stage-owner-mend"
        for user in (OWNER, SPARE):
            for action in ("CreateLoginProfile", "UpdateLoginProfile", "EnableMFADevice", "DeactivateMFADevice"):
                self.assertEqual(decide(self.r["mend"], mend, f"iam:{action}", resource=user), "Allow", action)
                self.assertEqual(decide(self.r["rule"], mend, f"iam:{action}", resource=user), "Deny", action)
            for action in ("CreateAccessKey", "PutUserPolicy", "AttachUserPolicy", "DeleteUser", "AddUserToGroup"):
                self.assertEqual(decide(self.r["mend"], mend, f"iam:{action}", resource=user), "Deny", action)
        for action, resource in (("iam:UpdateLoginProfile", f"arn:aws:iam::{ACCOUNT}:user/other"), ("iam:UpdateAssumeRolePolicy", TAKEN[0]), ("sts:AssumeRole", TAKEN[0]), ("s3:GetObject", "*")):
            self.assertNotEqual(decide(self.r["mend"], mend, action, resource=resource), "Allow", action)

    def test_only_a_certified_hardware_key_is_ever_registered(self):
        registering = lambda **extra: decide(self.r["registration"], ADMIN, "iam:EnableMFADevice", resource=OWNER, extra=extra)
        self.assertEqual(registering(**{"iam:RegisterSecurityKey": "Create"}), "NoGrant")  # its first half, before the key is known
        for level in ("L2", "L2plus", "L3"):
            self.assertEqual(registering(**{"iam:RegisterSecurityKey": "Activate", "iam:FIDO-certification": level}), "NoGrant")
        for level in ("L1", "L1plus"):  # which doesn't say that it's hardware
            self.assertEqual(registering(**{"iam:RegisterSecurityKey": "Activate", "iam:FIDO-certification": level}), "Deny")
        self.assertEqual(registering(**{"iam:RegisterSecurityKey": "Activate"}), "Deny")  # a passkey that a browser keeps
        self.assertEqual(registering(), "Deny")  # a code from an app
        opened = render(any_level="2027-01-08T20:00:00Z")["registration"]  # for a key that AWS knows no level for
        for now, there in (("2027-01-08T19:59:59Z", "NoGrant"), ("2027-01-08T20:00:01Z", "Deny"), ("2027-02-01T00:00:00Z", "Deny")):  # and it closes by itself
            any_key = lambda **extra: decide(opened, ADMIN, "iam:EnableMFADevice", resource=OWNER, extra={"aws:CurrentTime": now, **extra})
            self.assertEqual([any_key(**{"iam:RegisterSecurityKey": "Activate"}), any_key(), decide(opened, ADMIN, "iam:CreateVirtualMFADevice", resource="*")], [there, "Deny", "Deny"], now)
        self.assertEqual(decide(self.r["registration"], ADMIN, "iam:CreateVirtualMFADevice", resource="*"), "Deny")
        for action in ("CreateAccessKey", "CreateServiceSpecificCredential", "UploadSSHPublicKey", "UploadSigningCertificate"):
            self.assertEqual(decide(self.r["registration"], ADMIN, f"iam:{action}", resource=OWNER), "Deny")
        self.assertEqual(decide(self.r["registration"], ADMIN, "iam:CreateLoginProfile", resource=OWNER), "NoGrant")  # the owner sets the password
        # AWS takes 10,240 characters, and the module keeps to half. With the real list of calls that work everywhere, which is most of it.
        everywhere = re.search(r"dolphin_region_scp_global_actions = \[(.*?)\n  \]", (ROOT / "dolphin-region-scp.tf").read_text(), re.S)[1]
        real = len(json.dumps(self.r["registration"], separators=(",", ":"))) + len("".join(re.findall(r'"([^"]+)"', everywhere))) + 3 * len(re.findall(r'"[^"]+"', everywhere)) + 200
        self.assertLessEqual(real, 5120)


class TrustTests(unittest.TestCase):
    """The roles of a restore, once there is a person to take them."""

    @classmethod
    def setUpClass(cls):
        cls.with_people = recovery.render(people=[OWNER, SPARE])
        cls.trusts = {role: cls.with_people["person_trust"] for role in ROLES[:2]}
        tasks = (ROOT / "modules/family-restore-tasks/main.tf").read_text()
        person = re.search(r'resource "aws_iam_role" "person" \{.*?assume_role_policy = (jsonencode\(.*?\n  \}\))', tasks, re.S)[1]
        by = re.search(r"^  by_people = .*$", tasks, re.M)[0]
        cls.trusts[ROLES[2]] = terraform(by + "\n  trust = " + person + "\n", {"person_principals": [OWNER, SPARE], "region": "us-west-1"}, "local.trust")
        cls.machine = terraform(by + "\n  trust = " + person + "\n", {"person_principals": [recovery.MANAGEMENT], "region": "us-west-1"}, "local.trust")

    def test_only_that_person_with_a_key_and_within_the_hour(self):
        for role, trust in self.trusts.items():
            for who in (OWNER, SPARE):
                self.assertEqual(decide(trust, who, "sts:AssumeRole", extra=FRESH), "Allow", role)
                for wrong in ({"aws:MultiFactorAuthPresent": "false"}, {"aws:MultiFactorAuthAge": "3600"}, {"aws:MultiFactorAuthAge": "3660"}):
                    self.assertNotEqual(decide(trust, who, "sts:AssumeRole", extra={**FRESH, **wrong}), "Allow", (role, wrong))
                for missing in ("aws:MultiFactorAuthPresent", "aws:MultiFactorAuthAge"):
                    self.assertNotEqual(decide(trust, who, "sts:AssumeRole", extra={k: v for k, v in FRESH.items() if k != missing}), "Allow", (role, missing))
            for who in (recovery.MANAGEMENT, ADMIN, *recovery.ROLES, OWNER + "x"):
                self.assertNotEqual(decide(trust, who, "sts:AssumeRole", extra={**FRESH, "ec2:SourceInstanceARN": recovery.MACHINE}), "Allow", (role, who))

    def test_the_region_of_the_websites_address_keeps_no_person_out(self):
        elsewhere = {**FRESH, "aws:RequestedRegion": "us-east-1"}
        for role, trust in self.trusts.items():
            self.assertEqual(decide(trust, OWNER, "sts:AssumeRole", extra=elsewhere), "Allow", role)
        self.assertEqual(decide(self.machine, recovery.MANAGEMENT, "sts:AssumeRole", extra=elsewhere), "NoGrant")
        self.assertEqual(decide(self.machine, recovery.MANAGEMENT, "sts:AssumeRole", extra={"aws:RequestedRegion": "us-west-1"}), "Allow")

    def test_the_two_roles_get_the_command_window_and_nothing_more(self):
        alone = recovery.render()
        here = {"aws:RequestedRegion": "us-west-1"}
        for name, who, own in (("operator_policy", recovery.OPERATOR, ("lambda:InvokeFunction", recovery.APPROVES)), ("key_end_policy", recovery.KEY_END, ("kms:CancelKeyDeletion", recovery.KEY))):
            policy = self.with_people[name]
            self.assertEqual(decide(policy, who, own[0], resource=own[1]), "Allow")
            for action in ("CreateEnvironment", "CreateSession", "DeleteEnvironment", "GetEnvironmentStatus", "PutCredentials", "StartEnvironment"):
                self.assertEqual(decide(policy, who, f"cloudshell:{action}", extra=here), "Allow")
                self.assertEqual(decide(policy, who, f"cloudshell:{action}", extra={"aws:RequestedRegion": "us-east-1"}), "NoGrant")
                self.assertEqual(decide(alone[name], who, f"cloudshell:{action}", extra=here), "Deny")  # a machine needs none
            for action in ("cloudshell:GetFileUploadUrls", "cloudshell:GetFileDownloadUrls", "cloudshell:ApproveCommand", "lambda:GetFunction", "iam:ChangePassword", "sts:AssumeRole"):
                self.assertEqual(decide(policy, who, action, extra=here), "Deny", action)

    def test_the_other_rules_keep_the_roles_as_they_are(self):
        for role in TAKEN[:2]:
            for action in ("iam:UpdateAssumeRolePolicy", "iam:PutRolePolicy", "iam:DeleteRole", "iam:AttachRolePolicy"):
                self.assertEqual(decide(self.with_people["inside_rule"], ADMIN, action, resource=role), "Deny", (role, action))
        rules = (ROOT / "modules/family-restore-rules/main.tf").read_text()
        self.assertIn("iam:UpdateAssumeRolePolicy", rules)  # the third role: scripts/test-family-restore-rules.py


class Missing(Exception):
    response = {"Error": {"Code": "NoSuchEntity"}}


class Account:
    """A stand-in for IAM and the organization, as the owner leaves it. `change` puts something else in one answer."""

    KEYS = {"family-stage-owner": [f"arn:aws:iam::{ACCOUNT}:u2f/user/family-stage-owner/one-X", f"arn:aws:iam::{ACCOUNT}:u2f/user/family-stage-owner/two-Y"], "family-stage-owner-spare": [f"arn:aws:iam::{ACCOUNT}:u2f/user/family-stage-owner-spare/three-Z"]}

    ON = {"family-guardrails": "ou-example", "family-stage-owner-sign-in": ACCOUNT}

    def __init__(self, r, trusts):
        self.r, self.trusts, self.change, self.rules = r, trusts, {}, {"family-guardrails": r["registration"], "family-stage-owner-sign-in": r["rule"]}

    def expected(self, known=True):
        return {"account": ACCOUNT, "roles": ROLES, "mend": {"role": "family-stage-owner-mend", "trust": json.dumps(self.r["mend_trust"]), "policy": json.dumps(self.r["mend"])}, "rules": {name: {"target": self.ON[name], "content": json.dumps(text)} for name, text in (("family-guardrails", self.r["registration"]), ("family-stage-owner-sign-in", self.r["rule"]))},
                "users": {name: {"keys": [look.hashed(key) for key in keys] if known else [], "count": len(keys), "meant": len(keys), "uncertified": [], "policy": json.dumps(self.r["user"])} for name, keys in self.KEYS.items()}}

    def __getattr__(self, call):
        plain = {
            "get_user": lambda UserName: {"User": {"UserName": UserName}}, "get_login_profile": lambda UserName: {"LoginProfile": {}},
            "list_mfa_devices": lambda UserName: {"MFADevices": [{"SerialNumber": key} for key in self.KEYS[UserName]]},
            "get_mfa_device": lambda SerialNumber, UserName: {"Certifications": {"FIDO": "L2", "FIDO-FIPS-140-2": "L1"}},
            "list_access_keys": lambda UserName: {"AccessKeyMetadata": []}, "list_attached_user_policies": lambda UserName: {"AttachedPolicies": []}, "list_groups_for_user": lambda UserName: {"Groups": []},
            "list_ssh_public_keys": lambda UserName: {"SSHPublicKeys": []}, "list_signing_certificates": lambda UserName: {"Certificates": []}, "list_service_specific_credentials": lambda UserName: {"ServiceSpecificCredentials": []},
            "list_user_policies": lambda UserName: {"PolicyNames": ["choose-a-role"]}, "get_user_policy": lambda UserName, PolicyName: {"PolicyDocument": self.r["user"]}, "list_virtual_mfa_devices": lambda: {"VirtualMFADevices": []},
            "get_role": lambda RoleName: {"Role": {"AssumeRolePolicyDocument": self.trusts.get(RoleName, self.r["mend_trust"])}},
            "list_role_policies": lambda RoleName: {"PolicyNames": ["passwords-and-keys"]}, "list_attached_role_policies": lambda RoleName: {"AttachedPolicies": []},
            "get_role_policy": lambda RoleName, PolicyName: {"PolicyDocument": self.r["mend"]},
            "list_policies_for_target": lambda TargetId, Filter, NextToken=None: {"Policies": [{"Name": name, "Id": name} for name in self.rules if self.ON[name] == TargetId]} if NextToken else {"Policies": [], "NextToken": "x"},
            "describe_policy": lambda PolicyId: {"Policy": {"Content": json.dumps(self.rules[PolicyId])}}}
        return self.change.get(call, plain[call])


def gone(**_):
    raise Missing()


class LookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        TrustTests.setUpClass()
        cls.r, cls.trusts = render(), TrustTests.trusts

    def found(self, before=False, **change):
        account = Account(self.r, self.trusts)
        account.change = change
        return look.look(account, account, account.expected(not before), before)[0]

    def test_as_the_owner_left_it_nothing_is_said(self):
        self.assertEqual(self.found(), [])
        self.assertEqual(self.found(before=True), [])

    def test_whatever_somebody_added_or_took_is_found_before_the_rule_goes_on_and_after(self):
        other = lambda **answer: lambda **_: answer
        app = [{"SerialNumber": f"arn:aws:iam::{ACCOUNT}:mfa/x"}, {"SerialNumber": Account.KEYS["family-stage-owner"][0]}]
        for change, words in (({"get_user": gone}, "is gone"), ({"get_login_profile": gone}, "has no password"), ({"list_mfa_devices": other(MFADevices=[])}, "has 0 hardware keys"), ({"list_mfa_devices": other(MFADevices=app)}, "no hardware key"),
                              ({"list_mfa_devices": other(MFADevices=[{"SerialNumber": f"arn:u2f:u2f/user/x/{n}"} for n in range(3)])}, "has 3 hardware keys, and not 2"),
                              ({"list_mfa_devices": other(MFADevices=[{"SerialNumber": Account.KEYS["family-stage-owner"][0]}])}, "two sign-ins have the same key"),
                              ({"get_mfa_device": other(Certifications={})}, "a key without a certificate"), ({"get_mfa_device": other()}, "a key without a certificate"), ({"get_mfa_device": other(Certifications={"FIDO": "L1"})}, "a key without a certificate"), ({"list_access_keys": other(AccessKeyMetadata=[{}])}, "an access key"), ({"list_attached_user_policies": other(AttachedPolicies=[{}])}, "attached from outside"), ({"list_groups_for_user": other(Groups=[{}])}, "a group"),
                              ({"list_ssh_public_keys": other(SSHPublicKeys=[{}])}, "an SSH key"), ({"list_signing_certificates": other(Certificates=[{}])}, "a certificate"),
                              ({"list_service_specific_credentials": other(ServiceSpecificCredentials=[{}])}, "for a single service"), ({"list_user_policies": other(PolicyNames=["choose-a-role", "more"])}, "something else than reviewed"),
                              ({"get_user_policy": other(PolicyDocument={"Statement": []})}, "something else than reviewed"), ({"get_user": other(User={"PermissionsBoundary": {"x": 1}})}, "has a boundary"),
                              ({"list_virtual_mfa_devices": other(VirtualMFADevices=[{}])}, "no hardware key was made"), ({"get_role": gone}, "is gone"),
                              ({"list_role_policies": other(PolicyNames=["passwords-and-keys", "more"])}, "by which only you mend it"), ({"list_attached_role_policies": other(AttachedPolicies=[{}])}, "by which only you mend it"),
                              ({"get_role_policy": other(PolicyDocument={"Statement": []})}, "by which only you mend it")):
            for before in (False, True):
                self.assertTrue(any(words in one for one in self.found(before, **change)), (words, before))

    def test_a_key_without_a_level_is_named_and_excused_only_by_its_own_name(self):
        account = Account(self.r, self.trusts)
        account.change = {"get_mfa_device": lambda SerialNumber, UserName: {"Certifications": {} if SerialNumber.endswith("two-Y") else {"FIDO": "L2"}}}
        key = look.hashed(Account.KEYS["family-stage-owner"][1])
        for before in (True, False):
            found, = look.look(account, account, account.expected(not before), before)[0]
            self.assertIn(key, found)
        expected = account.expected()
        expected["users"]["family-stage-owner"]["uncertified"] = [key]
        self.assertEqual(look.look(account, account, expected)[0], [])
        account.change = {"get_mfa_device": lambda SerialNumber, UserName: {"Certifications": {"FIDO": "L1" if SerialNumber.endswith("two-Y") else "L2"}}}
        self.assertEqual(len(look.look(account, account, expected)[0]), 1)  # AWS knows its level, and it's too low: that isn't what the excuse is for
        account.change = {"get_mfa_device": lambda **_: {}}
        self.assertEqual(len(look.look(account, account, expected)[0]), 2)  # the others aren't excused with it

    def test_as_long_as_any_key_is_taken_it_is_told(self):
        account = Account(self.r, self.trusts)
        for before in (True, False):
            expected = {**account.expected(not before), "any_level_until": "2027-01-08T20:00:00Z"}
            for hour, there in ((19, 1), (21, 0)):
                found = look.look(account, account, expected, before, datetime(2027, 1, 8, hour, tzinfo=timezone.utc))[0]
                self.assertEqual(sum("takes any key until 2027-01-08T20:00:00Z" in one for one in found), there)
                self.assertEqual(len(found), there)

    def test_one_key_less_is_told_daily_and_does_not_keep_the_rule_off(self):
        account = Account(self.r, self.trusts)
        for known, said in ((True, 1), (False, 0)):
            expected = account.expected(known)
            expected["users"]["family-stage-owner"]["meant"] = 3
            found = look.look(account, account, expected, before=not known)[0]
            self.assertEqual((len(found), sum("the new one is still missing" in one for one in found)), (said, said), found)

    def test_a_role_that_somebody_else_may_take_is_found(self):
        good, = self.trusts[ROLES[0]]["Statement"]
        for statements in ([good, {**good, "Principal": "*"}], [{**good, "Principal": {"AWS": [OWNER]}}], [{**good, "Principal": {"AWS": [OWNER, SPARE], "Service": "x"}}], [{k: v for k, v in good.items() if k != "Condition"}],
                           [{**good, "Condition": {"BoolIfExists": {"aws:MultiFactorAuthPresent": "true"}}}], [{**good, "Condition": {**good["Condition"], "NumericLessThan": {"aws:MultiFactorAuthAge": "43200"}}}], []):
            self.assertEqual(len(self.found(get_role=lambda RoleName: {"Role": {"AssumeRolePolicyDocument": {"Statement": statements}}})), 4, statements)  # the three, and the one for mending

    def test_a_key_that_was_exchanged_and_a_rule_that_is_off_are_found_every_day(self):
        account = Account(self.r, self.trusts)
        expected = account.expected()
        expected["users"]["family-stage-owner"]["keys"][0] = "0" * 64
        self.assertEqual(look.look(account, account, expected)[0], ["family-stage-owner's keys are not the ones that were registered"])
        for name in ("family-guardrails", "family-stage-owner-sign-in"):
            for rules in ({k: v for k, v in account.rules.items() if k != name}, {**account.rules, name: {"Statement": []}}):
                other = Account(self.r, self.trusts)
                other.rules = rules
                found, = look.look(other, other, other.expected())[0]
                self.assertIn(name, found)

    def test_an_error_of_another_kind_is_no_answer(self):
        def broken(**_):
            raise RuntimeError("throttled")
        for call in ("get_user", "get_login_profile", "get_role", "list_mfa_devices"):
            self.assertRaises(RuntimeError, self.found, **{call: broken})

    def test_before_the_rule_it_prints_each_key_only_when_all_is_well(self):
        account = Account(self.r, self.trusts)
        for change, code in (({}, 0), ({"list_access_keys": lambda UserName: {"AccessKeyMetadata": [{}]}}, 1), ({"get_user": lambda UserName: 1 / 0}, 1)):
            account.change, out = change, io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(look.main(["before", json.dumps(account.expected(False))], (account, None)), code)
            self.assertEqual(look.hashed(Account.KEYS["family-stage-owner"][1]) in out.getvalue(), code == 0)
            self.assertNotIn("u2f", out.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual([look.main(wrong, (account, None)) for wrong in ([], ["before"], ["before", "null"], ["before", "{"])], [2] * 4)


class TheOwnersWindow(unittest.TestCase):
    """scripts/family-approve.sh in a real terminal, with a stand-in for the aws command."""

    TASK = f"arn:aws:ecs:us-west-1:{ACCOUNT}:task/family-stage-restores/" + "0123456789abcdef" * 2
    LINE = ("rehearsal", "rehearsal", "r-2027", "5", TASK)

    def window(self, line, typed="yes", answers='{"sent": true}', does="approve"):
        """What the owner sees, and what the function was asked."""
        with tempfile.TemporaryDirectory(prefix="family-approve-") as tmp:
            Path(tmp, "aws").write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$HERE/asked"\ncat "$HERE/answer" > /dev/fd/3\necho "{}"\n')
            Path(tmp, "aws").chmod(0o755)
            Path(tmp, "answer").write_text(answers)
            pid, terminal = pty.fork()
            if pid == 0:
                os.environ.update(HERE=tmp, PATH=f"{tmp}:{os.environ['PATH']}")
                os.execvp("bash", ["bash", "-c", f'. "$0"; {does} "$@"', str(ROOT / "scripts/family-approve.sh"), *line])
            seen = b""
            try:
                while True:
                    seen += os.read(terminal, 4096)
                    if typed is not None and seen.endswith(b"to stop: "):
                        os.write(terminal, typed.encode() + b"\n")
                        typed = None
            except OSError:  # Linux says so when the window is gone
                pass
            os.waitpid(pid, 0)
            os.close(terminal)
            asked = Path(tmp, "asked")
            return seen.decode().replace("\r", ""), asked.read_text().split("\n") if asked.exists() else None

    def test_it_shows_what_is_approved_and_waits_for_a_yes(self):
        seen, asked = self.window(self.LINE)
        for words in ("the MADE-UP test directory, a rehearsal", "restore      r-2027\n", "pair number  5\n", "its end      abcdef\n", "GOOD. It was approved.\nIf no code is shown here, it is in the message to your phone."):
            self.assertIn(words, seen)
        self.assertEqual(asked[asked.index("--function-name") + 1], "family-stage-recovery-approver")
        self.assertEqual(json.loads(asked[asked.index("--payload") + 1]), {"op": "approve", "task": self.TASK, "purpose": "rehearsal", "restore": "r-2027", "environment": "rehearsal", "pair": 5})
        for typed in ("no", "", "YES", "y", "yes please"):
            seen, asked = self.window(self.LINE, typed)
            self.assertIn("Stopped. Nothing was approved.", seen, typed)
            self.assertIsNone(asked, typed)

    def test_a_real_one_says_so_and_goes_to_productions_function(self):
        seen, asked = self.window(("production", "restore", *self.LINE[2:]), answers='{"sent": true, "code": "ABCD2345"}')
        self.assertIn("You approve: a REAL restore of Family\n", seen)
        self.assertIn("CODE: ABCD2345", seen)
        self.assertIn("family-prod-recovery-approver", asked)

    def test_whatever_isnt_a_yes_from_the_function_is_no_approval(self):
        for answers in ('{"errorMessage": "this program is not accepted, or was withdrawn", "errorType": "Refused"}', "", '{"sent": false}'):
            seen, _ = self.window(self.LINE, answers=answers)
            self.assertIn("NOT DONE.", seen, answers)
            self.assertNotIn("GOOD", seen)

    def test_the_answers_are_the_functions_own(self):
        """What the stand-in says here is what modules/family-recovery-key/approver.py returns."""
        text = (ROOT / "modules/family-recovery-key/approver.py").read_text()
        self.assertIn('return {"done": entry}', text)
        self.assertIn('return {"sent": True', text)

    def test_a_program_is_accepted_the_same_way(self):
        definition, digest = f"arn:aws:ecs:us-west-1:{ACCOUNT}:task-definition/family-prod-restore-keys:7", "sha256:" + "0123456789abcdef" * 4
        line = ("production", "runner", definition, digest, "ejc3/aws#1 the one that knows the real key")
        seen, asked = self.window(line, does="accept", answers=json.dumps({"done": "accepted"}))
        for words in ("You accept: the program that restores Family's keys, in production\n", "version   7\n", "checksum  01234567 89abcdef 01234567 89abcdef \n            01234567 89abcdef 01234567 89abcdef \n", "GOOD. It was accepted.\n"):
            self.assertIn(words, seen)
        self.assertEqual(json.loads(asked[asked.index("--payload") + 1]), {"op": "accept", "program": "runner", "definition": definition, "digest": digest, "why": line[4]})
        self.assertIsNone(self.window(line, "no", does="accept")[1])
        for wrong in (line[:4], ("x", *line[1:]), (line[0], "x", *line[2:]), (*line[:2], definition.rsplit(":", 1)[0], *line[3:]), (*line[:3], digest[:-1], line[4]), (*line[:4], 'a","op":"approve'), (*line[:4], "a\nb")):
            seen, asked = self.window(wrong, does="accept")
            self.assertIn("STOP:", seen, wrong)
            self.assertIsNone(asked, wrong)

    def test_the_line_that_fetches_it_runs_nothing_if_the_checksum_does_not_fit(self):
        script = (ROOT / "scripts/family-approve.sh").read_text()
        line, = re.findall(r"^#   curl \S+ approve\.sh \S+ (&& echo .*)$", script, re.M)
        for good in (True, False):
            with tempfile.TemporaryDirectory(prefix="family-approve-") as tmp:
                Path(tmp, "approve.sh").write_text(script)
                checksum = hashlib.sha256((script if good else script + "\n").encode()).hexdigest()
                ran = subprocess.run(["bash", "-c", "true " + line.replace("<checksum>", checksum) + " && type approve"], capture_output=True, text=True, cwd=tmp)
                self.assertEqual((ran.returncode == 0, "approve is a function" in ran.stdout), (good, good), ran.stderr)
                self.assertIn("OK" if good else "FAILED", ran.stdout)
        self.assertIn(line, (ROOT / "README.md").read_text())

    DENIED = "An error occurred (AccessDenied) when calling the AssumeRole operation: User: x is not authorized to perform: sts:AssumeRole on resource: y %s"
    RULE, OWN = "with an explicit deny in a service control policy", "with an explicit deny in an identity-based policy"

    def tries(self, take=(254, None), open_=(254, None), role="family-prod-recovery-operator", env="production", says=True):
        """What the owner sees of `refused`, and the calls that were made. Each answer: the exit status, and what AWS says as an error. Credentials come out whenever a call goes through."""
        with tempfile.TemporaryDirectory(prefix="family-refused-") as tmp:
            Path(tmp, "aws").write_text('''#!/bin/bash
printf "%s " "$@" >> "$HERE/asked"; echo >> "$HERE/asked"
case "$1 $2" in
  "sts get-caller-identity") cat "$HERE/who"; exit "$(cat "$HERE/who.status")" ;;
  "sts assume-role") w=take ;;
  "kms decrypt") w=open ;;
  *) echo "unexpected" >&2; exit 99 ;;
esac
s="$(cat "$HERE/$w.status")"; cat "$HERE/$w" >&2; [ "$s" = 0 ] && echo "SECRET-CREDENTIALS"; exit "$s"
''')
            Path(tmp, "aws").chmod(0o755)
            Path(tmp, "who").write_text(f"arn:aws:sts::{ACCOUNT}:assumed-role/{role}/family-prod-owner\n")
            Path(tmp, "who.status").write_text("0" if says else "255")
            for name, (status, said) in (("take", take), ("open", open_)):
                Path(tmp, name + ".status").write_text(str(status))
                Path(tmp, name).write_text(self.DENIED % self.RULE if said is None else said)
            before = set(os.listdir(tmp))
            ran = subprocess.run(["bash", "-c", '. "$0"; refused "$@"; code=$?; set > "$HERE/variables"; exit $code', str(ROOT / "scripts/family-approve.sh"), *env.split()], capture_output=True, text=True, cwd=tmp,
                                 env={**os.environ, "HERE": tmp, "PATH": f"{tmp}:{os.environ['PATH']}"}, timeout=30)
            self.assertNotIn("SECRET-CREDENTIALS", ran.stdout + ran.stderr + Path(tmp, "variables").read_text())
            self.assertEqual(set(os.listdir(tmp)) - before, {"asked", "variables"} if Path(tmp, "asked").exists() else {"variables"}, "no answer is kept in a file")
            asked = Path(tmp, "asked")
            return ran.returncode, ran.stdout, asked.read_text().splitlines() if asked.exists() else []

    def test_each_of_the_three_roles_is_refused_both(self):
        for role in ("recovery-operator", "recovery-key-end", "restore-person"):
            code, seen, asked = self.tries(role=f"family-prod-{role}")
            self.assertEqual((code, seen.count("refused by the organization's rule"), "ALL REFUSED for this role" in seen, "STOP" in seen), (0, 2, True, False), role)
            self.assertIn("messages about refused tries may come to your phone", seen)
            self.assertIn(f"arn:aws:iam::{ACCOUNT}:role/family-prod-key-copies-restore", asked[1])
            self.assertIn("--dry-run --key-id alias/family-prod-recovery ", asked[2])
            self.assertEqual(len(asked), 3, "nothing else is tried: no policy is written and no end asked for")
        self.assertIn("role/family-stage-key-copies-restore", self.tries(role="family-stage-restore-person", env="stage")[2][1])

    def test_a_refusal_by_the_roles_own_policy_is_told_as_no_more_than_that(self):
        code, seen, _ = self.tries(take=(254, self.DENIED % self.OWN), open_=(254, self.DENIED % "because no identity-based policy allows the sts:AssumeRole action"))
        self.assertEqual((code, seen.count("so it shows only that"), "organization's rule" in seen), (0, 2, False))

    def test_what_goes_through_or_was_not_tried_stops_it(self):
        ok, dry = (0, ""), (254, "An error occurred (DryRunOperationException) when calling the Decrypt operation: The request would have succeeded, but the DryRun option is set.")
        for given, words in (({"take": ok}, "WENT THROUGH"), ({"open_": ok}, "WENT THROUGH"), ({"open_": dry}, "WENT THROUGH"), ({"open_": (254, "An error occurred (InvalidCiphertextException) when calling the Decrypt operation: ")}, "WENT THROUGH"),
                             ({"take": (255, 'Could not connect to the endpoint URL: "https://sts.us-west-1.amazonaws.com/"')}, "NOT TRIED"), ({"open_": (254, "An error occurred (NotFoundException) when calling the Decrypt operation: Alias x is not found.")}, "NOT TRIED"),
                             ({"open_": (254, "An error occurred (ThrottlingException) when calling the Decrypt operation: Rate exceeded")}, "NOT TRIED"), ({"take": (253, "Unable to locate credentials")}, "NOT TRIED"),
                             ({"open_": (254, "")}, "NOT TRIED"), ({"take": (254, "An error occurred (ExpiredToken) when calling the AssumeRole operation: AccessDenied is not what this is")}, "NOT TRIED")):
            code, seen, _ = self.tries(**given)
            self.assertEqual((code, words in seen, "STOP." in seen, "ALL REFUSED" in seen), (1, True, True, False), given)

    def test_in_any_other_role_nothing_is_tried(self):
        for given in ({"role": "family-prod-recovery-approver"}, {"role": "family-stage-recovery-operator"}, {"role": "FamilyAccountBootstrapRole"}, {"says": False}, {"env": "prod"}, {"env": ""}, {"env": "production stage"}):
            code, seen, asked = self.tries(**given)
            self.assertEqual((code, "STOP: " in seen), (1, True), given)
            self.assertFalse([line for line in asked if "get-caller-identity" not in line], given)

    def test_a_line_that_does_not_read_asks_nobody(self):
        for wrong in (self.LINE[:4], (*self.LINE, "more"), ("staging", *self.LINE[1:]), (self.LINE[0], "real", *self.LINE[2:]), (*self.LINE[:2], 'x","op":"accept', *self.LINE[3:]),
                      (*self.LINE[:3], "5, 6", self.TASK), (*self.LINE[:4], self.TASK + '"'), (*self.LINE[:4], "x\n" + self.TASK), (*self.LINE[:2], "r1\nr2", *self.LINE[3:])):
            seen, asked = self.window(wrong)
            self.assertIn("STOP:", seen, wrong)
            self.assertIsNone(asked, wrong)


class WiringTests(unittest.TestCase):
    def test_it_is_off_and_the_account_admits_only_these_names(self):
        text, account = (ROOT / "family-owner-sign-in.tf").read_text(), (ROOT / "family-account.tf").read_text()
        self.assertRegex(text, r"stage = \{\n\s+enabled\s+= false\n\s+#.*\n\s+how_many\s+= \{ everyday = 1 \}\n\s+keys\s+= \{ everyday = \[\] \}.*\n\s+#.*\n\s+any_level_until\s+= null.*\n\s+uncertified\s+= \[\]\n\s+rule_on\s+= false\n\s+attach\s+= false")
        self.assertIn('local.family_owner_sign_in.stage.enabled ? [for who in keys(local.family_owner_sign_in.stage.keys) : who == "everyday" ? "family-stage-owner" : "family-stage-owner-${who}"] : []', account)

    def test_the_rule_and_a_rehearsal_only_change_apart(self):
        text = (ROOT / "family-owner-sign-in.tf").read_text()
        gate = re.search(r'^resource "terraform_data" "family_owner_gate" \{\n(.*?)^\}', text, re.M | re.S)[1]
        self.assertIn("if owner.rule_on }", gate)
        self.assertRegex(text, r"rule_with_a_rehearsal\s+= false\n")
        condition, = re.findall(r"^\s+condition\s+= (.*)\n", gate, re.M)
        for known, tried in ((False, False), (False, True), (True, False), (True, True)):
            with tempfile.TemporaryDirectory(prefix="family-owner-gate-") as tmp:
                Path(tmp, "main.tf").write_text("locals {\n  looked = { stage = { rule_with_a_rehearsal = %s } }\n  family_rehearsal_tried = %s\n}\n" % (json.dumps(known), '{ stage = "x" }' if tried else "{}")
                                                + "output \"good\" {\n  value = [for env, owner in local.looked : (" + condition.replace("each.value", "owner").replace("each.key", "env") + ")][0]\n}\n")
                ran = subprocess.run(["terraform", "plan", "-no-color", "-input=false"], capture_output=True, text=True, cwd=tmp, timeout=60)
                self.assertIn(f"good = {json.dumps(known == tried)}", ran.stdout, (known, tried, ran.stderr))

    def test_what_tells_the_owner_knows_the_name(self):
        self.assertIn('["family-stage-owner"]', (ROOT / "family-watch-accounts.tf").read_text())
        self.assertIn("module.family_owner_sign_in_stage : owner.organization_policies", (ROOT / "family-watch.tf").read_text())


if __name__ == "__main__":
    unittest.main(buffer=True)
