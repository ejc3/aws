#!/usr/bin/env python3
"""scripts/family-watch-accounts.py and family-watch-accounts.tf: what is done inside Family's production and backup accounts
reaches the owner in plain sentences, few of them, and no copy of Family's mail can be turned on.

Offline: AWS is a stand-in, and the two organization policies are rendered with Terraform's console (no providers, no
credentials) and decided with the evaluator of test-family-key-broker.py. That real records arrive is checked after an apply
(AGENTS.md, "Family's protections are watched").

Run from the repo root:  python3 -S -B scripts/test-family-watch-accounts.py
"""
import gzip
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import resource
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from types import SimpleNamespace
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
MGMT, PROD, BACK, STRANGE, STAGE = "100000000001", "222222222222", "333333333333", "999999999999", "444444444444"
RECOVERY = f"arn:aws:kms:us-west-1:{STAGE}:key/01234567-89ab-4cde-8123-456789abcdef"
RESTORE = "family-stage-key-copies-restore"
BOOT = "FamilyAccountBootstrapRole"
JUMP = "AROAEXAMPLEJUMPBOX"
os.environ.update(
    SNS_TOPIC_ARN="arn:example:topic", ANNOUNCED_PARAMETER="/example/announced", 
    ACCOUNTS=json.dumps({PROD: "production", BACK: "backup", STAGE: "staging"}), NARROW=json.dumps(["staging"]),
    KEY_COPIES=json.dumps({"staging": {"key": RECOVERY, "roles": {"restore": RESTORE, "operator": "family-stage-recovery-operator", "key_end": "family-stage-recovery-key-end", "mend": "family-stage-owner-mend"}, "prefixes": ["family-stage-key-copies", "family-stage-recovery"],
        "callers": {"family-stage-recovery-approver": ["family-stage-recovery-operator"], "family-stage-recovery-handout": ["family-stage-restore-keys"]},
        "tables": ["family-stage-recovery-approver", "family-stage-recovery-handout", "family-stage-recovery-check"],
        "look": {"roles": ["family-stage-recovery-check", "family-stage-recovery-handout"], "log": "/aws/lambda/family-stage-recovery-handout", "days": 365}}}),
    APPLIERS=json.dumps({"production": [BOOT, "family-prod-terraform"], "backup": [BOOT, "family-backup-terraform"],
                         "staging": ["OrganizationAccountAccessRole"]}),
    JUMPBOX_ID=JUMP, JUMPBOXES=json.dumps(["i-primary", "i-second"]), TABLE="example-table", HEARTBEAT="example-heartbeat",
    MAIL_READERS=json.dumps({"production": "arn:example:prod-reader", "staging": "arn:example:staging-reader"}), MAIL_REGION="us-west-1")


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


watch = load("family_watch", "family-watch.py")  # the name it has in the zip
acc = load("family_watch_accounts", "family-watch-accounts.py")
policy = load("family_key_broker_test", "test-family-key-broker.py")
TF = (ROOT / "family-watch-accounts.tf").read_text()

NOW = [watch.when("2026-12-28T20:06:00Z")]
acc.now = lambda: NOW[0]


def clock_at(text):
    NOW[0] = watch.when(f"2026-12-28T{text}Z")


def later(minutes):
    NOW[0] += acc.datetime.timedelta(minutes=minutes)


class Failed(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class ReadTimeoutError(Exception):
    """What boto3 raises when a call was taken and not answered."""


class Aws:
    """Every client in one. `files` is the trail bucket, `table` the DynamoDB table, `sent` what reached the owner."""

    def __init__(self, announced=(), broken=(), sets=None, archives=(), closed=()):
        self.files, self.table, self.sent, self.metrics, self.calls = {}, {}, [], [], []
        self.page, self.left = 1024 * 1024, 0  # a query's page in bytes; how many batches leave one item undone
        self.destinations, self.receiving, self.active, self.manager = {}, {}, None, {}
        self.history, self.broken = list(announced), set(broken)  # names of services and of calls
        self.sets, self.archives, self.closed, self.assumed, self.made = sets or {}, list(archives), closed, [], []
        self.shape, self.asked_history, self.addresses = {"ArchivingOptions": None}, 0, {}

    def __call__(self, service, region=None, **keys):
        self.works(service)
        self.made.append((service, region, keys.get("aws_access_key_id")))
        return self

    def works(self, call):
        self.calls.append(call)
        if call in self.broken:
            raise Failed("ServiceUnavailable")

    # S3, SNS, SSM, CloudWatch
    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.files[Key])}

    def publish(self, **kw):
        self.works("publish")
        self.sent.append(kw)

    def get_topic_attributes(self, TopicArn):
        return {}

    def get_parameter_history(self, Name, MaxResults):
        return {}

    def get_paginator(self, name):
        return self

    def paginate(self, Name):
        self.asked_history += 1
        return [{"Parameters": [v]} for v in self.history]

    def put_metric_data(self, Namespace, MetricData):
        self.metrics += [(Namespace, m["MetricName"], tuple(d["Value"] for d in m.get("Dimensions", [])), m.get("Timestamp")) for m in MetricData]

    # DynamoDB
    def get_item(self, TableName, Key, ConsistentRead):
        self.works("get_item")
        found = self.table.get(Key["id"]["S"])
        return {"Item": found} if found else {}

    def put_item(self, TableName, Item, ConditionExpression=None):
        self.works("put_item")
        assert ConditionExpression in (None, "attribute_not_exists(id)") and len(json.dumps(Item)) < 400 * 1024
        if ConditionExpression and Item["id"]["S"] in self.table:
            raise Failed("ConditionalCheckFailedException")
        self.table[Item["id"]["S"]] = Item

    def batch_write_item(self, RequestItems):
        self.works("batch_write_item")
        ((table, requests),) = RequestItems.items()
        assert 0 < len(requests) <= 25
        left, requests = (requests[-1:], requests[:-1]) if self.left > 0 else ([], requests)
        self.left -= bool(left)
        for one in requests:
            self.table[one["PutRequest"]["Item"]["id"]["S"]] = one["PutRequest"]["Item"]
        return {"UnprocessedItems": {table: left} if left else {}}

    def query(self, TableName, IndexName, KeyConditionExpression, ExpressionAttributeValues, ExclusiveStartKey=0):
        self.works("query")
        assert (IndexName, KeyConditionExpression) == ("untold", "untold = :account")
        found = [item for item in self.table.values() if item.get("untold") == ExpressionAttributeValues[":account"]]
        size, end = 0, ExclusiveStartKey
        while end < len(found) and size < self.page:
            size, end = size + len(json.dumps(found[end])), end + 1
        return {"Items": found[ExclusiveStartKey:end], **({"LastEvaluatedKey": end} if end < len(found) else {})}

    # the daily look
    def assume_role(self, RoleArn, RoleSessionName):
        if RoleArn in self.closed:
            raise RuntimeError("AccessDenied")
        self.assumed.append(RoleArn)
        return {"Credentials": {"AccessKeyId": RoleArn, "SecretAccessKey": "example", "SessionToken": "example"}}

    @property
    def meta(self):
        shape = SimpleNamespace(output_shape=SimpleNamespace(members=self.shape))
        return SimpleNamespace(service_model=SimpleNamespace(operation_model=lambda _name: shape))

    def account_now(self):
        return "production" if "prod" in self.assumed[-1] else "staging"

    def list_configuration_sets(self, NextToken=None):
        names = sorted(self.sets.get(self.account_now(), {}))
        return {"ConfigurationSets": names[:1], "NextToken": "n"} if len(names) > 1 and not NextToken else \
            {"ConfigurationSets": names[1:] if NextToken else names}

    def get_configuration_set(self, ConfigurationSetName):
        arn = self.sets[self.account_now()][ConfigurationSetName]
        return {"ArchivingOptions": {"ArchiveArn": arn}} if arn else {}

    def get_configuration_set_event_destinations(self, ConfigurationSetName):
        return {"EventDestinations": self.destinations.get(ConfigurationSetName, [])}

    def list_identities(self, NextToken=None):
        names = sorted(self.addresses.get(self.account_now(), {}))
        return {"Identities": names[:1], "NextToken": "n"} if len(names) > 1 and not NextToken else {"Identities": names[1:] if NextToken else names}

    def get_identity_notification_attributes(self, Identities):
        return {"NotificationAttributes": {name: self.addresses[self.account_now()][name] for name in Identities}}

    def list_archives(self, NextToken=None):
        return {"Archives": [a for where, a in self.archives if where == self.account_now()]}

    def describe_active_receipt_rule_set(self):
        return {"Metadata": {"Name": self.active}} if self.active else {}

    def list_receipt_rule_sets(self, NextToken=None):
        return {"RuleSets": [{"Name": n} for n in self.receiving.get(self.account_now(), [])]}

    def held(self, kind, field):
        return {kind: [{field: n} for n in self.manager.get((self.account_now(), kind), [])]}

    def list_rule_sets(self, NextToken=None):
        return self.held("RuleSets", "RuleSetName")

    def list_relays(self, NextToken=None):
        return self.held("Relays", "RelayName")

    def list_ingress_points(self, NextToken=None):
        return self.held("IngressPoints", "IngressPointName")


def role(name, account=PROD, session="example-session"):
    return {"type": "AssumedRole", "principalId": f"AROAEXAMPLE:{session}",
            "sessionContext": {"sessionIssuer": {"type": "Role", "userName": name, "accountId": account,
                                                 "arn": f"arn:aws:iam::{account}:role/{name}"}}}


KEY = "ASIAEXAMPLEJUMPBOXSESSION"  # the access key id of a session the jumpbox took
APPLY = {**role(BOOT), "accessKeyId": KEY}
STRANGER = role("example-stranger")
ROOT_USER = {"type": "Root", "principalId": PROD, "accountId": PROD}
SERVICE = {"type": "AWSService", "invokedBy": "example.amazonaws.com"}
SECRET_ROLE = "AWSReservedSSO_AdministratorAccess_0"


def caller(unique=JUMP, session="i-primary"):
    return {"type": "AWSAccount", "principalId": f"{unique}:{session}", "accountId": MGMT}


def record(name, source="iam", identity=STRANGER, eid="e-1", at="20:05:00", asked=..., **more):
    asked = {"roleName": "example-role"} if asked is ... else asked
    return {"eventName": name, "eventSource": f"{source}.amazonaws.com", "userIdentity": identity, "eventID": eid,
            "eventTime": f"2026-12-28T{at}Z", "requestParameters": asked, "readOnly": False, "eventType": "AwsApiCall", **more}


def assume(target="family-prod-terraform", identity=None, key=KEY, **more):
    asked = {"roleArn": f"arn:aws:iam::{PROD}:role/{target}", "roleSessionName": "example"}
    made = {"credentials": {"accessKeyId": key, "expiration": "example", "sessionToken": "example-session-token"}}
    return record("AssumeRole", "sts", identity or caller(), asked=asked,
                  **{"readOnly": True, "eid": f"assume-{key[-3:]}", "responseElements": made, **more})


def change(n, at="20:05:00", key=KEY, who=None, name="PutRolePolicy", **more):
    """What an applying role changes, in the session with this access key."""
    who = who or {**role(BOOT), **({"accessKeyId": key} if key else {})}
    return record(name, identity=who, eid=f"e-{n}", at=at, asked={"roleName": f"role-{n}"}, **more)


def refused(n, name="DeleteRole", target="example-role", **more):
    return record(name, eid=f"r-{n}", asked={"roleName": target}, errorCode="AccessDenied", **more)


def sign_in(name, result, who=ROOT_USER, **more):
    return record(name, "signin", who, asked=None, eventType="AwsConsoleSignIn", responseElements={name: result}, **more)


def named(aws, records, account=PROD, n=1, body=None):
    """The trail writes a file, and this is how S3 names it."""
    key = f"cloudtrail/AWSLogs/o-example/{account}/CloudTrail/us-east-1/2026/12/28/{account}_{n}=a.json.gz"
    aws.files[key] = body if body is not None else gzip.compress(json.dumps({"Records": records}).encode())
    return {"s3": {"bucket": {"name": "example-bucket"}, "object": {"key": quote(key)}}}


def arrive(aws, *records, **more):
    event = {"Records": [named(aws, list(records), **more)]}
    acc.reader(event, make=aws)
    return event


def send(aws):
    """A run of the sender: whether it worked."""
    try:
        acc.sender({}, make=aws)
    except RuntimeError:
        return False
    return True


def runs(aws, minutes):
    """The sender's runs of so many minutes: after how many minutes each message went."""
    went = []
    for minute in range(0, minutes + 1, 5):
        before = len(aws.sent)
        send(aws)
        went += [minute] * (len(aws.sent) - before)
        if minute < minutes:
            later(5)
    return went


def announcement(start="20:00:00", end="20:30:00", what="the new role for backups, #1"):
    value = {"what": what, "from": f"2026-12-28T{start}Z", "until": f"2026-12-28T{end}Z"}
    return {"Version": 1, "Value": json.dumps(value), "LastModifiedDate": watch.when(value["from"])}


def texts(aws):
    return [m["Message"] for m in aws.sent]


def rows(aws):
    return [json.loads(item["row"]["S"]) for name, item in aws.table.items() if not name.startswith(("session#", "sends#"))]


class Base(unittest.TestCase):
    def setUp(self):
        clock_at("20:06:00")
        self.paused = []
        patch = mock.patch.object(acc.time, "sleep", self.paused.append)
        patch.start()
        self.addCleanup(patch.stop)

    def one(self, aws):
        (message,) = aws.sent
        self.assertLessEqual(len(message["Subject"]), 99)
        self.assertTrue(message["Subject"].isascii())
        return message["Subject"], message["Message"]

    def told(self, *records, account=PROD, **aws):
        """What the next run says of these."""
        aws = Aws(**aws)
        arrive(aws, *records, account=account)
        self.assertTrue(send(aws))
        return texts(aws)


class Words(Base):
    """Which records are told, and how each reads."""

    def test_a_stranger_s_change(self):
        aws = Aws()
        arrive(aws, record("UpdateAssumeRolePolicy"))
        send(aws)
        subject, text = self.one(aws)
        self.assertEqual(subject, "Family: something done in production. Nobody announced this")
        self.assertEqual(text, "In Family's production account, Monday 28 December at 12:05 Pacific time:\n"
                         '- Somebody using "example-stranger" changed who may take on the role "example-role"\n\n'
                         "NOBODY ANNOUNCED THIS. If you don't know why it happened, have it looked into now.\n\n"
                         "For whoever looks into it, the first of these: UpdateAssumeRolePolicy (iam.amazonaws.com) e-1.")
        (text,) = self.told(record("UpdateAssumeRolePolicy"), account=BACK, announced=[announcement()])
        self.assertIn("In Family's backup account", text)
        self.assertNotIn("Expected", text)
        self.assertIn("Something else was announced for that time: the new role for backups", text)

    def test_every_call_in_the_list_has_words(self):
        for service, calls in acc.WORDS.items():
            for name in calls:
                for error in ({}, {"errorCode": "AccessDenied"}):
                    (text,) = self.told(record(name, service, **error))
                    self.assertNotIn("made the call", text, name)
                    self.assertNotIn("into words", text, name)
                    if error:
                        self.assertIn(f"tried to {calls[name][0]} ", text, name)

    def test_a_persons_address_is_not_named(self):
        address, unnamed = "ann.example@example.com", "(an email address, not named here)"
        refused = {"errorCode": "AccessDenied", "errorMessage": "with an explicit deny in a service control policy"}
        for name, asked, more in (
            ("CreateEmailIdentity", {"emailIdentity": address}, {}),
            ("DeleteEmailIdentity", {"emailIdentity": address}, {}),
            ("VerifyEmailIdentity", {"emailAddress": address}, {}),
            ("PutEmailIdentityFeedbackAttributes", {"emailIdentity": address}, {}),
            ("CreateEmailIdentity", {"emailIdentity": address}, refused),
            ("DeleteEmailIdentity", {}, {**refused, "errorMessage": f"ses:DeleteEmailIdentity on resource: arn:aws:ses:us-west-1:1:identity/{address}"}),
        ):
            row = acc.describe(record(name, "ses", asked=asked, **more), PROD,
                                    {"error": bool(more), "refused": bool(more), "apply": False})
            self.assertNotIn(address, json.dumps(row), name)
            self.assertIn(unnamed, row["what"] + json.dumps(row["targets"]), name)

    def test_what_the_common_ones_say(self):
        for name, source, asked, words in (
            ("PutRolePolicy", "iam", {"roleName": "r"}, 'changed what the role "r" may do'),
            ("CreateRole", "iam", {"roleName": "r"}, 'made a new role "r"'),
            ("DeleteRole", "iam", {"roleName": "r"}, 'deleted the role "r"'),
            ("CreateAccessKey", "iam", {"userName": "u"}, 'made a new access key, a way to sign in, for the user "u"'),
            ("CreatePolicyVersion", "iam", {"policyArn": "arn:aws:iam::1:policy/p"}, 'changed the set of rights "p"'),
            ("CreateEmailIdentity", "ses", {"emailIdentity": "mail.example.com"}, 'added the sending address "mail.example.com"'),
            ("PutConfigurationSetArchivingOptions", "ses", {}, "changed whether COPIES of sent mail are kept"),
            ("StopLogging", "cloudtrail", {}, "STOPPED AWS's record of what is done"),
            ("LeaveOrganization", "organizations", None, "TOOK Family's production account OUT of the organization"),
            ("CloseAccount", "organizations", None, "CLOSED Family's production account"),
            ("PutSomethingNew", "ses", {}, 'made the call "PutSomethingNew" (ses)'),
            ("CreateArchive", "mailmanager", {}, "made a place to KEEP COPIES of mail"),
        ):
            with self.subTest(name):
                (text,) = self.told(record(name, source, asked=asked))
                self.assertIn(words, text)

    def test_the_end_or_a_change_of_any_key_and_bucket_is_told_and_its_use_never(self):
        key = f"arn:aws:kms:us-west-2:{BACK}:key/mrk-0123456789abcdef0123456789abcdef"
        self.assertNotIn("mrk-0123456789", json.dumps(acc.KEY_COPIES))
        for account, where in ((PROD, "production"), (BACK, "backup")):
            for name, words in (("ScheduleKeyDeletion", "ASKED FOR the end of the encryption key"), ("DisableKey", "SWITCHED OFF the encryption key"), ("PutKeyPolicy", "CHANGED who may use the encryption key"),
                                ("CreateGrant", "LENT somebody the encryption key"), ("RevokeGrant", "changed whom an encryption key is lent to")):
                (text,) = self.told(record(name, "kms", asked={"keyId": key}), account=account)
                self.assertIn(words, text)
                self.assertTrue(name == "RevokeGrant" or '"mrk-0123456789abcdef0123456789abcdef"' in text, text)
                (text,) = self.told(record(name, "kms", asked=None, errorCode="AccessDenied", errorMessage=f"not authorized to perform: kms:{name} on resource: {key} with an explicit deny"), account=account)
                self.assertIn("AWS refused it", text)
            for name, words in (("PutBucketPolicy", "CHANGED who may use the bucket"), ("DeleteBucketPolicy", "TOOK away the rule on who may use the bucket"), ("PutBucketObjectLockConfiguration", "CHANGED how long new files in the bucket"),
                                ("PutBucketLifecycle", "CHANGED when files in the bucket"), ("DeleteBucketLifecycle", "CHANGED when files in the bucket"), ("PutBucketVersioning", "keeps older versions"),
                                ("PutBucketReplication", "copied elsewhere"), ("DeleteBucketPublicAccessBlock", "opened to everybody"), ("DeleteBucket", "DELETED the bucket")):
                (text,) = self.told(record(name, "s3", asked={"bucketName": "example-dumps"}), account=account)
                self.assertIn(words, text)
                self.assertIn('"example-dumps"', text)
            (text,) = self.told(record("DeleteAccountPublicAccessBlock", "s3", asked={}), account=account)
            self.assertIn(f"whether buckets of Family's {where} account can be opened to everybody", text)
            # uses, looks and what AWS does by itself
            for name, source in (("Decrypt", "kms"), ("GenerateDataKey", "kms"), ("Encrypt", "kms"), ("GenerateMac", "kms"), ("GetKeyPolicy", "kms"), ("RotateKey", "kms"), ("TagResource", "kms"),
                                 ("GetBucketPolicy", "s3"), ("PutObject", "s3"), ("DeleteObject", "s3"), ("PutBucketTagging", "s3")):
                for marked in (True, False):
                    self.assertEqual(self.told(record(name, source, asked={"keyId": key, "bucketName": "example-dumps"}, readOnly=marked), account=account), [], name)
            self.assertEqual(self.told(record("CreateGrant", "kms", {"type": "AWSService", "invokedBy": "rds.amazonaws.com"}, asked={"keyId": key}), account=account), [])

    def test_the_end_of_a_key_is_told_at_once_and_never_as_expected(self):
        key = {"keyId": "mrk-0123456789abcdef0123456789abcdef"}
        boot = {**role(BOOT), "accessKeyId": KEY}
        for name, grave in (("ScheduleKeyDeletion", True), ("DisableKey", True), ("PutKeyPolicy", False)):
            aws = Aws(announced=[announcement()])
            arrive(aws, assume(BOOT), record(name, "kms", boot, asked=key))
            for _ in range(12):
                send(aws)
                later(5)
            text = "\n".join(texts(aws) + [m["Subject"] for m in aws.sent])
            self.assertEqual("Expected" not in text, grave, (name, text))
            clock_at("20:06:00")

    def test_what_is_done_to_a_table_with_the_locks_is_told_and_a_lock_in_it_never(self):
        """A deleted household stays deleted because nobody can put such a table back."""
        table = f"arn:aws:dynamodb:us-west-2:{PROD}:table/family-prod-key-locks"
        for name, asked, words in (("PutResourcePolicy", {"resourceArn": table}, "CHANGED who may use a table with the locks"), ("DeleteResourcePolicy", {"resourceArn": table}, "TOOK away the rule on who may use"),
                                   ("UpdateContinuousBackups", {"tableName": "family-prod-key-locks"}, "CHANGED whether a table with the locks"), ("CreateBackup", {"tableName": table}, "COPIED a table with the locks"),
                                   ("RestoreTableToPointInTime", {"sourceTableName": "family-prod-key-locks", "targetTableName": "x"}, "back to an earlier state"),
                                   ("RestoreTableFromBackup", {"targetTableName": "example", "backupArn": table + "/backup/01"}, "back to an earlier state"),
                                   ("UpdateTimeToLive", {"tableName": "family-prod-key-locks"}, 'made the call "UpdateTimeToLive" on a table with the locks')):
            (text,) = self.told(record(name, "dynamodb", asked=asked))
            self.assertIn(words, text, name)
            # what the rule refuses is told as a try, also the applying role's
            (text,) = self.told(record(name, "dynamodb", APPLY, asked=asked, errorCode="AccessDeniedException", errorMessage=f"not authorized to perform: dynamodb:{name} on resource: {table} with an explicit deny"))
            self.assertIn("tried to ", text)
            self.assertIn("AWS refused it", text)
        found = acc.judge(record("PutResourcePolicy", "dynamodb", APPLY, asked={"resourceArn": table}), "production")
        self.assertEqual((found["tell"], found["apply"]), (True, True), "a reviewed apply is one of its message's changes")
        # AWS often leaves out of a refusal what was asked: then the refusal says it
        (text,) = self.told(record("ImportTable", "dynamodb", APPLY, asked=None, errorCode="AccessDeniedException", errorMessage=f"User: x is not authorized to perform: dynamodb:ImportTable on resource: {table} with an explicit deny"))
        self.assertIn("tried to put a table with the locks", text)
        for name, more in (("GetItem", {"eventCategory": "Data", "readOnly": True}), ("PutItem", {"eventCategory": "Data"}), ("DescribeTable", {"readOnly": True}), ("DescribeContinuousBackups", {"readOnly": True}),
                           ("PutItem", {"eventCategory": "Data", "errorCode": "AccessDenied"})):
            self.assertEqual(self.told(record(name, "dynamodb", asked={"tableName": "family-prod-key-locks"}, **more)), [], name)
        for name in sorted(acc.LOCK_CALLS):  # also if AWS left its mark out
            for error in ({}, {"errorCode": "AccessDenied"}):
                self.assertEqual(self.told(record(name, "dynamodb", asked={"tableName": "family-prod-key-locks"}, **error)), [], name)
        for name, words in (("StartBackupJob", "copy a table with the locks"), ("StartRestoreJob", "put a table with the locks")):  # by the service AWS Backup
            (text,) = self.told(record(name, "backup", APPLY, asked={"resourceArn": table, "metadata": {"targetTableName": "x"}}, errorCode="AccessDeniedException"))
            self.assertIn("tried to " + words, text)
            self.assertEqual(self.told(record(name, "backup", asked={"resourceArn": table.replace("key-locks", "other")})), [])
        for name in ("PutResourcePolicy", "CreateBackup"):  # another table's
            self.assertEqual(self.told(record(name, "dynamodb", asked={"tableName": "family-prod-other"})), [], name)

    def test_reading_and_sending_are_never_reported(self):
        for source, name, more in (("iam", "GetRole", {"readOnly": True}), ("iam", "ListRoles", {"readOnly": None}), ("ses", "GetAccount", {"readOnly": True}),
                                   ("cloudtrail", "LookupEvents", {"readOnly": True}), ("ses", "SendEmail", {}), ("ses", "SendRawEmail", {}),
                                   ("s3", "CreateBucket", {}), ("ec2", "RunInstances", {}), ("iam", "GetUser", {"readOnly": True, "errorCode": "AccessDenied"})):
            for who in (STRANGER, APPLY):
                aws = Aws()
                arrive(aws, record(name, source, who, **more))
                self.assertEqual(aws.table, {}, name)
        self.assertEqual(self.told(record("GetAccountSummary", identity=ROOT_USER, readOnly=True)), [])

    def test_anything_the_root_user_does(self):
        (text,) = self.told(record("RunInstances", "ec2", ROOT_USER))
        self.assertIn('Somebody signed in as the root user of Family\'s production account made the call "RunInstances" (ec2)', text)
        (text,) = self.told(record("CreateUser", identity=ROOT_USER, errorCode="AccessDenied"))
        self.assertIn("root user of Family's production account tried to make a new user", text)

    def test_an_aws_service_written_down_as_root_is_no_person(self):
        """AWS names the account's root for some of what its services do."""
        for identity, more in (({**ROOT_USER, "invokedBy": "example.amazonaws.com"}, {}), ({**ROOT_USER, "invokedBy": "AWS Internal"}, {}),
                               (ROOT_USER, {"eventType": "AwsServiceEvent"})):
            for name, source in (("CreateRole", "iam"), ("RunInstances", "ec2")):
                self.assertEqual(self.told(record(name, source, identity, **more)), [], (identity, name))
            for name in ("LeaveOrganization", "CloseAccount"):
                self.assertEqual(len(self.told(record(name, "organizations", identity, **more))), 1, name)
        # AWS's website once wrote its own name there, for the person using it
        self.assertEqual(len(self.told(record("CreateRole", identity={**ROOT_USER, "invokedBy": "signin.amazonaws.com"}))), 1)

    def test_an_aws_service_acting_by_itself_is_not_reported(self):
        linked = role("AWSServiceRoleForExample")
        linked["sessionContext"]["sessionIssuer"]["arn"] = f"arn:aws:iam::{PROD}:role/aws-service-role/example.amazonaws.com/AWSServiceRoleForExample"
        for who, more in ((SERVICE, {}), (linked, {}), ({"invokedBy": "example.amazonaws.com"}, {}), (STRANGER, {"eventType": "AwsServiceEvent"})):
            self.assertEqual(self.told(record("CreateRole", identity=who, **more)), [], who)
        self.assertEqual(self.told(assume("AWSReservedSSO_Example_0", SERVICE)), [])
        # but none has a reason to take on an applying role: that is somebody it let in
        (text,) = self.told(assume(identity=SERVICE))
        self.assertIn("Something let in through an AWS service (example.amazonaws.com) took on the role \"family-prod-terraform\"", text)
        self.assertEqual(len(self.told(record("CloseAccount", "organizations", SERVICE))), 1)
        # a service that acts with a person's session is that person acting
        self.assertEqual(len(self.told(record("CreateRole", identity={**STRANGER, "invokedBy": "cloudformation.amazonaws.com"}))), 1)

    def test_a_role_there_with_the_jumpbox_s_name_is_not_the_jumpbox(self):
        """Anybody who can make roles there can call one that."""
        (text,) = self.told(record("CreateRole", identity=role("jumpbox-admin-role")))
        self.assertIn('Somebody using "jumpbox-admin-role" made a new role', text)
        self.assertEqual(watch.PEOPLE, {})
        self.assertNotIn("PEOPLE", TF)

    def test_taking_on_an_applying_role_is_quiet_only_from_a_jumpbox(self):
        for session in ("i-primary", "i-second"):
            for target in (BOOT, "family-prod-terraform"):
                self.assertEqual(self.told(assume(target, caller(JUMP, session))), [])
        self.assertEqual(self.told(assume(identity=caller(), errorCode="Throttling")), [])
        for who, words in ((caller(JUMP, "i-other"), "with the jumpbox's role, not on one of the jumpboxes"),
                           (caller("AROAEXAMPLEOTHER", "i-primary"), "Somebody from another account"),
                           (caller(JUMP, "i-primary-not"), "not on one of the jumpboxes"),
                           (STRANGER, 'using "example-stranger"'), (APPLY, "using the applying role")):
            (text,) = self.told(assume(identity=who), announced=[announcement()])
            self.assertIn(words, text)
            self.assertIn('took on the role "family-prod-terraform", which can change everything', text)
            self.assertIn("NOBODY ANNOUNCED THIS", text)
        self.assertIn("family-backup-terraform", self.told(assume("family-backup-terraform", STRANGER), account=BACK)[0])
        self.assertEqual(self.told(assume("family-prod-task", STRANGER)), [])
        (text,) = self.told(record("AssumeRoleWithWebIdentity", "sts", {"type": "WebIdentityUser"}, readOnly=True,
                                   asked={"roleArn": f"arn:aws:iam::{PROD}:role/{BOOT}"}))
        self.assertIn(BOOT, text)

    def test_a_refused_try_is_reported_even_when_the_record_says_nothing(self):
        for source, name in (("iam", "CreateUser"), ("ses", "PutAccountDetails"), ("cloudtrail", "StopLogging"), ("sts", "AssumeRole"),
                             ("organizations", "LeaveOrganization"), ("mailmanager", "CreateRelay")):
            for asked in (None, {}, "not a dictionary"):
                for who in (STRANGER, APPLY, caller()):
                    with self.subTest(name, asked=asked, who=who["type"]):
                        (text,) = self.told(record(name, source, who, asked=asked, errorCode="AccessDenied", readOnly=None), announced=[announcement()])
                        self.assertNotIn("Expected", text)
                        if not isinstance(asked, str):
                            self.assertRegex(text, "tried to .*, and AWS refused it")

    def test_a_call_that_only_failed(self):
        for who in (APPLY, caller()):  # Terraform tries again
            self.assertEqual(self.told(record("CreateRole", identity=who, errorCode="EntityAlreadyExistsException")), [])
        self.assertIn("and it didn't work", self.told(record("CreateRole", errorCode="EntityAlreadyExistsException"))[0])
        for name in ("CloseAccount", "LeaveOrganization"):
            for who in (APPLY, caller()):
                self.assertEqual(len(self.told(record(name, "organizations", who, asked=None, errorCode="ConstraintViolationException"))), 1)

    def test_each_sign_in_event_has_its_words_and_its_own_result(self):
        for name, words in (("ConsoleLogin", "sign in"), ("CheckMfa", "enter a second"), ("GetSigninToken", "get a way"), ("SwitchRole", "switch to another"),
                            ("PasswordRecoveryRequested", "ask to reset"), ("PasswordRecoveryCompleted", "reset the root password"),
                            ("PasswordUpdated", "change a password"), ("SomethingNew", 'make the call "SomethingNew" (signing in)')):
            self.assertRegex(self.told(sign_in(name, "Failure"))[0], f"tried to {re.escape(words)}.*, and AWS refused it")
            for who in (ROOT_USER, STRANGER, APPLY):
                self.assertNotIn("tried", self.told(sign_in(name, "Success", who))[0], name)

    def test_a_failed_root_sign_in_is_anybody_s_try(self):
        aws = Aws()
        arrive(aws, sign_in("ConsoleLogin", "Failure", errorMessage="Failed authentication"))
        send(aws)
        subject, text = self.one(aws)
        self.assertEqual(subject, "Family: refused or failed tries in production. Nobody announced this")
        self.assertIn("- Somebody tried to sign in to AWS's website as the root user, and AWS refused it", text)
        self.assertNotIn("signed in", text)

    def test_taking_root_s_powers_is_always_said(self):
        for who, more in ((caller(), {}), (STRANGER, {"readOnly": True}), (SERVICE, {}), (APPLY, {"errorCode": "Throttling"}), (caller(), {"errorCode": "AccessDenied"})):
            (text,) = self.told(record("AssumeRoot", "sts", who, asked={"targetPrincipal": PROD}, **more), announced=[announcement()])
            self.assertRegex(text, "(took|take) on the root user's powers in Family's production account")
            self.assertNotIn("Expected", text)
            self.assertNotIn("not on one", text)
        self.assertIn("- The owner's jumpbox took on", self.told(record("AssumeRoot", "sts", caller(), asked={"targetPrincipal": PROD}))[0])

    def test_identity_center_giving_somebody_a_way_in_and_the_taking_of_it(self):
        who = role("AWSServiceRoleForSSO")
        who["sessionContext"]["sessionIssuer"]["arn"] = f"arn:aws:iam::{PROD}:role/aws-service-role/sso.amazonaws.com/AWSServiceRoleForSSO"
        who["invokedBy"] = "sso.amazonaws.com"
        for name, words in (("CreateRole", "made a new role"), ("AttachRolePolicy", "changed what the role"), ("CreateSAMLProvider", "added a new way to sign in")):
            (text,) = self.told(record(name, identity=who, asked={"roleName": SECRET_ROLE}), announced=[announcement()])
            self.assertIn("Somebody in the main account, through IAM Identity Center (which decides who can get in), " + words, text)
            self.assertNotIn("Expected", text)
        self.assertEqual(self.told(record("GetRole", identity=who, readOnly=True)), [])
        asked = {"roleArn": f"arn:aws:iam::{PROD}:role/aws-reserved/sso.amazonaws.com/us-west-1/{SECRET_ROLE}"}
        (text,) = self.told(record("AssumeRoleWithSAML", "sts", {"type": "SAMLUser"}, asked=asked, readOnly=True))
        self.assertIn(f'Somebody signing in through IAM Identity Center took on the role "{SECRET_ROLE}", a way in', text)
        self.assertNotIn("which can change everything", text)

    def test_the_role_is_read_from_the_refusal_and_only_what_matters_is_said(self):
        def tried(role_name):
            return self.told(record("AssumeRole", "sts", asked=None, errorCode="AccessDenied", errorMessage="User: example is not authorized to perform: "
                                    f"sts:AssumeRole on resource: arn:aws:iam::{PROD}:role/{role_name}" if role_name else None))
        self.assertIn(f'tried to take on the role "{BOOT}", which can change everything', tried(BOOT)[0])
        self.assertEqual(tried("family-prod-task"), [])
        self.assertNotIn("which can change everything", tried(SECRET_ROLE)[0])
        self.assertNotIn("which can change everything", tried(None)[0])

    def test_what_cannot_be_described_or_checked_is_reported_all_the_same(self):
        senseless = record("CreateRole")
        del senseless["eventTime"]
        (text,) = self.told(senseless, change(2, eventTime="not a time"), record("DeleteRole", eid="e-3"))
        self.assertIn("Somebody did something that this check couldn't put into words (2 times)", text)
        self.assertIn("deleted the role", text)
        aws = Aws()
        arrive(aws, record("CreateRole"))
        aws.broken = {"ssm"}
        self.assertFalse(send(aws))  # and the run isn't counted
        subject, text = self.one(aws)
        self.assertIn("Announced or not: we couldn't check", subject)
        self.assertNotIn("NOBODY", text)


def restoring(approval="approval-0123"):
    """Who opens a copy: the restore's role, in the session that the approval function made."""
    who = role(RESTORE, STAGE, approval or "example-session")
    who["sessionContext"].update({"sourceIdentity": approval} if approval else {})
    return who


def on_key(name, identity=None, key=RECOVERY, **more):
    return record(name, "kms", identity or role("example-stranger", STAGE),
                  **{"asked": {"keyId": key}, "resources": [{"type": "AWS::KMS::Key", "ARN": key, "accountId": STAGE}], **more})


class KeyCopies(Base):
    """The key that opens the copies of Family's encryption keys, and what guards them."""

    def staging(self, *records, **aws):
        return self.told(*records, account=STAGE, **aws)

    def test_a_restore_is_one_message_with_a_count(self):
        records = [on_key("Decrypt", restoring(), eid=f"d-{n}", readOnly=True) for n in range(700)]
        aws = Aws()
        arrive(aws, *records, account=STAGE)
        self.assertEqual(len(rows(aws)), 1)  # all in one minute
        self.assertTrue(send(aws))
        subject, text = self.one(aws)
        self.assertEqual(subject, "Family: something done in staging. Nobody announced this")
        self.assertIn(f'"{RESTORE}"', text)
        self.assertIn("OPENED copies of Family's encryption keys, with an approval (700 times)", text)

    def test_a_use_without_an_approval_is_serious_and_held_back_by_nothing(self):
        aws = Aws()
        for n in range(7):  # more than an hour's messages
            arrive(aws, on_key("Decrypt", restoring(None), eid=f"d-{n}", readOnly=True), account=STAGE, n=n)
            self.assertTrue(send(aws))
        self.assertEqual(len(aws.sent), 7)
        self.assertEqual(aws.sent[0]["Subject"], "Family: something SERIOUS done in staging. Nobody announced this")
        self.assertNotIn("with an approval", texts(aws)[0])

    def test_another_role_s_use_is_not_approved_whatever_it_calls_its_session(self):
        who = role("example-other", STAGE)
        who["sessionContext"]["sourceIdentity"] = "approval-0123"
        aws = Aws()
        arrive(aws, on_key("Decrypt", who, readOnly=True), account=STAGE)
        send(aws)
        subject, text = self.one(aws)
        self.assertIn("SERIOUS", subject)
        self.assertNotIn("with an approval", text)

    def test_muting_the_alarms_and_touching_the_records_is_told(self):
        for one, says in ((record("DeleteAlarms", "monitoring", asked={"alarmNames": ["example", "family-stage-key-copies-overdue"]}), '"family-stage-key-copies-overdue" (DeleteAlarms)'),
                          (record("DisableAlarmActions", "monitoring", asked={"alarmNames": ["family-stage-key-copies-overdue"]}), "(DisableAlarmActions)"),
                          (record("DisableRule", "events", asked={"name": "family-stage-key-copies-purge"}), "(DisableRule)"),
                          (record("DeleteLogGroup", "logs", asked={"logGroupName": "/family/family-stage-key-copies"}), "(DeleteLogGroup)"),
                          (record("PutBucketPolicy", "s3", asked={"bucketName": f"family-stage-key-copies-inventory-{STAGE}"}), "(PutBucketPolicy)")):
            (text,) = self.staging(one)
            self.assertIn(says, text)

    def test_a_use_without_an_approval_never_hides_behind_a_try_of_the_same_minute(self):
        for named_so, refused_ in (("False", False), ("True", True), ("approval-0123", False)):
            who = restoring(named_so)
            who["sessionContext"]["sessionIssuer"]["userName"] = "example-stranger"  # no restore, whatever it calls itself
            error = {"errorCode": "AccessDenied" if refused_ else "InvalidCiphertextException", "readOnly": True}
            tried, used = on_key("Decrypt", who, eid="d-1", **error), on_key("Decrypt", who, eid="d-2", at="20:05:30", readOnly=True)
            for records in ((tried, used), (used, tried)):
                aws = Aws()
                arrive(aws, *records, account=STAGE)
                self.assertEqual(sorted(row["rank"] for row in rows(aws)), [-1, 2], named_so)
                send(aws)
                self.assertIn("SERIOUS", aws.sent[0]["Subject"])
                self.assertIn("OPENED copies of Family's encryption keys", " ".join(texts(aws)))
        # nor behind one with an approval, by the same role
        aws = Aws()
        arrive(aws, on_key("Decrypt", restoring(), eid="d-1", readOnly=True), on_key("Decrypt", restoring("example"), eid="d-2", readOnly=True), account=STAGE)
        self.assertEqual(sorted(row["rank"] for row in rows(aws)), [-1, 0])

    def test_a_use_that_aws_does_not_call_reading_is_still_one(self):
        for more in ({"readOnly": False}, {"readOnly": None}):
            aws = Aws()
            arrive(aws, on_key("Decrypt", restoring(None), **more), account=STAGE)
            self.assertEqual([row["rank"] for row in rows(aws)], [-1], more)

    def test_what_happens_to_the_key(self):
        for name, says, serious in (
                ("PutKeyPolicy", "CHANGED who may use the key that opens", True), ("DisableKey", "SWITCHED OFF the key that opens", True),
                ("ScheduleKeyDeletion", "ASKED FOR the end of the key that opens", True), ("CreateGrant", "LENT somebody the key", True), ("ReEncrypt", "SEALED copies", True),
                ("CancelKeyDeletion", "called off the end", False), ("EnableKey", "switched on the key", False), ("TagResource", 'made the call "TagResource" on the key', False)):
            aws = Aws()
            arrive(aws, on_key(name), account=STAGE)
            send(aws)
            subject, text = self.one(aws)
            self.assertIn(says, text, name)
            self.assertEqual("SERIOUS" in subject, serious, name)
            (tried,) = self.staging(on_key(name, errorCode="AccessDenied", resources=[], asked=None,
                                           errorMessage=f"not authorized to perform: kms:{name} on resource: {RECOVERY} with an explicit deny in a service control policy"))
            self.assertIn("AWS refused it", tried, name)

    def test_looking_at_the_key_and_using_another_are_nobody_s_news(self):
        for name in ("DescribeKey", "GetKeyPolicy", "GetPublicKey", "ListResourceTags", "ListGrants"):
            self.assertEqual(self.staging(on_key(name, readOnly=True)), [])
        for name in ("Decrypt", "PutKeyPolicy", "DisableKey"):
            self.assertEqual(self.staging(on_key(name, key=RECOVERY[:-1] + "0")), [])

    def test_the_restore_s_role_and_what_guards_the_copies(self):
        asked = {"roleArn": f"arn:aws:iam::{STAGE}:role/{RESTORE}", "sourceIdentity": "approval-0123"}
        (text,) = self.staging(record("AssumeRole", "sts", role("family-stage-recovery-handout", STAGE), asked=asked, readOnly=True))
        self.assertIn("took on the role that opens the copies", text)
        for one, says in ((record("DeleteLogGroup", "logs", asked={"logGroupName": "/aws/lambda/family-stage-recovery-approver"}), '"family-stage-recovery-approver" (DeleteLogGroup)'),
                          (record("UpdateAssumeRolePolicy", asked={"roleName": RESTORE}), "changed who may take on the role"),
                          (record("UpdateFunctionCode20150331v2", "lambda", asked={"functionName": "family-stage-recovery-approver"}), '"family-stage-recovery-approver" (UpdateFunctionCode)'),
                          (record("UpdateFunctionConfiguration20150331v2", "lambda", asked={"functionName": f"arn:aws:lambda:us-west-1:{STAGE}:function:family-stage-key-copies-purge"}), 'purge" (UpdateFunctionConfiguration)'),
                          (record("PutBucketPolicy", "s3", asked={"bucketName": f"family-stage-key-copies-{STAGE}"}), "(PutBucketPolicy)"),
                          (record("DeleteTable", "dynamodb", asked={"tableName": "family-stage-recovery-approvals"}), 'approvals" (DeleteTable)'),
                          *((record("PutParameter", "ssm", asked={"name": f"/family/family-stage-recovery/{name}", "type": "String"}), "(PutParameter)") for name in ("rules", "ready"))):
            (text,) = self.staging(one)
            self.assertIn(says, text)
            self.assertIn("NOBODY ANNOUNCED THIS", text)

    def test_who_else_asks_what_approves_and_every_refused_try(self):
        function, table = (f"arn:aws:lambda:us-west-1:{STAGE}:function:family-stage-recovery-", f"arn:aws:dynamodb:us-west-1:{STAGE}:table/family-stage-recovery-")
        call = lambda name, who, **more: record("Invoke", "lambda", role(who, STAGE), asked={"functionName": function + name}, eventCategory="Data", readOnly=False, **more)
        use = lambda event, name, who, **more: record(event, "dynamodb", role(who, STAGE), asked={"tableName": f"family-stage-recovery-{name}"}, eventCategory="Data",
                                                      readOnly=event in ("GetItem", "Query", "Scan"), resources=[{"type": "AWS::DynamoDB::Table", "ARN": table + name}], **more)
        no = {"errorCode": "AccessDenied", "errorMessage": "with an explicit deny in a service control policy"}
        ordinary = [call("approver", "family-stage-recovery-operator"), call("handout", "family-stage-restore-keys"), use("PutItem", "approvals", "family-stage-recovery-approver"),
                    use("TransactWriteItems", "uses", "family-stage-recovery-handout"), use("Scan", "uses", "family-stage-recovery-check")]
        self.assertEqual(self.staging(*ordinary), [])
        for one in (call("approver", "family-stage-restore-keys"), call("handout", "family-stage-recovery-operator"), call("approver", "example-stranger"), use("GetItem", "approvals", "example-stranger"),
                    use("Query", "uses", "OrganizationAccountAccessRole")):
            (text,) = self.staging(one)
            self.assertIn("used what approves the opening of the copies", text)
        for one in (call("approver", "family-stage-restore-keys", **no), call("handout", "family-stage-restore-keys", **no), use("PutItem", "approvals", "family-stage-recovery-handout", **no), use("Scan", "approvals", "example-stranger", **no)):
            (text,) = self.staging(one)
            self.assertIn("tried to use what approves the opening of the copies", text)
            self.assertIn("AWS refused it", text)

    def test_the_hourly_look_is_no_news_and_the_same_by_anybody_else_is(self):
        log = {"logGroupName": "/aws/lambda/family-stage-recovery-handout", "retentionInDays": 365}
        no = {"errorCode": "AccessDenied", "errorMessage": f"logs:PutRetentionPolicy on resource: arn:aws:logs:us-west-1:{STAGE}:log-group:/aws/lambda/family-stage-recovery-handout with an explicit deny in a service control policy"}
        for name in ("handout", "check"):
            its = role(f"family-stage-recovery-{name}", STAGE)
            self.assertEqual(self.staging(record("PutRetentionPolicy", "logs", its, asked=log), record("PutRetentionPolicy", "logs", its, asked=None, **no)), [])
        for one in (record("PutRetentionPolicy", "logs", its, asked={**log, "retentionInDays": 1}), record("PutRetentionPolicy", "logs", role("example-stranger", STAGE), asked=log),
                    record("PutRetentionPolicy", "logs", role("family-stage-recovery-check", PROD), asked=log), record("DeleteLogGroup", "logs", its, asked={"logGroupName": log["logGroupName"]})):
            (text,) = self.staging(one)
            self.assertIn("what keeps the copies", text)

    def test_taking_on_the_two_roles_of_a_person_and_a_try_at_it(self):
        for name, says in (("operator", "that approves a restore"), ("key-end", "that can ask for the end of the key")):
            arn = f"arn:aws:iam::{STAGE}:role/family-stage-recovery-{name}"
            (text,) = self.staging(record("AssumeRole", "sts", caller(), asked={"roleArn": arn}, readOnly=True))
            self.assertIn("The owner's jumpbox took on the role " + says, text)
            (text,) = self.staging(record("AssumeRole", "sts", role("example-stranger", STAGE), asked=None, readOnly=True, errorCode="AccessDenied",
                                          errorMessage=f"User is not authorized to perform: sts:AssumeRole on resource: {arn}"))
            self.assertIn("tried to take on the role " + says, text)
            self.assertIn("AWS refused it", text)

    def test_nothing_else_in_staging_is_told(self):
        """Decided: changes of roles there are not reported."""
        self.assertEqual(self.staging(
            record("CreateRole", asked={"roleName": "example-new-role"}), record("AttachRolePolicy"), refused(1), sign_in("ConsoleLogin", "Success"),
            record("CreateEmailIdentity", "ses", asked={"emailIdentity": "example.invalid"}), record("StopLogging", "cloudtrail", asked={"name": "x"}),
            assume("OrganizationAccountAccessRole", role("example-stranger", STAGE)), record("PutBucketPolicy", "s3", asked={"bucketName": "example"}),
            record("AssumeRole", "sts", SERVICE, asked={"roleArn": f"arn:aws:iam::{STAGE}:role/family-stage-key-copies-purge"}, readOnly=True),
            record("AssumeRoleWithWebIdentity", "sts", {"type": "WebIdentityUser"}, asked={"roleArn": f"arn:aws:iam::{STAGE}:role/family-stage-key-copies-copier"}, readOnly=True),
            record("CreateLogStream", "logs", role("family-stage-key-copies-purge", STAGE), asked={"logGroupName": "/aws/lambda/family-stage-key-copies-purge"}),
            record("GetBucketPolicy", "s3", asked={"bucketName": f"family-stage-key-copies-{STAGE}"}, readOnly=True)), [])

    def test_an_announced_apply_is_expected_but_never_a_grave_change(self):
        applier = {**role("OrganizationAccountAccessRole", STAGE), "accessKeyId": KEY}
        aws = Aws(announced=[announcement()])
        arrive(aws, assume("OrganizationAccountAccessRole"), record("PutRolePolicy", identity=applier, asked={"roleName": RESTORE}), account=STAGE)
        self.assertEqual(runs(aws, 20), [15])
        self.assertIn("as expected", aws.sent[0]["Subject"])
        aws = Aws(announced=[announcement()])
        arrive(aws, assume("OrganizationAccountAccessRole"), on_key("PutKeyPolicy", applier), account=STAGE)
        send(aws)
        self.assertIn("SERIOUS", aws.sent[0]["Subject"])
        self.assertIn("NOBODY ANNOUNCED THIS", texts(aws)[0])

    def test_the_other_accounts_are_read_as_before(self):
        self.assertEqual(self.told(on_key("Decrypt", readOnly=True)), [])  # production has no such key yet
        self.assertEqual(len(self.told(record("CreateRole"))), 1)

    def test_the_reader_is_given_what_the_module_names(self):
        for env, account in (("stage", "staging"), ("prod", "backup")):  # production's restores run in the backup account
            self.assertIn('{ for recovery in module.family_recovery_key_%s : "%s" => merge(recovery.watched, { prefixes = concat(recovery.watched.prefixes, ["family-%s-owner"]), roles = merge(recovery.watched.roles, { mend = "family-%s-owner-mend" }) }) }' % (env, account, env, env), TF)
        self.assertRegex(TF, r"KEY_COPIES\s+= jsonencode\(merge\(\{ for recovery")
        self.assertIn('{ for name in keys(module.family_recovery_key_stage) : "staging" => module.family_account.account_id }', TF)
        given = re.search(r'output "watched" \{(.*?)\n\}', (ROOT / "modules/family-recovery-key/outputs.tf").read_text(), re.S)[1]
        for word in ("key   = aws_kms_key.recovery.arn", "restore = local.roles.restore", "operator = local.roles.operator", "key_end = local.roles.key_end", 'prefixes = ["${var.name}-key-copies", local.prefix]'):
            self.assertIn(word, given)


class Reader(Base):
    """Each record that matters is one row, whatever fails and however often it comes. No message."""

    def test_the_same_record_again_changes_nothing(self):
        aws = Aws()
        arrive(aws, record("CreateRole"), record("CreateRole"))
        clock_at("20:10:00")
        arrive(aws, record("CreateRole"), n=2)
        self.assertEqual((len(rows(aws)), aws.sent), (1, []))
        self.assertEqual(rows(aws)[0]["seen"], watch.when("2026-12-28T20:06:00Z").timestamp())
        send(aws)
        arrive(aws, record("CreateRole"), n=3)  # told already
        later(60)
        send(aws)
        self.assertEqual(len(aws.sent), 1)
        (item,) = [item for name, item in aws.table.items() if name == "production#e-1"]
        self.assertEqual(int(item["expires"]["N"]) - int(watch.when("2026-12-28T20:06:00Z").timestamp()), 14 * 86400)
        # another account's event of the same id is another
        arrive(aws, record("CreateRole"), account=BACK)
        send(aws)
        self.assertEqual(len(aws.sent), 2)

    def test_many_refused_tries_are_one_row_a_minute_and_no_change_is_in_it(self):
        flood = [refused(n, target=f"role-{n % 9}", at=f"20:05:{n % 60:02d}") for n in range(400)]
        aws = Aws()
        event = arrive(aws, *flood[:200], record("DeleteRole", eid="real"), *flood[200:])
        self.assertEqual(sorted((r["n"], r["rank"], len(r["targets"])) for r in rows(aws)), [(1, 0, 0), (400, 2, 5)])
        self.assertEqual(aws.calls.count("put_item"), 2)
        acc.reader(event, make=aws)  # the same file again
        self.assertEqual(len(rows(aws)), 2)
        # another minute, call, caller or outcome is another row
        aws = Aws()
        arrive(aws, refused(1), refused(2, at="20:06:00"), refused(3, "PutRolePolicy"), refused(4, identity=role("example-other")),
               refused(5, identity=role("example-stranger", session="other")), record("DeleteRole", eid="r-6", errorCode="NoSuchEntityException"))
        self.assertEqual(sorted(r["n"] for r in rows(aws)), [1, 1, 1, 1, 2])

    def test_a_file_that_cannot_be_read_holds_up_no_other(self):
        for body in (b"not a gzip", b"\x1f\x8b\x08\x00broken", gzip.compress(b"{}"), gzip.compress(b'{"Records": [{"eventID"')):
            aws = Aws()
            with self.assertRaises(RuntimeError):  # Lambda tries again, then the queue has it
                acc.reader({"Records": [named(aws, [], body=body), named(aws, [record("CreateRole")], n=2)]}, make=aws)
            self.assertEqual(len(rows(aws)), 1)

    def test_what_waited_in_the_queue_is_read_again(self):
        aws = Aws()
        kept = {"Records": [{"body": json.dumps({"requestPayload": {"Records": [named(aws, [record("CreateRole")])]}})}]}
        aws.broken = {"s3"}
        with self.assertRaises(RuntimeError):  # so it stays there
            acc.reader(kept, make=aws)
        aws.broken = set()
        acc.reader(kept, make=aws)
        self.assertEqual(len(rows(aws)), 1)
        with self.assertRaises(RuntimeError):
            acc.reader({"Records": [{"body": "not JSON"}]}, make=aws)
        acc.reader({"Event": "s3:TestEvent"}, make=aws)

    def test_a_row_that_cannot_be_written_is_not_silent_and_comes_with_the_next_try(self):
        aws, puts = Aws(), []
        real = aws.put_item

        def busy(**kw):
            puts.append(kw)
            if len(puts) == 3:
                raise Failed("ThrottlingException")
            return real(**kw)
        aws.put_item = busy
        records = [record("CreateRole", eid=f"e-{n}") for n in range(5)]
        with self.assertRaises(RuntimeError):
            arrive(aws, *records)
        self.assertEqual(len(rows(aws)), 4)  # it holds up no other
        arrive(aws, *records)
        self.assertEqual(len(rows(aws)), 5)

    def test_every_taking_of_an_applying_role_is_noted_with_who_took_it_and_no_key(self):
        for who, by in ((caller(), "jumpbox"), (caller(JUMP, "i-other"), "other"), (STRANGER, "other"), (SERVICE, "other"), (APPLY, "other")):
            aws = Aws()
            arrive(aws, assume(identity=who), change(1), change(2, key="ASIAEXAMPLESTRANGER"))
            self.assertEqual([json.loads(v["row"]["S"]) for k, v in aws.table.items() if k.startswith("session#production#")], [by], who)
            later(20)
            send(aws)
            for secret in (KEY, "ASIAEXAMPLESTRANGER", "example-session-token"):
                self.assertNotIn(secret, json.dumps([aws.table, aws.sent]))
        for rec in (assume(errorCode="Throttling"), assume(errorCode="AccessDenied"), assume("family-prod-task", STRANGER)):
            aws = Aws()
            arrive(aws, rec)
            self.assertFalse([k for k in aws.table if k.startswith("session#")])

    def test_the_heartbeat_is_counted_from_its_own_record_and_never_told(self):
        beat = assume("example-heartbeat", caller("AROAEXAMPLESENDER", "family-watch"), at="19:58:00")
        aws = Aws()
        arrive(aws, beat, record("GetRole", readOnly=True))
        self.assertEqual(aws.metrics, [("Family/Watch", "HeartbeatRead", ("production",), watch.when("2026-12-28T19:58:00Z"))])
        self.assertEqual(aws.table, {})
        for other in (record("CreateRole"), assume(), assume("example-heartbeat", errorCode="AccessDenied")):
            aws = Aws()
            arrive(aws, other, account=BACK)
            self.assertEqual(aws.metrics, [])
        # not before what is in the same file is kept
        aws = Aws(broken=("put_item",))
        with self.assertRaises(RuntimeError):
            arrive(aws, beat, record("CreateRole"))
        self.assertEqual(aws.metrics, [])

    def test_a_file_of_50_mb_fits_into_the_function(self):
        limit = int(re.search(r"memory\s+= (\d+) # a file can hold 50 MB", TF)[1])
        out = subprocess.run([sys.executable, "-S", "-B", __file__, "--a-large-file"], capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-500:])
        size, used, kept = json.loads(out.stdout.splitlines()[-1])
        self.assertGreater(size, 50e6)
        self.assertLess(used, limit - 300)  # what AWS's own libraries need, and some room
        self.assertEqual(kept, 2)


def a_large_file():
    """In a process of its own: a file of more than 50 MB, read. Prints its size, the most memory it took in MB, and how many rows it made."""
    filler = json.dumps({**refused(0), "eventID": "ID", "userAgent": "example " * 60})
    wide = json.dumps(record("StopLogging", "cloudtrail", eid="real", asked={"name": "\U0001f600"}), ensure_ascii=False)  # four bytes for each character
    aws = Aws()
    packed, size, n = io.BytesIO(), 0, 0
    with gzip.GzipFile(fileobj=packed, mode="wb", compresslevel=1) as out:
        size += out.write(b'{"Records": [' + wide.encode())
        while size < 50.5e6:
            size += out.write(b"," + filler.replace('"ID"', f'"r-{n}"').encode())
            n += 1
        out.write(b"]}")
    arrive(aws, body=packed.getvalue())
    print(json.dumps([size, resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024, len(rows(aws))]))


class Sender(Base):
    """When a message goes, and what is in it."""

    def flood(self, n):
        return [refused(i, target=f"role-{i}", at=f"20:{i // 60 % 60:02d}:{i % 60:02d}") for i in range(n)]

    def test_a_flood_with_one_change_in_it_in_one_file(self):
        aws = Aws()
        arrive(aws, *self.flood(3000), record("StopLogging", "cloudtrail", eid="real", asked={}))
        self.assertLess(aws.calls.count("put_item"), 60)
        self.assertEqual(runs(aws, 55), [0])
        subject, text = self.one(aws)
        self.assertEqual(subject, "Family: something SERIOUS done in production. Nobody announced this")
        self.assertEqual(text.split("\n")[1:3], [
            '- Somebody using "example-stranger" STOPPED AWS\'s record of what is done',
            '- Somebody using "example-stranger" tried to delete the role "role-0", and AWS refused it (3,000 times, at "role-0", "role-1", '
            '"role-2", "role-3", "role-4" and maybe others)'])

    def test_a_flood_with_one_change_in_it_over_fifty_files(self):
        aws, flood, went = Aws(), self.flood(3000), []
        for n in range(50):
            clock_at(f"20:{n:02d}:30")
            arrive(aws, *flood[n * 60:n * 60 + 60], *([record("StopLogging", "cloudtrail", eid="real", asked={}, at="20:22:00")] if n == 23 else []), n=n)
            if n % 5 == 4:
                before = len(aws.sent)
                send(aws)
                went += [n + 1] * (len(aws.sent) - before)
        self.assertEqual(went, [5, 25])
        self.assertNotIn("STOPPED", texts(aws)[0])
        self.assertTrue(texts(aws)[1].split("\n")[1].endswith("STOPPED AWS's record of what is done"))
        self.assertEqual(runs(aws, 60), [35])  # an hour after the second, all the rest
        self.assertIn("1,500 times", texts(aws)[2])

    def test_five_hundred_changes_by_a_stranger_are_one_message(self):
        aws = Aws()
        aws.page, aws.left = 20000, 3  # many pages, and batches with some left undone
        with mock.patch.object(acc.time, "sleep"):
            arrive(aws, *[change(n, who=STRANGER) for n in range(500)])
            aws.made.clear()
            send(aws)
            services = [service for service, _, _ in aws.made]
            self.assertEqual(len(services), len(set(services)), "one client of each for a run")
            self.assertEqual(runs(aws, 55), [])
        listed = self.one(aws)[1].split("\n\n")[0].split("\n")[1:]
        self.assertEqual((len(listed), listed[-1]), (16, "and 485 more"))
        self.assertGreater(aws.calls.count("query"), 12)
        self.assertEqual(aws.calls.count("batch_write_item"), 21)  # 25 at a time
        self.assertFalse([item for item in aws.table.values() if "untold" in item])

    def test_a_table_too_busy_to_finish_a_batch(self):
        aws = Aws()
        arrive(aws, record("CreateRole"))
        aws.left = 1000
        with mock.patch.object(acc.time, "sleep"):
            self.assertFalse(send(aws))
        self.assertEqual(aws.metrics, [])

    def test_the_order_and_equal_lines_and_the_time_it_spans(self):
        aws = Aws()
        arrive(aws, refused(1, at="19:50:00"), refused(2, at="19:51:00"), record("RunInstances", "ec2", ROOT_USER, "root", "20:01:00"),
               record("CreateRole", eid="a", at="20:03:00"), record("CreateRole", eid="b", at="20:02:00"))
        send(aws)
        lines = texts(aws)[0].split("\n")
        self.assertEqual(lines[0], "In Family's production account, from Monday 28 December at 11:50 Pacific time to Monday 28 December at 12:03 Pacific time:")
        for line, words in zip(lines[1:4], ('made a new role "example-role" (2 times)', 'made the call "RunInstances"', "AWS refused it (2 times, at")):
            self.assertIn(words, line)

    def test_the_rest_goes_once_an_hour_unless_something_went_through_or_root_did_something(self):
        aws = Aws()
        arrive(aws, refused(1))
        self.assertEqual(runs(aws, 5), [0])
        arrive(aws, refused(2, "PutRolePolicy"), n=2)
        self.assertEqual(runs(aws, 45), [])
        arrive(aws, sign_in("ConsoleLogin", "Failure", eid="s-1"), n=3)  # anybody can do that: it doesn't hurry
        self.assertEqual(runs(aws, 5), [])
        for urgent in (record("CreateRole", identity=ROOT_USER, eid="root", errorCode="AccessDenied"), record("CreateRole", eid="done")):
            with self.subTest(urgent["eventID"]):
                aws = Aws()
                arrive(aws, refused(1))
                send(aws)
                later(5)
                arrive(aws, refused(2, "PutRolePolicy"), urgent, n=2)
                self.assertEqual(runs(aws, 55), [0])
                self.assertIn("AWS refused it", texts(aws)[1])  # with what was held back
        # what was held back goes when the hour is over
        clock_at("20:06:00")
        aws = Aws()
        arrive(aws, refused(1))
        send(aws)
        arrive(aws, refused(2, "PutRolePolicy"), n=2)
        self.assertEqual(runs(aws, 120), [60])

    def test_no_more_than_six_an_hour_and_nothing_lost(self):
        aws, went = Aws(), []
        for n in range(24):
            arrive(aws, record("CreateRole", eid=f"e-{n}", asked={"roleName": f"role-{n}"}), n=n)
            before = len(aws.sent)
            send(aws)
            went += [n * 5] * (len(aws.sent) - before)
            later(5)
        self.assertEqual(went, [0, 5, 10, 15, 20, 25, 60, 65, 70, 75, 80, 85])
        self.assertIn("role-6", texts(aws)[6])
        self.assertIn("role-12", texts(aws)[6])
        arrive(aws, record("CreateRole"), account=BACK)  # the other account has its own six
        send(aws)
        self.assertEqual(len(aws.sent), 14)  # and the hour is over for this one

    def test_what_is_grave_comes_first_and_no_noise_holds_it_back(self):
        grave = [("StopLogging", "cloudtrail"), ("DeleteTrail", "cloudtrail"), ("UpdateTrail", "cloudtrail"), ("PutEventSelectors", "cloudtrail"),
                 ("LeaveOrganization", "organizations"), ("CloseAccount", "account"), ("AssumeRoot", "sts")]
        for name, service in grave:
            with self.subTest(name):
                clock_at("20:06:00")
                aws, noise = Aws(), lambda n: [record("CreateRole", eid=f"n-{n}-{i}", asked={"roleName": f"role-{n}-{i}"}, at="19:00:00") for i in range(20)]
                for n in range(6):
                    arrive(aws, *noise(n), n=n)
                    send(aws)
                    later(5)
                self.assertEqual(len(aws.sent), 6)
                arrive(aws, *noise(6), record(name, service, eid="grave", asked={}, at="20:35:00"), n=6)
                self.assertEqual(runs(aws, 10), [0])  # the seventh in this hour, and only once
                self.assertIn("something SERIOUS done in production", aws.sent[6]["Subject"])
                self.assertIn(f"the first of these: {name} ", texts(aws)[6])
                self.assertNotIn("role-6-", texts(aws)[6])  # the noise still waits
                clock_at("21:12:00")  # five left of the hour: the seventh counted too
                self.assertEqual(runs(aws, 5), [0])
                self.assertIn("role-6-0", texts(aws)[7])
        clock_at("20:06:00")
        aws = Aws()
        arrive(aws, *noise(0), record("StopLogging", "cloudtrail", eid="tried", asked={}, errorCode="AccessDenied"))
        send(aws)
        self.assertNotIn("SERIOUS", aws.sent[0]["Subject"])  # a refused try ended nothing

    def test_an_apply_is_one_message_once_nothing_new_came_for_a_quarter_of_an_hour(self):
        aws = Aws(announced=[announcement()])
        arrive(aws, assume())
        for n, at in ((1, "20:05:00"), (2, "20:10:00"), (3, "20:15:00")):
            clock_at(at)
            arrive(aws, change(n, at), n=n)
            send(aws)
        clock_at("20:18:00")
        arrive(aws, change(3, "20:15:00"), n=4)  # the same again makes it no busier
        clock_at("20:29:59")
        send(aws)
        self.assertEqual(aws.sent, [])
        clock_at("20:30:00")
        self.assertEqual(runs(aws, 60), [0])
        subject, text = self.one(aws)
        self.assertEqual(subject, "Family: an apply changed production, as expected")
        self.assertEqual(text.split("\n\n")[:2], [
            "The owner's jumpbox applied 3 changes in Family's production account, from Monday 28 December at 12:05 Pacific time to "
            "Monday 28 December at 12:15 Pacific time:\n" + "\n".join(f'- changed what the role "role-{n}" may do' for n in (1, 2, 3)),
            "Expected: the new role for backups, #1"])
        self.assertEqual(aws.asked_history, 1)

    def test_a_trickle_cannot_hold_the_message_back(self):
        aws = Aws()
        clock_at("20:00:00")
        arrive(aws, assume())
        for n in range(7):
            arrive(aws, change(n), n=n)
            send(aws)
            self.assertEqual(len(aws.sent), 0 if n < 6 else 1, n)
            later(10)

    def test_expected_only_if_every_change_is_in_the_announced_time(self):
        for said, words in (([announcement(end="20:09:00")], "Only part of it falls in an announced time: the new role"), ([], "NOBODY ANNOUNCED THIS")):
            clock_at("20:11:00")
            aws = Aws(announced=said)
            arrive(aws, assume(), change(1, "20:05:00"), change(2, "20:10:00"))
            clock_at("20:30:00")
            send(aws)
            subject, text = self.one(aws)
            self.assertEqual(subject, "Family: an apply changed production. Nobody announced this")
            self.assertIn(words, text)
            self.assertNotIn("Expected", text)

    def test_two_applies_in_one_window_are_one_message_and_each_account_has_its_own(self):
        aws = Aws(announced=[announcement()])
        arrive(aws, assume(key="ASIAEXAMPLEFIRST"), assume(BOOT, key="ASIAEXAMPLESECOND"), change(1, key="ASIAEXAMPLEFIRST"), change(2, key="ASIAEXAMPLESECOND"))
        arrive(aws, assume(BOOT), change(3, who={**role(BOOT, BACK), "accessKeyId": KEY}), account=BACK)
        self.assertEqual(runs(aws, 60), [15, 15])
        self.assertEqual([m["Subject"] for m in aws.sent], [f"Family: an apply changed {a}, as expected" for a in ("backup", "production")])
        self.assertIn("applied 1 change in Family's backup", texts(aws)[0])
        self.assertIn("applied 2 changes in Family's production", texts(aws)[1])

    def test_a_stranger_and_a_stranger_s_session_during_an_announced_apply(self):
        aws = Aws(announced=[announcement()])
        arrive(aws, assume(), assume(identity=STRANGER, key="ASIAEXAMPLESTRANGER"),
               change(1), change(2, key="ASIAEXAMPLESTRANGER"), change(3, who=STRANGER), change(4, who=role(BOOT, STRANGE)))
        self.assertEqual(runs(aws, 60), [0, 15])
        rest, apply = texts(aws)
        self.assertIn(f'Somebody using the applying role "{BOOT}", in a session that the jumpbox wasn\'t seen to take, changed what the role "role-2" may do', rest)
        self.assertIn('Somebody using "example-stranger" changed what the role "role-3" may do', rest)
        self.assertIn('"role-4"', rest)  # another account's role of that name isn't this one's
        self.assertIn("took on the role", rest)
        self.assertNotIn("Expected", rest)
        self.assertNotIn("role-1", rest)
        self.assertIn("applied 1 change in", apply)
        self.assertIn("role-1", apply)
        self.assertIn("Expected: ", apply)

    def test_the_session_s_record_may_come_after_the_change(self):
        aws = Aws(announced=[announcement()])
        arrive(aws, change(1))
        clock_at("20:16:00")
        send(aws)
        arrive(aws, assume(), n=2)
        self.assertEqual(runs(aws, 60), [5])
        self.assertEqual(self.one(aws)[0], "Family: an apply changed production, as expected")

    def test_a_session_never_seen_or_not_named_or_another_account_s_is_not_the_jumpbox_s(self):
        for key, minutes in (("ASIAEXAMPLEUNSEEN", 15), (KEY, 15), (None, 0)):
            clock_at("20:06:00")
            aws = Aws(announced=[announcement()])
            arrive(aws, assume(BOOT), account=BACK)
            arrive(aws, change(1, key=key))
            self.assertEqual(runs(aws, 60), [minutes], key)
            self.assertIn("Nobody announced this", self.one(aws)[0])
            self.assertNotIn("Expected", texts(aws)[0])

    def test_marking_fails_for_two_hours(self):
        aws = Aws()
        arrive(aws, assume(), change(1), record("CreateRole", eid="other"))
        aws.broken = {"batch_write_item"}
        self.assertEqual(runs(aws, 50), [0, 15])
        arrive(aws, record("DeleteRole", eid="new"), n=2)  # what is new goes, without what went already
        self.assertEqual(runs(aws, 5), [0])
        self.assertNotIn("made a new role", texts(aws)[2])
        self.assertEqual(runs(aws, 65), [5, 20, 55, 65])  # once an hour, not every five minutes
        aws.broken = set()
        self.assertEqual(len(runs(aws, 60)), 3)
        self.assertEqual(runs(aws, 120), [])

    def test_sending_fails_for_two_hours_and_then_everything_comes_once(self):
        aws = Aws(announced=[announcement()])
        aws.broken = {"publish"}
        arrive(aws, assume(), change(1), record("CreateRole", eid="other"), refused(1))
        self.assertEqual(runs(aws, 60), [])
        arrive(aws, record("DeleteRole", eid="new"), n=2)
        self.assertEqual(runs(aws, 60), [])
        self.assertEqual(aws.metrics, [])
        aws.broken = set()
        self.assertEqual(runs(aws, 180), [0, 0])
        apply, rest = texts(aws)
        self.assertIn("THIS MESSAGE IS LATE", apply)
        self.assertIn("role-1", apply)
        for words in ("made a new role", "deleted the role", "tried to delete"):
            self.assertIn(words, rest)

    def test_a_note_nobody_knows_the_end_of_holds_nothing_back(self):
        """Stored, but the answer never came: nothing was sent, so the next run sends it."""
        aws, put = Aws(), Aws.put_item
        arrive(aws, record("StopLogging", "cloudtrail", asked={}))

        def lost(TableName, Item, **more):
            put(aws, TableName, Item, **more)
            aws.put_item = lambda **kw: put(aws, **kw)
            raise ReadTimeoutError()
        aws.put_item = lost
        self.assertEqual(runs(aws, 60), [5])

    def test_what_is_grave_goes_at_once_and_is_never_expected_from_an_apply_either(self):
        for taken in ([assume()], []):
            clock_at("20:06:00")
            aws = Aws(announced=[announcement()])
            arrive(aws, *taken, change(1), {**change(2, name="StopLogging"), "eventSource": "cloudtrail.amazonaws.com"})
            send(aws)
            self.assertIn("something SERIOUS done in production. Nobody announced this", self.one(aws)[0])
            self.assertIn(f'Somebody using the applying role "{BOOT}" STOPPED', texts(aws)[0])
            self.assertNotIn("role-1", texts(aws)[0])

    def test_a_send_nobody_knows_the_end_of_is_not_repeated_within_the_hour(self):
        aws = Aws()
        arrive(aws, record("CreateRole"))

        def hangs(**kw):
            aws.sent.append(kw)
            raise ReadTimeoutError()
        aws.publish = hangs
        self.assertEqual(runs(aws, 55), [0])
        del aws.publish
        later(5)
        self.assertEqual(runs(aws, 120), [0])
        # the same if the run ended before it sent: nothing is lost
        clock_at("20:06:00")
        aws = Aws()
        arrive(aws, record("CreateRole"))
        aws.publish = mock.Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            send(aws)
        del aws.publish
        self.assertEqual(runs(aws, 120), [60])

    def test_nothing_is_sent_that_cannot_be_noted(self):
        aws = Aws()
        arrive(aws, record("CreateRole"))
        aws.broken = {"put_item"}
        self.assertEqual((runs(aws, 30), aws.metrics), ([], []))
        aws.broken = set()
        self.assertEqual(runs(aws, 30), [0])

    def test_one_account_or_message_that_fails_holds_up_no_other(self):
        aws = Aws()
        real = aws.query
        aws.query = lambda **kw: real(**kw) if kw["ExpressionAttributeValues"][":account"]["S"] == "production" else aws.works(aws.broken.add("x") or "x")
        arrive(aws, record("CreateRole"))
        arrive(aws, record("CreateRole"), account=BACK)
        self.assertFalse(send(aws))
        self.assertIn("In Family's production", self.one(aws)[1])
        self.assertEqual(aws.metrics, [])

    def test_a_late_record_says_so(self):
        for at, late in (("19:06:00", False), ("19:05:00", True)):
            self.assertEqual("THIS MESSAGE IS LATE" in self.told(record("CreateRole", at=at))[0], late)
        clock_at("20:06:00")
        aws = Aws()
        arrive(aws, refused(1))
        send(aws)
        arrive(aws, refused(2, "PutRolePolicy", at="20:06:00"), n=2)
        self.assertEqual(runs(aws, 60), [60])
        self.assertNotIn("LATE", texts(aws)[1])  # held back on purpose

    def test_the_note_of_an_hour_s_messages_fits_into_the_table(self):
        aws = Aws()
        for n in range(6 * acc.LARGEST + 1):
            row = {"at": "2026-12-28T20:05:00Z", "who": "x", "what": "y", "call": "z", "rank": 0, "targets": [], "n": 1, "event": str(n), "seen": 0}
            aws.table[f"production#{n}"] = {"id": {"S": f"production#{n}"}, "row": {"S": json.dumps(row)}, "untold": {"S": "production"}}
        self.assertEqual(runs(aws, 60), [0, 5, 10, 15, 20, 25, 60])  # the stand-in takes no larger item than AWS

    def test_the_run_is_counted_only_when_a_message_could_go(self):
        aws = Aws()
        self.assertTrue(send(aws))
        self.assertEqual([m[:2] for m in aws.metrics], [("Family/Watch", "SenderRan")])
        for broken in ("sns", "ssm", "dynamodb"):
            aws = Aws(broken=(broken,))
            self.assertFalse(send(aws))
            self.assertEqual(aws.metrics, [])

    def test_the_heartbeat_takes_on_the_role_it_is_given(self):
        aws = Aws()
        acc.sender({"heartbeat": "arn:example:heartbeat"}, make=aws)
        self.assertEqual((aws.assumed, aws.sent, aws.metrics), (["arn:example:heartbeat"], [], []))


class Logs(Base):
    def test_no_error_s_text_reaches_the_log(self):
        secret = "ASIAEXAMPLEKEY example-token someone@example.com"

        class Loud(Exception):
            response = {"Error": {"Code": "ThrottlingException", "Message": secret}}

        def loud(*_, **__):
            raise Loud(secret)

        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(watch.handler({"probe": True}, make=loud), "probe failed")
        self.assertIn("Loud ThrottlingException", out.getvalue())
        self.assertNotIn("example-token", out.getvalue())
        for handler, event, calls in ((acc.reader, None, ("get_object", "put_item")), (acc.sender, {}, ("query", "get_item", "put_item", "publish", "batch_write_item")),
                                      (acc.sender, {"mail": "production"}, ("assume_role", "publish")), (acc.sender, {"heartbeat": "x"}, ("assume_role",))):
            for call in calls:
                aws = Aws(archives=[("production", {"ArchiveName": "kept"})])
                read = arrive(aws, record("CreateRole"))
                aws.table = aws.table if handler is acc.sender else {}
                setattr(aws, call, loud)
                with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                    try:
                        handler(event if event is not None else read, make=aws)
                    except RuntimeError as error:
                        print(error, error.__cause__, error.__suppress_context__)  # what Lambda would log
                self.assertIn("Loud ThrottlingException", out.getvalue(), call)
                self.assertNotIn("example-token", out.getvalue(), call)


class Mail(Base):
    def test_one_failed_call_is_no_message(self):
        """AWS answers some of these calls once a second only."""
        aws, tries = Aws(), []

        def busy():
            tries.append(1)
            if len(tries) in (1, 2):
                raise Failed("Throttling")
            return {}
        aws.describe_active_receipt_rule_set = busy
        self.assertEqual(self.look(aws), [])
        self.assertEqual(self.paused, [20, 20])
        # calls that hang: said after the first try, while there is time to say it
        self.paused.clear()
        aws = Aws(closed=("arn:example:prod-reader",))
        with mock.patch.object(acc.time, "monotonic", iter(range(0, 1000, 61)).__next__):
            acc.sender({"mail": "production"}, make=aws)
        self.assertIn("couldn't look into Family's production account", self.one(aws)[1])
        self.assertEqual(self.paused, [])

    def test_what_our_own_alarms_count_is_no_finding(self):
        checked = set()
        for path in sorted(ROOT.glob("*.tf")):
            for match in re.finditer(r"matching_event_types\s*=\s*\[(.*?)\]", path.read_text(), re.S):
                checked.add(path.name)
                self.assertLessEqual(set(re.findall(r'"(\w+)"', match[1])), acc.REPORTS_ALLOWED, path.name)
        self.assertTrue({"family-staging-alerts.tf", "family-identity-mail.tf"}.issubset(checked))

    def test_the_older_way_of_reporting_on_mail(self):
        aws = Aws()
        aws.addresses = {"production": {"a.example": {"BounceTopic": "arn:example:bounces", "HeadersInBounceNotificationsEnabled": False, "ForwardingEnabled": True},
                                        "b.example": {"DeliveryTopic": "arn:example:all", "HeadersInDeliveryNotificationsEnabled": True}},
                         "staging": {"c.example": {"ComplaintTopic": "arn:example:heads", "HeadersInComplaintNotificationsEnabled": True},
                                     "d.example": {"DeliveryTopic": "arn:example:who", "HeadersInDeliveryNotificationsEnabled": False}}}
        first, second = self.look(aws)
        self.assertNotIn("a.example", first)
        self.assertIn('the sending address "b.example" reports each delivery to "all", naming who it was for and the subject', first)
        self.assertIn('"c.example" reports each complaint to "heads", naming who it was for and the subject', second)
        self.assertIn('"d.example" reports each delivery to "who", naming who it was for\n', second)

    def look(self, aws):
        for account in ("production", "staging"):
            acc.sender({"mail": account}, make=aws)
        return texts(aws)

    def test_nothing_kept_is_no_message(self):
        aws = Aws(sets={"production": {"family-prod-sign-in": None}})
        self.assertEqual(self.look(aws), [])
        self.assertEqual(aws.assumed, ["arn:example:prod-reader", "arn:example:staging-reader"])
        self.assertEqual({(s, r, k) for s, r, k in aws.made if s in ("sesv2", "mailmanager")},
                         {(s, "us-west-1", f"arn:example:{a}-reader") for s in ("sesv2", "mailmanager") for a in ("prod", "staging")})

    def test_copies_are_reported_every_day_until_gone(self):
        aws = Aws(sets={"staging": {"a": None, "b": "arn:example:archive"}},
                  archives=[("production", {"ArchiveName": "kept", "ArchiveState": "ACTIVE"}),
                            ("production", {"ArchiveName": "old", "ArchiveState": "PENDING_DELETION"})])
        first, second = self.look(aws)
        self.assertIn("Family's production account had these, which keep mail or pass it", first)
        self.assertIn('a store of mail copies called "kept"', first)
        self.assertIn('"old", which is being deleted and still holds', first)
        self.assertIn('the mail settings "b" keep a copy', second)
        self.assertEqual(len(self.look(aws)), 4)

    def test_it_says_so_when_it_cannot_look(self):
        aws = Aws(closed=("arn:example:prod-reader",), sets={"staging": {"b": "arn:example:archive"}})
        first, second = self.look(aws)
        self.assertIn("couldn't look into Family's production account", first)
        self.assertIn("keep a copy", second)
        for broken in ("sts", "sesv2", "mailmanager"):
            self.assertEqual(len([t for t in self.look(Aws(broken=(broken,))) if "couldn't look" in t]), 2, broken)
        aws = Aws()
        aws.shape = {}  # a boto3 that doesn't know the setting would see no copies anywhere
        self.assertEqual(len([t for t in self.look(aws) if "couldn't look" in t]), 2)

    def test_a_finding_that_cannot_be_sent_is_not_lost(self):
        with self.assertRaises(RuntimeError):
            self.look(Aws(broken=("publish",), closed=("arn:example:prod-reader",)))

    def test_the_daily_look_needs_no_exception_for_the_test_inbox(self):
        """family-stage-test-inbox.tf puts one thing in staging: a verified domain, which reports to nobody."""
        aws = Aws()
        aws.addresses = {"staging": {"family-test.example.com": {"ForwardingEnabled": True, "HeadersInBounceNotificationsEnabled": False,
                                                                 "HeadersInComplaintNotificationsEnabled": False,
                                                                 "HeadersInDeliveryNotificationsEnabled": False}}}
        asked, tell = [], aws.get_identity_notification_attributes
        aws.get_identity_notification_attributes = lambda Identities: asked.extend(Identities) or tell(Identities=Identities)
        self.look(aws)
        self.assertIn("family-test.example.com", asked)  # it was looked at, and there was nothing to say
        self.assertEqual(aws.sent, [])

    def test_the_daily_look_reports_what_could_keep_mail_or_pass_it_on(self):
        reports = lambda name, *kinds, on=True: {"Name": name, "Enabled": on, "MatchingEventTypes": list(kinds)}
        aws = Aws(sets={"production": {"family-prod-sign-in": None}})
        aws.destinations = {"family-prod-sign-in": [reports("feedback", "BOUNCE", "COMPLAINT"), reports("off", "CLICK", on=False)]}
        self.look(aws)
        self.assertEqual(aws.sent, [])
        aws.destinations["family-prod-sign-in"].append(reports("elsewhere", "BOUNCE", "SEND"))
        aws.receiving, aws.active = {"production": ["in", "spare"]}, "in"
        aws.manager = {("production", "RuleSets"): ["example-rules"], ("production", "Relays"): ["example-relay"],
                       ("production", "IngressPoints"): ["example-way-in"]}
        self.look(aws)
        (text,) = texts(aws)
        for words in ('send reports about more than bounces and complaints to "elsewhere"', 'rules for mail that comes in, called "in", which is the one at work',
                      'called "spare"\n', 'a set of rules that acts on mail, called "example-rules"', 'a relay that passes mail to another server, called "example-relay"',
                      'a way for mail to come in, called "example-way-in"'):
            self.assertIn(words, text)
        self.assertNotIn('"feedback"', text)
        self.assertNotIn('"off"', text)


def rendered():
    """The two policies as Terraform renders them, from the file's own locals."""
    locals_ = re.search(r"^locals \{\n(  family_watch_trail = .*?)^\}", TF, re.M | re.S)[1]
    wanted = "".join(re.findall(r"^  family_mail_\w+ +=.*?(?=^  [#\w]|\Z)", locals_, re.M | re.S))
    text = 'locals {\n  family_production_appliers = { bootstrap_role_name = "%s" }\n%s}\n' % (BOOT, wanted)
    with tempfile.TemporaryDirectory(prefix="family-watch-accounts-test-") as tmp:
        Path(tmp, "main.tf").write_text(text)
        out = subprocess.run(["terraform", "console", "-no-color"], capture_output=True, text=True, cwd=tmp, check=True, timeout=120,
                             input="jsonencode([local.family_mail_settings_policy, local.family_mail_no_copy_policy])\n")
    documents = json.loads(json.loads(out.stdout.strip()))  # the console quotes the string that jsonencode made
    return [json.loads(d) for d in documents], [len(d) for d in documents]


# Every call of the mail service that changes something, from AWS's service authorization reference for ses (Mail Manager's
# are under ses too): all but Get*, List*, Describe*, BatchGet*, Send* and the two TestRender*.
CHANGES = """AllowVendedLogDeliveryForResource ApplyTrackingConfigurationOverrides AssociateEmailIdentityCertificate CancelExportJob
CloneReceiptRuleSet CreateAddonInstance CreateAddonSubscription CreateAddressList CreateAddressListImportJob CreateArchive
CreateConfigurationSet CreateConfigurationSetEventDestination CreateConfigurationSetTrackingOptions CreateContact CreateContactList
CreateCustomVerificationEmailTemplate CreateDedicatedIpPool CreateDeliverabilityTestReport CreateDnsSetupUrl CreateEmailIdentity
CreateEmailIdentityPolicy CreateEmailTemplate CreateExportJob CreateImportJob CreateIngressPoint CreateMultiRegionEndpoint
CreateReceiptFilter CreateReceiptRule CreateReceiptRuleSet CreateRelay CreateRuleSet CreateTemplate CreateTenant
CreateTenantResourceAssociation CreateTrafficPolicy DeleteAddonInstance DeleteAddonSubscription DeleteAddressList DeleteArchive
DeleteConfigurationSet DeleteConfigurationSetEventDestination DeleteConfigurationSetTrackingOptions DeleteContact DeleteContactList
DeleteCustomVerificationEmailTemplate DeleteDedicatedIpPool DeleteEmailIdentity DeleteEmailIdentityPolicy DeleteEmailTemplate
DeleteIdentity DeleteIdentityPolicy DeleteIngressPoint DeleteMultiRegionEndpoint DeleteReceiptFilter DeleteReceiptRule
DeleteReceiptRuleSet DeleteRelay DeleteRuleSet DeleteSuppressedDestination DeleteTemplate DeleteTenant DeleteTenantResourceAssociation
DeleteTrafficPolicy DeleteVerifiedEmailAddress DeregisterMemberFromAddressList DisassociateEmailIdentityCertificate
PutAccountDedicatedIpWarmupAttributes PutAccountDeliveryAttributes PutAccountDetails PutAccountPricingAttributes
PutAccountSendingAttributes PutAccountSuppressionAttributes PutAccountVdmAttributes PutConfigurationSetArchivingOptions
PutConfigurationSetDeliveryOptions PutConfigurationSetReputationOptions PutConfigurationSetSendingOptions
PutConfigurationSetSuppressionOptions PutConfigurationSetTrackingOptions PutConfigurationSetVdmOptions PutDedicatedIpInPool
PutDedicatedIpPoolScalingAttributes PutDedicatedIpWarmupAttributes PutDeliverabilityDashboardOption
PutEmailIdentityConfigurationSetAttributes PutEmailIdentityDkimAttributes PutEmailIdentityDkimSigningAttributes
PutEmailIdentityFeedbackAttributes PutEmailIdentityMailFromAttributes PutIdentityPolicy PutSuppressedDestination
PutTenantSuppressionAttributes RegisterMemberToAddressList ReorderReceiptRuleSet ReplicateEmailIdentityDkimSigningKey
SetActiveReceiptRuleSet SetIdentityDkimEnabled SetIdentityFeedbackForwardingEnabled SetIdentityHeadersInNotificationsEnabled
SetIdentityMailFromDomain SetIdentityNotificationTopic SetReceiptRulePosition StartAddressListImportJob StartArchiveExport
StartArchiveSearch StopAddressListImportJob StopArchiveExport StopArchiveSearch TagResource UntagResource UpdateAccountSendingEnabled
UpdateArchive UpdateConfigurationSet UpdateConfigurationSetEventDestination UpdateConfigurationSetReputationMetricsEnabled
UpdateConfigurationSetSendingEnabled UpdateConfigurationSetTrackingOptions UpdateContact UpdateContactList
UpdateCustomVerificationEmailTemplate UpdateEmailIdentityPolicy UpdateEmailTemplate UpdateIngressPoint UpdateReceiptRule
UpdateRecommendation UpdateRelay UpdateReputationEntityCustomerManagedStatus UpdateReputationEntityPolicy UpdateRuleSet UpdateTemplate
UpdateTrafficPolicy VerifyDomainDkim VerifyDomainIdentity VerifyEmailAddress VerifyEmailIdentity""".split()


class Policies(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        (cls.settings, cls.copies), cls.sizes = rendered()

    def refused(self, document, who, action, resource="*"):
        # an SCP sits beside FullAWSAccess, so what it doesn't deny is not refused by it
        return policy.decide(document, who, action, resource) == "Deny"

    def arn(self, name):
        return f"arn:aws:iam::{PROD}:role/{name}"

    def test_only_the_applying_roles_change_production_s_mail(self):
        others = [self.arn(n) for n in ("family-prod-task", "family-terraform", "family-prod-terraform-2", "OrganizationAccountAccessRole")]
        others.append(f"arn:aws:iam::{PROD}:root")
        self.assertGreater(len(CHANGES), 130)
        for action in CHANGES:
            for who in others:
                self.assertTrue(self.refused(self.settings, who, f"ses:{action}"), (who, action))
            for name in (BOOT, "family-prod-terraform"):
                self.assertFalse(self.refused(self.settings, self.arn(name), f"ses:{action}"), (name, action))

    def test_sending_and_reading_stay(self):
        for action in ("ses:SendEmail", "ses:SendRawEmail", "ses:SendBulkEmail", "ses:GetAccount", "ses:ListArchives", "ses:GetConfigurationSet",
                       "iam:CreateRole", "s3:PutObject", "sns:Publish"):
            self.assertFalse(self.refused(self.settings, self.arn("family-prod-task"), action), action)

    def test_nobody_turns_on_copies(self):
        for action in ("PutConfigurationSetArchivingOptions", "CreateArchive", "UpdateArchive", "CreateRuleSet", "UpdateRuleSet", "CreateRelay",
                       "CreateIngressPoint", "CreateReceiptRule", "CreateAddonInstance", "CreateExportJob"):
            for name in (BOOT, "family-prod-terraform", "family-terraform", "OrganizationAccountAccessRole", "family-prod-task"):
                self.assertTrue(self.refused(self.copies, self.arn(name), f"ses:{action}"), (name, action))
        archive = f"arn:aws:ses:us-west-1:{PROD}:mailmanager-archive/a-example"
        self.assertTrue(self.refused(self.copies, self.arn(BOOT), "ses:CreateConfigurationSet", archive))

    def test_reports_about_mail_are_the_applies_alone_in_staging_too(self):
        for action in ("CreateConfigurationSetEventDestination", "UpdateConfigurationSetEventDestination", "PutAccountVdmAttributes", "PutConfigurationSetVdmOptions",
                       "SetIdentityNotificationTopic", "SetIdentityHeadersInNotificationsEnabled"):
            for name in ("family-task", "family-prod-task", "example-role"):
                self.assertTrue(self.refused(self.copies, self.arn(name), f"ses:{action}"), (name, action))
            for name in (BOOT, "family-prod-terraform", "family-terraform", "OrganizationAccountAccessRole"):
                self.assertFalse(self.refused(self.copies, self.arn(name), f"ses:{action}"), (name, action))

    def test_rules_that_are_there_already_cannot_be_put_to_work(self):
        for action in ("SetActiveReceiptRuleSet", "CloneReceiptRuleSet"):
            for name in (BOOT, "family-prod-terraform", "family-terraform", "OrganizationAccountAccessRole"):
                self.assertTrue(self.refused(self.copies, self.arn(name), f"ses:{action}"), (name, action))

    def test_what_the_applies_of_both_accounts_must_still_do(self):
        ordinary = ["CreateEmailIdentity", "PutEmailIdentityMailFromAttributes", "PutEmailIdentityFeedbackAttributes", "PutEmailIdentityDkimAttributes",
                    "PutEmailIdentityConfigurationSetAttributes", "CreateConfigurationSet", "DeleteConfigurationSet",
                    "CreateConfigurationSetEventDestination", "PutAccountSuppressionAttributes", "PutAccountDetails", "TagResource", "DeleteArchive",
                    "DeleteRuleSet", "DeleteReceiptRule"]
        sets = f"arn:aws:ses:us-west-1:{PROD}:configuration-set/family-prod-sign-in"
        for action in ordinary:
            for name in (BOOT, "family-prod-terraform", "family-terraform", "OrganizationAccountAccessRole"):
                self.assertFalse(self.refused(self.copies, self.arn(name), f"ses:{action}", sets), (name, action))
        self.assertFalse(self.refused(self.copies, self.arn("family-prod-task"), "ses:SendEmail"))

    def test_their_size_and_where_they_are_attached(self):
        for size in self.sizes:
            self.assertLess(size, 5120)
        block = lambda name: re.search(rf'^resource "aws_organizations_policy_attachment" "{name}" \{{\n(.*?)^\}}', TF, re.M | re.S)[1]
        self.assertIn("target_id = module.family_prod_account.account_id", block("family_prod_mail_settings"))
        self.assertEqual(re.findall(r"= (module\.\w+)\.account_id", block("family_mail_keeps_no_copy")), ["module.family_prod_account", "module.family_account"])
        watched = (ROOT / "family-watch.tf").read_text()
        for name in ("family_prod_mail_settings", "family_mail_keeps_no_copy"):
            self.assertIn(f"aws_organizations_policy.{name}", watched)
        for name, words in (("family-prod-mail-settings-guard", "how mail is sent"), ("family-mail-keeps-no-copy", "no copy of Family's mail")):
            watch.OURS["p"] = name
            self.assertIn(words, watch.rule("p", None)[0])
            del watch.OURS["p"]


def block(kind, name):
    return re.search(rf'^resource "{kind}" "{name}" \{{\n(.*?)^\}}', TF, re.M | re.S)[1]


class Wiring(unittest.TestCase):
    def test_the_two_accounts_records_and_no_digest(self):
        prefix = re.search(r'name => "(cloudtrail/AWSLogs/.*?)" \}', TF)[1]
        self.assertEqual(prefix, "cloudtrail/AWSLogs/${data.aws_organizations_organization.current.id}/${id}/CloudTrail/")
        trail = re.search(r"family_watch_trail = \{(.*?)\n  \}", TF, re.S)[1]
        self.assertEqual(re.findall(r"= (module\.\w+)\.account_id", trail), ["module.family_prod_account", "module.family_backup_account"])
        notification = block("aws_s3_bucket_notification", "security_audit")
        self.assertIn("for_each = local.family_watch_trail_prefixes", notification)
        self.assertIn("filter_prefix       = lambda_function.value", notification)
        self.assertIn('lambda_function_arn = aws_lambda_function.family_watch_accounts["read"].arn', notification)
        everywhere = "".join(p.read_text() for p in ROOT.glob("*.tf"))
        self.assertEqual(everywhere.count('resource "aws_s3_bucket_notification" "security_audit"'), 1)

    def test_what_each_function_may_do(self):
        functions = re.search(r"family_watch_accounts_functions = \{\n(.*?)^  \}", TF, re.M | re.S)[1]
        reader, sender = functions.split("    send = {")
        self.assertEqual(sorted(re.findall(r'"([a-z0-9]+:[A-Z]\w+)"', reader)), sorted(
            ["s3:GetObject", "kms:Decrypt", "kms:ViaService", "dynamodb:PutItem", "sqs:DeleteMessage", "sqs:GetQueueAttributes", "sqs:ReceiveMessage", "sqs:SendMessage"]))
        self.assertIn('[for prefix in values(local.family_watch_trail_prefixes) : "${aws_s3_bucket.security_audit.arn}/${prefix}*"]', reader)
        self.assertEqual(sorted(re.findall(r'"([a-z0-9]+:[A-Z]\w+)"', sender)), sorted(
            ["dynamodb:BatchWriteItem", "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query", "sts:AssumeRole", "ssm:GetParameterHistory",
             "sns:GetTopicAttributes", "sns:Publish"]))
        self.assertIn("concat(values(local.family_watch_mail_readers), values(local.family_watch_heartbeats))", sender)
        self.assertRegex(reader, r"only\s+= null")
        self.assertRegex(sender, r"only\s+= 1 ")
        self.assertIn('hash_key        = "untold"\n    projection_type = "ALL"', block("aws_dynamodb_table", "family_watch_accounts"))

    def test_the_roles_in_family_s_accounts(self):
        self.assertIn('Principal = { AWS = aws_iam_role.family_watch_accounts["send"].arn }', TF)
        self.assertEqual(TF.count("assume_role_policy = local.family_watch_sender_trust"), 4)
        for name, provider in (("production", "aws.family_prod"), ("staging", "aws.family")):
            made = block("aws_iam_role", f"family_watch_mail_read_{name}")
            self.assertRegex(made, rf"provider\s+= {provider}\n")
            self.assertRegex(made, r"name\s+= local\.family_watch_mail_reader_name\n")
            self.assertRegex(block("aws_iam_role_policy", f"family_watch_mail_read_{name}"), r"policy\s+= local\.family_watch_mail_read_policy")
        for name, provider in (("production", "aws.family_prod"), ("backup", "aws.family_backup")):
            made = block("aws_iam_role", f"family_watch_heartbeat_{name}")
            self.assertRegex(made, rf"provider\s+= {provider}\n")
            self.assertRegex(made, r"name\s+= local\.family_watch_heartbeat_name\n")
        everywhere = "".join(p.read_text() for p in ROOT.glob("*.tf"))
        self.assertNotRegex(everywhere, r"role\s+= aws_iam_role\.family_watch_heartbeat")  # no rights at all
        # the trail is being read before any of them is made in a watched account
        for name in ("mail_read_production", "heartbeat_production", "heartbeat_backup"):
            self.assertRegex(block("aws_iam_role", f"family_watch_{name}"), r"depends_on\s+= \[aws_s3_bucket_notification\.security_audit\]")
        given = re.search(r"family_watch_mail_read_policy = jsonencode\((.*?)\n  \}\)", TF, re.S)[1]
        self.assertEqual(re.findall(r'"(\w+:\w+)"', given), [
            "ses:DescribeActiveReceiptRuleSet", "ses:GetConfigurationSet", "ses:GetConfigurationSetEventDestinations",
            "ses:GetIdentityNotificationAttributes", "ses:ListArchives", "ses:ListConfigurationSets", "ses:ListIdentities", "ses:ListIngressPoints", "ses:ListReceiptRuleSets", "ses:ListRelays", "ses:ListRuleSets"])

    def test_the_zip_is_both_files_and_nothing_is_copied(self):
        self.assertRegex(TF, r'filename = "index.py"\s+content  = file\("\$\{path.module\}/scripts/family-watch-accounts.py"\)')
        self.assertRegex(TF, r'filename = "family_watch.py"\s+content  = file\("\$\{path.module\}/scripts/family-watch.py"\)')
        self.assertEqual(re.findall(r'handler = "index\.(\w+)"', TF), ["reader", "sender"])
        own = (ROOT / "scripts/family-watch-accounts.py").read_text()
        for name in ("clock", "when", "announced", "client", "why", "who"):
            self.assertNotRegex(own, rf"(?m)^def {name}\(")

    def test_what_fails_waits_and_is_tried_every_hour(self):
        self.assertIn("on_failure { destination = aws_sqs_queue.family_watch_accounts_failed.arn }", block("aws_lambda_function_event_invoke_config", "family_watch_accounts"))
        self.assertIn("visibility_timeout_seconds = 3600", block("aws_sqs_queue", "family_watch_accounts_failed"))
        self.assertLess(max(int(n) for n in re.findall(r"timeout = (\d+)", TF)), 3600)
        again = block("aws_lambda_event_source_mapping", "family_watch_accounts_failed")
        self.assertIn('function_name    = aws_lambda_function.family_watch_accounts["read"].arn', again)
        self.assertIn("batch_size       = 1", again)

    def test_the_clock_and_the_alarms(self):
        for run, every in (("messages", "rate(5 minutes)"), ("heartbeat", "rate(1 hour)"), ("mail", "rate(1 day)")):
            self.assertRegex(TF, rf'{run}\s+= "{re.escape(every)}"')
        for name, metric in (("heartbeat", "HeartbeatRead"), ("sender", "SenderRan")):
            alarm = block("aws_cloudwatch_metric_alarm", f"family_watch_accounts_{name}")
            self.assertIn(f'metric_name         = "{metric}"', alarm)
            self.assertIn('treat_missing_data  = "breaching"', alarm)
            self.assertRegex(alarm, r"actions_enabled\s+= local\.family_watch_accounts_armed\n")  # silent until data has arrived once
        self.assertIn("period              = 3600\n  evaluation_periods  = 4\n  datapoints_to_alarm = 4", block("aws_cloudwatch_metric_alarm", "family_watch_accounts_heartbeat"))
        self.assertIn("family_watch_accounts_armed = true", TF)
        failed = block("aws_cloudwatch_metric_alarm", "family_watch_accounts_failed")
        self.assertIn('treat_missing_data  = "notBreaching"', failed)
        self.assertNotIn("actions_enabled", failed)  # only a failure fills the queue, so it is on from the start
        self.assertNotIn("ok_actions", failed)
        self.assertIn("ApproximateNumberOfMessagesNotVisible", failed)  # where one is while it waits for its hour


if __name__ == "__main__":
    if "--a-large-file" in sys.argv:
        NOW[0] = watch.when("2026-12-28T20:06:00Z")
        a_large_file()
    else:
        unittest.main(buffer=True)
