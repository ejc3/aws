#!/usr/bin/env python3
"""Offline contracts for the Family identity broker's keys (modules/family-key-broker, family-key-broker.tf; A7 of
dolphin-labs docs/family/PRODUCTION.md).

Renders the module's own policy locals with Terraform's console in an empty, credential-free module (no providers,
no AWS, no network), then decides each request with a small evaluator of exactly the operators those policies use.
This is offline evidence about the policy text, not a live refusal: the jumpbox's apply and W2's checks are that.

Run from the repo root:  python3 -S -B scripts/test-family-key-broker.py
"""
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
MOD = ROOT / "modules" / "family-key-broker"
POLICIES = (MOD / "policies.tf").read_text()
MAIN = (MOD / "main.tf").read_text()
VARS = (MOD / "variables.tf").read_text()
WIRING = (ROOT / "family-key-broker.tf").read_text()

ACCOUNT = "111122223333"
ADMIN = f"arn:aws:iam::{ACCOUNT}:role/ExampleBootstrapRole"
BROKER = f"arn:aws:iam::{ACCOUNT}:role/family-prod-key-broker"
STAGE_BROKER = f"arn:aws:iam::{ACCOUNT}:role/family-stage-key-broker"
ISSUER = "https://identity.example.com/aws-federation"
PROVIDER = f"arn:aws:iam::{ACCOUNT}:oidc-provider/identity.example.com/aws-federation"
PRIMARY_ARN = f"arn:aws:kms:us-west-1:{ACCOUNT}:key/mrk-0123456789abcdef0123456789abcdef"
REPLICA_ARN = f"arn:aws:kms:us-west-2:{ACCOUNT}:key/mrk-0123456789abcdef0123456789abcdef"
FIND_ARN = f"arn:aws:kms:us-west-1:{ACCOUNT}:key/mrk-fedcba9876543210fedcba9876543210"
FIND_REPLICA_ARN = f"arn:aws:kms:us-west-2:{ACCOUNT}:key/mrk-fedcba9876543210fedcba9876543210"
TOPIC = f"arn:aws:sns:us-west-1:{ACCOUNT}:example-alerts"
ROOT_CONTEXT = {"dolphin-identity": "root/7/group/g1"}
# Everyone who must not touch the key: the workload's own apply role, a dev box role, the account root, a backup
# writer, the RDS service, a role in another account.
OTHERS = [
    f"arn:aws:iam::{ACCOUNT}:role/family-prod-terraform",
    f"arn:aws:iam::{ACCOUNT}:role/example-dev-role",
    f"arn:aws:iam::{ACCOUNT}:root",
    f"arn:aws:iam::{ACCOUNT}:role/example-backup-writer",
    "rds.amazonaws.com",
    "arn:aws:iam::444455556666:role/ExampleBootstrapRole",
]
# A service control policy governs only principals in the account it is attached to: not an AWS service, and not a
# role in another account (AWS Organizations' SCP and RCP pages). The guards' tests use these.
IN_ACCOUNT = [p for p in OTHERS if p.startswith(f"arn:aws:iam::{ACCOUNT}:")]


def render(replica, restore=None):
    """The module's policies.tf locals, rendered by Terraform itself with fixture inputs."""
    body = re.search(r"^locals \{\n(.*?)^\}", POLICIES, re.M | re.S)[1]
    inputs = {
        "name": "family-prod" if replica else "family-stage",
        "account_id": ACCOUNT,
        "primary_region": "us-west-1",
        "replica_region": "us-west-2" if replica else None,
        "key_admin_role_arn": ADMIN,
        "federation": {"issuer_url": ISSUER, "audience": f"family-{'prod' if replica else 'stage'}-key-broker",
                       "subject": "example-directory"},
        "alarm_topic_arn": TOPIC if replica else None,
        "restore": restore,
    }
    text = "".join(f"variable {json.dumps(k)} {{\n  default = {json.dumps(v)}\n}}\n" for k, v in inputs.items())
    arns = [PRIMARY_ARN, REPLICA_ARN] if replica else [PRIMARY_ARN]
    finds = [FIND_ARN, FIND_REPLICA_ARN] if replica else [FIND_ARN]
    text += ("locals {\n  key_arns = " + json.dumps(arns) + "\n  find_key_arns = " + json.dumps(finds) + "\n" + body + "}\n")
    expression = (
        "jsonencode({ primary = jsondecode(local.key_policies.primary), replica = jsondecode(local.key_policies.replica),"
        " find = jsondecode(local.find_key_policies.primary), find_replica = jsondecode(local.find_key_policies.replica),"
        " trust = jsondecode(local.trust_policy), guard = jsondecode(local.broker_guard_policy),"
        " pattern = jsondecode(local.guard_event_pattern), forward_trust = try(jsondecode(local.forward_trust_policy), null),"
        " forward = try(jsondecode(local.forward_policy), null), replica_rule = local.replica_guard_rule_arn,"
        " identity_guard = jsondecode(local.identity_guard_policy), identity_guard_size = length(local.identity_guard_policy),"
        " key_guard = jsondecode(local.key_guard_policy), key_guard_size = length(local.key_guard_policy),"
        " publish_trust = try(jsondecode(local.publish_trust_policy), null), publish = try(jsondecode(local.publish_policy), null),"
        " topic_statement = local.alarm_topic_statement, context = local.encryption_context,"
        " guarded_iam_actions = local.guarded_iam_actions })\n"
    )
    with tempfile.TemporaryDirectory(prefix="family-key-broker-test-") as tmp:
        Path(tmp, "main.tf").write_text(text)
        out = subprocess.run(["terraform", "console", "-no-color"], input=expression, capture_output=True,
                             text=True, cwd=tmp, check=True, timeout=60)
    if out.stderr.strip():
        raise RuntimeError(out.stderr)
    rendered = out.stdout.strip()
    rendered = rendered.split("\n", 1)[1].rsplit("\n", 1)[0] if rendered.startswith("<<") else json.loads(rendered)
    return json.loads(rendered)


def as_list(value):
    return [value] if isinstance(value, str) else list(value)


def condition_holds(op, key, expected, request):
    """Only the operators these policies use; anything else fails the test.

    An absent key: a positive operator is false. A negated one is true ("If the policy condition requires that the key
    is not matched ... and the right key is not present, the condition is true": IAM's condition operators page), and
    an IfExists operator is true.
    """
    actual = request.get(key)
    if op == "StringLike":
        return actual is not None and any(fnmatchcase(actual, p) for p in as_list(expected))
    if op == "ForAllValues:StringNotLike":  # true as well when the request has no such key, as in IAM
        return not any(fnmatchcase(have, want) for have in actual or [] for want in as_list(expected))
    if op == "ForAllValues:StringLike":
        return all(any(fnmatchcase(have, want) for want in as_list(expected)) for have in actual or [])
    if op == "ForAnyValue:StringNotLike":  # false when the request has no such key
        return any(not any(fnmatchcase(have, want) for want in as_list(expected)) for have in actual or [])
    if op == "Null":
        return (key not in request) == (str(expected).lower() == "true")
    if op == "ForAllValues:StringEquals":
        return all(v in as_list(expected) for v in (actual or []))
    if op == "StringEquals":
        return actual is not None and actual in as_list(expected)
    if op == "ArnEquals":  # IAM treats ArnEquals as ArnLike: * and ? are wildcards
        return actual is not None and any(fnmatchcase(actual, e) for e in as_list(expected))
    if op == "Bool":
        return actual is not None and str(actual).lower() in [str(e).lower() for e in as_list(expected)]
    if op == "StringEqualsIfExists":
        return actual is None or actual in as_list(expected)
    if op == "StringNotEquals":
        return actual is None or actual not in as_list(expected)
    if op == "ArnNotEquals":
        return actual is None or not any(fnmatchcase(actual, e) for e in as_list(expected))
    if op == "ForAllValues:StringLike":
        return all(any(fnmatchcase(have, want) for want in as_list(expected)) for have in actual or [])
    if op == "ForAnyValue:StringNotLike":  # false when the request has no such key
        return any(not any(fnmatchcase(have, want) for want in as_list(expected)) for have in actual or [])
    if op == "Null":
        return (key not in request) == (str(expected).lower() == "true")
    if op == "ForAllValues:StringEquals":
        return all(v in as_list(expected) for v in (actual or []))
    if op == "StringEquals":
        return actual is not None and actual in as_list(expected)
    if op == "ArnEquals":  # IAM treats ArnEquals as ArnLike: * and ? are wildcards
        return actual is not None and any(fnmatchcase(actual, e) for e in as_list(expected))
    if op == "Bool":
        return actual is not None and str(actual).lower() in [str(e).lower() for e in as_list(expected)]
    if op == "StringEqualsIfExists":
        return actual is None or actual in as_list(expected)
    if op == "StringNotEquals":
        return actual is None or actual not in as_list(expected)
    if op == "ArnNotEquals":
        return actual is None or not any(fnmatchcase(actual, e) for e in as_list(expected))
    raise AssertionError(f"unmodelled operator {op}")


def principal_type(principal):
    if principal.endswith(".amazonaws.com"):
        return "Service"
    if ":oidc-provider/" in principal:
        return "Federated"
    return "AWS"


def decide(policy, principal, action, resource="*", context=None, extra=None):
    """Explicit deny wins, then an allow; otherwise nothing grants it. Actions match case-insensitively, as in IAM."""
    context = context or {}
    request = {"kms:EncryptionContextKeys": sorted(context)}
    if principal.startswith("arn:"):  # an AWS service has no aws:PrincipalArn
        request["aws:PrincipalArn"] = principal
    request.update({f"kms:EncryptionContext:{k}": v for k, v in context.items()})
    request.update(extra or {})
    effects = set()
    for s in policy["Statement"]:
        p = s.get("Principal")
        if p is not None and p != "*" and principal not in as_list(p.get(principal_type(principal), [])):
            continue
        if "Action" in s and not any(fnmatchcase(action.lower(), a.lower()) for a in as_list(s["Action"])):
            continue
        if "NotAction" in s and any(fnmatchcase(action.lower(), a.lower()) for a in as_list(s["NotAction"])):
            continue
        if "Resource" in s and not any(fnmatchcase(resource, r) for r in as_list(s["Resource"])):
            continue
        if "NotResource" in s and any(fnmatchcase(resource, r) for r in as_list(s["NotResource"])):
            continue
        if all(condition_holds(op, k, v, request) for op, kv in s.get("Condition", {}).items() for k, v in kv.items()):
            effects.add(s["Effect"])
    return "Deny" if "Deny" in effects else "Allow" if "Allow" in effects else "NoGrant"


class KeyPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.prod = render(replica=True)
        cls.stage = render(replica=False)
        cls.keys = [cls.prod["primary"], cls.prod["replica"], cls.stage["primary"]]
        # Each key and its own environment's broker role.
        cls.pairs = [(cls.prod["primary"], BROKER), (cls.prod["replica"], BROKER), (cls.stage["primary"], STAGE_BROKER)]

    def test_one_environments_broker_never_uses_the_others_key(self):
        self.assertEqual(decide(self.stage["primary"], BROKER, "kms:Decrypt", context=ROOT_CONTEXT), "Deny")
        self.assertEqual(decide(self.prod["primary"], STAGE_BROKER, "kms:Decrypt", context=ROOT_CONTEXT), "Deny")

    def test_only_the_broker_wraps_and_unwraps_and_only_root_keys(self):
        for policy, broker in self.pairs:
            for action in ("kms:Encrypt", "kms:Decrypt"):
                self.assertEqual(decide(policy, broker, action, context=ROOT_CONTEXT), "Allow")
                for context in ({}, {"dolphin-identity": "app/7/1/family"}, {"other": "root/7/group/g1"},
                                {**ROOT_CONTEXT, "other": "x"}):
                    with self.subTest(action=action, context=context):
                        self.assertNotEqual(decide(policy, broker, action, context=context), "Allow")
            for action in ("kms:GenerateDataKey", "kms:ReEncryptFrom", "kms:DescribeKey", "kms:CreateGrant"):
                self.assertNotEqual(decide(policy, broker, action, context=ROOT_CONTEXT), "Allow")

    def test_a_restore_wraps_and_unwraps_root_keys_with_the_primary_and_nothing_else(self):
        """The account of the copies runs it: one role there, from its own network, in a session that an approval made."""
        vpc, restore = "vpc-0123456789abcdef0", "arn:aws:iam::444455556666:role/family-prod-key-copies-restore"
        r = render(True, {"role_arn": restore, "vpc": vpc})
        here, root = {"aws:SourceIdentity": "approval-example", "aws:SourceVpc": vpc}, {"dolphin-identity": "root/r1/account/a1"}
        for action in ("kms:Encrypt", "kms:Decrypt"):
            self.assertEqual(decide(r["primary"], restore, action, context=root, extra=here), "Allow")
            self.assertEqual(decide(r["primary"], f"arn:aws:iam::{ACCOUNT}:role/family-prod-key-broker", action, context=root), "Allow")
            for context, extra in (({}, here), ({"dolphin-identity": "app/x"}, here), ({**root, "more": "x"}, here), (root, {}), (root, {**here, "aws:SourceVpc": "vpc-1"}), (root, {**here, "aws:SourceIdentity": "somebody"})):
                self.assertEqual(decide(r["primary"], restore, action, context=context, extra=extra), "NoGrant", (context, extra))
            self.assertEqual(decide(r["primary"], "arn:aws:iam::444455556666:role/example", action, context=root, extra=here), "Deny")
            self.assertEqual(decide(r["replica"], restore, action, context=root, extra=here), "Deny")
            for key in ("find", "find_replica"):  # with the right context as well
                self.assertEqual(decide(r[key], restore, action, context=root, extra=here), "Deny", key)
        for key in ("primary", "replica", "find", "find_replica"):
            for action in ("kms:GenerateDataKey", "kms:ReEncryptFrom", "kms:ReEncryptTo", "kms:GenerateMac", "kms:VerifyMac", "kms:CreateGrant", "kms:PutKeyPolicy", "kms:ScheduleKeyDeletion", "kms:DisableKey", "kms:DescribeKey"):
                self.assertNotEqual(decide(r[key], restore, action, context=root, extra=here), "Allow", (key, action))
        for key in ("replica", "find", "find_replica", "identity_guard", "key_guard", "trust", "guard"):
            self.assertEqual(r[key], self.prod[key], key)

    def test_no_principal_deletes_or_disables_a_key_the_administering_role_included(self):
        for policy, broker in self.pairs:
            for who in [ADMIN, broker, *OTHERS]:
                for action in ("kms:ScheduleKeyDeletion", "kms:DisableKey"):
                    with self.subTest(who=who, action=action):
                        self.assertEqual(decide(policy, who, action), "Deny")

    def test_nobody_else_uses_or_administers_the_key(self):
        uses = ["kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey", "kms:ReEncryptTo", "kms:CreateGrant"]
        admin = ["kms:PutKeyPolicy", "kms:EnableKey", "kms:CancelKeyDeletion", "kms:TagResource",
                 "kms:UpdatePrimaryRegion", "kms:ReplicateKey", "kms:DisableKeyRotation", "kms:CreateAlias"]
        for policy in self.keys:
            for who in OTHERS:
                for action in uses + admin:
                    with self.subTest(who=who, action=action):
                        self.assertEqual(decide(policy, who, action, context=ROOT_CONTEXT,
                                                extra={"kms:ReplicaRegion": "us-west-2"}), "Deny")
                self.assertEqual(decide(policy, who, "kms:DescribeKey"), "NoGrant")

    def test_the_administering_role_manages_but_never_uses_or_grants(self):
        for policy in self.keys:
            for action in ("kms:PutKeyPolicy", "kms:EnableKeyRotation", "kms:CancelKeyDeletion", "kms:EnableKey",
                           "kms:DescribeKey", "kms:GetKeyPolicy", "kms:TagResource", "kms:CreateAlias"):
                self.assertEqual(decide(policy, ADMIN, action), "Allow", action)
            for action in ("kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey", "kms:CreateGrant"):
                self.assertEqual(decide(policy, ADMIN, action, context=ROOT_CONTEXT), "Deny", action)
            for action in ("kms:DisableKeyRotation", "kms:UpdatePrimaryRegion", "kms:RotateKeyOnDemand"):
                self.assertEqual(decide(policy, ADMIN, action), "NoGrant", action)

    def test_replication_only_from_the_production_primary_to_the_recovery_region(self):
        primary, replica, stage = self.keys
        to = lambda region: {"kms:ReplicaRegion": region}
        self.assertEqual(decide(primary, ADMIN, "kms:ReplicateKey", extra=to("us-west-2")), "Allow")
        for region in ("us-east-1", "us-west-1", None):
            self.assertEqual(decide(primary, ADMIN, "kms:ReplicateKey", extra=to(region) if region else {}), "Deny")
        self.assertNotEqual(decide(replica, ADMIN, "kms:ReplicateKey", extra=to("us-west-2")), "Allow")
        for region in ("us-west-2", "us-east-1"):
            self.assertEqual(decide(stage, ADMIN, "kms:ReplicateKey", extra=to(region)), "Deny")

    def test_no_account_root_delegation_no_service_and_no_grant_path(self):
        for policy, broker in self.pairs:
            text = json.dumps(policy)
            self.assertNotIn(":root", text)
            self.assertNotIn("kms:ViaService", text)
            self.assertNotIn("Service", text)
            allowed = {p for s in policy["Statement"] if s["Effect"] == "Allow" for p in as_list(s["Principal"]["AWS"])}
            self.assertEqual(allowed, {ADMIN, broker})
            for s in policy["Statement"]:
                if "kms:CreateGrant" in as_list(s.get("Action", [])):
                    self.assertEqual(s["Effect"], "Deny")


class FindingKeyTests(unittest.TestCase):
    """The key that people are found by: the wrapping key's rules, with GenerateMac as its one use."""
    MAC = {"kms:MacAlgorithm": "HMAC_SHA_256"}

    @classmethod
    def setUpClass(cls):
        cls.prod, cls.stage = render(replica=True), render(replica=False)
        cls.pairs = [(cls.prod["find"], BROKER), (cls.prod["find_replica"], BROKER), (cls.stage["find"], STAGE_BROKER)]

    def test_only_its_own_broker_makes_a_fingerprint_and_nobody_verifies_one(self):
        for policy, broker in self.pairs:
            self.assertEqual(decide(policy, broker, "kms:GenerateMac", extra=self.MAC), "Allow")
            self.assertEqual(decide(policy, broker, "kms:GenerateMac", extra={"kms:MacAlgorithm": "HMAC_SHA_512"}), "NoGrant")
            self.assertEqual(decide(policy, broker, "kms:GenerateMac"), "NoGrant")
            other = STAGE_BROKER if broker == BROKER else BROKER
            for who in [ADMIN, other, *OTHERS]:
                for action in ("kms:GenerateMac", "kms:VerifyMac"):
                    with self.subTest(who=who, action=action):
                        self.assertEqual(decide(policy, who, action, extra=self.MAC), "Deny")
            for action in ("kms:VerifyMac", "kms:Encrypt", "kms:Decrypt", "kms:GenerateDataKey"):
                self.assertNotEqual(decide(policy, broker, action, context=ROOT_CONTEXT, extra=self.MAC), "Allow", action)

    def test_every_other_rule_is_the_wrapping_keys(self):
        for find, wrap in (("find", "primary"), ("find_replica", "replica")):
            for r in (self.prod, self.stage):
                uses = {"BrokerMakesFingerprints", "BrokerWrapsAndUnwrapsRootKeys", "NoUseButTheBroker"}
                rest = lambda policy: [s for s in policy["Statement"] if s["Sid"] not in uses]
                self.assertEqual(rest(r[find]), rest(r[wrap]))
                self.assertEqual(len(r[find]["Statement"]), len(r[wrap]["Statement"]))
                deny = next(s for s in r[find]["Statement"] if s["Sid"] == "NoUseButTheBroker")
                was = next(s for s in r[wrap]["Statement"] if s["Sid"] == "NoUseButTheBroker")
                self.assertEqual({k: v for k, v in deny.items() if k != "Action"}, {k: v for k, v in was.items() if k != "Action"})
                self.assertLess(set(was["Action"]), set(deny["Action"]))

    def test_the_wrapping_key_makes_no_fingerprint(self):
        for policy, broker in ((self.prod["primary"], BROKER), (self.stage["primary"], STAGE_BROKER)):
            self.assertNotEqual(decide(policy, broker, "kms:GenerateMac", extra=self.MAC), "Allow")

    def test_nobody_deletes_disables_or_grants_on_it_and_it_is_the_brokers_alone(self):
        for policy, broker in self.pairs:
            for who in [ADMIN, broker, *OTHERS]:
                for action in ("kms:ScheduleKeyDeletion", "kms:DisableKey", "kms:CreateGrant"):
                    self.assertEqual(decide(policy, who, action), "Deny", (who, action))
        for r, arns in ((self.prod, (FIND_ARN, FIND_REPLICA_ARN)), (self.stage, (FIND_ARN,))):
            for arn in arns:
                for action in ("kms:ScheduleKeyDeletion", "kms:DisableKey", "kms:CreateGrant"):
                    self.assertEqual(decide(r["key_guard"], ADMIN, action, resource=arn), "Deny", (arn, action))
                self.assertEqual(decide(r["key_guard"], ADMIN, "kms:PutKeyPolicy", resource=arn,
                                        extra={"kms:BypassPolicyLockoutSafetyCheck": "true"}), "Deny")

    def test_the_role_makes_fingerprints_under_these_keys_and_uses_neither_for_the_others_job(self):
        guard, stage = self.prod["guard"], self.stage["guard"]
        for arn in (FIND_ARN, FIND_REPLICA_ARN):
            self.assertNotEqual(decide(guard, BROKER, "kms:GenerateMac", resource=arn), "Deny")
            for action in ("kms:Decrypt", "kms:Encrypt", "kms:VerifyMac"):
                self.assertEqual(decide(guard, BROKER, action, resource=arn), "Deny", action)
        for arn in (PRIMARY_ARN, REPLICA_ARN):
            self.assertEqual(decide(guard, BROKER, "kms:GenerateMac", resource=arn), "Deny")
        self.assertNotEqual(decide(stage, STAGE_BROKER, "kms:GenerateMac", resource=FIND_ARN), "Deny")
        self.assertEqual(decide(stage, STAGE_BROKER, "kms:GenerateMac", resource=FIND_REPLICA_ARN), "Deny")


class FederationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = render(replica=True)

    def test_only_a_token_from_the_federation_issuer_for_this_audience_and_subject(self):
        trust = self.r["trust"]
        good = {"identity.example.com/aws-federation:aud": "family-prod-key-broker",
                "identity.example.com/aws-federation:sub": "example-directory"}
        call = "sts:AssumeRoleWithWebIdentity"
        self.assertEqual(decide(trust, PROVIDER, call, extra=good), "Allow")
        for key, value in (("aud", "family"), ("aud", "sts.amazonaws.com"), ("sub", "a-person")):
            claims = dict(good, **{f"identity.example.com/aws-federation:{key}": value})
            self.assertEqual(decide(trust, PROVIDER, call, extra=claims), "NoGrant", (key, value))
        # IAM reads :aud from azp when the token has one; the token's own aud is then :oaud, and must match too.
        oaud = "identity.example.com/aws-federation:oaud"
        self.assertEqual(decide(trust, PROVIDER, call, extra=dict(good, **{oaud: "family-prod-key-broker"})), "Allow")
        self.assertEqual(decide(trust, PROVIDER, call, extra=dict(good, **{oaud: "another-client"})), "NoGrant")
        person = f"arn:aws:iam::{ACCOUNT}:oidc-provider/identity.example.com"
        self.assertEqual(decide(trust, person, call, extra=good), "NoGrant")
        self.assertEqual(decide(trust, ADMIN, "sts:AssumeRole"), "NoGrant")
        self.assertEqual(len(trust["Statement"]), 1)
        self.assertEqual(trust["Statement"][0]["Principal"], {"Federated": PROVIDER})

    def test_the_role_can_do_nothing_but_wrap_and_unwrap_on_its_wrapping_keys(self):
        guard = self.r["guard"]
        for key in (PRIMARY_ARN, REPLICA_ARN):
            for action in ("kms:Encrypt", "kms:Decrypt"):
                self.assertNotEqual(decide(guard, BROKER, action, resource=key), "Deny")
        other_key = f"arn:aws:kms:us-west-1:{ACCOUNT}:key/mrk-ffffffffffffffffffffffffffffffff"
        self.assertEqual(decide(guard, BROKER, "kms:Decrypt", resource=other_key), "Deny")
        for action in ("kms:CreateGrant", "kms:GenerateDataKey", "s3:GetObject", "iam:PassRole", "sts:AssumeRole"):
            self.assertEqual(decide(guard, BROKER, action, resource=PRIMARY_ARN), "Deny", action)
        self.assertEqual(decide(guard, BROKER, "kms:Encrypt", resource="*"), "Deny")
        self.assertEqual({st["Effect"] for st in guard["Statement"]}, {"Deny"})  # the key policies are the grant
        stage_guard = render(replica=False)["guard"]
        self.assertNotEqual(decide(stage_guard, STAGE_BROKER, "kms:Decrypt", resource=PRIMARY_ARN), "Deny")
        self.assertEqual(decide(stage_guard, STAGE_BROKER, "kms:Decrypt", resource=REPLICA_ARN), "Deny")


RULE_PRIMARY = f"arn:aws:events:us-west-1:{ACCOUNT}:rule/family-prod-key-guard"
RULE_REPLICA = f"arn:aws:events:us-west-2:{ACCOUNT}:rule/family-prod-key-guard"
DELIVERY_ALARM = f"arn:aws:cloudwatch:us-west-1:{ACCOUNT}:alarm:family-prod-key-guard-delivery-failed"
FORWARD_ROLE = f"arn:aws:iam::{ACCOUNT}:role/family-prod-key-guard-forward"
PUBLISH_ROLE = f"arn:aws:iam::{ACCOUNT}:role/family-prod-key-guard-publish"


class AccountGuardTests(unittest.TestCase):
    """The two service control policies: what holds even if a key policy or the broker role's trust were rewritten."""

    @classmethod
    def setUpClass(cls):
        cls.prod = render(replica=True)
        cls.stage = render(replica=False)

    def test_nobody_in_the_account_deletes_disables_or_grants_on_either_key(self):
        guard = self.prod["key_guard"]
        self.assertEqual(len(IN_ACCOUNT), 4)
        for who in [ADMIN, BROKER, *IN_ACCOUNT]:
            for key in (PRIMARY_ARN, REPLICA_ARN):
                for action in ("kms:ScheduleKeyDeletion", "kms:DisableKey", "kms:CreateGrant"):
                    with self.subTest(who=who, key=key, action=action):
                        self.assertEqual(decide(guard, who, action, resource=key), "Deny")
        other_key = f"arn:aws:kms:us-west-1:{ACCOUNT}:key/0123abcd-0000-0000-0000-000000000000"
        self.assertEqual(decide(guard, ADMIN, "kms:ScheduleKeyDeletion", resource=other_key), "NoGrant")
        # Restoring is not refused: the key policy gives it to the administering role.
        self.assertEqual(decide(guard, ADMIN, "kms:CancelKeyDeletion", resource=PRIMARY_ARN), "NoGrant")
        self.assertEqual(decide(guard, ADMIN, "kms:EnableKey", resource=REPLICA_ARN), "NoGrant")

    def test_nobody_rewrites_a_key_policy_without_kms_lockout_check(self):
        guard = self.prod["key_guard"]
        bypass = {"kms:BypassPolicyLockoutSafetyCheck": "true"}
        for key in (PRIMARY_ARN, REPLICA_ARN):
            self.assertEqual(decide(guard, ADMIN, "kms:PutKeyPolicy", resource=key, extra=bypass), "Deny")
            # An ordinary repair, with the check (the parameter absent or false), is the key policy's to decide.
            self.assertEqual(decide(guard, ADMIN, "kms:PutKeyPolicy", resource=key), "NoGrant")
            self.assertEqual(decide(guard, ADMIN, "kms:PutKeyPolicy", resource=key,
                                    extra={"kms:BypassPolicyLockoutSafetyCheck": "false"}), "NoGrant")

    def test_only_the_administering_role_changes_the_broker_role_its_provider_or_itself(self):
        guard = self.prod["identity_guard"]
        workload_admin = OTHERS[0]
        self.assertEqual(len(self.prod["guarded_iam_actions"]), 17)
        for resource in (BROKER, ADMIN, PROVIDER, FORWARD_ROLE, PUBLISH_ROLE):
            for action in self.prod["guarded_iam_actions"]:
                with self.subTest(resource=resource, action=action):
                    for who in IN_ACCOUNT:
                        self.assertEqual(decide(guard, who, action, resource=resource), "Deny", who)
                    self.assertEqual(decide(guard, ADMIN, action, resource=resource), "NoGrant")
        other_role = f"arn:aws:iam::{ACCOUNT}:role/example-app-role"
        self.assertEqual(decide(guard, workload_admin, "iam:UpdateAssumeRolePolicy", resource=other_role), "NoGrant")

    def test_only_the_administering_role_changes_the_alarm(self):
        guard = self.prod["identity_guard"]
        workload_admin = OTHERS[0]
        cases = [(RULE_PRIMARY, "events:RemoveTargets"), (RULE_PRIMARY, "events:DisableRule"),
                 (RULE_REPLICA, "events:PutTargets"), (RULE_REPLICA, "events:DeleteRule"),
                 (DELIVERY_ALARM, "cloudwatch:DeleteAlarms"), (DELIVERY_ALARM, "cloudwatch:DisableAlarmActions"),
                 (FORWARD_ROLE, "iam:DeleteRole"), (PUBLISH_ROLE, "iam:DeleteRole")]
        for resource, action in cases:
            with self.subTest(resource=resource, action=action):
                self.assertEqual(decide(guard, workload_admin, action, resource=resource), "Deny")
                self.assertEqual(decide(guard, ADMIN, action, resource=resource), "NoGrant")
        other_rule = f"arn:aws:events:us-west-1:{ACCOUNT}:rule/example-app-rule"
        self.assertEqual(decide(guard, workload_admin, "events:PutTargets", resource=other_rule), "NoGrant")
        # In the recovery Region, which A1 opens for this alarm alone, no other rule may be made or pointed anywhere.
        recovery = {"aws:RequestedRegion": "us-west-2"}
        other_recovery_rule = f"arn:aws:events:us-west-2:{ACCOUNT}:rule/example-forwarder"
        for who in (ADMIN, workload_admin):
            for action in ("events:PutRule", "events:PutTargets"):
                self.assertEqual(decide(guard, who, action, resource=other_recovery_rule, extra=recovery), "Deny")
        self.assertEqual(decide(guard, ADMIN, "events:PutTargets", resource=RULE_REPLICA, extra=recovery), "NoGrant")
        self.assertNotIn("events:", json.dumps(self.stage["identity_guard"]))  # staging here has no alarm

    def test_neither_role_is_deleted_or_passed_by_anyone(self):
        guard = self.prod["identity_guard"]
        for who in [ADMIN, *IN_ACCOUNT]:
            for role in (BROKER, ADMIN):
                for action in ("iam:DeleteRole", "iam:PassRole"):
                    with self.subTest(who=who, role=role, action=action):
                        self.assertEqual(decide(guard, who, action, resource=role), "Deny")

    def test_the_identity_guard_names_no_key_so_it_can_come_first(self):
        self.assertNotIn(":kms:", json.dumps(self.prod["identity_guard"]))
        body = POLICIES[POLICIES.index("  identity_guard_policy = jsonencode("):POLICIES.index("  key_guard_policy = jsonencode(")]
        self.assertNotIn("key_arns", body)

    def test_staging_guards_cover_its_own_key_and_role(self):
        self.assertEqual(decide(self.stage["key_guard"], ADMIN, "kms:ScheduleKeyDeletion", resource=PRIMARY_ARN), "Deny")
        self.assertEqual(decide(self.stage["key_guard"], ADMIN, "kms:DisableKey", resource=REPLICA_ARN), "NoGrant")
        guard = self.stage["identity_guard"]
        self.assertEqual(decide(guard, OTHERS[0], "iam:UpdateAssumeRolePolicy", resource=STAGE_BROKER), "Deny")
        self.assertEqual(decide(guard, ADMIN, "iam:UpdateAssumeRolePolicy", resource=STAGE_BROKER), "NoGrant")

    def test_they_are_only_denies_and_fit_the_cap(self):
        for r in (self.prod, self.stage):
            for name in ("identity_guard", "key_guard"):
                self.assertEqual({st["Effect"] for st in r[name]["Statement"]}, {"Deny"}, name)
                self.assertLessEqual(r[name + "_size"], 5120, name)
                self.assertNotIn("IfExists", json.dumps(r[name]), name)


class AlarmTests(unittest.TestCase):
    def test_both_regions_watch_deletion_and_disabling_in_any_region(self):
        r = render(replica=True)
        pattern = r["pattern"]
        self.assertEqual(pattern["source"], ["aws.kms"])
        self.assertTrue({"ScheduleKeyDeletion", "DisableKey", "PutKeyPolicy"} <= set(pattern["detail"]["eventName"]))
        self.assertNotIn("region", pattern)
        self.assertNotIn("resources", pattern["detail"])  # a refused call may not name the key's ARN
        self.assertEqual(r["replica_rule"], RULE_REPLICA)
        events = {"aws:SourceAccount": ACCOUNT, "aws:SourceArn": RULE_REPLICA}
        self.assertEqual(decide(r["forward_trust"], "events.amazonaws.com", "sts:AssumeRole", extra=events), "Allow")
        self.assertEqual(decide(r["forward_trust"], "events.amazonaws.com", "sts:AssumeRole",
                                extra=dict(events, **{"aws:SourceArn": RULE_PRIMARY})), "NoGrant")
        self.assertEqual(r["forward"]["Statement"], [{"Effect": "Allow", "Action": "events:PutEvents",
                         "Resource": f"arn:aws:events:us-west-1:{ACCOUNT}:event-bus/default"}])

    def test_eventbridge_publishes_through_a_role_only_the_primary_rule_assumes(self):
        r = render(replica=True)
        events = {"aws:SourceAccount": ACCOUNT, "aws:SourceArn": RULE_PRIMARY}
        self.assertEqual(decide(r["publish_trust"], "events.amazonaws.com", "sts:AssumeRole", extra=events), "Allow")
        self.assertEqual(decide(r["publish_trust"], "events.amazonaws.com", "sts:AssumeRole",
                                extra=dict(events, **{"aws:SourceArn": RULE_REPLICA})), "NoGrant")
        self.assertEqual(r["publish_trust"]["Statement"][0]["Principal"], {"Service": "events.amazonaws.com"})
        self.assertEqual(r["forward_trust"]["Statement"][0]["Principal"], {"Service": "events.amazonaws.com"})
        self.assertEqual(r["topic_statement"]["Principal"], {"Service": "cloudwatch.amazonaws.com"})
        publish = r["publish"]
        self.assertEqual(decide(publish, PUBLISH_ROLE, "sns:Publish", resource=TOPIC), "Allow")
        self.assertEqual(decide(publish, PUBLISH_ROLE, "sns:Publish", resource=TOPIC + "-other"), "NoGrant")
        via = {"kms:ViaService": "sns.us-west-1.amazonaws.com"}
        self.assertEqual(decide(publish, PUBLISH_ROLE, "kms:GenerateDataKey", extra=via), "Allow")
        self.assertEqual(decide(publish, PUBLISH_ROLE, "kms:Decrypt"), "NoGrant")
        self.assertEqual(decide(publish, PUBLISH_ROLE, "kms:Decrypt", extra={"kms:ViaService": "s3.us-west-1.amazonaws.com"}), "NoGrant")

    def test_the_topic_statement_lets_only_the_delivery_alarm_publish(self):
        prod, stage = render(replica=True), render(replica=False)
        statement = {"Version": "2012-10-17", "Statement": [prod["topic_statement"]]}
        alarm = {"aws:SourceArn": DELIVERY_ALARM, "aws:SourceAccount": ACCOUNT}
        self.assertEqual(decide(statement, "cloudwatch.amazonaws.com", "sns:Publish", resource=TOPIC, extra=alarm), "Allow")
        self.assertEqual(decide(statement, "cloudwatch.amazonaws.com", "sns:Publish", resource=TOPIC,
                                extra=dict(alarm, **{"aws:SourceArn": DELIVERY_ALARM + "-other"})), "NoGrant")
        self.assertEqual(decide(statement, "events.amazonaws.com", "sns:Publish", resource=TOPIC, extra=alarm), "NoGrant")
        self.assertIsNone(stage["topic_statement"])

    def test_the_module_wires_rules_in_both_regions_and_staging_has_none(self):
        self.assertRegex(MAIN, r'resource "aws_cloudwatch_event_rule" "guard_primary" \{\n  count\s+= var\.alarm_topic_arn == null \? 0 : 1\n  provider\s+= aws\.primary')
        self.assertRegex(MAIN, r'resource "aws_cloudwatch_event_rule" "guard_replica" \{\n  count\s+= var\.replica_region == null \? 0 : 1\n  provider\s+= aws\.replica')
        self.assertIn("condition     = var.replica_region == null || var.alarm_topic_arn != null", VARS)
        stage = block(WIRING, 'module "family_key_broker_stage"')
        self.assertNotIn("alarm_topic_arn", stage)
        # The module counts on this ARN: built from known values, never read from the topic, or the plan fails.
        self.assertIn("alarm_topic_arn      = local.family_prod_key_alarm_arn", block(WIRING, 'module "family_key_broker_prod"'))
        self.assertIn('family_prod_key_alarm_arn = "arn:aws:sns:${local.family_primary_region}:${module.family_prod_account.account_id}:family-prod-key-alarm"', WIRING)
        self.assertIn('name     = "family-prod-key-alarm"', block(WIRING, 'resource "aws_sns_topic" "family_prod_key_alarm"'))


def block(text, header):
    """One top-level block of a .tf file, by its header line."""
    start = text.index(header + " {\n")
    return text[start:text.index("\n}\n", start) + 2]


class ModuleShapeTests(unittest.TestCase):
    def test_every_attachment_names_its_own_resource(self):
        # What a mocked plan cannot see (the ARNs and ids are unknown until apply), read from the configuration.
        expect = {
            'resource "aws_iam_role_policy" "broker_guard"': [r"role\s+= aws_iam_role\.broker\.id\n", r"policy\s+= local\.broker_guard_policy\n"],
            'resource "aws_organizations_policy" "identity_guard"': [r"content\s+= local\.identity_guard_policy\n", r'type\s+= "SERVICE_CONTROL_POLICY"\n', r"prevent_destroy = true"],
            'resource "aws_organizations_policy_attachment" "identity_guard"': [r"policy_id = aws_organizations_policy\.identity_guard\.id\n", r"target_id = var\.account_id\n", r"prevent_destroy = true"],
            'resource "aws_organizations_policy" "key_guard"': [r"content\s+= local\.key_guard_policy\n", r'type\s+= "SERVICE_CONTROL_POLICY"\n', r"prevent_destroy = true"],
            'resource "aws_organizations_policy_attachment" "key_guard"': [r"policy_id = aws_organizations_policy\.key_guard\.id\n", r"target_id = var\.account_id\n", r"prevent_destroy = true"],
            'resource "aws_cloudwatch_event_target" "guard_primary"': [r"rule\s+= aws_cloudwatch_event_rule\.guard_primary\[0\]\.name\n", r"arn\s+= var\.alarm_topic_arn\n", r"role_arn\s+= aws_iam_role\.guard_publish\[0\]\.arn\n"],
            'resource "aws_iam_role" "guard_publish"': [r"assume_role_policy = local\.publish_trust_policy\n"],
            'resource "aws_iam_role_policy" "guard_publish"': [r"role\s+= aws_iam_role\.guard_publish\[0\]\.id\n", r"policy\s+= local\.publish_policy\n"],
            'resource "aws_cloudwatch_event_target" "guard_replica"': [r"rule\s+= aws_cloudwatch_event_rule\.guard_replica\[0\]\.name\n", r"arn\s+= local\.primary_default_bus_arn\n", r"role_arn\s+= aws_iam_role\.guard_forward\[0\]\.arn\n"],
            'resource "aws_iam_role_policy" "guard_forward"': [r"role\s+= aws_iam_role\.guard_forward\[0\]\.id\n", r"policy\s+= local\.forward_policy\n"],
            'resource "aws_iam_role" "guard_forward"': [r"assume_role_policy = local\.forward_trust_policy\n"],
            'resource "aws_kms_replica_key" "replica"': [r"primary_key_arn\s+= aws_kms_key\.primary\.arn\n"],
            'resource "aws_kms_alias" "primary"': [r"target_key_id = aws_kms_key\.primary\.key_id\n"],
            'resource "aws_kms_alias" "replica"': [r"target_key_id = aws_kms_replica_key\.replica\[0\]\.key_id\n"],
            'resource "aws_cloudwatch_metric_alarm" "guard_delivery"': [r"dimensions\s+= \{ RuleName = aws_cloudwatch_event_rule\.guard_primary\[0\]\.name \}\n"],
        }
        for header, patterns in expect.items():
            body = block(MAIN, header)
            for pattern in patterns:
                self.assertRegex(body, pattern, header)
        # The guards are the management account's: no provider alias, so the default provider.
        for guard in ("identity_guard", "key_guard"):
            self.assertNotRegex(block(MAIN, f'resource "aws_organizations_policy" "{guard}"'), r"\n  provider\s+=")
            self.assertNotRegex(block(MAIN, f'resource "aws_organizations_policy_attachment" "{guard}"'), r"\n  provider\s+=")
        # The identity guard is attached before anything it protects is made.
        for header in ('resource "aws_iam_openid_connect_provider" "federation"', 'resource "aws_iam_role" "guard_forward"',
                       'resource "aws_iam_role" "guard_publish"', 'resource "aws_cloudwatch_event_rule" "guard_primary"',
                       'resource "aws_cloudwatch_event_rule" "guard_replica"', 'resource "aws_cloudwatch_metric_alarm" "guard_delivery"'):
            self.assertRegex(block(MAIN, header), r"depends_on\s+= \[aws_organizations_policy_attachment\.identity_guard\]", header)
        self.assertRegex(block(MAIN, 'resource "aws_iam_role" "broker"'), r"depends_on\s+= \[aws_iam_openid_connect_provider\.federation\]")
        outputs = (MOD / "outputs.tf").read_text()
        self.assertRegex(outputs, r"\n    key_arns\s+= local\.key_arns\n")
        self.assertRegex(outputs, r"\n    find_key_arns\s+= local\.find_key_arns\n")
        self.assertRegex(outputs, r"encryption_context = local\.encryption_context\n")

    def test_the_context_is_a_constant_matching_the_wrapper(self):
        # services/identity/src/keywrap.ts kmsWrapper: {"dolphin-identity": rootContext}, rootContext "root/...".
        self.assertEqual(render(replica=False)["context"], {"key": "dolphin-identity", "value_patterns": ["root/*"]})
        self.assertNotIn('variable "encryption_context"', VARS)

    def test_negated_operators_refuse_a_caller_without_the_key(self):
        # IAM: a negated operator is true when the key is absent, so these denies also refuse an AWS service.
        self.assertTrue(condition_holds("ArnNotEquals", "aws:PrincipalArn", BROKER, {}))
        self.assertTrue(condition_holds("StringNotEquals", "kms:ReplicaRegion", "us-west-2", {}))
        self.assertFalse(condition_holds("ArnEquals", "aws:PrincipalArn", BROKER, {}))
        self.assertTrue(condition_holds("ArnEquals", "aws:SourceArn", "arn:aws:events:*:1:rule/*", {"aws:SourceArn": "arn:aws:events:us-west-1:1:rule/x"}))
        self.assertTrue(condition_holds("ArnNotEquals", "aws:SourceArn", "arn:aws:events:*:1:rule/x", {"aws:SourceArn": "arn:aws:events:us-west-1:1:rule/y"}))
        self.assertEqual(decide({"Statement": [{"Effect": "Allow", "Principal": {"AWS": "events.amazonaws.com"},
                                               "Action": "sts:AssumeRole"}]}, "events.amazonaws.com", "sts:AssumeRole"), "NoGrant")
        self.assertEqual(decide({"Statement": [{"Effect": "Deny", "Action": "KMS:decrypt", "Resource": "*"}]},
                                ADMIN, "kms:Decrypt"), "Deny")
        self.assertTrue(condition_holds("StringEqualsIfExists", "x:oaud", "a", {}))
        self.assertFalse(condition_holds("StringEqualsIfExists", "x:oaud", "a", {"x:oaud": "b"}))
        r = render(replica=True)
        self.assertNotIn("NotEqualsIfExists", json.dumps([r["primary"], r["replica"], r["identity_guard"], r["key_guard"]]))
        for policy in (r["primary"], r["replica"]):
            for action in ("kms:Decrypt", "kms:PutKeyPolicy"):
                self.assertEqual(decide(policy, "rds.amazonaws.com", action, context=ROOT_CONTEXT), "Deny")

    def test_the_policy_block_reads_only_inputs_and_the_keys_arns(self):
        self.assertEqual(len(re.findall(r"^locals \{", POLICIES, re.M)), 1)
        body = re.search(r"^locals \{\n(.*?)^\}", POLICIES, re.M | re.S)[1]
        self.assertNotRegex(body, r"\b(aws_[a-z_]+|data)\.[a-z_]+")
        self.assertEqual(set(re.findall(r"local\.\w*key_arns", POLICIES)), {"local.key_arns", "local.find_key_arns"})
        self.assertIn("find_key_arns = concat([aws_kms_key.find.arn], aws_kms_replica_key.find[*].arn)", MAIN)
        self.assertIn("key_arns = concat([aws_kms_key.primary.arn], aws_kms_replica_key.replica[*].arn)", MAIN)
        for resource, local in (("aws_kms_key\" \"primary", "local.key_policies.primary"),
                                ("aws_kms_replica_key\" \"replica", "local.key_policies.replica"),
                                ("aws_kms_key\" \"find", "local.find_key_policies.primary"),
                                ("aws_kms_replica_key\" \"find", "local.find_key_policies.replica"),
                                ("aws_iam_role\" \"broker", "local.trust_policy"),
                                ("aws_iam_role_policy\" \"broker_guard", "local.broker_guard_policy")):
            block = MAIN[MAIN.index(f'resource "{resource}"'):]
            self.assertIn(local, block[:block.index("\n}\n")], resource)

    def test_keys_are_never_destroyed_by_terraform(self):
        for header in ('resource "aws_kms_key" "primary"', 'resource "aws_kms_replica_key" "replica"',
                       'resource "aws_kms_key" "find"', 'resource "aws_kms_replica_key" "find"'):
            block = MAIN[MAIN.index(header):]
            block = block[:block.index("\n}\n")]
            self.assertIn("prevent_destroy = true", block)
            self.assertRegex(block, r"deletion_window_in_days\s+= 30")
            self.assertRegex(block, r"bypass_policy_lockout_safety_check = false")
        self.assertRegex(MAIN, r"multi_region\s+= true")

    def test_federation_has_no_default_and_never_a_person_issuer(self):
        self.assertNotRegex(VARS[VARS.index('variable "federation"'):VARS.index('variable "person_token_issuers"')], r"\n  default\s*=")
        self.assertIn("!contains([for i in var.person_token_issuers : lower(trimsuffix(i, \"/\"))], lower(var.federation.issuer_url))", VARS)
        self.assertNotIn("thumbprint_list", MAIN)  # IAM fetches it from the issuer when the provider is made


class WiringTests(unittest.TestCase):
    def test_staging_trusts_exactly_its_own_issuer_and_no_other_environment_is_on(self):
        federation = WIRING[WIRING.index("  family_key_broker_federation = {"):]
        federation = federation[:federation.index("\n  }\n")]
        self.assertEqual(re.findall(r"(?m)^    (\w+) = ", federation), ["stage", "prod"])
        self.assertRegex(federation, r"(?m)^    prod = null$")  # no issuer for production is chosen: it is off
        # What the service signs with: dolphin-labs services/identity/wrangler.jsonc env.staging, changed in the same review.
        for line in ('issuer_url = "https://family-identity-stage.dolphin-labs.dev/aws-federation"',
                     'audience   = "sts.amazonaws.com"',
                     'subject    = "family-identity-stage:key-broker"',
                     'person_token_issuers = ["https://family-identity-stage.dolphin-labs.dev"]'):
            self.assertIn(line, federation)
        self.assertIn('for_each = local.family_key_broker_federation.stage == null ? {} : { stage = local.family_key_broker_federation.stage }', WIRING)

    def test_staging_is_in_the_staging_account_administered_by_this_repositorys_role(self):
        call = WIRING[WIRING.index('module "family_key_broker_stage"'):]
        call = call[:call.index("\n}\n")]
        self.assertRegex(call, r"aws\s+= aws # the management account: the account guard\n    aws\.primary = aws\.family\n    aws\.replica = aws\.family")
        self.assertIn('name           = "family-stage"', call)
        self.assertIn("account_id     = module.family_account.account_id", call)
        self.assertIn('key_admin_role_arn = "arn:aws:iam::${module.family_account.account_id}:role/OrganizationAccountAccessRole"', call)
        self.assertNotIn("replica_region", call)
        self.assertNotIn("family-terraform", call.split("key_admin_role_arn", 1)[1])

    def test_with_no_issuer_production_gets_nothing(self):
        # Every production addition, in the four files that make one, hangs on this one local.
        self.assertIn("family_key_broker_prod_on = local.family_key_broker_federation.prod != null", WIRING)
        self.assertIn("for_each = local.family_key_broker_prod_on ? { prod = local.family_key_broker_federation.prod } : {}",
                      block(WIRING, 'module "family_key_broker_prod"'))
        for kind in ('resource "aws_sns_topic" "family_prod_key_alarm"', 'resource "aws_sns_topic_subscription" "family_prod_key_alarm"'):
            self.assertIn("count     = local.family_key_broker_prod_on ? 1 : 0" if "subscription" in kind else
                          "count    = local.family_key_broker_prod_on ? 1 : 0", block(WIRING, kind))
        locks = (ROOT / "family-key-locks.tf").read_text()
        self.assertIn("for_each = module.family_key_broker_prod\n", block(locks, 'module "family_key_locks_prod"'))
        self.assertIn("if local.family_key_broker_prod_on", locks)
        account = block((ROOT / "family-production-accounts.tf").read_text(), 'module "family_prod_account"')
        self.assertIn("local.family_key_broker_prod_on ? local.family_key_broker_recovery_actions : []", account)
        self.assertIn('dynamodb_replica_table = local.family_key_broker_prod_on ? "family-prod-key-locks" : null', account)
        self.assertRegex(account, r"dynamodb_table_actions = local\.family_key_broker_prod_on \? \[[^\]]*\] : \[\]")

    def test_no_resource_outside_the_modules_is_made_while_production_is_off(self):
        # A plan cannot run here, so the guard is read: every resource these files add beside the module calls.
        made = re.findall(r'(?m)^resource "(\w+)" "(\w+)" \{$', WIRING)
        self.assertGreaterEqual(len(made), 4)
        for kind, name in made:
            self.assertRegex(block(WIRING, f'resource "{kind}" "{name}"'),
                             r"(?m)^  count\s+= local\.family_key_broker_prod_on \? 1 : 0$", f"{kind}.{name}")
        topic = block(WIRING, 'resource "aws_sns_topic" "family_prod_key_alarm"')
        self.assertIn("local.family_key_broker_federation.prod.person_token_issuers", topic)

    def test_only_the_administering_role_can_silence_productions_key_alarm(self):
        guard = block(WIRING, 'resource "aws_organizations_policy" "family_prod_key_alarm_guard"')
        for action in ("sns:DeleteTopic", "sns:SetTopicAttributes", "sns:Unsubscribe"):
            self.assertIn(f'"{action}"', guard)
        self.assertIn("ArnNotEquals", guard)
        self.assertIn("local.family_production_appliers.bootstrap_role_name", guard)
        self.assertIn('Effect   = "Deny"', guard)
        self.assertIn('Resource = [local.family_prod_key_alarm_arn, "${local.family_prod_key_alarm_arn}:*"]', guard)
        attached = block(WIRING, 'resource "aws_organizations_policy_attachment" "family_prod_key_alarm_guard"')
        self.assertIn("policy_id = aws_organizations_policy.family_prod_key_alarm_guard[0].id", attached)
        self.assertIn("target_id = module.family_prod_account.account_id", attached)
        topic = block(WIRING, 'resource "aws_sns_topic" "family_prod_key_alarm"')
        self.assertIn("family_key_broker_federation.prod[value] != local.family_key_broker_federation.stage[value]", topic)

    def test_production_shares_nothing_with_staging(self):
        prod = block(WIRING, 'module "family_key_broker_prod"') + block((ROOT / "family-key-locks.tf").read_text(), 'module "family_key_locks_prod"')
        for of_staging in ("family-stage", "module.family_account", "aws.family\n", "family_identity", "_stage"):
            self.assertNotIn(of_staging, prod)

    # The recovery Region's decision, call by call: what each resource there needs, as this module uses it, and what
    # is refused there on purpose. A1's KMS list is proposed in ejc3/aws#1206 (family_recovery_kms_actions); IAM and STS
    # are in its global exemptions. A new recovery-Region resource fails this test until its calls are decided here.
    A1_RECOVERY_KMS = {"kms:CreateAlias", "kms:CreateGrant", "kms:CreateKey", "kms:Decrypt", "kms:DescribeKey",
                       "kms:Encrypt", "kms:GenerateDataKey*", "kms:GetKeyPolicy", "kms:GetKeyRotationStatus",
                       "kms:ListAliases", "kms:ListGrants", "kms:ListResourceTags", "kms:PutKeyPolicy", "kms:ReEncrypt*",
                       "kms:RetireGrant", "kms:RevokeGrant", "kms:TagResource", "kms:UntagResource", "kms:UpdateAlias",
                       "kms:UpdateKeyDescription"}
    RECOVERY_CALLS = {
        # ReplicateKey itself is called in the primary Region; in the recovery Region it authorizes CreateKey.
        "aws_kms_replica_key": {"kms:CreateKey", "kms:TagResource", "kms:DescribeKey", "kms:GetKeyPolicy",
                                "kms:ListResourceTags", "kms:PutKeyPolicy", "kms:UpdateKeyDescription", "kms:UntagResource",
                                "kms:EnableKey"},
        "aws_kms_alias": {"kms:CreateAlias", "kms:ListAliases", "kms:UpdateAlias"},
        "aws_cloudwatch_event_rule": {"events:PutRule", "events:DescribeRule", "events:ListTagsForResource",
                                      "events:TagResource", "events:UntagResource", "events:DeleteRule",
                                      "events:EnableRule"},
        "aws_cloudwatch_event_target": {"events:PutTargets", "events:ListTargetsByRule", "events:RemoveTargets"},
        "aws_caller_identity": {"sts:GetCallerIdentity"},
        "aws_region": set(),
    }
    # Refused there on purpose: deleting or disabling a key, and removing the alias (its name never changes).
    RECOVERY_REFUSED = {"kms:ScheduleKeyDeletion", "kms:DisableKey", "kms:DeleteAlias"}

    def test_the_recovery_region_actions_are_the_replicas_alarm_the_two_undo_calls_and_the_finding_keys_use(self):
        actions = re.search(r"family_key_broker_recovery_actions = \[(.*?)\]", WIRING, re.S)[1]
        actions = re.findall(r'"([^"]+)"', actions)
        self.assertEqual(actions, sorted(actions))
        self.assertEqual([a for a in actions if not a.startswith("events:")], ["kms:CancelKeyDeletion", "kms:EnableKey", "kms:GenerateMac"])
        for never in (*self.RECOVERY_REFUSED, "kms:CreateGrant", "kms:*", "events:*"):
            self.assertNotIn(never, actions)
        replica_types = {t for t, body in re.findall(r'^(?:resource|data) "([a-z_]+)" "[a-z_]+" \{\n(.*?)^\}', MAIN, re.M | re.S)
                         if re.search(r"^  provider\s+= aws\.replica$", body, re.M)}
        self.assertEqual(replica_types, set(self.RECOVERY_CALLS))
        allowed = set(actions) | self.A1_RECOVERY_KMS
        for resource, calls in self.RECOVERY_CALLS.items():
            for call in calls:
                with self.subTest(resource=resource, call=call):
                    self.assertTrue(call in allowed or call.startswith(("iam:", "sts:")), call)
        self.assertFalse(self.RECOVERY_REFUSED & allowed)
        # And what the broker itself calls there when the primary Region is away: every use its key policies allow it.
        used = {a for policy in (render(replica=True)[k] for k in ("replica", "find_replica")) for s in policy["Statement"]
                if s["Effect"] == "Allow" and BROKER in as_list(s["Principal"]["AWS"]) for a in as_list(s["Action"])}
        self.assertEqual(used, {"kms:Encrypt", "kms:Decrypt", "kms:GenerateMac"})
        self.assertLessEqual(used, allowed)
        # Break-glass: the two undo calls are A7's to add, and the only other KMS call it adds is GenerateMac.
        self.assertFalse({"kms:CancelKeyDeletion", "kms:EnableKey"} & self.A1_RECOVERY_KMS)

    def test_a1s_list_is_the_one_this_table_assumes_once_a1_is_on_main(self):
        a1 = ROOT / "family-production-accounts.tf"
        if not a1.exists():
            self.skipTest("A1 (ejc3/aws#1206) is not on this branch; the table above states what it proposes")
        listed = re.search(r"family_recovery_kms_actions = \[(.*?)\]", a1.read_text(), re.S)[1]
        self.assertEqual(set(re.findall(r'"([^"]+)"', listed)), self.A1_RECOVERY_KMS)

if __name__ == "__main__":
    unittest.main(buffer=True)
