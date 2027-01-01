#!/usr/bin/env python3
"""dolphin-labs-packing.tf: a packing host reaches its own rows, the snapshots and the place for usage records, and no more.

As test-dolphin-labs-ci-store.py: Terraform's console renders the file's own policies in an empty module, and a small
evaluator of exactly the operators they use decides each request: the role's policy and the bucket's, each alone. Evidence about the policy text, not a live refusal.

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
MY_ID, OTHER_ID = "AROAEXAMPLE:i-me", "AROAEXAMPLE:i-other"  # aws:userid of an instance's role: the role's ID and the instance's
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
            value = value.replace("aws_iam_role.runner_app_packing[*].arn", json.dumps([HOST]))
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


def filled(text, context):
    """A policy's text with its variables in it. None when the request lacks one: to AWS such a value matches nothing."""
    names = re.findall(r"\$\{([^}]+)\}", text)
    if any(name not in context for name in names):
        return None
    return re.sub(r"\$\{([^}]+)\}", lambda found: context[found.group(1)], text)


def covers(patterns, target, context):
    return any(p is not None and fnmatchcase(target, p) for p in (filled(p, context) for p in many(patterns)))


def holds(conditions, context):
    for operator, wants in conditions.items():
        for key, values in wants.items():
            have = many(context[key]) if key in context else []
            exact = [filled(v, context) for v in many(values)]
            if operator == "Null":
                ok = (not have) == (values == "true")
            elif operator == "ForAllValues:StringEquals":
                ok = all(h in exact for h in have)
            elif operator in ("StringEquals", "Bool"):
                ok = bool(have) and have[0] in exact
            else:
                assert operator == "ArnNotLike", operator
                ok = not (have and covers(values, have[0], context))
            if not ok:
                return False
    return True


def verdict(policy, action, target, context):
    effects = {s["Effect"] for s in policy["Statement"]
               if any(fnmatchcase(action, a) for a in many(s["Action"]))
               and (covers(s["Resource"], target, context) if "Resource" in s else not covers(s["NotResource"], target, context))
               and holds(s.get("Condition", {}), context)}
    return "Deny" if "Deny" in effects else "Allow" if "Allow" in effects else None


def asked(who=HOST, **context):
    """What AWS knows of a request: a packing host's in Ohio, unless the case says otherwise. None takes a key away."""
    given = {"aws:PrincipalArn": who, "aws:SecureTransport": "true", "aws:userid": MY_ID, "ec2:SourceInstanceARN": ME,
             "aws:Ec2InstanceSourceVpc": OHIO, **{k.replace("__", ":"): v for k, v in context.items()}}
    return {k: v for k, v in given.items() if v is not None}


def host(action, target, **context):
    """The role's own policy says yes."""
    return verdict(P["host"], action, target, asked(**context)) == "Allow"


def refused(action, key=None, who=HOST, **context):
    """The bucket's policy says no, whatever the caller's own policy allows."""
    return verdict(P["bucket"], action, f"{USAGE}/{key}" if key else USAGE, asked(who, **context)) == "Deny"


ONCE = {"s3:if-none-match": "*"}  # the header If-None-Match: *, which S3 answers with 412 when the key is there


class PackingHostTests(unittest.TestCase):
    def test_its_own_rows_only(self):
        for action in ("dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem", "dynamodb:UpdateItem"):
            self.assertTrue(host(action, TABLE, dynamodb__LeadingKeys=[ME]), action)
            self.assertFalse(host(action, TABLE, dynamodb__LeadingKeys=[OTHER]), action)
            self.assertFalse(host(action, TABLE, dynamodb__LeadingKeys=[ME, OTHER]), action)
            self.assertFalse(host(action, TABLE), f"{action} that names no key")
            self.assertFalse(host(action, TABLE, dynamodb__LeadingKeys=[ME], ec2__SourceInstanceARN=None), f"{action} of no instance")
        for action in ("dynamodb:Scan", "dynamodb:DeleteItem", "dynamodb:DeleteTable"):
            self.assertFalse(host(action, TABLE, dynamodb__LeadingKeys=[ME]), action)

    def test_a_snapshot_is_read_in_ohio_and_nothing_else_of_the_store(self):
        self.assertTrue(host("s3:GetObject", f"{STORE}/vm/a"))
        self.assertFalse(host("s3:GetObject", f"{STORE}/build/a"))
        self.assertFalse(host("s3:PutObject", f"{STORE}/vm/a"))
        self.assertFalse(host("s3:GetObject", f"{STORE}/vm/a", **{"aws:Ec2InstanceSourceVpc": "vpc-other"}))

    def test_a_host_adds_its_own_usage_records_and_reads_none(self):
        for key, how in ((f"usage/live/{MY_ID}/a", {}), (f"usage/v1/{MY_ID}/a", ONCE)):
            self.assertTrue(host("s3:PutObject", f"{USAGE}/{key}", **how), key)
            self.assertFalse(refused("s3:PutObject", key, **how), key)
            self.assertFalse(host("s3:GetObject", f"{USAGE}/{key}", **how), key)

    def test_another_hosts_records_and_any_other_key_are_refused_by_both_policies(self):
        for key in (f"usage/live/{OTHER_ID}/a", f"usage/v1/{OTHER_ID}/a", f"usage/live/{MY_ID}0/a", "usage/live/a", "usage/v1/a", "usage/other", "a"):
            with self.subTest(key=key):
                self.assertFalse(host("s3:PutObject", f"{USAGE}/{key}", **ONCE), "the role")
                self.assertTrue(refused("s3:PutObject", key, **ONCE), "the bucket")

    def test_a_finished_record_is_never_written_over(self):
        key = f"usage/v1/{MY_ID}/a"
        self.assertFalse(host("s3:PutObject", f"{USAGE}/{key}"), "the role")
        self.assertFalse(host("s3:PutObject", f"{USAGE}/{key}", **{"s3:if-none-match": "anything"}), "the role, and * is no wildcard")
        for who in (HOST, ADMIN, SOMEBODY):
            self.assertTrue(refused("s3:PutObject", key, who), who)
        self.assertFalse(refused("s3:PutObject", key, ADMIN, **ONCE))

    def test_a_record_comes_from_a_host_in_ohio_only(self):
        for key in (f"usage/live/{MY_ID}/a", f"usage/v1/{MY_ID}/a"):
            for name in ("ec2:SourceInstanceARN", "aws:Ec2InstanceSourceVpc", "aws:userid"):
                with self.subTest(key=key, without=name):
                    self.assertFalse(host("s3:PutObject", f"{USAGE}/{key}", **{**ONCE, name: None}))
            with self.subTest(key=key, network="another"):
                self.assertFalse(host("s3:PutObject", f"{USAGE}/{key}", **{**ONCE, "aws:Ec2InstanceSourceVpc": "vpc-other"}))

    def test_only_administration_deletes_a_record_or_changes_its_acl_or_tags(self):
        for action in ("s3:DeleteObject", "s3:DeleteObjectVersion", "s3:DeleteObjectTagging", "s3:PutObjectAcl", "s3:PutObjectVersionAcl",
                       "s3:PutObjectTagging", "s3:PutObjectVersionTagging", "s3:ReplicateObject", "s3:ReplicateDelete", "s3:ReplicateTags"):
            for key in (f"usage/live/{MY_ID}/a", f"usage/v1/{MY_ID}/a"):
                with self.subTest(action=action, key=key):
                    self.assertFalse(host(action, f"{USAGE}/{key}", **ONCE))
                    self.assertTrue(refused(action, key, **ONCE), "a host")
                    self.assertTrue(refused(action, key, SOMEBODY, **ONCE), "somebody")
                    self.assertFalse(refused(action, key, ADMIN), "administration")

    def test_only_administration_changes_the_bucket(self):
        for action in ("s3:PutBucketPolicy", "s3:DeleteBucketPolicy", "s3:DeleteBucket", "s3:PutBucketAcl", "s3:PutBucketVersioning",
                       "s3:PutBucketPublicAccessBlock", "s3:PutBucketOwnershipControls", "s3:PutLifecycleConfiguration",
                       "s3:PutReplicationConfiguration", "s3:PutEncryptionConfiguration", "s3:PutInventoryConfiguration"):
            with self.subTest(action=action):
                self.assertFalse(host(action, USAGE))
                self.assertTrue(refused(action), "a host")
                self.assertTrue(refused(action, who=SOMEBODY), "somebody")
                self.assertFalse(refused(action, who=ADMIN), "administration")

    def test_nobody_else_writes_usage_records(self):
        for key in (f"usage/live/{MY_ID}/a", f"usage/v1/{MY_ID}/a", "a"):
            self.assertTrue(refused("s3:PutObject", key, SOMEBODY, **ONCE), key)
            self.assertFalse(refused("s3:PutObject", key, ADMIN, **ONCE), key)

    def test_a_request_without_tls_is_refused_to_all(self):
        for who in (HOST, ADMIN):
            for action, key in (("s3:PutObject", f"usage/live/{MY_ID}/a"), ("s3:GetObject", f"usage/v1/{MY_ID}/a"), ("s3:ListBucket", None)):
                self.assertTrue(refused(action, key, who, aws__SecureTransport="false"), action)
                self.assertFalse(refused(action, key, who), action)

    def test_the_bucket_has_its_policy_whenever_it_is_there_and_keeps_no_unfinished_upload(self):
        for kind, name, text in re.findall(r'^resource "(aws_s3_bucket\w*)" "(\w+)" \{\n(.*?)^\}', TF, re.M | re.S):
            self.assertNotRegex(text, r"(?m)^  count\s*=", kind)
        life = body("aws_s3_bucket_lifecycle_configuration", "dolphin_labs_ci_usage")
        self.assertRegex(life, r"filter \{\}\n\s*abort_incomplete_multipart_upload \{\n\s*days_after_initiation = 1\n")

    def test_every_allow_of_the_host_is_one_of_these_three(self):
        actions = sorted({a for s in P["host"]["Statement"] for a in many(s["Action"])})
        self.assertEqual(actions, ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query", "dynamodb:UpdateItem",
                                   "s3:GetObject", "s3:PutObject"])
        self.assertNotIn("secretsmanager", TF)


if __name__ == "__main__":
    unittest.main(buffer=True)
