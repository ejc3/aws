#!/usr/bin/env python3
"""Offline contracts for the key of Family's production database (modules/family-database-key,
family-production-database-key.tf). Renders the module's policy locals with Terraform's console (no providers, no AWS, no
network) and decides each request with the evaluator scripts/test-family-key-broker.py uses. This is evidence about the
policy text. That RDS works with the key is seen when the database is made.

Run from the repo root:  python3 -S -B scripts/test-family-database-key.py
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

STACK = f"arn:aws:iam::{ACCOUNT}:role/family-prod-terraform"
KEYS = [f"arn:aws:kms:{r}:{ACCOUNT}:key/mrk-0123456789abcdef0123456789abcdef" for r in ("us-west-1", "us-west-2")]
STRANGERS = [w for w in [*OTHERS, f"arn:aws:iam::{ACCOUNT}:role/family-prod-api-ci", f"arn:aws:iam::{ACCOUNT}:role/family-prod-task"] if w != STACK]
EVERYONE = [ADMIN, STACK, *STRANGERS]
BY_RDS = [{"kms:GrantIsForAWSResource": "true", "kms:ViaService": f"rds.{r}.amazonaws.com"} for r in ("us-west-1", "us-west-2")]
READS = ("kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey", "kms:GenerateDataKeyWithoutPlaintext", "kms:ReEncryptFrom", "kms:ReEncryptTo")


# every change of a role that the key broker's rule keeps to the administering role
ROLE_CHANGES = [a for a in re.findall(r'"(iam:\w+)"', re.search(r"guarded_iam_actions = \[(.*?)\]", (ROOT / "modules/family-key-broker/policies.tf").read_text(), re.S)[1])
                if "OpenIDConnect" not in a]


def render():
    body = re.search(r"^locals \{\n(.*?)^\}", (ROOT / "modules/family-database-key/policies.tf").read_text(), re.M | re.S)[1]
    inputs = {"account_id": ACCOUNT, "regions": {"primary": "us-west-1", "replica": "us-west-2"},
              "admin_role_name": ADMIN.rsplit("/", 1)[1], "stack_role_name": STACK.rsplit("/", 1)[1]}
    text = "".join(f"variable {json.dumps(k)} {{\n  default = {json.dumps(v)}\n}}\n" for k, v in inputs.items())
    expression = "jsonencode({ key = jsondecode(local.key_policy), guard = jsondecode(local.guard_policy), size = length(local.guard_policy) })\n"
    with tempfile.TemporaryDirectory(prefix="family-database-key-test-") as tmp:
        Path(tmp, "main.tf").write_text(text + "locals {\n  key_arns = " + json.dumps(KEYS) + "\n" + body + "}\n")
        out = subprocess.run(["terraform", "console", "-no-color"], input=expression, capture_output=True, text=True, cwd=tmp, check=True, timeout=60)
    return json.loads(json.loads(out.stdout.strip()))


class DatabaseKeyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = render()

    def test_two_roles_let_rds_use_it_and_only_rds(self):
        for who in (ADMIN, STACK):
            for by in BY_RDS:  # a copy to the second Region is asked for there and reads in the first
                self.assertEqual(decide(self.r["key"], who, "kms:CreateGrant", extra=by), "Allow", who)
            self.assertEqual(decide(self.r["key"], who, "kms:DescribeKey"), "Allow", who)
            for odd in ({}, {"kms:GrantIsForAWSResource": "true"}, {"kms:ViaService": "rds.us-west-1.amazonaws.com"},
                        {"kms:GrantIsForAWSResource": "false", "kms:ViaService": "rds.us-west-1.amazonaws.com"},
                        {"kms:GrantIsForAWSResource": "true", "kms:ViaService": "ec2.us-west-1.amazonaws.com"}):
                self.assertEqual(decide(self.r["key"], who, "kms:CreateGrant", extra=odd), "NoGrant", (who, odd))

    def test_nobody_reads_with_it_directly_and_nobody_else_is_let_in(self):
        elsewhere = {"kms:ViaService": "s3.us-west-1.amazonaws.com"}
        for action in READS:
            for who in EVERYONE:
                for extra in ({}, elsewhere):
                    self.assertEqual(decide(self.r["key"], who, action, extra=extra), "NoGrant", (who, action))
                for by in BY_RDS:  # what AWS asks for to copy a snapshot
                    self.assertEqual(decide(self.r["key"], who, action, extra=by), "Allow" if who in (ADMIN, STACK) else "NoGrant", (who, action))
        for who in STRANGERS:
            for action in ("kms:CreateGrant", "kms:DescribeKey", "kms:PutKeyPolicy", "kms:RevokeGrant", "kms:EnableKey"):
                self.assertEqual(decide(self.r["key"], who, action, extra=BY_RDS[0]), "NoGrant", (who, action))
        # a refusal of use to all but a few would stop RDS too, and a statement for the account's root would let anybody there in
        for s in self.r["key"]["Statement"]:
            if s["Effect"] == "Deny":
                self.assertEqual(sorted(s["Action"]), ["kms:DisableKey", "kms:ScheduleKeyDeletion"])
            else:
                self.assertNotIn(":root", json.dumps(s["Principal"]))
                self.assertNotEqual(s["Principal"], "*")

    def test_nobody_ends_it(self):
        for who in EVERYONE:
            for action in ("kms:ScheduleKeyDeletion", "kms:DisableKey"):
                self.assertEqual(decide(self.r["key"], who, action), "Deny", (who, action))
        for who in [ADMIN, STACK, *IN_ACCOUNT]:
            for key in KEYS:
                for action in ("kms:ScheduleKeyDeletion", "kms:DisableKey"):
                    self.assertEqual(decide(self.r["guard"], who, action, resource=key), "Deny", (who, action))
                self.assertEqual(decide(self.r["guard"], who, "kms:PutKeyPolicy", resource=key), "NoGrant" if who == ADMIN else "Deny", who)
                self.assertEqual(decide(self.r["guard"], who, "kms:PutKeyPolicy", resource=key, extra={"kms:BypassPolicyLockoutSafetyCheck": "true"}), "Deny")
                # what RDS does with it, for whoever may, isn't the rule's to stop
                for action in ("kms:CreateGrant", "kms:DescribeKey", "kms:Decrypt"):
                    self.assertEqual(decide(self.r["guard"], who, action, resource=key), "NoGrant", (who, action))
                for action in ("kms:RetireGrant", "kms:RevokeGrant"):  # RDS's own grant is what the database runs on
                    self.assertEqual(decide(self.r["guard"], who, action, resource=key), "Deny", (who, action))
                    self.assertEqual(decide(self.r["guard"], who, action, resource=key, extra=BY_RDS[0]), "NoGrant", (who, action))
            for action in ("iam:DeleteRole", "iam:PassRole"):
                self.assertEqual(decide(self.r["guard"], who, action, resource=ADMIN), "Deny", (who, action))
            # the role that looks after the key: only it says who may take it on and what it may do
            for action in ROLE_CHANGES:
                self.assertEqual(decide(self.r["guard"], who, action, resource=ADMIN), "NoGrant" if who == ADMIN else "Deny", (who, action))
            for action in ("iam:DeleteRole", "iam:PassRole", *ROLE_CHANGES):  # every other role is none of this rule's business
                self.assertEqual(decide(self.r["guard"], who, action, resource=STACK), "NoGrant", (who, action))
            self.assertEqual(decide(self.r["guard"], who, "kms:ScheduleKeyDeletion", resource=KEYS[0][:-1] + "0"), "NoGrant")
        self.assertLessEqual(self.r["size"], 5120)

    def test_terraform_can_make_and_read_it_and_the_second_region_admits_what_that_takes(self):
        made = ("DescribeKey", "GetKeyPolicy", "GetKeyRotationStatus", "ListResourceTags", "CreateAlias", "TagResource", "PutKeyPolicy")
        for action in (*made, "EnableKeyRotation", "ReplicateKey", "CancelKeyDeletion", "EnableKey"):
            self.assertEqual(decide(self.r["key"], ADMIN, f"kms:{action}"), "Allow", action)
        admitted = re.search(r"family_recovery_kms_actions = \[(.*?)\]", (ROOT / "family-production-accounts.tf").read_text(), re.S)[1]
        for action in (*made, "CreateKey", "CreateGrant", "ListAliases"):
            self.assertIn(f'"kms:{action}"', admitted)

    def test_it_is_off_and_the_copy_takes_it_from_here(self):
        wiring = (ROOT / "family-production-database-key.tf").read_text()
        self.assertRegex(wiring, r'variable "family_prod_database_key_enabled" \{\s+type\s+= bool\s+default\s+= false')
        self.assertRegex(wiring, r"aws\.primary = aws\.family_prod\n\s+aws\.replica = aws\.family_prod_recovery\n")
        self.assertIn("stack_role_name = basename(module.family_prod_account.terraform_role_arn)", wiring)
        backup = (ROOT / "family-production-backup.tf").read_text()
        self.assertRegex(backup, r"rds_storage_keys\s+= one\(module\.family_prod_database_key\[\*\]\.keys\)")
        self.assertNotIn("family_rds_recovery_storage_keys", backup)  # no second place to name a key in
        # the second Region's list of actions reaches the production account
        accounts = (ROOT / "family-production-accounts.tf").read_text()
        production = re.search(r'^module "family_prod_account" \{\n(.*?)^\}', accounts, re.M | re.S)[1]
        self.assertRegex(production, r"actions\s+= concat\(local\.family_recovery_kms_actions")
        main = (ROOT / "modules/family-database-key/main.tf").read_text()
        # the ARNs and policies decided above stand for these
        self.assertRegex(main, r"\n  key_arns = \[aws_kms_key\.primary\.arn, aws_kms_replica_key\.replica\.arn\]\n")
        self.assertRegex(re.search(r'resource "aws_organizations_policy" "guard" \{(.*?)\n\}', main, re.S)[1], r"\n  content\s+= local\.guard_policy\n")
        for kind, name in (("aws_kms_key", "primary"), ("aws_kms_replica_key", "replica"), ("aws_organizations_policy", "guard"), ("aws_organizations_policy_attachment", "guard")):
            self.assertIn("prevent_destroy = true", re.search(r'resource "%s" "%s" \{(.*?)\n\}' % (kind, name), main, re.S)[1], (kind, name))


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
