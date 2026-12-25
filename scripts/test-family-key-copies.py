#!/usr/bin/env python3
"""Offline contracts for the copies of Family's keys (modules/family-key-copies, family-key-copies.tf; dolphin-labs
docs/family/KEY-COPIES.md, "Who may do what").

Renders the module's own policy locals with Terraform's console (no providers, no AWS, no network) and decides each
request with the evaluator scripts/test-family-key-broker.py uses. This is evidence about the policy text, not a live
refusal: the README's checks after an apply are that.

Run from the repo root:  python3 -S -B scripts/test-family-key-copies.py
"""
import importlib.util
import json
from pathlib import Path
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


broker, locks = load("test-family-key-broker"), load("test-family-key-locks")
ACCOUNT, ADMIN, OTHERS, IN_ACCOUNT = broker.ACCOUNT, broker.ADMIN, broker.OTHERS, broker.IN_ACCOUNT

known = broker.condition_holds


def condition_holds(op, key, expected, request):
    if op == "Null":
        return (key not in request) == (str(expected).lower() == "true")
    return known(op, key, expected, request)


broker.condition_holds = condition_holds
decide = broker.decide

BUCKET = f"arn:aws:s3:::family-stage-key-copies-{ACCOUNT}"
COPIER, PURGE, WATCH, RESTORE = (f"arn:aws:iam::{ACCOUNT}:role/family-stage-key-copies-{r}" for r in ("copier", "purge", "watch", "restore"))
BROKER, LOCKS = (f"arn:aws:iam::{ACCOUNT}:role/family-stage-key-{r}" for r in ("broker", "locks"))
R = "0123456789abcdef0123456789abcdef"
# The names the service gives its objects.
COPIES = [f"{BUCKET}/copies/g000001/{n}" for n in (
    f"entry/000000000001-000000000004-{R}", f"part/000000000001-{R}/0001-{R}", f"set/000000000001-000000000004-{R}", f"serves/{R}")]
COPIES.append(f"{BUCKET}/deletions/20261230T101500Z/asked/group.g1/{R}")
CANARY = f"{BUCKET}/canary/20261230"
ELSEWHERE = [f"{BUCKET}/copies", f"{BUCKET}/other/x", f"{BUCKET}/x"]
READS = ("s3:GetObject", "s3:GetObjectVersion", "s3:GetObjectAttributes", "s3:GetObjectVersionAttributes")
NEVER = ("s3:PutObjectRetention", "s3:PutObjectLegalHold", "s3:BypassGovernanceRetention", "s3:DeleteObject",
         "s3:ReplicateObject", "s3:ReplicateDelete", "s3:UpdateObjectEncryption")
RULES = ("s3:PutBucketPolicy", "s3:DeleteBucketPolicy", "s3:PutLifecycleConfiguration", "s3:PutBucketObjectLockConfiguration",
         "s3:PutBucketVersioning", "s3:PutBucketPublicAccessBlock", "s3:PutInventoryConfiguration", "s3:PutBucketNotification")
LOG = f"arn:aws:logs:us-west-1:{ACCOUNT}:log-group:/family/family-stage-key-copies"
STREAM = f"{LOG}:log-stream:directory"
NEW = {"s3:if-none-match": "*"}
TLS = {"aws:SecureTransport": "true"}
EVERYONE = [ADMIN, COPIER, PURGE, WATCH, RESTORE, BROKER, LOCKS, *OTHERS]
HERE = [ADMIN, COPIER, PURGE, WATCH, RESTORE, BROKER, LOCKS, *IN_ACCOUNT]


def render():
    body = re.search(r"^locals \{\n(.*?)^\}", (ROOT / "modules/family-key-copies/policies.tf").read_text(), re.M | re.S)[1]
    inputs = {
        "name": "family-stage", "account_id": ACCOUNT, "region": "us-west-1", "admin_role_arn": ADMIN,
        "federation": {"oidc_provider_arn": broker.PROVIDER, "audience": "sts.amazonaws.com", "subject": "example-directory:copier"},
        "alarm_topic_arn": f"arn:aws:sns:us-west-1:{ACCOUNT}:family-alerts", "armed": False,
    }
    text = "".join(f"variable {json.dumps(k)} {{\n  default = {json.dumps(v)}\n}}\n" for k, v in inputs.items())
    names = ["copier_trust", "copier_policy", "bucket_policy", "guard_policy", "function_trust", "inventory_policy"]
    expression = ("jsonencode({ " + ", ".join(f"{n} = jsondecode(local.{n})" for n in names) 
                  + ", functions = { for k, p in local.function_role_policies : k => jsondecode(p) }, size = length(local.guard_policy) })\n")
    with tempfile.TemporaryDirectory(prefix="family-key-copies-test-") as tmp:
        Path(tmp, "main.tf").write_text(text + "locals {\n" + body + "}\n")
        out = subprocess.run(["terraform", "console", "-no-color"], input=expression, capture_output=True, text=True,
                             cwd=tmp, check=True, timeout=60)
    return json.loads(json.loads(out.stdout.strip()))


class KeyCopiesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = render()

    def bucket(self, who, action, resource, **extra):
        return decide(self.r["bucket_policy"], who, action, resource=resource, extra={**TLS, **extra.get("extra", {})})

    def guard(self, who, action, resource, extra=None):
        return decide(self.r["guard_policy"], who, action, resource=resource, extra=extra)

    def test_before_the_service_can_sign_in_nobody_writes_and_nobody_makes_its_role(self):
        """The store then stands without the role. Its name is held: whoever could make it, or let somebody into it, could write a copy."""
        for who in [w for w in HERE if w != COPIER]:
            for name in COPIES:
                self.assertEqual(self.guard(who, "s3:PutObject", name, NEW), "Deny", who)
            self.assertEqual(self.guard(who, "logs:PutLogEvents", STREAM), "Deny", who)
            for action in ("CreateRole", "UpdateAssumeRolePolicy", "PutRolePolicy", "AttachRolePolicy", "PassRole"):
                self.assertEqual(self.guard(who, f"iam:{action}", COPIER), "NoGrant" if who == ADMIN else "Deny", (who, action))

    def test_the_copier_writes_new_objects_a_line_and_its_numbers(self):
        mine = self.r["copier_policy"]
        for name in COPIES:
            self.assertEqual(decide(mine, COPIER, "s3:PutObject", resource=name, extra=NEW), "Allow", name)
            self.assertEqual(self.bucket(COPIER, "s3:PutObject", name, extra=NEW), "NoGrant", name)  # not refused
            self.assertEqual(self.guard(COPIER, "s3:PutObject", name, NEW), "NoGrant", name)
        self.assertEqual(decide(mine, COPIER, "logs:PutLogEvents", resource=STREAM), "Allow")
        self.assertEqual(self.guard(COPIER, "logs:PutLogEvents", STREAM), "NoGrant")
        ours, other = ({"cloudwatch:namespace": n} for n in ("Family/Copies", "Family/Other"))
        self.assertEqual(decide(mine, COPIER, "cloudwatch:PutMetricData", extra=ours), "Allow")
        self.assertEqual(decide(mine, COPIER, "cloudwatch:PutMetricData", extra=other), "NoGrant")
        self.assertEqual(self.guard(COPIER, "cloudwatch:PutMetricData", "*", ours), "NoGrant")

    def test_the_copier_overwrites_reads_lists_deletes_and_locks_nothing(self):
        mine = self.r["copier_policy"]
        for name in COPIES:
            # without the header S3 would write over an object, or begin an upload in parts
            self.assertEqual(decide(mine, COPIER, "s3:PutObject", resource=name), "NoGrant")
            self.assertEqual(self.bucket(COPIER, "s3:PutObject", name), "Deny")
            for action in (*READS, *NEVER, "s3:DeleteObjectVersion", "s3:AbortMultipartUpload", "s3:PutObjectTagging"):
                self.assertEqual(decide(mine, COPIER, action, resource=name, extra=NEW), "Deny", action)
        for action in ("s3:ListBucket", "s3:ListBucketVersions", "s3:GetBucketPolicy", *RULES):
            self.assertEqual(decide(mine, COPIER, action, resource=BUCKET), "Deny", action)
        for action in ("kms:Decrypt", "kms:Encrypt", "kms:GetPublicKey", "logs:GetLogEvents", "logs:FilterLogEvents", "logs:CreateLogStream",
                       "dynamodb:GetItem", "sts:AssumeRole", "iam:PassRole"):
            self.assertEqual(decide(mine, COPIER, action, resource="*"), "Deny", action)
        for name in (*ELSEWHERE, CANARY):
            self.assertNotEqual(decide(mine, COPIER, "s3:PutObject", resource=name, extra=NEW), "Allow", name)
            self.assertEqual(self.bucket(COPIER, "s3:PutObject", name, extra=NEW), "Deny", name)

    def test_nobody_else_writes_a_copy_or_a_line(self):
        for who in [w for w in EVERYONE if w != COPIER]:
            for name in COPIES:
                self.assertEqual(self.bucket(who, "s3:PutObject", name, extra=NEW), "Deny", (who, name))
        for who in [w for w in HERE if w != COPIER]:
            for name in COPIES:
                self.assertEqual(self.guard(who, "s3:PutObject", name, NEW), "Deny", (who, name))
            self.assertEqual(self.guard(who, "logs:PutLogEvents", STREAM), "Deny", who)
            self.assertEqual(self.guard(who, "cloudwatch:PutMetricData", "*", {"cloudwatch:namespace": "Family/Copies"}), "Deny", who)
            self.assertEqual(self.guard(who, "cloudwatch:PutMetricData", "*", {"cloudwatch:namespace": "Family/Other"}), "NoGrant", who)
        for who in EVERYONE:  # only the watcher has objects of its own
            self.assertEqual(self.bucket(who, "s3:PutObject", CANARY, extra=NEW), "NoGrant" if who == WATCH else "Deny", who)
            for name in ELSEWHERE:
                self.assertEqual(self.bucket(who, "s3:PutObject", name, extra=NEW), "Deny", (who, name))

    def test_only_the_purge_deletes_and_only_a_version(self):
        for name in (*COPIES, CANARY, *ELSEWHERE):
            for who in EVERYONE:
                want = "NoGrant" if who == PURGE else "Deny"
                self.assertEqual(self.bucket(who, "s3:DeleteObjectVersion", name), want, (who, name))
                self.assertEqual(self.bucket(who, "s3:DeleteObject", name), "Deny", (who, name))
            for who in HERE:
                self.assertEqual(self.guard(who, "s3:DeleteObjectVersion", name), "NoGrant" if who == PURGE else "Deny", (who, name))

    def test_only_a_restore_reads(self):
        for name in COPIES:
            for action in READS:
                for who in EVERYONE:
                    self.assertEqual(self.bucket(who, action, name), "NoGrant" if who == RESTORE else "Deny", (who, action))
                for who in HERE:
                    self.assertEqual(self.guard(who, action, name), "NoGrant" if who == RESTORE else "Deny", (who, action))

    def test_nobody_keeps_a_copy_longer(self):
        for name in COPIES:
            for action in NEVER:
                for who in EVERYONE:
                    self.assertEqual(self.bucket(who, action, name), "Deny", (who, action))
                for who in HERE:
                    self.assertEqual(self.guard(who, action, name), "Deny", (who, action))
        for who in HERE:  # the administering role included
            for action in ("s3:PutReplicationConfiguration", "s3:DeleteBucket"):
                self.assertEqual(self.guard(who, action, BUCKET), "Deny", (who, action))

    def test_the_rules_the_log_and_the_roles_change_only_from_here(self):
        for who in HERE:
            want = "NoGrant" if who == ADMIN else "Deny"
            for action in (*RULES, "s3:CreateBucket"):
                self.assertEqual(self.guard(who, action, BUCKET), want, (who, action))
            for action in ("logs:DeleteLogGroup", "logs:DeleteLogStream", "logs:PutRetentionPolicy", "logs:DeleteRetentionPolicy",
                           "logs:AssociateKmsKey", "logs:PutDataProtectionPolicy", "logs:PutTransformer"):
                # the minute's, and those out of which the alarms get their numbers
                for log in (LOG, f"{LOG}:*", *(f"arn:aws:logs:us-west-1:{ACCOUNT}:log-group:/aws/lambda/family-stage-key-copies-{f}{end}"
                                              for f in ("watch", "purge") for end in ("", ":*", ":log-stream:x"))):
                    self.assertEqual(self.guard(who, action, log), want, (who, action, log))
                self.assertEqual(self.guard(who, action, f"arn:aws:logs:us-west-1:{ACCOUNT}:log-group:/aws/lambda/example:*"), "NoGrant")
            self.assertEqual(self.guard(who, "logs:PutAccountPolicy", "*"), want, who)
            for role in (COPIER, PURGE, WATCH, RESTORE):
                for action in ("iam:UpdateAssumeRolePolicy", "iam:PutRolePolicy", "iam:AttachRolePolicy", "iam:DeleteRole", "iam:PassRole", "iam:CreateRole"):
                    self.assertEqual(self.guard(who, action, role), want, (who, action, role))
            # what Terraform reads at each plan, and what is none of this guard's business
            for action in ("s3:GetBucketPolicy", "s3:GetLifecycleConfiguration", "s3:ListBucketVersions"):
                self.assertEqual(self.guard(who, action, BUCKET), "NoGrant", (who, action))
            self.assertEqual(self.guard(who, "s3:PutBucketPolicy", "arn:aws:s3:::example"), "NoGrant")
            self.assertEqual(self.guard(who, "s3:PutObject", "arn:aws:s3:::example/x"), "NoGrant")
            self.assertEqual(self.guard(who, "iam:PutRolePolicy", BROKER), "NoGrant")
            self.assertEqual(self.guard(who, "logs:PutLogEvents", f"arn:aws:logs:us-west-1:{ACCOUNT}:log-group:example:log-stream:x"), "NoGrant")
        # as long as it is in the account: staging's administering role has a longer name than the one here
        longer = len("OrganizationAccountAccessRole") - len(ADMIN.split("/")[-1])
        self.assertLessEqual(self.r["size"] + longer * json.dumps(self.r["guard_policy"]).count(ADMIN), 5120)

    def test_the_purge_deletes_and_can_read_nothing(self):
        mine = self.r["functions"]["purge"]
        self.assertEqual(decide(mine, PURGE, "s3:ListBucketVersions", resource=BUCKET), "Allow")
        for name in COPIES:
            self.assertEqual(decide(mine, PURGE, "s3:DeleteObjectVersion", resource=name), "Allow")
            for action in (*READS, *NEVER, "s3:PutObject", "s3:GetObjectTagging"):
                self.assertEqual(decide(mine, PURGE, action, resource=name, extra=NEW), "Deny", action)
        self.assertEqual(decide(mine, PURGE, "s3:DeleteObjectVersion", resource=CANARY), "NoGrant")  # it leaves the watcher's
        for action in ("kms:Decrypt", "sts:AssumeRole", "lambda:UpdateFunctionCode", "dynamodb:GetItem", *RULES):
            self.assertEqual(decide(mine, PURGE, action, resource="*"), "Deny", action)

    def test_the_watcher_lists_and_can_delete_and_read_no_copy(self):
        mine, lists = self.r["functions"]["watch"], f"arn:aws:s3:::family-stage-key-copies-inventory-{ACCOUNT}"
        self.assertEqual(decide(mine, WATCH, "s3:ListBucketVersions", resource=BUCKET), "Allow")
        self.assertEqual(decide(mine, WATCH, "s3:PutObject", resource=CANARY, extra=NEW), "Allow")
        self.assertEqual(self.guard(WATCH, "s3:PutObject", CANARY, NEW), "NoGrant")
        self.assertEqual(decide(mine, WATCH, "s3:ListBucket", resource=lists), "Allow")
        self.assertEqual(decide(mine, WATCH, "s3:GetObject", resource=f"{lists}/x"), "Allow")
        for name in COPIES:
            for action in ("s3:DeleteObjectVersion", "s3:DeleteObject", "s3:GetObjectVersion", "s3:PutObjectRetention"):
                self.assertEqual(decide(mine, WATCH, action, resource=name), "Deny", action)
            for action in ("s3:GetObject", "s3:PutObject"):
                self.assertEqual(decide(mine, WATCH, action, resource=name, extra=NEW), "NoGrant", action)
        for action in ("kms:Decrypt", "sts:AssumeRole", "cloudwatch:PutMetricData", "s3:PutBucketPolicy"):
            self.assertEqual(decide(mine, WATCH, action, resource="*"), "Deny", action)

    def test_both_read_which_set_was_opened_and_neither_says_it(self):
        there = f"arn:aws:ssm:us-west-1:{ACCOUNT}:parameter/family/family-stage-recovery/"
        for name, who in (("purge", PURGE), ("watch", WATCH)):
            mine = self.r["functions"][name]
            self.assertEqual(decide(mine, who, "ssm:GetParameter", resource=there + "opened-set"), "Allow")
            for other in ("rules", "ready", "opened-set/x"):
                self.assertEqual(decide(mine, who, "ssm:GetParameter", resource=there + other), "NoGrant")
            for action in ("ssm:PutParameter", "ssm:DeleteParameter", "ssm:GetParameters", "ssm:GetParameterHistory"):
                self.assertEqual(decide(mine, who, action, resource=there + "opened-set"), "Deny", action)

    def test_only_lambda_takes_their_roles_and_only_s3_writes_the_inventory(self):
        trust, lists = self.r["function_trust"], f"arn:aws:s3:::family-stage-key-copies-inventory-{ACCOUNT}/x"
        self.assertEqual(decide(trust, "lambda.amazonaws.com", "sts:AssumeRole"), "Allow")
        for who in EVERYONE:
            self.assertEqual(decide(trust, who, "sts:AssumeRole"), "NoGrant", who)
        by_s3 = {"aws:SourceArn": BUCKET, "aws:SourceAccount": ACCOUNT, "s3:x-amz-acl": "bucket-owner-full-control"}
        policy = self.r["inventory_policy"]
        self.assertEqual(decide(policy, "s3.amazonaws.com", "s3:PutObject", resource=lists, extra=by_s3), "Allow")
        for change in ({"aws:SourceArn": "arn:aws:s3:::example"}, {"aws:SourceAccount": "444455556666"}):
            self.assertEqual(decide(policy, "s3.amazonaws.com", "s3:PutObject", resource=lists, extra={**by_s3, **change}), "NoGrant")

    def test_the_functions_and_their_schedules_change_only_from_here(self):
        for name in ("purge", "watch"):
            function = f"arn:aws:lambda:us-west-1:{ACCOUNT}:function:family-stage-key-copies-{name}"
            rule = f"arn:aws:events:us-west-1:{ACCOUNT}:rule/family-stage-key-copies-{name}"
            for who in HERE:
                want = "NoGrant" if who == ADMIN else "Deny"
                for action in ("UpdateFunctionCode", "UpdateFunctionConfiguration", "DeleteFunction", "AddPermission", "PutFunctionConcurrency", "CreateFunction"):
                    self.assertEqual(self.guard(who, f"lambda:{action}", function), want, (who, action))
                for action in ("DisableRule", "DeleteRule", "PutRule", "PutTargets", "RemoveTargets"):
                    self.assertEqual(self.guard(who, f"events:{action}", rule), want, (who, action))
                self.assertEqual(self.guard(who, "lambda:InvokeFunction", function), "NoGrant")
                self.assertEqual(self.guard(who, "lambda:UpdateFunctionCode", function.replace("family-stage-key-copies", "example")), "NoGrant")

    def test_the_alarms_change_only_from_here(self):
        alarm = f"arn:aws:cloudwatch:us-west-1:{ACCOUNT}:alarm:family-stage-key-copies-overdue"
        for who in HERE:
            for action in ("DeleteAlarms", "DisableAlarmActions", "PutAlarmMuteRule", "PutMetricAlarm", "SetAlarmState"):
                self.assertEqual(self.guard(who, f"cloudwatch:{action}", alarm), "NoGrant" if who == ADMIN else "Deny", (who, action))
                self.assertEqual(self.guard(who, f"cloudwatch:{action}", alarm.replace("key-copies", "example")), "NoGrant")

    def test_the_way_to_the_owner_changes_only_from_here(self):
        for who in HERE:
            want = "NoGrant" if who == ADMIN else "Deny"
            for topic in ("family-alerts", "family-alerts-email", "family-alerts-delivery-health"):
                for action in ("Unsubscribe", "Subscribe", "SetTopicAttributes", "SetSubscriptionAttributes", "PutDataProtectionPolicy", "AddPermission",
                               "RemovePermission", "DeleteTopic"):
                    self.assertEqual(self.guard(who, f"sns:{action}", f"arn:aws:sns:us-west-1:{ACCOUNT}:{topic}"), want, (who, action))
            for name in ("email", "telegram"):
                self.assertEqual(self.guard(who, "lambda:UpdateFunctionCode", f"arn:aws:lambda:us-west-1:{ACCOUNT}:function:family-alerts-{name}"), want, who)
                self.assertEqual(self.guard(who, "iam:PutRolePolicy", f"arn:aws:iam::{ACCOUNT}:role/family-alerts-{name}"), want, who)
            self.assertEqual(self.guard(who, "sns:Publish", f"arn:aws:sns:us-west-1:{ACCOUNT}:family-alerts"), "NoGrant")

    def test_the_buckets_policy_grants_nothing_and_wants_tls(self):
        self.assertEqual({s["Effect"] for s in self.r["bucket_policy"]["Statement"]}, {"Deny"})
        plain = {"aws:SecureTransport": "false", **NEW}
        self.assertEqual(decide(self.r["bucket_policy"], COPIER, "s3:PutObject", resource=COPIES[0], extra=plain), "Deny")
        self.assertEqual(decide(self.r["bucket_policy"], ADMIN, "s3:ListBucketVersions", resource=BUCKET, extra=plain), "Deny")

    def test_a_token_takes_the_role_it_names_and_no_other(self):
        issuer, call = "identity.example.com/aws-federation", "sts:AssumeRoleWithWebIdentity"

        def token(subject, audience="sts.amazonaws.com"):
            return {f"{issuer}:aud": audience, f"{issuer}:sub": subject}

        copier, wrapping, lock = self.r["copier_trust"], broker.render(replica=False)["trust"], locks.render()["trust_policy"]
        self.assertEqual(decide(copier, broker.PROVIDER, call, extra=token("example-directory:copier")), "Allow")
        for change in (token("example-directory"), token("example-directory:copier2"), token("example-directory:copier", "another"),
                       {f"{issuer}:aud": "sts.amazonaws.com"}, {f"{issuer}:sub": "example-directory:copier"}):
            self.assertEqual(decide(copier, broker.PROVIDER, call, extra=change), "NoGrant", change)
        self.assertEqual(decide(copier, broker.PROVIDER, call, extra={**token("example-directory:copier"), f"{issuer}:oaud": "another"}), "NoGrant")
        # the other two roles name their own subject by equality, so the copier's token takes neither
        for trust, audience in ((wrapping, "family-stage-key-broker"), (lock, "sts.amazonaws.com")):
            self.assertEqual(decide(trust, broker.PROVIDER, call, extra=token("example-directory", audience)), "Allow")
            self.assertEqual(decide(trust, broker.PROVIDER, call, extra=token("example-directory:copier", audience)), "NoGrant")
        for who in EVERYONE:
            self.assertEqual(decide(copier, who, "sts:AssumeRole"), "NoGrant", who)

    def test_staging_is_on_its_alarms_wait_and_nothing_of_productions_is_named(self):
        wiring = (ROOT / "family-key-copies.tf").read_text()
        self.assertRegex(wiring, r'variable "family_key_copies_stage_enabled" \{\s+type\s+= bool\s+default\s+= true')
        self.assertRegex(wiring, r'variable "family_key_copies_stage_armed" \{\s+type\s+= bool\s+default\s+= false')
        self.assertIn("if var.family_key_copies_stage_enabled }", wiring)
        code = "\n".join(line for line in wiring.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotRegex(code, r"family_(prod|backup)")
        # its subject is the copier's own, and the broker's is another
        self.assertIn('subject = "family-identity-stage:copier"', code)
        self.assertIn('subject    = "family-identity-stage:key-broker"', (ROOT / "family-key-broker.tf").read_text())

    def test_nothing_keeps_a_second_copy(self):
        main = (ROOT / "modules/family-key-copies/main.tf").read_text()
        self.assertEqual(main.count('resource "aws_s3_bucket" '), 1)  # ending.tf has one for S3's list of names
        for word in ("aws_s3_bucket_replication", "aws_backup", "aws_s3_bucket_notification"):
            self.assertNotIn(word, main)
        for kind, name in (("aws_s3_bucket", "copies"), ("aws_cloudwatch_log_group", "minutes"), ("aws_organizations_policy", "guard"),
                           ("aws_organizations_policy_attachment", "guard")):
            block = re.search(r'resource "%s" "%s" \{(.*?)\n\}' % (kind, name), main, re.S)[1]
            self.assertIn("prevent_destroy = true", block, (kind, name))


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
