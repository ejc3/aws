#!/usr/bin/env python3
"""Offline contracts for the rehearsal of a whole restore on staging (modules/family-rehearsal, family-rehearsal.tf).

Renders the module's policies with Terraform's console, beside staging's own (the other tests' render()), and tries each side's roles
on the other's things with the evaluator scripts/test-family-key-broker.py uses. This is evidence about the policies' text. AWS's own
simulator is asked after the apply and before the directory's first deploy (the pull request says how).

Run from the repo root:  python3 -S -B scripts/test-family-rehearsal.py
"""
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load(name, file=None):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "scripts" / f"{file or name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


copies = load("test-family-key-copies")
broker, locks, decide = copies.broker, copies.locks, copies.decide
reminder = load("family-rehearsal-reminder")
ACCOUNT, ADMIN, IN_ACCOUNT, OTHERS = broker.ACCOUNT, broker.ADMIN, broker.IN_ACCOUNT, broker.OTHERS
DEPLOYS = f"arn:aws:iam::{ACCOUNT}:role/family-terraform"  # what deploys Family's staging, with every right in the account

HOST = "family-identity-rehearsal.example.com"
PROVIDER = f"arn:aws:iam::{ACCOUNT}:oidc-provider/{HOST}/aws-federation"
KEYS = {k: f"arn:aws:kms:us-west-1:{ACCOUNT}:key/{v}" for k, v in {"wrap": "mrk-" + "a" * 32, "find": "mrk-" + "b" * 32, "seal": "cccccccc-0000-4000-8000-cccccccccccc"}.items()}
BROKER, LOCKS, COPIER = (f"arn:aws:iam::{ACCOUNT}:role/family-stage-rehearsal-{r}" for r in ("key-broker", "key-locks", "copier"))
MINE = [BROKER, LOCKS, COPIER]
READER = f"arn:aws:iam::{ACCOUNT}:role/family-stage-read"  # the owner's machine
TABLES = [f"arn:aws:dynamodb:{r}:{ACCOUNT}:table/family-stage-rehearsal-key-locks" for r in ("us-west-1", "us-west-2")]
BUCKET = f"arn:aws:s3:::family-stage-rehearsal-copies-{ACCOUNT}"
OBJECTS = [f"{BUCKET}/copies/g000001/set/x", f"{BUCKET}/deletions/20270105T101500Z/asked/group.g1/x"]
STREAM = f"arn:aws:logs:us-west-1:{ACCOUNT}:log-group:/family/family-stage-rehearsal-copies:log-stream:directory"
ROOT_KEY, MAC = {"dolphin-identity": "root/7/group/g1"}, {"kms:MacAlgorithm": "HMAC_SHA_256"}

STAGE_ROLES = [copies.BROKER, copies.LOCKS, copies.COPIER, copies.PURGE, copies.WATCH, copies.RESTORE]
STAGE_KEYS = [f"arn:aws:kms:us-west-1:{ACCOUNT}:key/mrk-{c * 32}" for c in "de"]
EVERYONE = [ADMIN, DEPLOYS, *MINE, *STAGE_ROLES, *IN_ACCOUNT, *OTHERS]
USES = ("kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey", "kms:GenerateMac", "kms:VerifyMac", "kms:ReEncryptFrom", "kms:Sign", "kms:CreateGrant")
ITEMS = ("GetItem", "PutItem", "UpdateItem", "DeleteItem", "Scan", "Query", "BatchGetItem", "BatchWriteItem", "PartiQLSelect", "PartiQLInsert")
OBJECT_CALLS = ("s3:GetObject", "s3:GetObjectVersion", "s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion", "s3:PutObjectRetention")
BUCKET_CALLS = ("s3:ListBucket", "s3:ListBucketVersions", "s3:PutBucketPolicy", "s3:DeleteBucketPolicy", "s3:DeleteBucket", "s3:PutBucketVersioning", "s3:PutReplicationConfiguration")


def render(tried=None, shut=(), family_writes=None):
    body = re.search(r"^locals \{\n(.*?)^\}", (ROOT / "modules/family-rehearsal/policies.tf").read_text(), re.M | re.S)[1]
    inputs = {"name": "family-stage", "account_id": ACCOUNT, "admin_role_arn": ADMIN, "reader_role_arn": READER, "tried": tried, "family_writes": family_writes, "regions": {"first": "us-west-1", "second": "us-west-2"},
              "federation": {"issuer_url": f"https://{HOST}/aws-federation", "audience": "sts.amazonaws.com",
                             "subjects": {"broker": "family-identity-rehearsal:key-broker", "copier": "family-identity-rehearsal:copier"}},
              "copier_shut": list(shut)}
    text = "".join(f"variable {json.dumps(k)} {{\n  default = {json.dumps(v)}\n}}\n" for k, v in inputs.items())
    expression = ("jsonencode({ trust = { for k, p in local.trust_policies : k => jsondecode(p) }, roles = { for k, p in local.role_policies : k => jsondecode(p) }, "
                  "keys = { for k, p in local.key_policies : k => jsondecode(p) }, tables = [for p in local.table_policies : jsondecode(p)], bucket = jsondecode(local.bucket_policy), records = jsondecode(local.records_policy) })\n")
    with tempfile.TemporaryDirectory(prefix="family-rehearsal-test-") as tmp:
        Path(tmp, "main.tf").write_text(text + "locals {\n  key_arns = " + json.dumps(KEYS) + "\n" + body + "}\n")
        out = subprocess.run(["terraform", "console", "-no-color"], input=expression, capture_output=True, text=True, cwd=tmp, check=True, timeout=60)
    return json.loads(json.loads(out.stdout.strip()))


known = broker.condition_holds


def condition_holds(op, key, expected, request):
    if op in ("DateGreaterThanEquals", "DateLessThan"):  # all written the same way, to the second, in UTC
        have = request.get(key)
        return have is not None and (have >= expected if op == "DateGreaterThanEquals" else have < expected)
    if op == "Null":
        return (key not in request) == (expected == "true")
    if op == "ForAnyValue:StringNotEquals":
        return any(value not in expected for value in request.get(key, []))
    return known(op, key, expected, request)


broker.condition_holds = condition_holds


class ShutTests(unittest.TestCase):
    """The times at which the copier is shut, planned with the two variables alone: a slip there would only show on the day of the try."""

    TRY = {"from": "2027-01-06T15:00:30Z", "until": "2027-01-06T15:10:30Z"}

    def plan(self, shut, days=("2026-12-30", "2027-01-27")):
        text = (ROOT / "family-rehearsal.tf").read_text()
        parts = [re.search(r"^%s \{\n.*?^\}\n" % re.escape(head), text, re.M | re.S)[0] for head in ('variable "family_rehearsal"', 'variable "family_rehearsal_copier_shut"', 'check "family_rehearsal_copier_shut_lies_ahead"')]
        given = {"family_rehearsal_copier_shut": shut, **({"family_rehearsal": dict(zip(("from", "until"), days))} if days else {})}
        with tempfile.TemporaryDirectory(prefix="family-rehearsal-shut-") as tmp:
            Path(tmp, "main.tf").write_text("\n".join(parts) + 'output "times" {\n  value = length(var.family_rehearsal_copier_shut)\n}\n')
            Path(tmp, "given.tfvars.json").write_text(json.dumps(given))
            ran = subprocess.run(["terraform", "plan", "-input=false", "-no-color", "-lock=false", "-var-file=given.tfvars.json"], cwd=tmp, capture_output=True, text=True, timeout=60)
        return ran.returncode == 0, ran.stdout + ran.stderr

    def test_a_slip_in_a_time_is_refused(self):
        at = lambda day, begin="15:00:30", end="15:10:30": {"from": f"{day}T{begin}Z", "until": f"{day}T{end}Z"}
        good, _ = self.plan([at("2027-01-02", end="15:05:30"), self.TRY, at("2027-01-07")])
        self.assertTrue(good)
        self.assertTrue(self.plan([])[0])
        for shut, says in (([at("2027-01-06", "15:10:30", "15:00:30")], "Two times in UTC"), ([at("2027-01-06", end="16:10:30")], "Two times in UTC"), ([{**self.TRY, "from": "2027-01-06 15:00"}], "Two times in UTC"),
                           ([at("2026-01-06")], "in the days of the rehearsal"), ([at("2027-02-06")], "in the days of the rehearsal"),
                           ([self.TRY, self.TRY], "Four at most"), ([self.TRY, at("2027-01-06", "15:30:00", "15:59:00")], "Four at most"), ([at(f"2027-01-0{day}") for day in range(1, 6)], "Four at most")):
            good, text = self.plan(shut)
            self.assertEqual((good, says in " ".join(text.split())), (False, True), (shut, text[-800:]))
        self.assertFalse(self.plan([self.TRY], days=None)[0], "without a rehearsal there is nothing to shut")

    def test_times_that_have_all_passed_are_said_and_stop_no_later_plan(self):
        good, text = self.plan([{"from": "2026-01-06T15:00:30Z", "until": "2026-01-06T15:10:30Z"}], days=("2026-01-01", "2026-01-28"))
        self.assertTrue(good)
        self.assertIn("have passed", " ".join(text.split()))


class ReadingTests(unittest.TestCase):
    def test_this_machine_reads_the_rehearsals_lines_while_it_is_there_and_nothing_of_stagings(self):
        text = (ROOT / "family-rehearsal.tf").read_text()
        rule = re.search(r'^resource "aws_iam_role_policy" "family_rehearsal_minutes" \{\n(.*?)^\}', text, re.M | re.S)[1]
        self.assertIn("for_each = module.family_rehearsal\n", rule)
        self.assertIn("role     = aws_iam_role.family_stage_read.name\n", rule)
        self.assertEqual(re.findall(r'"(\w+:\w+)"', rule), ["logs:FilterLogEvents", "logs:GetLogEvents", "dynamodb:GetItem"])
        self.assertIn("table/${each.value.rehearsal.AWS_LOCKS_TABLE}", rule)
        self.assertRegex(text, r"reader_role_arn\s+= aws_iam_role.family_stage_read.arn\n")
        self.assertEqual(re.findall(r"log-group:(.*?):\*", rule), ["${each.value.rehearsal.log_group}"])
        self.assertIn('log_group  = "/family/${local.prefix}-copies"', (ROOT / "modules/family-rehearsal/policies.tf").read_text())


class PolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = render()
        cls.stage = {"broker": broker.render(replica=False), "locks": locks.render(), "copies": copies.render()}
        cls.role = {BROKER: cls.r["roles"]["key-broker"], LOCKS: cls.r["roles"]["key-locks"], COPIER: cls.r["roles"]["copier"]}

    def test_the_copies_and_the_minutes_line_stop_together_to_the_second_and_begin_again(self):
        shut = [{"from": "2027-01-02T16:00:00Z", "until": "2027-01-02T16:05:00Z"}, {"from": "2027-01-06T15:20:00Z", "until": "2027-01-06T15:50:00Z"}]
        with_it = render(shut=shut)
        policy, before = with_it["roles"]["copier"], self.r["roles"]["copier"]
        log = next(s["Resource"] for s in before["Statement"] if s["Sid"] == "TheMinutesLine")
        path = next(s["Resource"] for s in before["Statement"] if s["Sid"] == "NewObjectsOnly")
        log, path = (one if isinstance(one, str) else one[0] for one in (log, path))
        for at, there in (("2027-01-02T15:59:59Z", "Allow"), ("2027-01-02T16:00:00Z", "Deny"), ("2027-01-02T16:04:59Z", "Deny"), ("2027-01-02T16:05:00Z", "Allow"),
                          ("2027-01-06T15:19:59Z", "Allow"), ("2027-01-06T15:20:00Z", "Deny"), ("2027-01-06T15:49:59Z", "Deny"), ("2027-01-06T15:50:00Z", "Allow")):
            self.assertEqual(decide(policy, COPIER, "logs:PutLogEvents", resource=log.replace("*", "x"), extra={"aws:CurrentTime": at}), there, at)
            self.assertEqual(decide(policy, COPIER, "s3:PutObject", resource=path.replace("*", "x"), extra={"aws:CurrentTime": at, "s3:if-none-match": "*"}), there, at)
        self.assertEqual({k: v for k, v in with_it["roles"].items() if k != "copier"}, {k: v for k, v in self.r["roles"].items() if k != "copier"})  # its keys and locks go on
        self.assertEqual(policy["Statement"][:len(before["Statement"])], before["Statement"])

    def key(self, name, who, action, context=None, **extra):
        return decide(self.r["keys"][name], who, action, context=context, extra=extra)

    def bucket(self, who, action, resource, **extra):
        return decide(self.r["bucket"], who, action, resource=resource, extra={**copies.TLS, **extra})

    # ------------------------------------------------------------ what works
    def test_the_directory_does_its_work(self):
        for action in ("kms:Encrypt", "kms:Decrypt"):
            self.assertEqual((self.key("wrap", self_account(), action, ROOT_KEY, **{"aws:PrincipalArn": BROKER}), decide(self.role[BROKER], BROKER, action, resource=KEYS["wrap"])), ("Allow", "Allow"))
        self.assertEqual((self.key("find", self_account(), "kms:GenerateMac", **MAC, **{"aws:PrincipalArn": BROKER}), decide(self.role[BROKER], BROKER, "kms:GenerateMac", resource=KEYS["find"])), ("Allow", "Allow"))
        for policy, table in zip(self.r["tables"], TABLES):
            for action in ("dynamodb:GetItem", "dynamodb:PutItem"):
                self.assertEqual((decide(policy, LOCKS, action, resource=table), decide(self.role[LOCKS], LOCKS, action, resource=table)), ("NoGrant", "Allow"))
        for name in OBJECTS:
            self.assertEqual((self.bucket(COPIER, "s3:PutObject", name), decide(self.role[COPIER], COPIER, "s3:PutObject", resource=name, extra=copies.NEW)), ("NoGrant", "Allow"))
            self.assertEqual(decide(self.role[COPIER], COPIER, "s3:PutObject", resource=name), "NoGrant")  # never over another
        self.assertEqual(decide(self.role[COPIER], COPIER, "logs:PutLogEvents", resource=STREAM), "Allow")
        self.assertEqual(decide(self.role[COPIER], COPIER, "cloudwatch:PutMetricData", extra={"cloudwatch:namespace": "Family/Copies"}), "Deny")  # they'd count as staging's

    def test_only_its_own_address_makes_a_role(self):
        for role, subject in (("key-broker", "key-broker"), ("key-locks", "key-broker"), ("copier", "copier")):
            statement, = self.r["trust"][role]["Statement"]
            self.assertEqual((statement["Principal"], statement["Action"]), ({"Federated": PROVIDER}, "sts:AssumeRoleWithWebIdentity"))
            self.assertEqual(statement["Condition"]["StringEquals"], {f"{HOST}/aws-federation:aud": "sts.amazonaws.com", f"{HOST}/aws-federation:sub": f"family-identity-rehearsal:{subject}"})

    # ------------------------------------------------------------ the rehearsal's roles on staging's things
    def test_the_rehearsals_roles_reach_nothing_of_stagings(self):
        for who in MINE:
            for action in USES:
                for key in STAGE_KEYS:
                    self.assertNotEqual(decide(self.role[who], who, action, resource=key, context=ROOT_KEY, extra=MAC), "Allow", (who, action))
                self.assertNotEqual(decide(self.stage["broker"]["primary"], who, action, context=ROOT_KEY, extra=MAC), "Allow", (who, action))
            for action in ITEMS:
                for policy, table in zip(self.stage["locks"]["tables"], locks.TABLES):
                    self.assertNotEqual(decide(self.role[who], who, f"dynamodb:{action}", resource=table), "Allow", (who, action))
                    self.assertEqual(decide(policy, who, f"dynamodb:{action}", resource=table), "Deny", (who, action))
            for action in OBJECT_CALLS:
                for name in copies.COPIES:
                    self.assertNotEqual(decide(self.role[who], who, action, resource=name, extra=copies.NEW), "Allow", (who, action))
            for action in BUCKET_CALLS:
                self.assertNotEqual(decide(self.role[who], who, action, resource=copies.BUCKET), "Allow", (who, action))
            self.assertNotEqual(decide(self.role[who], who, "logs:PutLogEvents", resource=copies.STREAM), "Allow", who)
            for role in (*STAGE_ROLES, DEPLOYS, ADMIN):
                for action in ("sts:AssumeRole", "iam:PassRole", "iam:UpdateAssumeRolePolicy", "iam:PutRolePolicy"):
                    self.assertNotEqual(decide(self.role[who], who, action, resource=role), "Allow", (who, action))

    # ------------------------------------------------------------ staging's roles on the rehearsal's things
    def test_nobody_else_reaches_the_rehearsals_things_whatever_their_own_rights(self):
        """By the things' own policies, so also for the role that deploys Family's staging and may do everything in the account."""
        self.assertIn(DEPLOYS, EVERYONE)
        for who in EVERYONE:
            for name in KEYS:
                for action in USES:
                    if (who, name) in ((BROKER, "wrap"), (BROKER, "find")) and action not in ("kms:CreateGrant",):
                        continue
                    self.assertIn(self.key(name, who, action, ROOT_KEY, **MAC), ("Deny", "NoGrant"), (who, name, action))
                    self.assertEqual(self.key(name, self_account(), action, ROOT_KEY, **MAC, **{"aws:PrincipalArn": who}), "Deny", (who, name, action))
            for policy, table in zip(self.r["tables"], TABLES):
                for action in ITEMS:
                    if who == LOCKS and action in ("GetItem", "PutItem"):
                        continue
                    self.assertEqual(decide(policy, who, f"dynamodb:{action}", resource=table), "Deny", (who, action))
            for action, resources in ((OBJECT_CALLS, OBJECTS), (BUCKET_CALLS, [BUCKET])):
                for one in action:
                    for resource in resources:
                        self.assertEqual(self.bucket(who, one, resource), "NoGrant" if who in (ADMIN, COPIER) else "Deny", (who, one))

    def test_the_reader_sees_whether_a_row_is_there_and_never_the_lock(self):
        for policy, table in zip(self.r["tables"], TABLES):
            ask = lambda who, action="dynamodb:GetItem", select="SPECIFIC_ATTRIBUTES", **extra: decide(policy, who, action, resource=table, extra={"dynamodb:Select": select, **extra})
            for names in (["id"], ["wipedAt"], ["id", "wipedAt"]):
                self.assertEqual(ask(READER, **{"dynamodb:Attributes": names}), "NoGrant", names)  # not stopped: its own policy allows it
                for who in EVERYONE:
                    self.assertEqual(ask(who, **{"dynamodb:Attributes": names}), "NoGrant" if who == LOCKS else "Deny", who)
            for names in (["lock"], ["id", "lock"], ["id", "wipedAt", "lock"]):
                self.assertEqual(ask(READER, **{"dynamodb:Attributes": names}), "Deny", names)
            self.assertEqual(ask(READER), "Deny")
            for counted in ({}, {"dynamodb:Attributes": ["id"]}):  # whether AWS counts the row's own id as named or not
                self.assertEqual(ask(READER, select="ALL_ATTRIBUTES", **counted), "Deny", "a request that names nothing gets the whole row")
                self.assertEqual(decide(policy, READER, "dynamodb:GetItem", resource=table, extra=counted), "Deny", "nor if AWS doesn't say")
            self.assertEqual(decide(policy, LOCKS, "dynamodb:GetItem", resource=table), "NoGrant", "the directory itself reads whole rows")
            for action in ITEMS[1:]:
                self.assertEqual(ask(READER, f"dynamodb:{action}", **{"dynamodb:Attributes": ["id"]}), "Deny", action)

    def test_familys_two_files_come_each_from_its_own_task_and_on_those_days_alone(self):
        tls = {**copies.TLS, "s3:if-none-match": "*"}
        days = {"from": "2027-01-18T00:00:00Z", "until": "2027-01-23T00:00:00Z"}
        records = f"arn:aws:s3:::family-stage-rehearsal-records-{ACCOUNT}"
        tried = {"restorer_role": "family-stage-recovery-practice", "task_role": "family-stage-restore-rehearsal"}
        there, before = render(tried=tried, family_writes=days)["records"], render(tried=tried)["records"]
        for mine, theirs in (("list", "removed"), ("removed", "list")):
            who = f"arn:aws:iam::{ACCOUNT}:role/family-stage-rehearsal-restore-{mine}"
            ask = lambda policy, action="s3:PutObject", name=f"family-{mine}.json", at="2027-01-20T16:00:00Z", role=who, extra=tls: decide(policy, role, action, resource=f"{records}/restore-reports/r1/{name}", extra={**extra, "aws:CurrentTime": at})
            self.assertEqual((ask(there), ask(there, name=f"family-{mine}-2.json"), ask(there, at=days["from"])), ("NoGrant",) * 3)  # not stopped: its own policy allows it
            for at in ("2027-01-17T23:59:59Z", days["until"]):
                self.assertEqual(ask(there, at=at), "Deny", at)
            for name in (f"family-{theirs}.json", "evidence.json", "for-gathering.json", "stated.json", "x"):
                self.assertEqual(ask(there, name=name), "Deny", name)
            for action in ("s3:GetObject", "s3:DeleteObject", "s3:DeleteObjectVersion", "s3:PutObjectRetention"):
                self.assertEqual(ask(there, action), "Deny", action)
            self.assertEqual(ask(there, extra=copies.TLS), "Deny", "never over another")
            self.assertEqual(ask(before), "Deny", "without those days it has no right")
            for other in (DEPLOYS, READER, copies.RESTORE, f"arn:aws:iam::{ACCOUNT}:role/family-stage-restore-{mine}"):
                self.assertEqual(ask(there, role=other), "Deny", other)

    def test_staging_s_own_roles_have_no_right_to_them_either(self):
        for who, policy in ((copies.LOCKS, self.stage["locks"]["role_policy"]), (copies.COPIER, self.stage["copies"]["copier_policy"])):
            for action, resource in (("dynamodb:PutItem", TABLES[0]), ("dynamodb:GetItem", TABLES[1]), ("s3:PutObject", OBJECTS[0]), ("logs:PutLogEvents", STREAM)):
                self.assertNotEqual(decide(policy, who, action, resource=resource, extra=copies.NEW), "Allow", (who, action))

    def test_only_the_administering_role_changes_or_ends_anything(self):
        for who in EVERYONE:
            good = who == ADMIN
            for name in KEYS:
                for action in ("kms:PutKeyPolicy", "kms:ScheduleKeyDeletion", "kms:CancelKeyDeletion", "kms:UpdateAlias"):
                    self.assertEqual(self.key(name, who, action), "Allow" if good else "Deny", (who, action))
                self.assertEqual(self.key(name, who, "kms:ReplicateKey"), "Deny", who)
            for policy, table in zip(self.r["tables"], TABLES):
                for action in ("DeleteTable", "UpdateTable", "PutResourcePolicy", "DeleteResourcePolicy"):
                    self.assertEqual(decide(policy, who, f"dynamodb:{action}", resource=table), "NoGrant" if good else "Deny", (who, action))
                for action in ("CreateBackup", "UpdateContinuousBackups", "ExportTableToPointInTime"):  # a copy that would stay
                    self.assertEqual(decide(policy, who, f"dynamodb:{action}", resource=table), "Deny", (who, action))


class TriedTests(unittest.TestCase):
    """While a restore is tried: its session and its task come in, and nobody else does."""

    RESTORER, TASK = (f"arn:aws:iam::{ACCOUNT}:role/family-stage-{r}" for r in ("recovery-practice", "restore-rehearsal"))
    RECORDS = f"arn:aws:s3:::family-stage-rehearsal-records-{ACCOUNT}"
    OAEP = {"kms:EncryptionAlgorithm": "RSAES_OAEP_SHA_256"}

    @classmethod
    def setUpClass(cls):
        cls.off, cls.on = render(), render({"restorer_role": "family-stage-recovery-practice", "task_role": "family-stage-restore-rehearsal"})

    def key(self, r, name, who, action, **extra):
        return decide(r["keys"][name], self_account(), action, context=extra.pop("context", None), extra={"aws:PrincipalArn": who, **extra})

    def test_the_restore_opens_the_copies_and_writes_locks_and_wrapped_keys(self):
        self.assertEqual(self.key(self.on, "seal", self.RESTORER, "kms:Decrypt", **self.OAEP), "Allow")
        self.assertNotEqual(self.key(self.on, "seal", self.RESTORER, "kms:Decrypt", **{"kms:EncryptionAlgorithm": "RSAES_OAEP_SHA_1"}), "Allow")
        for action in ("kms:Encrypt", "kms:Decrypt"):
            self.assertEqual(self.key(self.on, "wrap", self.RESTORER, action, context=ROOT_KEY), "Allow")
            self.assertNotEqual(self.key(self.on, "wrap", self.RESTORER, action, context={"dolphin-identity": "app/7/1/family"}), "Allow")
        self.assertEqual(self.key(self.on, "find", self.RESTORER, "kms:GenerateMac", **MAC), "Deny")
        for policy, table in zip(self.on["tables"], TABLES):
            ask = lambda action, lock, **extra: decide(policy, self.RESTORER, f"dynamodb:{action}", resource=table, extra={"dynamodb:LeadingKeys": [lock], **extra})
            for action in ("GetItem", "PutItem"):
                self.assertEqual(ask(action, "lr2_x", **{"dynamodb:Select": "ALL_ATTRIBUTES"}), "NoGrant")  # not refused
            named = {"dynamodb:Attributes": ["id", "wipedAt"], "dynamodb:Select": "SPECIFIC_ATTRIBUTES"}
            self.assertEqual(ask("GetItem", "l_x", **named), "NoGrant")
            for given in ({}, {"dynamodb:Select": "ALL_ATTRIBUTES"}, {"dynamodb:Attributes": ["id"], "dynamodb:Select": "ALL_ATTRIBUTES"}, {**named, "dynamodb:Attributes": ["id", "lock"]}):
                self.assertEqual(ask("GetItem", "l_x", **given), "Deny", given)
            self.assertEqual(ask("PutItem", "l_x"), "Deny")
            self.assertEqual(decide(policy, READER, "dynamodb:GetItem", resource=table), "Deny")  # the reading role gets no whole row now either
            for action in ("Scan", "DeleteItem", "UpdateItem"):
                self.assertEqual(decide(policy, self.RESTORER, f"dynamodb:{action}", resource=table), "Deny")
        self.assertEqual(decide(self.on["bucket"], self.RESTORER, "s3:GetObjectVersion", resource=OBJECTS[0], extra=copies.TLS), "NoGrant")

    def test_before_and_after_the_try_it_is_refused(self):
        self.assertEqual(self.key(self.off, "seal", self.RESTORER, "kms:Decrypt", **self.OAEP), "Deny")
        self.assertEqual(self.key(self.off, "wrap", self.RESTORER, "kms:Encrypt", context=ROOT_KEY), "Deny")
        self.assertEqual(decide(self.off["tables"][0], self.RESTORER, "dynamodb:PutItem", resource=TABLES[0]), "Deny")
        self.assertEqual(decide(self.off["bucket"], self.RESTORER, "s3:GetObjectVersion", resource=OBJECTS[0], extra=copies.TLS), "Deny")

    def test_nobody_else_comes_in_with_it(self):
        for who in [w for w in (*EVERYONE, self.TASK) if w not in (*MINE, ADMIN)]:
            self.assertEqual(self.key(self.on, "seal", who, "kms:Decrypt", **self.OAEP), "Deny", who)
            self.assertEqual(self.key(self.on, "wrap", who, "kms:Decrypt", context=ROOT_KEY), "Deny", who)
            self.assertEqual(decide(self.on["tables"][1], who, "dynamodb:PutItem", resource=TABLES[1]), "Deny", who)
            self.assertEqual(decide(self.on["bucket"], who, "s3:GetObject", resource=OBJECTS[0], extra=copies.TLS), "Deny", who)
            self.assertEqual(self.on["roles"], self.off["roles"])

    def test_the_records_are_the_tasks_and_each_is_written_once(self):
        record, new = f"{self.RECORDS}/restore-reports/r_1/opening", {**copies.TLS, **copies.NEW}
        self.assertEqual(decide(self.on["records"], self.TASK, "s3:PutObject", resource=record, extra=new), "NoGrant")
        self.assertEqual(decide(self.on["records"], self.TASK, "s3:PutObject", resource=record, extra=copies.TLS), "Deny")
        self.assertEqual(decide(self.on["records"], self.TASK, "s3:DeleteObjectVersion", resource=record, extra=new), "Deny")
        for who in [w for w in (*EVERYONE, self.RESTORER) if w != ADMIN]:
            for action in ("s3:GetObject", "s3:PutObject"):
                self.assertEqual(decide(self.on["records"], who, action, resource=record, extra=new), "Deny", who)
        self.assertEqual(decide(self.on["records"], ADMIN, "s3:DeleteObjectVersion", resource=record, extra=new), "NoGrant")  # it goes with the rest


def self_account():
    """A key's policy lets the account in and asks for the role by its name, so a request is tried as the account's with that name."""
    return f"arn:aws:iam::{ACCOUNT}:root"


class WiringTests(unittest.TestCase):
    def test_it_is_off_and_the_region_rule_takes_one_more_table_by_its_name(self):
        text, account = (ROOT / "family-rehearsal.tf").read_text(), (ROOT / "family-account.tf").read_text()
        self.assertRegex(text, r'variable "family_rehearsal" \{\n\s+type .*\n\s+default\s+= null\n')
        self.assertIn('family_rehearsal_tables = var.family_rehearsal == null ? [] : ["family-stage-rehearsal-key-locks"]', text)
        self.assertIn('names = concat(["family-stage-key-locks"], local.family_rehearsal_tables)', account)
        self.assertEqual(len(re.findall(r'for_each\s+= (?:local\.family_rehearsal_there|module\.family_rehearsal|\{ for k, v in local\.family_rehearsal_there : k => v if v\.aws != "none" \})\n', text)),
                         len(re.findall(r'^(?:resource|module) "', text, re.M)))
        self.assertIn('values = [format("user:Purpose$%s", "family-stage-rehearsal")]', text)

    def test_it_is_there_for_four_weeks_at_most(self):
        text = (ROOT / "family-rehearsal.tf").read_text()
        variable = re.search(r'^variable "family_rehearsal" \{\n.*?^\}\n', text, re.M | re.S)[0]
        for value, good in ((None, True), ({"from": "2026-12-29", "until": "2027-01-26"}, True), ({"from": "2026-12-29", "until": "2027-01-27"}, False), ({"from": "2026-12-29", "until": "2026-12-29"}, False),
                            ({"from": "2026-12-29", "until": "never"}, False), ({"from": "2026-12-29", "until": "2027-02-30"}, False), ({"from": "2026-12-29", "until": "2027-01-26", "aws": "some"}, False),
                            ({"from": "2026-12-29", "until": "2027-01-26", "aws": "no-sign-in"}, True)):
            with tempfile.TemporaryDirectory(prefix="family-rehearsal-test-") as tmp:
                Path(tmp, "main.tf").write_text(variable)
                ran = subprocess.run(["terraform", "plan", "-no-color", "-input=false", "-refresh=false"], capture_output=True, text=True, cwd=tmp, timeout=60,
                                     env={**os.environ, "TF_VAR_family_rehearsal": json.dumps(value) if value else "null"})
                self.assertEqual(ran.returncode == 0, good, (value, ran.stderr))


class ReminderTests(unittest.TestCase):
    ISSUER = json.dumps({"issuer": f"https://{HOST}/aws-federation"}).encode()

    def run_on(self, day, aws, answer):
        sent = []

        def asked(host):
            self.assertEqual(host, HOST)
            if isinstance(answer, Exception):
                raise answer
            return answer
        with mock.patch.dict(os.environ, {"UNTIL": "2027-01-26", "AWS_SIDE": aws, "HOST": HOST, "TOPIC": "arn:made-up"}), mock.patch("builtins.print"):
            reminder.handler({}, None, datetime.fromisoformat(day).replace(tzinfo=timezone.utc), asked, lambda **said: sent.append(said))
        self.assertLessEqual(len(sent), 1)
        return sent[0]["Message"] if sent else None

    THERE, GONE = (200, "", ISSUER), (302, f"https://example.cloudflareaccess.com/cdn-cgi/access/login/{HOST}?kid=x", b"")

    def test_it_says_nothing_before_the_day_and_something_each_day_from_then_on(self):
        self.assertIsNone(self.run_on("2027-01-25T23:59", "all", self.THERE))
        self.assertIn("gone today", self.run_on("2027-01-26T00:00", "all", self.THERE))
        self.assertIn("on January 26, 1 day ago", self.run_on("2027-01-27T17:00", "all", self.THERE))
        self.assertIn("on January 26, 9 days ago", self.run_on("2027-02-04T17:00", "all", self.THERE))

    def test_it_names_what_is_left_and_stops_once_nothing_is(self):
        both = self.run_on("2027-01-27T17:00", "all", self.THERE)
        self.assertIn(f"its directory, at {HOST}; at AWS all of it", both)
        self.assertNotIn("directory", self.run_on("2027-01-27T17:00", "no-sign-in", self.GONE).split("Still there")[1])
        self.assertIn("its sign-in is gone", self.run_on("2027-01-27T17:00", "no-sign-in", self.GONE))
        self.assertNotIn("AWS the", self.run_on("2027-01-27T17:00", "none", self.THERE))
        self.assertIsNone(self.run_on("2027-01-27T17:00", "none", self.GONE))

    def test_an_unclear_answer_never_counts_as_gone(self):
        for answer in (OSError("no network"), TimeoutError(), (200, "", b"not json"), (200, "", b"[]"), (200, "", b'{"issuer": "https://other.example.com/aws-federation"}'), (404, "", b""), (502, "", b""),
                       (302, "https://elsewhere.example.com/", b""), (302, "https://example.cloudflareaccess.com/cdn-cgi/access/login/other.example.com", b"")):
            self.assertIn("gave no clear answer", self.run_on("2027-01-27T17:00", "none", answer) or "nothing was said", answer)

    def test_when_it_costs_too_much_the_owner_is_told_what_to_do(self):
        for said, amount in (("...\nBudgeted Amount: $10.00\nAlert Type: ACTUAL\nAlert Threshold: > $5.00\nACTUAL Amount: $5.07\n", "more than $5 this"), ("Alert Threshold: > $10.00", "more than $10 this"), ("another text", "more than planned this"), ("", "more than planned this")):
            sent = []
            with mock.patch.dict(os.environ, {"TOPIC": "arn:made-up"}):
                reminder.handler({"Records": [{"Sns": {"Message": said}}]}, None, publish=lambda **asked: sent.append(asked))
            self.assertIn(amount, sent[0]["Message"])
            self.assertIn("Answer us \"take it down\"", sent[0]["Message"])

    def test_a_message_that_cannot_be_sent_fails_the_run(self):
        def no(**_):
            raise RuntimeError("no")
        with mock.patch.dict(os.environ, {"UNTIL": "2027-01-26", "AWS_SIDE": "all", "HOST": HOST, "TOPIC": "arn:made-up"}), mock.patch("builtins.print"):
            self.assertRaises(RuntimeError, reminder.handler, {}, None, datetime(2027, 1, 27, tzinfo=timezone.utc), lambda _host: self.THERE, no)


class Refusal(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class Account:
    """A stand-in for the account, whose simulator goes by the rendered role policies."""

    def __init__(self, roles, also=()):
        self.roles, self.also = {f"arn:aws:iam::{ACCOUNT}:role/family-stage-rehearsal-{name}": policy for name, policy in roles.items()}, also
        self.keys = {"wrap": KEYS["wrap"], "find": KEYS["find"], "seal": KEYS["seal"], "stage": STAGE_KEYS[0]}
        self.region, self.lets_in, self.second = None, (), Refusal("AccessDeniedException")

    def __call__(self, name, region):
        self.region = region
        return self

    def get_paginator(self, call):
        return mock.Mock(paginate=lambda **asked: [getattr(self, call)(**asked)])

    def list_tables(self):
        return {"TableNames": ["family-stage-key-locks", "family-stage-rehearsal-key-locks"]}

    def describe_table(self, TableName):
        return {"Table": {"TableArn": f"arn:aws:dynamodb:{self.region}:{ACCOUNT}:table/{TableName}"}}

    def answer(self, arn):
        if arn in self.lets_in:
            raise Refusal("DryRunOperationException")
        raise Refusal("AccessDeniedException")

    def get_item(self, TableName, Key):
        if f"arn:aws:dynamodb:{self.region}:{ACCOUNT}:table/{TableName}" in self.lets_in:
            return {}
        raise Refusal("AccessDeniedException")

    def encrypt(self, KeyId, Plaintext, DryRun, **how):
        assert DryRun is True and how in ({"EncryptionAlgorithm": "RSAES_OAEP_SHA_256"}, {"EncryptionContext": ROOT_KEY})
        self.answer(KeyId)

    def generate_mac(self, KeyId, Message, MacAlgorithm, DryRun):
        assert DryRun is True
        self.answer(KeyId)

    def list_aliases(self):
        if self.region == "us-west-2":
            raise self.second
        return {"Aliases": [{"AliasName": f"alias/family-stage-{'key-broker' if name == 'stage' else 'rehearsal-' + name}", "TargetKeyId": arn} for name, arn in self.keys.items()] + [{"AliasName": "alias/aws/s3"}]}

    def list_keys(self):
        return {"Keys": [{"KeyId": arn, "KeyArn": arn} for arn in self.keys.values()]}

    def list_buckets(self):
        return {"Buckets": [{"Name": one.rsplit(":", 1)[1]} for one in (BUCKET, copies.BUCKET)]}

    def list_roles(self):
        return {"Roles": [{"Arn": arn, "RoleName": arn.rsplit("/", 1)[1]} for arn in (*self.roles, copies.LOCKS, DEPLOYS)]}

    def simulate_principal_policy(self, PolicySourceArn, ActionNames, ResourceArns, ContextEntries):
        extra = {one["ContextKeyName"]: one["ContextKeyValues"] if one["ContextKeyType"] == "stringList" else one["ContextKeyValues"][0] for one in ContextEntries}
        said = [decide(self.roles[PolicySourceArn], PolicySourceArn, action, resource=ResourceArns[0], extra=extra) == "Allow" or (action, ResourceArns[0]) in self.also for action in ActionNames]
        return {"EvaluationResults": [{"EvalActionName": action, "EvalDecision": "allowed" if yes else "implicitDeny"} for action, yes in zip(ActionNames, said)]}


class ReaderAtAwsTests(unittest.TestCase):
    """The second look: a stand-in for the two tables that goes by their rendered policies."""

    def look(self, change=lambda policy: policy, **also):
        check, tables = load("family-rehearsal-check").check_reader, dict(zip(("us-west-1", "us-west-2"), render()["tables"]))

        def client(name, region):
            def get_item(TableName, Key, ProjectionExpression=None, ExpressionAttributeNames=None):
                named = [ExpressionAttributeNames[one] for one in ProjectionExpression.split(", ")] if ProjectionExpression else ["id"]
                extra = {"dynamodb:Attributes": named, "dynamodb:Select": "SPECIFIC_ATTRIBUTES" if ProjectionExpression else "ALL_ATTRIBUTES", **also}
                if decide(change(tables[region]), READER, "dynamodb:GetItem", resource=f"arn:aws:dynamodb:{region}:{ACCOUNT}:table/{TableName}", extra=extra) == "Deny":
                    raise Refusal("AccessDeniedException")
                return {}
            return mock.Mock(get_item=get_item)
        return check(client)

    def without(self, sid):
        return lambda policy: {"Statement": [one for one in policy["Statement"] if one["Sid"] != sid]}

    def test_the_tables_as_written_pass(self):
        self.assertEqual(self.look(), [])

    def test_a_table_that_gives_out_a_whole_row_or_the_lock_is_found(self):
        self.assertEqual(self.look(self.without("AReaderAsksForNoWholeRow")), [f"{region}, asked for a whole row: answered" for region in ("us-west-1", "us-west-2")])
        self.assertEqual(len(self.look(self.without("AndNeverTheLock"))), 4)

    def test_a_table_that_refuses_the_reader_everything_is_found(self):
        self.assertEqual(self.look(**{"dynamodb:Select": "something else"}), [f"{region}, asked for whether a row is there and was wiped: refused" for region in ("us-west-1", "us-west-2")])


class SimulatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.check, cls.roles = staticmethod(load("family-rehearsal-check").check), render()["roles"]

    def test_the_roles_as_written_pass(self):
        self.assertEqual(self.check(Account(self.roles)), [])

    def test_one_right_too_many_is_found(self):
        for action, resource in (("dynamodb:GetItem", locks.TABLES[1]), ("kms:Decrypt", STAGE_KEYS[0]), ("s3:PutObject", f"{copies.BUCKET}/copies/x"), ("sts:AssumeRole", DEPLOYS), ("secretsmanager:GetSecretValue", "*")):
            found = self.check(Account(self.roles, also={(action, resource)}))
            self.assertEqual(len(found), 3, found)  # the stand-in gives it to each of the three roles
            self.assertTrue(all(action in line and resource in line for line in found))

    def test_a_table_or_key_that_lets_in_the_role_this_looks_with_is_found(self):
        for arn in (*TABLES, *KEYS.values()):
            account = Account(self.roles)
            account.lets_in = (arn,)
            found, = self.check(account)
            self.assertIn(arn, found)

    def test_a_second_region_that_does_not_answer_for_another_reason_stops_it(self):
        account = Account(self.roles)
        account.second = Refusal("ThrottlingException")
        self.assertRaises(Refusal, self.check, account)

    def test_the_records_of_a_try_are_not_theirs(self):
        account, records = Account(self.roles), f"family-stage-rehearsal-records-{ACCOUNT}"
        account.list_buckets = lambda: {"Buckets": [{"Name": one} for one in (BUCKET.rsplit(":", 1)[1], copies.BUCKET.rsplit(":", 1)[1], records)]}
        self.assertEqual(self.check(account), [])
        account.also = {("s3:PutObject", f"arn:aws:s3:::{records}/x")}
        self.assertEqual(len([one for one in self.check(account) if records in one]), 3)

    def test_a_simulator_that_refuses_everything_proves_nothing(self):
        nothing = {name: {"Statement": []} for name in self.roles}
        self.assertEqual(len(self.check(Account(nothing))), 3)

    def test_a_role_that_could_send_the_directorys_mail_is_found(self):
        found, = self.check(Account({**self.roles, "no-mail": {"Statement": []}}))
        self.assertIn("no-mail", found)

    def test_what_is_not_there_was_not_tried(self):
        self.assertIn("roles are", self.check(Account({}))[0])
        account = Account(self.roles)
        account.list_buckets = lambda: {"Buckets": [{"Name": BUCKET.rsplit(":", 1)[1]}]}
        self.assertIn("buckets weren't found", self.check(account)[0])


if __name__ == "__main__":
    unittest.main(buffer=True)
