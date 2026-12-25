#!/usr/bin/env python3
"""Offline contracts for the locks on Family's keys (modules/family-key-locks, family-key-locks.tf; dolphin-labs
docs/family/KEY-COPIES.md, "The lock tables").

Renders the module's own policy locals with Terraform's console (no providers, no AWS, no network) and decides each
request with the evaluator scripts/test-family-key-broker.py uses. This is evidence about the policy text, not a live
refusal: the README's checks after an apply are that.

Run from the repo root:  python3 -S -B scripts/test-family-key-locks.py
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
decide, ACCOUNT, ADMIN, OTHERS, IN_ACCOUNT = broker.decide, broker.ACCOUNT, broker.ADMIN, broker.OTHERS, broker.IN_ACCOUNT

ROLE = f"arn:aws:iam::{ACCOUNT}:role/family-stage-key-locks"
KMS_ROLE = f"arn:aws:iam::{ACCOUNT}:role/family-stage-key-broker"
TABLES = [f"arn:aws:dynamodb:{r}:{ACCOUNT}:table/family-stage-key-locks" for r in ("us-west-1", "us-west-2")]
ONE = ("dynamodb:GetItem", "dynamodb:PutItem")
MANY = ("dynamodb:Scan", "dynamodb:Query", "dynamodb:BatchGetItem", "dynamodb:BatchWriteItem", "dynamodb:DeleteItem",
        "dynamodb:UpdateItem", "dynamodb:ConditionCheckItem")
PARTIQL = ("dynamodb:PartiQLSelect", "dynamodb:PartiQLInsert", "dynamodb:PartiQLUpdate", "dynamodb:PartiQLDelete")
HISTORY = ("dynamodb:UpdateContinuousBackups", "dynamodb:CreateBackup", "dynamodb:StartAwsBackupJob",
           "dynamodb:ExportTableToPointInTime", "dynamodb:UpdateTable", "dynamodb:EnableKinesisStreamingDestination",
           "dynamodb:CreateTableReplica", "dynamodb:UpdateTimeToLive", "dynamodb:DeleteTable",
           "dynamodb:UpdateContributorInsights", "dynamodb:BulkPutItems", "dynamodb:AnActionAwsAddsLater")
EVERYONE = [ADMIN, ROLE, KMS_ROLE, *OTHERS]


def render(restore=None):
    body = re.search(r"^locals \{\n(.*?)^\}", (ROOT / "modules/family-key-locks/policies.tf").read_text(), re.M | re.S)[1]
    inputs = {
        "name": "family-stage", "account_id": ACCOUNT, "admin_role_arn": ADMIN,
        "regions": {"first": "us-west-1", "second": "us-west-2"},
        "federation": {"oidc_provider_arn": broker.PROVIDER, "audience": "sts.amazonaws.com", "subject": "example-directory"}, "restore": restore,
    }
    text = "".join(f"variable {json.dumps(k)} {{\n  default = {json.dumps(v)}\n}}\n" for k, v in inputs.items())
    names = ["trust_policy", "role_policy", "guard_policy", "outsiders_policy"]
    expression = ("jsonencode({ " + ", ".join(f"{n} = jsondecode(local.{n})" for n in names)
                  + ", tables = [for p in local.table_policies : jsondecode(p)], size = length(local.guard_policy), sizes = [length(local.guard_policy), length(local.outsiders_policy)] })\n")
    with tempfile.TemporaryDirectory(prefix="family-key-locks-test-") as tmp:
        Path(tmp, "main.tf").write_text(text + "locals {\n" + body + "}\n")
        out = subprocess.run(["terraform", "console", "-no-color"], input=expression, capture_output=True, text=True,
                             cwd=tmp, check=True, timeout=60)
    return json.loads(json.loads(out.stdout.strip()))


class LockTableTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = render()

    def test_only_the_services_role_reads_or_writes_a_lock_and_one_at_a_time(self):
        for policy, table in zip(self.r["tables"], TABLES):
            self.assertEqual({s["Effect"] for s in policy["Statement"]}, {"Deny"})  # it grants nothing
            for action in ONE:
                self.assertEqual(decide(self.r["role_policy"], ROLE, action, resource=table), "Allow")
                self.assertEqual(decide(policy, ROLE, action, resource=table), "NoGrant")
                self.assertEqual(decide(self.r["guard_policy"], ROLE, action, resource=table), "NoGrant")
                for who in [ADMIN, KMS_ROLE, *OTHERS]:
                    self.assertEqual(decide(policy, who, action, resource=table), "Deny", (who, action))
                for who in [ADMIN, KMS_ROLE, *IN_ACCOUNT]:
                    self.assertEqual(decide(self.r["guard_policy"], who, action, resource=table), "Deny", (who, action))
            for who in EVERYONE:
                for action in (*MANY, *PARTIQL):
                    self.assertEqual(decide(policy, who, action, resource=table), "Deny", (who, action))

    def test_another_account_is_refused_though_a_tables_policy_lets_it_in(self):
        # The administering role may write a table's policy, and the guard does not bind another account's principals.
        policy, elsewhere = self.r["outsiders_policy"], {"aws:PrincipalAccount": "444455556666"}
        for table in TABLES:
            for resource in (table, table + "/stream/any", table + "/index/any"):
                for action in (*ONE, *MANY, *PARTIQL, *HISTORY, "dynamodb:GetRecords", "dynamodb:PutResourcePolicy"):
                    self.assertEqual(decide(policy, "arn:aws:iam::444455556666:root", action, resource=resource, extra=elsewhere), "Deny")
                    self.assertEqual(decide(policy, "backup.amazonaws.com", action, resource=resource), "Deny")
                    self.assertEqual(decide(policy, ROLE, action, resource=resource, extra={"aws:PrincipalAccount": ACCOUNT}), "NoGrant")

    def test_that_policy_reaches_nothing_but_the_two_tables_of_the_one_account(self):
        policy, other = self.r["outsiders_policy"], "444455556666"
        self.assertEqual(policy["Statement"][0]["Resource"], [*TABLES, *(t + "/*" for t in TABLES)])
        everyday = [("dynamodb:Scan", f"arn:aws:dynamodb:us-west-1:{ACCOUNT}:table/example"),
                    ("dynamodb:GetItem", f"arn:aws:dynamodb:us-west-1:{other}:table/family-stage-key-locks"),  # the same name elsewhere
                    ("dynamodb:GetItem", f"arn:aws:dynamodb:us-west-2:{ACCOUNT}:table/family-stage-key-locks-other"),
                    ("s3:GetObject", "arn:aws:s3:::example/key"), ("kms:Decrypt", f"arn:aws:kms:us-west-1:{other}:key/example"),
                    ("secretsmanager:GetSecretValue", f"arn:aws:secretsmanager:us-west-1:{other}:secret:example"), ("sts:AssumeRole", ROLE)]
        for account in (ACCOUNT, other):
            for action, resource in everyday:
                self.assertEqual(decide(policy, f"arn:aws:iam::{account}:role/example-ordinary", action, resource=resource,
                                        extra={"aws:PrincipalAccount": account}), "NoGrant", (account, action, resource))
        # and it is attached to that account, once
        main = (ROOT / "modules/family-key-locks/main.tf").read_text()
        self.assertEqual(re.findall(r"policy_id = aws_organizations_policy\.outsiders\.id\s+target_id = (\S+)", main), ["var.account_id"])

    def test_a_restore_reaches_its_own_new_locks_and_of_the_others_only_whether_they_were_wiped(self):
        """The account of the copies runs it. Its session is narrower still (modules/family-recovery-key)."""
        other, vpc = "444455556666", "vpc-0123456789abcdef0"
        restore = f"arn:aws:iam::{other}:role/family-stage-key-copies-restore"
        r = render({"role_arn": restore, "vpc": vpc})
        here = {"aws:PrincipalAccount": other, "aws:SourceIdentity": "approval-example", "aws:SourceVpc": vpc}
        fields = lambda *names, select="SPECIFIC_ATTRIBUTES": {"dynamodb:Attributes": list(names), "dynamodb:Select": select}
        whole = {"dynamodb:Select": "ALL_ATTRIBUTES"}  # AWS's word for a request that names nothing, whether or not it counts the row's own id as named
        for policy, table in zip(r["tables"], TABLES):
            may = lambda action, lock, who=restore, **extra: decide(policy, who, action, resource=table, extra={**here, "dynamodb:LeadingKeys": [lock], **extra})
            outside = lambda action, who=restore, **extra: decide(r["outsiders_policy"], who, action, resource=table, extra={**here, **extra})
            for action in ONE:
                self.assertEqual(may(action, "lr3_example"), "Allow")
                self.assertEqual(outside(action, **{"dynamodb:LeadingKeys": ["lr3_example"]}), "NoGrant")
                # from elsewhere, or not by an approval
                for wrong in ({"aws:SourceVpc": "vpc-1"}, {"aws:SourceVpc": None}, {"aws:SourceIdentity": "somebody"}, {"aws:SourceIdentity": None}):
                    given = {**here, "dynamodb:LeadingKeys": ["lr3_example"], **wrong}
                    self.assertEqual(decide(policy, restore, action, resource=table, extra={k: v for k, v in given.items() if v is not None}), "NoGrant", wrong)
                # another role of that account, and the restore's name in this one
                self.assertEqual(may(action, "lr3_example", who=f"arn:aws:iam::{other}:role/example"), "Deny")
                self.assertEqual(outside(action, who=f"arn:aws:iam::{other}:role/example", **{"dynamodb:LeadingKeys": ["lr3_example"]}), "Deny")
                self.assertEqual(may(action, "lr3_example", who=f"arn:aws:iam::{ACCOUNT}:role/family-stage-key-copies-restore"), "Deny")
            # a lock in use: never written, never read, and only whether it was wiped is said
            self.assertEqual(may("dynamodb:PutItem", "l_example"), "Deny")
            self.assertEqual(outside("dynamodb:PutItem", **{"dynamodb:LeadingKeys": ["l_example"]}), "Deny")
            self.assertEqual(may("dynamodb:PutItem", "l_example", **fields("id", "wipedAt")), "Deny")
            for given, there in ((fields("id", "wipedAt"), "Allow"), (fields("wipedAt"), "Allow"), ({}, "NoGrant"), (whole, "NoGrant"), (fields("id", select="ALL_ATTRIBUTES"), "NoGrant"), ({"dynamodb:Attributes": ["id"]}, "NoGrant"), (fields("id", "lock"), "NoGrant"), (fields("lock"), "NoGrant"), (fields("id", "wipedAt", "lock"), "NoGrant")):
                self.assertEqual(may("dynamodb:GetItem", "l_example", **given), there, given)
            for action in (*MANY, *PARTIQL):
                self.assertEqual(may(action, "lr3_example", **fields("id", "wipedAt")), "Deny", action)
            for action in ("dynamodb:PutResourcePolicy", "dynamodb:DescribeTable", "dynamodb:ExportTableToPointInTime", "dynamodb:Scan"):
                self.assertEqual(outside(action), "Deny", action)  # whatever a table's policy says
            # and the service as before
            for action in ONE:
                self.assertEqual(decide(policy, ROLE, action, resource=table, extra={"dynamodb:LeadingKeys": ["l_example"]}), "NoGrant")
                self.assertEqual(decide(policy, ADMIN, action, resource=table), "Deny")
        self.assertEqual(r["guard_policy"], self.r["guard_policy"])
        for size in r["sizes"]:
            self.assertLess(size, 5120)

    def test_nobody_lists_the_locks_or_turns_on_anything_that_keeps_or_loses_one(self):
        for table in TABLES:
            for who in [ADMIN, ROLE, KMS_ROLE, *IN_ACCOUNT]:
                for action in (*MANY, *PARTIQL, *HISTORY):
                    with self.subTest(who=who, action=action):
                        self.assertEqual(decide(self.r["guard_policy"], who, action, resource=table), "Deny")
                        self.assertEqual(decide(self.r["guard_policy"], who, action, resource=table + "/index/any"), "Deny")
        # another table in the account is not this guard's
        other = f"arn:aws:dynamodb:us-west-1:{ACCOUNT}:table/example"
        self.assertEqual(decide(self.r["guard_policy"], ADMIN, "dynamodb:Scan", resource=other), "NoGrant")

    def test_the_role_can_do_nothing_else_anywhere(self):
        other = f"arn:aws:dynamodb:us-west-1:{ACCOUNT}:table/example"
        for action in ONE:
            self.assertEqual(decide(self.r["role_policy"], ROLE, action, resource=other), "Deny")
        for action in (*MANY, *PARTIQL, *HISTORY, "kms:Decrypt", "s3:GetObject", "sts:AssumeRole", "iam:PassRole"):
            for resource in (TABLES[0], "*"):
                self.assertEqual(decide(self.r["role_policy"], ROLE, action, resource=resource), "Deny", action)

    def test_only_the_services_own_token_takes_the_role(self):
        trust, call = self.r["trust_policy"], "sts:AssumeRoleWithWebIdentity"
        issuer = "identity.example.com/aws-federation"
        good = {f"{issuer}:aud": "sts.amazonaws.com", f"{issuer}:sub": "example-directory"}
        self.assertEqual(decide(trust, broker.PROVIDER, call, extra=good), "Allow")
        for change in ({f"{issuer}:sub": "a-person"}, {f"{issuer}:aud": "another"}, {f"{issuer}:oaud": "another"}):
            self.assertEqual(decide(trust, broker.PROVIDER, call, extra={**good, **change}), "NoGrant", change)
        for who in EVERYONE:
            self.assertEqual(decide(trust, who, "sts:AssumeRole"), "NoGrant")

    def test_the_role_and_the_tables_policies_change_only_from_here(self):
        guard = self.r["guard_policy"]
        for who, want in [(ADMIN, "NoGrant"), *((w, "Deny") for w in [ROLE, KMS_ROLE, *IN_ACCOUNT])]:
            for action in ("dynamodb:PutResourcePolicy", "dynamodb:DeleteResourcePolicy"):
                for resource in (TABLES[1], TABLES[1] + "/stream/any"):
                    self.assertEqual(decide(guard, who, action, resource=resource), want, (who, action))
            for action in ("iam:PutRolePolicy", "iam:AttachRolePolicy", "iam:UpdateRole"):
                self.assertEqual(decide(guard, who, action, resource=ROLE), want, (who, action))
            # every call the provider makes to create a table with its policy, and to read it again at each plan
            for action in ("CreateTable", "DescribeContinuousBackups", "DescribeTable", "DescribeTimeToLive",
                           "GetResourcePolicy", "ListTagsOfResource", "TagResource"):
                for table in TABLES:
                    self.assertEqual(decide(guard, who, f"dynamodb:{action}", resource=table), "NoGrant", (who, action))
            # its trust too: whoever could change it could become the service
            for action in ("iam:DeleteRole", "iam:PassRole", "iam:UpdateAssumeRolePolicy"):
                self.assertEqual(decide(guard, who, action, resource=ROLE), "Deny", (who, action))
        self.assertLessEqual(self.r["size"], 5120)

    def test_no_table_asks_for_recovery_or_a_replica(self):
        # A mocked plan cannot show a setting that is absent.
        main = (ROOT / "modules/family-key-locks/main.tf").read_text()
        self.assertEqual(main.count('resource "aws_dynamodb_table"'), 2)
        for block in ("point_in_time_recovery {", "replica {", "ttl {", "global_secondary_index {", "restore_"):
            self.assertNotIn(block, main)
        for table in main.split('resource "aws_dynamodb_table"')[1:]:
            lifecycle = table[table.index("lifecycle {"):table.index("\n}\n")]
            self.assertIn("prevent_destroy = true", lifecycle)
            self.assertIn("depends_on = [aws_organizations_policy_attachment.guard, aws_organizations_policy_attachment.outsiders]", table)
        for name in ("guard", "outsiders"):
            for kind in ("aws_organizations_policy", "aws_organizations_policy_attachment"):
                block = re.search(r'resource "%s" "%s" \{(.*?)\n\}' % (kind, name), main, re.S)[1]
                self.assertIn("prevent_destroy = true", block, (kind, name))

    def test_the_wiring_names_the_same_tables_everywhere(self):
        wiring = (ROOT / "family-key-locks.tf").read_text()
        account = (ROOT / "family-account.tf").read_text()
        trail = (ROOT / "security-monitoring.tf").read_text()
        name = "family-stage-key-locks"
        listed = re.search(r"family_key_lock_tables = concat\(\s+\[for r in \[(.*?)\] :\s+\"(.*?)\"", wiring, re.S)
        self.assertEqual(listed[1], "var.aws_region, local.family_recovery_region")
        self.assertEqual(listed[2], f"arn:aws:dynamodb:${{r}}:${{module.family_account.account_id}}:table/{name}")
        self.assertIn("regions        = { first = var.aws_region, second = local.family_recovery_region }", wiring)
        self.assertIn(f'second_region_tables = {{ region = local.family_recovery_region, names = concat(["{name}"], local.family_rehearsal_tables) }}', account)
        self.assertIn("equals = local.family_key_lock_tables", trail)
        # the trail's key takes this account's events, or they are never delivered
        encryption = re.search(r'"kms:EncryptionContext:aws:cloudtrail:arn" = \[(.*?)\]\) :', trail, re.S)[1]
        self.assertIn("module.family_account.account_id", encryption)
        self.assertIn("for_each = module.family_key_broker_stage", wiring)


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
