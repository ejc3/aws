#!/usr/bin/env python3
"""dolphin-labs-ci-store.tf: one workflow on main writes each prefix of dolphin-labs' CI store, and its own runners only read.

Terraform's console renders the file's own policies in an empty module (no providers, credentials or network), and a small
evaluator of exactly the operators they use decides each request. That is evidence about the policy text, not a live refusal.

Run from the repo root:  python3 -S -B scripts/test-dolphin-labs-ci-store.py
"""
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TF = (ROOT / "dolphin-labs-ci-store.tf").read_text()
RELAY = (ROOT / "watchdog-alarms.tf").read_text()
MAIN_SUB = re.search(r'dolphin_labs_main_sub = "([^"]+)"', (ROOT / "bedrock-haiku.tf").read_text()).group(1)
REPO_SUB = MAIN_SUB.removesuffix(":ref:refs/heads/main")
FILES = "dolphin-labs-hq/dolphin-labs/.github/workflows/"

BUCKET = "arn:aws:s3:::example-store"
WRITERS = {p: f"arn:aws:iam::111122223333:role/write-{p}" for p in ("vm", "build")}
OHIO = "vpc-ohio"  # stands for the Ohio runners' network
READER, ADMIN, OTHER = (f"arn:aws:iam::111122223333:role/{n}" for n in ("read", "admin", "other"))


def resource(kind, name):
    return re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), TF, re.M | re.S).group(1)


def rendered():
    """Every policy of the file, with stand-ins for what other resources give it."""
    def doc(kind, name, field):
        body = resource(kind, name)
        return re.search(r"^  %s\s*= (jsonencode\(\{\n.*?^  \}\))" % field, body, re.M | re.S).group(1)

    each = "{ for key, value in local.dolphin_labs_ci_store : key => %s }"
    parts = {
        "bucket": doc("aws_s3_bucket_policy", "dolphin_labs_ci_store", "policy"),
        "write_trust": each % doc("aws_iam_role", "dolphin_labs_ci_store_write", "assume_role_policy"),
        "write": each % doc("aws_iam_role_policy", "dolphin_labs_ci_store_write", "policy"),
        "read": doc("aws_iam_role_policy", "runner_app_dolphin_labs_ci_store", "policy"),
    }
    text = re.search(r"^locals \{\n.*?^\}", TF, re.M | re.S).group(0) + "\nlocals {\n"
    text += "  given = %s\n" % json.dumps({"bucket": BUCKET, "writers": {p: {"arn": a} for p, a in WRITERS.items()}})
    text += "  dolphin_labs_main_sub = %s\n  games_mp_admin_principals = %s\n" % (json.dumps(MAIN_SUB), json.dumps([ADMIN]))
    for name, value in parts.items():
        for real, stand_in in (("aws_s3_bucket.dolphin_labs_ci_store.arn", "local.given.bucket"),
                               ("aws_iam_role.dolphin_labs_ci_store_write", "local.given.writers"),
                               ("aws_iam_openid_connect_provider.github.arn", '"github"'),
                               ("aws_vpc.ohio_runner[0].id", json.dumps(OHIO)),
                               ("each.", "")):
            value = value.replace(real, stand_in)
        text += "  %s = %s\n" % (name, value)
    text += "}\n"
    with tempfile.TemporaryDirectory(prefix="ci-store-") as tmp:
        Path(tmp, "main.tf").write_text(text)
        out = subprocess.run(["terraform", "console", "-no-color"], input="jsonencode({ %s })\n" % ", ".join(f"{n} = local.{n}" for n in parts),
                             capture_output=True, text=True, cwd=tmp, timeout=60)
    assert out.returncode == 0 and not out.stderr.strip(), out.stderr
    got = json.loads(json.loads(out.stdout))
    return {k: {p: json.loads(d) for p, d in v.items()} if isinstance(v, dict) else json.loads(v) for k, v in got.items()}


P = rendered()


def many(value):
    return value if isinstance(value, list) else [value]


def holds(conditions, context):
    for operator, wants in conditions.items():
        for key, values in wants.items():
            hit = any(fnmatchcase(context.get(key, ""), v) for v in many(values))
            assert operator in ("StringEquals", "Bool", "ArnNotLike"), operator
            if hit == (operator == "ArnNotLike"):
                return False
    return True


def verdict(policy, action, target, context):
    effects = {s["Effect"] for s in policy["Statement"]
               if any(fnmatchcase(action, a) for a in many(s["Action"]))
               and any(fnmatchcase(target, r) for r in many(s.get("Resource", target)))
               and holds(s.get("Condition", {}), context)}
    return "Deny" if "Deny" in effects else "Allow" if "Allow" in effects else None


def allowed(who, policy, action, key=None, tls="true", network=OHIO):
    """The role's own policy says yes and the bucket's does not say no."""
    target = f"{BUCKET}/{key}" if key else BUCKET
    context = {"aws:PrincipalArn": who, "aws:SecureTransport": tls, "aws:Ec2InstanceSourceVpc": network}
    return verdict(policy, action, target, context) == "Allow" and verdict(P["bucket"], action, target, context) != "Deny"


def admits(trust, sub, workflow="", aud="sts.amazonaws.com"):
    prefix = "token.actions.githubusercontent.com:"
    return verdict(trust, "sts:AssumeRoleWithWebIdentity", "", {prefix + "aud": aud, prefix + "sub": sub, prefix + "job_workflow_ref": workflow}) == "Allow"


EVERYTHING = {"Statement": [{"Effect": "Allow", "Action": "s3:*", "Resource": "*"}]}


class WhoWritesTests(unittest.TestCase):
    def test_each_writer_writes_its_prefix_and_nothing_else(self):
        for prefix, other in (("vm", "build"), ("build", "vm")):
            who, policy = WRITERS[prefix], P["write"][prefix]
            for action in ("s3:PutObject", "s3:GetObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"):
                self.assertTrue(allowed(who, policy, action, f"{prefix}/a"), action)
                self.assertFalse(allowed(who, policy, action, f"{other}/a"), action)
                self.assertFalse(allowed(who, policy, action, "a"), action)
            self.assertTrue(allowed(who, policy, "s3:ListBucket"))
            self.assertFalse(allowed(who, policy, "s3:DeleteObject", f"{prefix}/a"))
            self.assertFalse(allowed(who, policy, "s3:PutBucketPolicy"))

    def test_the_bucket_refuses_every_other_write_whatever_the_role_may(self):
        for key in ("vm/a", "build/a", "a"):
            for action in ("s3:PutObject", "s3:PutObjectAcl", "s3:PutObjectTagging", "s3:DeleteObject", "s3:ReplicateObject", "s3:ReplicateDelete"):
                self.assertFalse(allowed(OTHER, EVERYTHING, action, key))
                self.assertFalse(allowed(READER, EVERYTHING, action, key))
                self.assertTrue(allowed(ADMIN, EVERYTHING, action, key))
        self.assertFalse(allowed(WRITERS["vm"], EVERYTHING, "s3:PutObject", "build/a"))
        self.assertFalse(allowed(WRITERS["build"], EVERYTHING, "s3:PutObject", "vm/a"))

    def test_only_administration_changes_the_bucket(self):
        for action in ("s3:PutBucketPolicy", "s3:DeleteBucketPolicy", "s3:DeleteBucket", "s3:PutLifecycleConfiguration", "s3:PutBucketPublicAccessBlock"):
            for who in (OTHER, READER, *WRITERS.values()):
                self.assertFalse(allowed(who, EVERYTHING, action), action)
            self.assertTrue(allowed(ADMIN, EVERYTHING, action), action)

    def test_a_request_without_tls_is_refused_to_all(self):
        self.assertFalse(allowed(ADMIN, EVERYTHING, "s3:GetObject", "vm/a", tls="false"))

    def test_the_reader_reads_both_prefixes_and_changes_nothing(self):
        for key in ("vm/a", "build/a"):
            self.assertTrue(allowed(READER, P["read"], "s3:GetObject", key))
            for action in ("s3:PutObject", "s3:DeleteObject"):
                self.assertFalse(allowed(READER, P["read"], action, key), action)
        self.assertTrue(allowed(READER, P["read"], "s3:ListBucket"))
        self.assertEqual({a for s in P["read"]["Statement"] for a in many(s["Action"])}, {"s3:GetObject", "s3:ListBucket"})

    def test_a_snapshot_is_read_only_from_the_ohio_runners_network(self):
        for network in ("vpc-other", ""):
            self.assertFalse(allowed(READER, P["read"], "s3:GetObject", "vm/a", network=network))
            self.assertTrue(allowed(READER, P["read"], "s3:GetObject", "build/a", network=network))

    def test_the_reader_is_the_runners_role_with_the_shared_roles_policy_as_it_is(self):
        role, same = resource("aws_iam_role", "runner_app_dolphin_labs"), resource("aws_iam_role_policy", "runner_app_dolphin_labs")
        self.assertRegex(role, r"assume_role_policy\s*= aws_iam_role\.runner_app_instance\[0\]\.assume_role_policy\n")
        self.assertRegex(same, r"policy\s*= aws_iam_role_policy\.runner_app_instance\[0\]\.policy\n")
        self.assertEqual(len(re.findall(r"^\s*role\s*= aws_iam_role\.runner_app_dolphin_labs\b", TF, re.M)), 3, "two policies and the profile")
        self.assertNotIn(":pull_request", TF)


class WhoMayTakeARoleTests(unittest.TestCase):
    def test_a_writer_is_one_file_on_main(self):
        for prefix, file, other in (("vm", "vm-snapshot.yml", "build-results.yml"), ("build", "build-results.yml", "vm-snapshot.yml")):
            trust = P["write_trust"][prefix]
            main, pull = FILES + file + "@refs/heads/main", FILES + file + "@refs/pull/1/merge"
            self.assertTrue(admits(trust, MAIN_SUB, main))
            self.assertFalse(admits(trust, REPO_SUB + ":pull_request", main))
            self.assertFalse(admits(trust, REPO_SUB + ":pull_request", pull))
            self.assertFalse(admits(trust, MAIN_SUB, pull))
            self.assertFalse(admits(trust, MAIN_SUB, FILES + other + "@refs/heads/main"))
            self.assertFalse(admits(trust, REPO_SUB + ":ref:refs/heads/example", FILES + file + "@refs/heads/example"))
            self.assertFalse(admits(trust, REPO_SUB + ":environment:example", main))
            self.assertFalse(admits(trust, MAIN_SUB, main, aud="example"))


class BucketTests(unittest.TestCase):
    def test_every_part_is_in_the_runners_region(self):
        for kind, name, body in re.findall(r'^resource "(aws_(?:s3|cloudwatch)\w+)" "(\w+)" \{\n(.*?)^\}', TF, re.M | re.S):
            self.assertRegex(body, r"(?m)^  provider\s*= aws\.ohio$", kind + "." + name)

    def test_private_and_expiring(self):
        block = resource("aws_s3_bucket_public_access_block", "dolphin_labs_ci_store")
        self.assertEqual(len(re.findall(r"= true$", block, re.M)), 4)
        self.assertRegex(TF, r'vm\s*= \{ workflow = "vm-snapshot.yml", days = 3,')
        self.assertRegex(TF, r'build\s*= \{ workflow = "build-results.yml", days = 7,')
        life = resource("aws_s3_bucket_lifecycle_configuration", "dolphin_labs_ci_store")
        self.assertIn("days = rule.value.days", life)
        self.assertIn('prefix = "${rule.key}/"', life)
        self.assertIn("days_after_initiation = 1", life)

    def test_both_alarms_reach_the_alert_topic(self):
        for name in ("watchdog_alarm_relay_ohio", "watchdog_alarms"):
            rule = re.search(r'^resource "aws_cloudwatch_event_rule" "%s" \{\n(.*?)^\}' % name, RELAY, re.M | re.S).group(1)
            for alarm in ("size", "requests"):
                self.assertIn(f"aws_cloudwatch_metric_alarm.dolphin_labs_ci_store_{alarm}.arn", rule)


if __name__ == "__main__":
    unittest.main(buffer=True)
