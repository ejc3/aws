#!/usr/bin/env python3
"""dolphin-labs-packing.tf: a packing host reaches its own rows, the snapshots and the place for usage records, and no more.

As test-dolphin-labs-ci-store.py: Terraform's console renders the file's own policies in an empty module, and a small
evaluator of exactly the operators they use decides each request. Evidence about the policy text, not a live refusal.

Run from the repo root:  python3 -S -B scripts/test-dolphin-labs-packing.py
"""
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TF = (ROOT / "dolphin-labs-packing.tf").read_text()
ME, OTHER = (f"arn:aws:ec2:us-east-2:111122223333:instance/i-{n}" for n in ("me", "other"))
HOST, ADMIN, SOMEBODY = (f"arn:aws:iam::111122223333:role/{n}" for n in ("packing", "admin", "somebody"))
TABLE, USAGE, STORE, OHIO = "arn:table", "arn:aws:s3:::usage-bucket", "arn:aws:s3:::store-bucket", "vpc-ohio"


def body(kind, name):
    return re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), TF, re.M | re.S).group(1)


def rendered():
    parts = {"host": body("aws_iam_role_policy", "runner_app_packing_host"), "bucket": body("aws_s3_bucket_policy", "dolphin_labs_ci_usage")}
    text = "locals {\n  games_mp_admin_principals = %s\n" % json.dumps([ADMIN])
    for name, value in parts.items():
        value = re.search(r"^  policy = (jsonencode\(\{\n.*?^  \}\))", value, re.M | re.S).group(1)
        for real, stand_in in (("aws_dynamodb_table.runner_app_packing[0].arn", TABLE), ("aws_s3_bucket.dolphin_labs_ci_usage.arn", USAGE),
                               ("aws_s3_bucket.dolphin_labs_ci_store.arn", STORE), ("aws_vpc.ohio_runner[0].id", OHIO),
                               ("aws_iam_role.runner_app_packing[0].arn", HOST)):
            value = value.replace("${%s}" % real, stand_in).replace(real, json.dumps(stand_in))
        text += "  %s = %s\n" % (name, value)
    with tempfile.TemporaryDirectory(prefix="packing-") as tmp:
        Path(tmp, "main.tf").write_text(text + "}\n")
        out = subprocess.run(["terraform", "console", "-no-color"], input="jsonencode({ host = local.host, bucket = local.bucket })\n",
                             capture_output=True, text=True, cwd=tmp, timeout=60)
    assert out.returncode == 0 and not out.stderr.strip(), out.stderr
    return {k: json.loads(v) for k, v in json.loads(json.loads(out.stdout)).items()}


P = rendered()


def many(value):
    return value if isinstance(value, list) else [value]


def holds(conditions, context):
    for operator, wants in conditions.items():
        for key, values in wants.items():
            have = many(context[key]) if key in context else []
            like = lambda v: any(fnmatchcase(v, w.replace("${ec2:SourceInstanceARN}", context.get("ec2:SourceInstanceARN", "")))
                                 for w in many(values))
            if operator == "Null":
                ok = (not have) == (values == "true")
            elif operator == "ForAllValues:StringEquals":
                ok = all(map(like, have))
            elif operator in ("StringEquals", "Bool"):
                ok = bool(have) and like(have[0])
            else:
                assert operator == "ArnNotLike", operator
                ok = not (have and like(have[0]))
            if not ok:
                return False
    return True


def verdict(policy, action, target, context):
    effects = {s["Effect"] for s in policy["Statement"]
               if any(fnmatchcase(action, a) for a in many(s["Action"])) and any(fnmatchcase(target, r) for r in many(s["Resource"]))
               and holds(s.get("Condition", {}), context)}
    return "Deny" if "Deny" in effects else "Allow" if "Allow" in effects else None


def host(action, target, **context):
    given = {"ec2:SourceInstanceARN": ME, "aws:Ec2InstanceSourceVpc": OHIO, **{k.replace("__", ":"): v for k, v in context.items()}}
    return verdict(P["host"], action, target, {k: v for k, v in given.items() if v is not None}) == "Allow"


class PackingHostTests(unittest.TestCase):
    def test_its_own_rows_only(self):
        for action in ("dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem", "dynamodb:UpdateItem"):
            self.assertTrue(host(action, TABLE, dynamodb__LeadingKeys=[ME]), action)
            self.assertFalse(host(action, TABLE, dynamodb__LeadingKeys=[OTHER]), action)
            self.assertFalse(host(action, TABLE, dynamodb__LeadingKeys=[ME, OTHER]), action)
            self.assertFalse(host(action, TABLE), f"{action} that names no key")
        for action in ("dynamodb:Scan", "dynamodb:DeleteItem", "dynamodb:DeleteTable"):
            self.assertFalse(host(action, TABLE, dynamodb__LeadingKeys=[ME]), action)

    def test_a_snapshot_is_read_in_ohio_and_nothing_else_of_the_store(self):
        self.assertTrue(host("s3:GetObject", f"{STORE}/vm/a"))
        self.assertFalse(host("s3:GetObject", f"{STORE}/build/a"))
        self.assertFalse(host("s3:PutObject", f"{STORE}/vm/a"))
        self.assertFalse(host("s3:GetObject", f"{STORE}/vm/a", **{"aws:Ec2InstanceSourceVpc": "vpc-other"}))

    def test_usage_records_are_added_and_not_read(self):
        for key in ("usage/live/a", "usage/v1/a"):
            self.assertTrue(host("s3:PutObject", f"{USAGE}/{key}"))
            self.assertFalse(host("s3:GetObject", f"{USAGE}/{key}"))
        self.assertFalse(host("s3:PutObject", f"{USAGE}/other"))

    def test_nobody_else_writes_usage_records(self):
        for who, want in ((HOST, None), (ADMIN, None), (SOMEBODY, "Deny")):
            self.assertEqual(verdict(P["bucket"], "s3:PutObject", f"{USAGE}/usage/v1/a",
                                     {"aws:PrincipalArn": who, "aws:SecureTransport": "true"}), want)

    def test_every_allow_of_the_host_is_one_of_these_three(self):
        actions = sorted({a for s in P["host"]["Statement"] for a in many(s["Action"])})
        self.assertEqual(actions, ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query", "dynamodb:UpdateItem",
                                   "s3:GetObject", "s3:PutObject"])
        self.assertNotIn("secretsmanager", TF)


if __name__ == "__main__":
    unittest.main(buffer=True)
