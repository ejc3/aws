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


def render(replica):
    """The module's policies.tf locals, rendered by Terraform itself with fixture inputs."""
    body = re.search(r"^locals \{\n(.*?)^\}", POLICIES, re.M | re.S)[1]
    inputs = {
        "name": "family-prod" if replica else "family-stage",
        "account_id": ACCOUNT,
        "primary_region": "us-west-1",
        "replica_region": "us-west-2" if replica else None,
        "key_admin_role_arn": ADMIN,
        "federation": {"issuer_url": ISSUER, "audience": "family-prod-key-broker", "subject": "example-directory"},
        "encryption_context": {"key": "dolphin-identity", "value_patterns": ["root/*"]},
    }
    text = "".join(f"variable {json.dumps(k)} {{\n  default = {json.dumps(v)}\n}}\n" for k, v in inputs.items())
    arns = [PRIMARY_ARN, REPLICA_ARN] if replica else [PRIMARY_ARN]
    text += "locals {\n  key_arns = " + json.dumps(arns) + "\n" + body + "}\n"
    expression = (
        "jsonencode({ primary = jsondecode(local.key_policies.primary), replica = jsondecode(local.key_policies.replica),"
        " trust = jsondecode(local.trust_policy), guard = jsondecode(local.broker_guard_policy),"
        " pattern = jsondecode(local.guard_event_pattern), forward_trust = try(jsondecode(local.forward_trust_policy), null),"
        " forward = try(jsondecode(local.forward_policy), null), replica_rule = local.replica_guard_rule_arn })\n"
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
    """Only the operators these policies use; anything else fails the test."""
    actual = request.get(key)
    if op == "StringLike":
        return actual is not None and any(fnmatchcase(actual, p) for p in as_list(expected))
    if op == "ForAllValues:StringEquals":
        return all(v in as_list(expected) for v in (actual or []))
    if op in ("StringEquals", "ArnEquals"):
        return actual is not None and actual in as_list(expected)
    if op in ("StringNotEquals", "ArnNotEquals"):
        return actual is None or actual not in as_list(expected)  # a negated operator matches an absent key
    raise AssertionError(f"unmodelled operator {op}")


def decide(policy, principal, action, resource="*", context=None, extra=None):
    """Explicit deny wins, then an allow; otherwise nothing grants it."""
    context = context or {}
    request = {"aws:PrincipalArn": principal, "kms:EncryptionContextKeys": sorted(context)}
    request.update({f"kms:EncryptionContext:{k}": v for k, v in context.items()})
    request.update(extra or {})
    effects = set()
    for s in policy["Statement"]:
        p = s.get("Principal")
        if p is not None and p != "*" and principal not in [v for vals in p.values() for v in as_list(vals)]:
            continue
        if "Action" in s and not any(fnmatchcase(action, a) for a in as_list(s["Action"])):
            continue
        if "NotAction" in s and any(fnmatchcase(action, a) for a in as_list(s["NotAction"])):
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
        person = f"arn:aws:iam::{ACCOUNT}:oidc-provider/identity.example.com"
        self.assertEqual(decide(trust, person, call, extra=good), "NoGrant")
        self.assertEqual(decide(trust, ADMIN, "sts:AssumeRole"), "NoGrant")
        self.assertEqual(len(trust["Statement"]), 1)
        self.assertEqual(trust["Statement"][0]["Principal"], {"Federated": PROVIDER})

    def test_the_role_can_do_nothing_but_the_two_calls_on_its_own_keys(self):
        guard = self.r["guard"]
        for key in (PRIMARY_ARN, REPLICA_ARN):
            for action in ("kms:Encrypt", "kms:Decrypt"):
                self.assertNotEqual(decide(guard, BROKER, action, resource=key), "Deny")
        other_key = f"arn:aws:kms:us-west-1:{ACCOUNT}:key/mrk-ffffffffffffffffffffffffffffffff"
        self.assertEqual(decide(guard, BROKER, "kms:Decrypt", resource=other_key), "Deny")
        for action in ("kms:CreateGrant", "kms:GenerateDataKey", "s3:GetObject", "iam:PassRole", "sts:AssumeRole"):
            self.assertEqual(decide(guard, BROKER, action, resource=PRIMARY_ARN), "Deny", action)


class AlarmTests(unittest.TestCase):
    def test_both_regions_watch_deletion_and_disabling_in_any_region(self):
        r = render(replica=True)
        pattern = r["pattern"]
        self.assertEqual(pattern["source"], ["aws.kms"])
        self.assertTrue({"ScheduleKeyDeletion", "DisableKey", "PutKeyPolicy"} <= set(pattern["detail"]["eventName"]))
        self.assertNotIn("region", pattern)
        self.assertNotIn("resources", pattern["detail"])  # a refused call may not name the key's ARN
        rule = f"arn:aws:events:us-west-2:{ACCOUNT}:rule/family-prod-key-guard"
        self.assertEqual(r["replica_rule"], rule)
        events = {"aws:SourceAccount": ACCOUNT, "aws:SourceArn": rule}
        self.assertEqual(decide(r["forward_trust"], "events.amazonaws.com", "sts:AssumeRole", extra=events), "Allow")
        self.assertEqual(decide(r["forward_trust"], "events.amazonaws.com", "sts:AssumeRole",
                                extra=dict(events, **{"aws:SourceArn": rule.replace("key-guard", "other")})), "NoGrant")
        self.assertEqual(r["forward"]["Statement"], [{"Effect": "Allow", "Action": "events:PutEvents",
                         "Resource": f"arn:aws:events:us-west-1:{ACCOUNT}:event-bus/default"}])

    def test_the_module_wires_rules_in_both_regions_and_staging_has_none(self):
        self.assertRegex(MAIN, r'resource "aws_cloudwatch_event_rule" "guard_primary" \{\n  count\s+= var\.alarm_topic_arn == null \? 0 : 1\n  provider\s+= aws\.primary')
        self.assertRegex(MAIN, r'resource "aws_cloudwatch_event_rule" "guard_replica" \{\n  count\s+= var\.replica_region == null \? 0 : 1\n  provider\s+= aws\.replica')
        self.assertIn("condition     = var.replica_region == null || var.alarm_topic_arn != null", VARS)
        self.assertNotIn("alarm_topic_arn", WIRING.split('module "family_key_broker_stage"', 1)[1])


class ModuleShapeTests(unittest.TestCase):
    def test_the_policy_block_reads_only_inputs_and_the_keys_arns(self):
        body = re.search(r"^locals \{\n(.*?)^\}", POLICIES, re.M | re.S)[1]
        self.assertNotRegex(body, r"\b(aws_[a-z_]+|data)\.[a-z_]+")
        self.assertEqual(set(re.findall(r"local\.key_arns", POLICIES)), {"local.key_arns"})
        self.assertIn("key_arns = concat([aws_kms_key.primary.arn], aws_kms_replica_key.replica[*].arn)", MAIN)
        for resource, local in (("aws_kms_key\" \"primary", "local.key_policies.primary"),
                                ("aws_kms_replica_key\" \"replica", "local.key_policies.replica"),
                                ("aws_iam_role\" \"broker", "local.trust_policy"),
                                ("aws_iam_role_policy\" \"broker_guard", "local.broker_guard_policy")):
            block = MAIN[MAIN.index(f'resource "{resource}"'):]
            self.assertIn(local, block[:block.index("\n}\n")], resource)

    def test_keys_are_never_destroyed_by_terraform(self):
        for header in ('resource "aws_kms_key" "primary"', 'resource "aws_kms_replica_key" "replica"'):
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
    def test_every_environment_is_off_until_its_issuer_is_set(self):
        self.assertRegex(WIRING, r"family_key_broker_federation = \{\n    stage = null\n  \}")
        self.assertIn('for_each = local.family_key_broker_federation.stage == null ? {} : { stage = local.family_key_broker_federation.stage }', WIRING)

    def test_staging_is_in_the_staging_account_administered_by_this_repositorys_role(self):
        call = WIRING[WIRING.index('module "family_key_broker_stage"'):]
        call = call[:call.index("\n}\n")]
        self.assertIn("aws.primary = aws.family\n    aws.replica = aws.family", call)
        self.assertIn('name           = "family-stage"', call)
        self.assertIn("account_id     = module.family_account.account_id", call)
        self.assertIn('key_admin_role_arn = "arn:aws:iam::${module.family_account.account_id}:role/OrganizationAccountAccessRole"', call)
        self.assertNotIn("replica_region", call)
        self.assertNotIn("family-terraform", call.split("key_admin_role_arn", 1)[1])

    def test_it_stands_on_main_without_a1(self):
        code = "\n".join(line for line in WIRING.splitlines() if not line.lstrip().startswith("#"))
        for a1 in ("family_prod_account", "aws.family_prod", "family_primary_region", "family_recovery_region",
                   "family_production_appliers"):
            self.assertNotIn(a1, code)

    def test_the_recovery_region_actions_cover_exactly_the_replicas_alarm(self):
        actions = re.search(r"family_key_broker_recovery_actions = \[(.*?)\]", WIRING, re.S)[1]
        actions = re.findall(r'"([^"]+)"', actions)
        self.assertEqual(actions, sorted(actions))
        self.assertTrue(all(a.startswith("events:") for a in actions))
        for needed in ("events:PutRule", "events:PutTargets", "events:DescribeRule", "events:ListTargetsByRule",
                       "events:ListTagsForResource", "events:TagResource"):
            self.assertIn(needed, actions)
        replica_types = set(re.findall(r'(?:resource|data) "([a-z_]+)" "[a-z_]+" \{\n(?:  count[^\n]*\n)?  provider\s+= aws\.replica', MAIN))
        self.assertEqual(replica_types, {"aws_caller_identity", "aws_region", "aws_kms_replica_key", "aws_kms_alias",
                                         "aws_cloudwatch_event_rule", "aws_cloudwatch_event_target"})


if __name__ == "__main__":
    unittest.main(buffer=True)
