#!/usr/bin/env python3
"""scripts/family-watch-accounts.py and family-watch-accounts.tf: what is done inside Family's production and backup accounts
reaches the owner in one plain sentence, and no copy of Family's mail can be turned on.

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
from fnmatch import fnmatchcase
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from types import SimpleNamespace
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
MGMT, PROD, BACK, STRANGE = "100000000001", "222222222222", "333333333333", "999999999999"
BOOT = "FamilyAccountBootstrapRole"
JUMP = "AROAEXAMPLEJUMPBOX"
os.environ.update(
    SNS_TOPIC_ARN="arn:example:topic", ANNOUNCED_PARAMETER="/example/announced", PEOPLE=json.dumps({"example-jumpbox": "the owner's jumpbox"}),
    ACCOUNTS=json.dumps({PROD: "production", BACK: "backup"}),
    APPLIERS=json.dumps({"production": [BOOT, "family-prod-terraform"], "backup": [BOOT, "family-backup-terraform"]}),
    JUMPBOX_ID=JUMP, JUMPBOXES=json.dumps(["i-primary", "i-second"]), TABLE="example-table", FAILED_QUEUE="failed", EAST_QUEUE="east",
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


def busy(**_):
    raise Failed("ThrottlingException")


class Failed(Exception):
    def __init__(self, code="ConditionalCheckFailedException"):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class Aws:
    """Every client in one. `files` is the trail bucket, `table` the DynamoDB table, `sent` what reached the owner."""

    def __init__(self, announced=(), broken=(), sets=None, archives=(), closed=()):
        self.files, self.table, self.sent, self.metrics, self.waiting, self.east = {}, {}, [], [], [], []
        self.calls, self.page, self.left = [], 4, 0
        self.destinations, self.receiving, self.active, self.manager = {}, {}, None, {}
        acc.SENDING.clear()  # another stand-in is another life of the function
        self.history, self.broken = list(announced), set(broken)
        self.sets, self.archives, self.closed, self.assumed, self.made = sets or {}, list(archives), closed, [], []
        self.hidden, self.shape, self.asked_history = [], {"ArchivingOptions": None}, 0

    def __call__(self, service, region=None, **keys):
        if service in self.broken:
            raise RuntimeError(f"{service} doesn't answer")
        self.made.append((service, region, keys.get("aws_access_key_id")))
        return self

    # S3, SNS, SSM, CloudWatch
    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.files[Key])}

    def publish(self, **kw):
        if "publish" in self.broken:
            raise RuntimeError("refused")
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
        self.metrics += [(Namespace, m["MetricName"], tuple(d["Value"] for d in m.get("Dimensions", []))) for m in MetricData]

    # DynamoDB
    def get_item(self, TableName, Key, ConsistentRead):
        self.calls.append("get_item")
        found = self.table.get((Key["pk"]["S"], Key["sk"]["S"]))
        return {"Item": found} if found else {}

    def put_item(self, TableName, Item):
        self.calls.append("put_item")
        self.table[(Item["pk"]["S"], Item["sk"]["S"])] = Item

    def batch_get_item(self, RequestItems):
        self.calls.append("batch_get_item")
        ((table, asked),) = RequestItems.items()
        keys = [(k["pk"]["S"], k["sk"]["S"]) for k in asked["Keys"]]
        assert asked["ConsistentRead"] and 0 < len(keys) <= 100 and len(set(keys)) == len(keys), keys[:3]
        left, keys = ([asked["Keys"][-1]], keys[:-1]) if self.left > 0 else ([], keys)  # as a busy table does
        self.left -= bool(left)
        out = {"Responses": {table: [self.table[k] for k in keys if k in self.table]}}
        return {**out, "UnprocessedKeys": {table: {**asked, "Keys": left}} if left else {}}

    def batch_write_item(self, RequestItems):
        self.calls.append("batch_write_item")
        ((table, requests),) = RequestItems.items()
        assert 0 < len(requests) <= 25
        left, requests = (requests[-1:], requests[:-1]) if self.left > 0 else ([], requests)
        self.left -= bool(left)
        for one in requests:
            if "PutRequest" in one:
                item = one["PutRequest"]["Item"]
                self.table[(item["pk"]["S"], item["sk"]["S"])] = item
            else:
                key = one["DeleteRequest"]["Key"]
                self.table.pop((key["pk"]["S"], key["sk"]["S"]), None)
        return {"UnprocessedItems": {table: left} if left else {}}

    def query(self, TableName, KeyConditionExpression, ExpressionAttributeValues, ConsistentRead, ExclusiveStartKey=0):
        self.calls.append("query")
        found = [v for k, v in self.table.items() if k[0] == ExpressionAttributeValues[":p"]["S"]]
        more = {"LastEvaluatedKey": ExclusiveStartKey + self.page} if len(found) > ExclusiveStartKey + self.page else {}
        return {"Items": found[ExclusiveStartKey:ExclusiveStartKey + self.page], **more}

    # SQS
    def queue(self, url):
        return {"failed": self.waiting, "east": self.east}[url]

    def receive_message(self, QueueUrl, WaitTimeSeconds=0, **_):
        shown = [b for b in self.queue(QueueUrl) if (QueueUrl, b) not in self.hidden][:10]
        self.hidden += [(QueueUrl, b) for b in shown]
        return {"Messages": [{"Body": b, "ReceiptHandle": b, "MessageId": "example-message"} for b in shown]}

    def delete_message(self, QueueUrl, ReceiptHandle):
        self.queue(QueueUrl).remove(ReceiptHandle)

    def send_message(self, QueueUrl, MessageBody):
        self.queue(QueueUrl).append(MessageBody)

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
                  **{"readOnly": True, "eid": f"assume-{key}", "responseElements": made, **more})


def took(aws, account="production", key=KEY):
    """The jumpbox takes an applying role, as the trail tells it."""
    acc.handle(assume(BOOT, key=key), account, aws)  # a role both accounts have


def key_of(account, n=1):
    return f"cloudtrail/AWSLogs/o-example/{account}/CloudTrail/us-east-1/2026/12/28/{account}_{n}=a.json.gz"


def arrive(aws, *records, account=PROD, n=1, body=None):
    """The trail writes a file and S3 names it."""
    key = key_of(account, n)
    aws.files[key] = body if body is not None else gzip.compress(json.dumps({"Records": list(records)}).encode())
    event = {"Records": [{"s3": {"bucket": {"name": "example-bucket"}, "object": {"key": quote(key)}}}]}
    acc.handler(event, make=aws)
    return event


def collect(aws):
    return acc.handler({"collect": True}, make=aws)


def announcement(start="20:00:00", end="20:30:00", what="the new role for backups, #1"):
    value = {"what": what, "from": f"2026-12-28T{start}Z", "until": f"2026-12-28T{end}Z"}
    return {"Version": 1, "Value": json.dumps(value), "LastModifiedDate": watch.when(value["from"])}


def texts(aws):
    return [m["Message"] for m in aws.sent]


def one(aws):
    (message,) = aws.sent
    return message["Subject"], message["Message"]


class Base(unittest.TestCase):
    def setUp(self):
        clock_at("20:06:00")
        acc.SENDING.clear()

    def told(self, rec, **aws):
        aws = Aws(**aws)
        arrive(aws, rec)
        return texts(aws)


class Records(Base):
    def test_a_stranger_s_change_is_one_sentence_at_once(self):
        aws = Aws()
        arrive(aws, record("UpdateAssumeRolePolicy"))
        subject, text = one(aws)
        self.assertEqual(text.split("\n\n")[0], 'Somebody using "example-stranger" changed who may take on the role "example-role" '
                         "in Family's production account, Monday 28 December at 12:05 Pacific time.")
        self.assertIn("NOBODY ANNOUNCED THIS", text)
        self.assertEqual(subject, "Family: something done in production. Nobody announced this")
        self.assertIn("UpdateAssumeRolePolicy (iam.amazonaws.com), event e-1", text)
        aws = Aws(announced=[announcement()])
        arrive(aws, record("UpdateAssumeRolePolicy"), account=BACK)
        self.assertIn("in Family's backup account", texts(aws)[0])
        self.assertNotIn("Expected", texts(aws)[0])
        self.assertIn("Something else was announced for that time: the new role for backups", texts(aws)[0])

    def test_every_call_in_the_list_has_words(self):
        for service, calls in acc.WORDS.items():
            for name in calls:
                source = {"organizations": "organizations"}.get(service, service)
                for error in ({}, {"errorCode": "AccessDenied"}):
                    (text,) = self.told(record(name, source, **error))
                    self.assertNotIn("made the call", text, name)
                    self.assertNotIn("describe", text, name)
                    if error:
                        self.assertIn(f"tried to {calls[name][0]} ", text, name)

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

    def test_reading_and_sending_are_never_reported(self):
        for source, name, more in (("iam", "GetRole", {"readOnly": True}), ("iam", "ListRoles", {"readOnly": None}), ("ses", "GetAccount", {"readOnly": True}),
                                   ("cloudtrail", "LookupEvents", {"readOnly": True}), ("ses", "SendEmail", {}), ("ses", "SendRawEmail", {}),
                                   ("s3", "CreateBucket", {}), ("ec2", "RunInstances", {}), ("iam", "GetUser", {"readOnly": True, "errorCode": "AccessDenied"})):
            for who in (STRANGER, APPLY):
                aws = Aws()
                arrive(aws, record(name, source, who, **more))
                self.assertEqual((aws.sent, aws.table), ([], {}), name)
        self.assertEqual(self.told(record("GetAccountSummary", identity=ROOT_USER, readOnly=True)), [])

    def test_anything_the_root_user_does_and_any_sign_in(self):
        (text,) = self.told(record("RunInstances", "ec2", ROOT_USER))
        self.assertIn('Somebody signed in as the root user of Family\'s production account made the call "RunInstances" (ec2)', text)
        signin = dict(source="signin", asked=None, eventType="AwsConsoleSignIn")
        for who in (ROOT_USER, STRANGER, APPLY):
            (text,) = self.told(record("ConsoleLogin", identity=who, responseElements={"ConsoleLogin": "Success"}, **signin))
            self.assertIn("signed in to AWS's website in Family's production account", text)
        (text,) = self.told(record("ConsoleLogin", identity=ROOT_USER, responseElements={"ConsoleLogin": "Failure"}, errorMessage="Failed authentication", **signin))
        self.assertIn("tried to sign in to AWS's website", text)
        self.assertIn("AWS refused it.", text)
        (text,) = self.told(record("SwitchRole", identity=STRANGER, **signin))
        self.assertIn("switched to another role on AWS's website", text)

    def test_an_aws_service_acting_by_itself_is_not_reported(self):
        linked = role("AWSServiceRoleForExample")
        linked["sessionContext"]["sessionIssuer"]["arn"] = f"arn:aws:iam::{PROD}:role/aws-service-role/example.amazonaws.com/AWSServiceRoleForExample"
        for who, more in ((SERVICE, {}), (linked, {}), ({"invokedBy": "example.amazonaws.com"}, {}), (STRANGER, {"eventType": "AwsServiceEvent"})):
            self.assertEqual(self.told(record("CreateRole", identity=who, **more)), [], who)
        self.assertEqual(self.told(assume(identity=SERVICE)), [])
        # leaving is reported all the same
        self.assertEqual(len(self.told(record("CloseAccount", "organizations", SERVICE))), 1)
        # a service that acts with a person's session is that person acting
        through = {**STRANGER, "invokedBy": "cloudformation.amazonaws.com"}
        (text,) = self.told(record("CreateRole", identity=through))
        self.assertIn("NOBODY ANNOUNCED THIS", text)

    def test_taking_on_an_applying_role_is_quiet_only_from_a_jumpbox(self):
        for session in ("i-primary", "i-second"):
            for target in (BOOT, "family-prod-terraform"):
                aws = Aws()
                arrive(aws, assume(target, caller(JUMP, session)))
                self.assertEqual((aws.sent, [k[0] for k in aws.table]), ([], ["session"]), (target, session))
        self.assertEqual(self.told(assume(identity=caller(), errorCode="Throttling")), [])
        for who, words in ((caller(JUMP, "i-other"), "with the jumpbox's role, not on one of the jumpboxes"),
                           (caller("AROAEXAMPLEOTHER", "i-primary"), "Somebody from another account"),
                           (caller(JUMP, "i-primary-not"), "not on one of the jumpboxes"),
                           (STRANGER, 'using "example-stranger"'), (APPLY, "using the applying role")):
            aws = Aws(announced=[announcement()])
            arrive(aws, assume(identity=who))
            subject, text = one(aws)
            self.assertIn(words, text)
            self.assertIn('took on the role "family-prod-terraform", which can change everything', text)
            self.assertIn("NOBODY ANNOUNCED THIS", text)
        self.assertIn("family-backup-terraform", self.told_in_backup(assume("family-backup-terraform", STRANGER)))
        self.assertEqual(self.told(assume("family-prod-task", STRANGER)), [])
        (text,) = self.told(record("AssumeRoleWithWebIdentity", "sts", {"type": "WebIdentityUser"}, readOnly=True,
                                   asked={"roleArn": f"arn:aws:iam::{PROD}:role/{BOOT}"}))
        self.assertIn(BOOT, text)

    def told_in_backup(self, rec):
        aws = Aws()
        arrive(aws, rec, account=BACK)
        return texts(aws)[0]

    def test_a_refused_try_is_reported_even_when_the_record_says_nothing(self):
        for source, name in (("iam", "CreateUser"), ("ses", "PutAccountDetails"), ("cloudtrail", "StopLogging"), ("sts", "AssumeRole"),
                             ("organizations", "LeaveOrganization"), ("mailmanager", "CreateRelay")):
            for asked in (None, {}):
                for who in (STRANGER, APPLY, caller()):
                    with self.subTest(name, asked=asked, who=who["type"]):
                        aws = Aws(announced=[announcement()])
                        arrive(aws, record(name, source, who, asked=asked, errorCode="AccessDenied", readOnly=None))
                        subject, text = one(aws)  # at once, an apply's too
                        self.assertIn("tried to ", text)
                        self.assertIn("AWS refused it.", text)
                        self.assertNotIn("Expected", text)

    def test_a_call_that_only_failed(self):
        for who in (APPLY, caller()):
            aws = Aws()
            arrive(aws, record("CreateRole", identity=who, errorCode="EntityAlreadyExistsException"))
            self.assertEqual((aws.sent, aws.table), ([], {}))
        (text,) = self.told(record("CreateRole", errorCode="EntityAlreadyExistsException"))
        self.assertIn("and it didn't work.", text)

    def test_a_late_record_says_so(self):
        for at, late in (("19:06:00", False), ("19:05:00", True)):
            self.assertEqual("THIS MESSAGE IS LATE" in self.told(record("CreateRole", at=at))[0], late)

    def test_what_cannot_be_looked_up_or_described_is_reported_all_the_same(self):
        aws = Aws(broken=("ssm",))
        arrive(aws, record("CreateRole"))
        self.assertIn("couldn't check whether this was announced", texts(aws)[0])
        self.assertNotIn("NOBODY", texts(aws)[0])
        aws = Aws()
        senseless = record("CreateRole")
        del senseless["eventTime"]
        arrive(aws, senseless, record("DeleteRole", eid="e-2"))
        self.assertEqual(len(aws.sent), 2)
        self.assertIn("couldn't put it into words", texts(aws)[0])
        aws = Aws()
        arrive(aws, record("CreateRole", identity=APPLY, eventTime="not a time"))
        self.assertIn("couldn't put it into words", texts(aws)[0])
        aws = Aws(broken=("dynamodb",))  # it can't tell whether it was sent: better twice than never
        arrive(aws, record("CreateRole"))
        self.assertEqual(len(aws.sent), 1)

    def test_a_subject_sns_takes(self):
        aws = Aws(broken=("ssm",))
        arrive(aws, record("CreateRole", errorCode="AccessDenied"))
        arrive(aws, record("CreateRole", identity=APPLY, eid="e-2"))
        clock_at("20:30:00")
        collect(aws)
        self.assertEqual(len(aws.sent), 2)
        for message in aws.sent:
            self.assertLessEqual(len(message["Subject"]), 100)
            self.assertTrue(message["Subject"].isascii())


class Applies(Base):
    def change(self, n, at, name="PutRolePolicy", who=APPLY, **more):
        return record(name, identity=who, eid=f"e-{n}", at=at, asked={"roleName": f"role-{n}"}, **more)

    def test_one_message_for_an_apply_over_three_files_and_ten_minutes(self):
        aws = Aws(announced=[announcement()])
        took(aws)
        for n, at in ((1, "20:05:00"), (2, "20:10:00"), (3, "20:15:00")):
            clock_at(at)
            arrive(aws, self.change(n, at), n=n)
            collect(aws)
        clock_at("20:29:59")
        collect(aws)
        self.assertEqual(aws.sent, [])
        clock_at("20:30:00")
        collect(aws)
        subject, text = one(aws)
        self.assertEqual(subject, "Family: an apply changed production, as expected")
        self.assertEqual(text.split("\n\n")[0], f'An apply (role "{BOOT}") made 3 changes in Family\'s production account, '
                         "from Monday 28 December at 12:05 Pacific time to Monday 28 December at 12:15 Pacific time:\n"
                         + "\n".join(f'- changed what the role "role-{n}" may do' for n in (1, 2, 3)))
        self.assertIn("Expected: the new role for backups, #1", text)
        self.assertEqual(aws.asked_history, 1)
        collect(aws)
        self.assertEqual(len(aws.sent), 1)
        self.assertFalse([k for k in aws.table if k[0].startswith("apply#")])

    def test_expected_only_if_every_change_is_in_the_announced_time(self):
        for said, words in (([announcement(end="20:09:00")], "Only part of it falls in an announced time: the new role"), ([], "NOBODY ANNOUNCED THIS")):
            clock_at("20:11:00")
            aws = Aws(announced=said)
            took(aws)
            arrive(aws, self.change(1, "20:05:00"), self.change(2, "20:10:00"))
            clock_at("20:30:00")
            collect(aws)
            subject, text = one(aws)
            self.assertEqual(subject, "Family: an apply changed production. Nobody announced this")
            self.assertIn(words, text)
            self.assertNotIn("Expected", text)

    def test_each_account_has_its_own_message(self):
        aws = Aws()
        took(aws)
        took(aws, "backup")
        arrive(aws, self.change(1, "20:05:00"))
        arrive(aws, record("CreateRole", identity={**role("family-backup-terraform", BACK), "accessKeyId": KEY}, eid="b-1"), account=BACK)
        clock_at("20:30:00")
        collect(aws)
        self.assertEqual(sorted(m["Subject"] for m in aws.sent),
                         [f"Family: an apply changed {a}. Nobody announced this" for a in ("backup", "production")])

    def test_a_stranger_s_change_during_an_apply_comes_at_once(self):
        aws = Aws(announced=[announcement()])
        took(aws)
        arrive(aws, self.change(1, "20:05:00"), self.change(2, "20:05:30", who=STRANGER))
        subject, text = one(aws)
        self.assertIn('Somebody using "example-stranger"', text)
        self.assertIn("NOBODY ANNOUNCED THIS", text)
        self.assertNotIn("Expected", text)
        clock_at("20:30:00")
        collect(aws)
        self.assertNotIn("role-2", texts(aws)[1])
        # nor does another account's role of the same name count as this account's apply
        aws = Aws()
        arrive(aws, self.change(3, "20:05:00", who=role(BOOT, STRANGE)))
        self.assertEqual(len(aws.sent), 1)

    def test_the_longest_is_fifteen_lines_and_then_how_many_more(self):
        aws = Aws()
        took(aws)
        arrive(aws, *[self.change(n, f"20:05:{n:02d}") for n in range(20)], self.change(30, "20:05:40"),
               record("PutRolePolicy", identity=APPLY, eid="again", at="20:05:00", asked={"roleName": "role-0"}))
        clock_at("20:30:00")
        collect(aws)
        (text,) = texts(aws)
        listed = text.split("\n\n")[0].split("\n")[1:]
        self.assertEqual(len(listed), 16)
        self.assertIn('- changed what the role "role-0" may do (2 times)', listed)
        self.assertEqual(listed[-1], "and 6 more")
        self.assertIn("made 22 changes", text)

    def test_a_trickle_cannot_hold_the_message_back(self):
        aws = Aws()
        for n in range(7):
            at = f"{20 + (n * 10) // 60}:{(n * 10) % 60:02d}:00"
            clock_at(at)
            arrive(aws, self.change(n, at), n=n)
            collect(aws)
            self.assertEqual(len(aws.sent), 0 if n < 6 else 1, at)


class Sessions(Base):
    """An applying role's name doesn't say who used it: only what the jumpbox's own sessions changed is an apply's."""

    def change(self, n, key=KEY, at="20:05:00"):
        who = {**role(BOOT), "accessKeyId": key} if key else role(BOOT)
        return record("PutRolePolicy", identity=who, eid=f"e-{n}", at=at, asked={"roleName": f"role-{n}"})

    def sent_after_quiet(self, aws):
        clock_at("20:30:00")
        collect(aws)
        return {m["Subject"]: m["Message"] for m in aws.sent}

    def test_a_session_somebody_else_took_during_an_announced_apply(self):
        aws = Aws(announced=[announcement()])
        took(aws)
        arrive(aws, assume(identity=STRANGER, key="ASIAEXAMPLESTRANGER"))
        aws.sent.clear()
        arrive(aws, self.change(1), self.change(2, "ASIAEXAMPLESTRANGER"), self.change(3, "ASIAEXAMPLEUNSEEN"))
        self.assertEqual(aws.sent, [])
        told = self.sent_after_quiet(aws)
        apply = told.pop("Family: an apply changed production, as expected")
        self.assertIn("role-1", apply)
        self.assertNotIn("role-2", apply)
        other = told.pop("Family: production changed in a session the jumpbox didn't take")
        self.assertIn(f'Somebody used the applying role "{BOOT}" in a session that the jumpbox didn\'t take, and made 1 change', other)
        self.assertIn('"role-2"', other)
        self.assertIn("NOBODY ANNOUNCED THIS", other)
        self.assertNotIn("Expected", other)
        unseen = told.pop("Family: production changed. We couldn't check whose session it was")
        self.assertIn('"role-3"', unseen)
        self.assertIn("we couldn't check whose session it was", unseen)
        self.assertNotIn("NOBODY", unseen)
        self.assertNotIn("Expected", unseen)
        self.assertEqual(told, {})

    def test_every_taking_of_an_applying_role_is_noted_with_who_took_it(self):
        for who, by in ((caller(), "jumpbox"), (caller(JUMP, "i-other"), "other"), (STRANGER, "other"), (SERVICE, "other"), (APPLY, "other")):
            aws = Aws()
            arrive(aws, assume(identity=who))
            self.assertEqual([v["by"]["S"] for k, v in aws.table.items() if k[0] == "session"], [by], who)
        for rec in (assume(errorCode="Throttling"), assume(errorCode="AccessDenied"), assume("family-prod-task", STRANGER)):
            aws = Aws()
            arrive(aws, rec)
            self.assertFalse([k for k in aws.table if k[0] == "session"])

    def test_the_session_s_record_may_come_after_the_change(self):
        aws = Aws(announced=[announcement()])
        arrive(aws, self.change(1), n=1)
        clock_at("20:10:00")
        arrive(aws, assume(), n=2)
        self.assertEqual(list(self.sent_after_quiet(aws)), ["Family: an apply changed production, as expected"])

    def test_a_change_without_an_access_key_is_not_an_apply_s(self):
        aws = Aws(announced=[announcement()])
        took(aws)
        arrive(aws, self.change(1, None))
        self.assertEqual(list(self.sent_after_quiet(aws)), ["Family: production changed. We couldn't check whose session it was"])

    def test_two_applies_in_one_window_are_one_message_and_another_account_s_session_is_not_this_one_s(self):
        aws = Aws(announced=[announcement()])
        took(aws, key="ASIAEXAMPLEFIRST")
        took(aws, key="ASIAEXAMPLESECOND")
        arrive(aws, self.change(1, "ASIAEXAMPLEFIRST"), self.change(2, "ASIAEXAMPLESECOND"))
        ((subject, text),) = self.sent_after_quiet(aws).items()
        self.assertEqual(subject, "Family: an apply changed production, as expected")
        self.assertIn("made 2 changes", text)
        clock_at("20:06:00")
        aws = Aws()
        took(aws, account="backup")
        arrive(aws, self.change(3))
        self.assertEqual(list(self.sent_after_quiet(aws)), ["Family: production changed. We couldn't check whose session it was"])

    def test_a_session_that_cannot_be_noted_is_tried_again(self):
        for who in (caller(), STRANGER):
            aws = Aws()
            aws.batch_write_item = busy
            with self.assertRaises(RuntimeError):
                arrive(aws, assume(identity=who))

    def test_no_key_is_kept_or_sent(self):
        aws = Aws()
        took(aws)
        arrive(aws, self.change(1), self.change(2, "ASIAEXAMPLESTRANGER"))
        (marker,) = [v for k, v in aws.table.items() if k[0] == "session"]
        self.assertEqual(int(marker["expires"]["N"]) - int(NOW[0].timestamp()), 86400)
        kept = json.dumps([list(aws.table), list(aws.table.values())])
        self.sent_after_quiet(aws)
        for secret in (KEY, "ASIAEXAMPLESTRANGER", "example-session-token"):
            self.assertNotIn(secret, kept + json.dumps(aws.sent))

    def test_a_lookup_that_fails_keeps_no_message_back(self):
        def failing(partition):
            def batch_get_item(RequestItems):
                ((_, asked),) = RequestItems.items()
                if asked["Keys"][0]["pk"]["S"] == partition:
                    raise Failed("InternalServerError")
                return Aws.batch_get_item(aws, RequestItems)
            return batch_get_item
        # whether it was sent already can't be looked up: it goes
        aws = Aws(announced=[announcement()])
        took(aws)
        arrive(aws, self.change(1))
        aws.batch_get_item = failing("sent")
        self.assertEqual(list(self.sent_after_quiet(aws)), ["Family: an apply changed production, as expected"])
        self.assertFalse([k for k in aws.table if k[0].startswith("apply#")])
        # whose session it was can't be looked up: it goes, and says so
        clock_at("20:06:00")
        aws = Aws(announced=[announcement()])
        took(aws)
        arrive(aws, self.change(1))
        aws.batch_get_item = failing("session")
        ((subject, text),) = self.sent_after_quiet(aws).items()
        self.assertEqual(subject, "Family: production changed. We couldn't check whose session it was")
        self.assertNotIn("Expected", text)
        # the note that it was sent can't be written: it is let go all the same
        clock_at("20:06:00")
        aws = Aws()
        arrive(aws, self.change(1), self.change(2))
        def only_deletes(RequestItems):
            ((_, requests),) = RequestItems.items()
            if "PutRequest" in requests[0]:
                raise Failed("ThrottlingException")
            return Aws.batch_write_item(aws, RequestItems)
        aws.batch_write_item = only_deletes
        self.sent_after_quiet(aws)
        self.assertEqual((len(aws.sent), [k for k in aws.table if k[0].startswith("apply#")]), (1, []))
        # one sent before that can't be let go holds no other back
        clock_at("20:06:00")
        aws = Aws()
        arrive(aws, self.change(1), self.change(2))
        aws.table[("sent", "e-1")] = {"pk": {"S": "sent"}, "sk": {"S": "e-1"}}
        aws.batch_write_item = busy
        clock_at("20:30:00")
        self.assertEqual(collect(aws), "failed")
        self.assertEqual(len(aws.sent), 1)
        self.assertIn("role-2", aws.sent[0]["Message"])


class Logs(Base):
    def test_part_one_s_log_has_no_error_s_text_either(self):
        class Loud(Exception):
            response = {"Error": {"Code": "ThrottlingException"}}

        def loud(*_, **__):
            raise Loud("ASIAEXAMPLEKEY example-token")

        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(watch.handler({"probe": True}, make=loud), "probe failed")
        self.assertIn("Loud ThrottlingException", out.getvalue())
        self.assertNotIn("example-token", out.getvalue())

    def test_no_error_s_text_reaches_the_log(self):
        secret = "ASIAEXAMPLEKEY example-token someone@example.com"

        class Loud(Exception):
            response = {"Error": {"Code": "ThrottlingException", "Message": secret}}

        def loud(*_, **__):
            raise Loud(secret)

        def printed(prepare, event):
            aws = Aws()
            prepare(aws)
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                try:
                    acc.handler(event, make=aws)
                except RuntimeError as error:
                    print(error)  # what Lambda would log
            self.assertNotIn(secret, out.getvalue())
            return out.getvalue()

        file = {"Records": [{"s3": {"bucket": {"name": "b"}, "object": {"key": key_of(PROD)}}}]}
        kept = {"pk": {"S": "apply#production"}, "sk": {"S": "e-1"}, "change": {"S": json.dumps(
            {"id": "e-1", "at": "2026-12-28T19:00:00Z", "arrived": "2026-12-28T19:00:00Z", "line": "x", "role": "r", "session": "s"})}}

        def one_record(method):
            def prepare(aws):
                aws.files[key_of(PROD)] = gzip.compress(json.dumps({"Records": [record("CreateRole")]}).encode())
                setattr(aws, method, loud)
            return prepare

        def waiting(method):
            def prepare(aws):
                aws.table[("apply#production", "e-1")] = kept
                setattr(aws, method, loud)
            return prepare

        said = [printed(one_record(m), file) for m in ("get_object", "publish", "batch_get_item", "put_item", "put_metric_data")]
        said += [printed(waiting(m), {"collect": True}) for m in ("query", "batch_get_item", "batch_write_item", "publish", "get_topic_attributes")]
        def looking(method):
            def prepare(aws):
                aws.archives = [("production", {"ArchiveName": "kept"})]
                setattr(aws, method, loud)
            return prepare

        said += [printed(looking(m), {"mail": True}) for m in ("assume_role", "list_archives", "publish")]
        said.append(printed(lambda aws: setattr(aws, "receive_message", loud), {"retry": True}))
        self.assertTrue(all("Loud ThrottlingException" in text for text in said), said)


class OnceAndOnly(Base):
    def test_the_same_record_twice_is_told_once(self):
        aws = Aws()
        arrive(aws, record("CreateRole"), record("CreateRole"))
        arrive(aws, record("CreateRole"), n=2)
        self.assertEqual(len(aws.sent), 1)
        (marker,) = [v for k, v in aws.table.items() if k[0] == "sent"]
        self.assertEqual(int(marker["expires"]["N"]) - int(NOW[0].timestamp()), 86400)
        aws = Aws()
        change = record("CreateRole", identity=APPLY)
        arrive(aws, change)
        clock_at("20:18:00")
        arrive(aws, change)  # again: the apply is no busier for it
        clock_at("20:21:00")
        collect(aws)
        self.assertIn("made 1 change in", texts(aws)[0])
        arrive(aws, change)
        clock_at("20:50:00")
        collect(aws)
        self.assertEqual(len(aws.sent), 1)

    def test_a_send_that_fails_loses_nothing_and_marks_nothing(self):
        aws = Aws(broken=("publish",))
        with self.assertRaises(RuntimeError):  # Lambda tries again, then the queue has it
            arrive(aws, record("CreateRole"))
        self.assertEqual(aws.table, {})
        aws.broken = set()
        arrive(aws, record("CreateRole"))
        self.assertEqual(len(aws.sent), 1)

    def test_one_that_cannot_be_sent_holds_up_no_other(self):
        aws = Aws()
        aws.publish = lambda **kw: (_ for _ in ()).throw(RuntimeError("no")) if "DeleteRole" in kw["Message"] else aws.sent.append(kw)
        with self.assertRaises(RuntimeError):
            arrive(aws, record("DeleteRole"), record("CreateRole", eid="e-2"))
        self.assertEqual(len(aws.sent), 1)

    def test_what_an_apply_changed_is_kept_until_its_message_has_gone(self):
        aws = Aws()
        for account, identity, n in ((PROD, APPLY, 1), (BACK, role(BOOT, BACK), 2)):
            arrive(aws, record("CreateRole", identity=identity, eid=f"e-{n}"), account=account)
        clock_at("20:30:00")
        aws.metrics = []
        aws.publish = lambda **kw: (_ for _ in ()).throw(RuntimeError("no")) if "backup" in kw["Subject"] else aws.sent.append(kw)
        self.assertEqual(collect(aws), "failed")
        self.assertEqual((len(aws.sent), aws.metrics), (1, []))
        self.assertEqual([k for k in aws.table if k[0] not in ("sent", "sending")], [("apply#backup", "e-2")])
        self.assertNotIn(("sent", "e-2"), aws.table)
        del aws.publish
        self.assertEqual(collect(aws), "done")
        self.assertEqual((len(aws.sent), aws.metrics), (2, [("Family/Watch", "Collected", ())]))

    def test_an_apply_s_change_that_cannot_be_kept_is_tried_again(self):
        aws = Aws()
        aws.batch_write_item = busy
        with self.assertRaises(RuntimeError):
            arrive(aws, record("CreateRole", identity=APPLY))


class StillLooking(Base):
    def test_each_file_read_is_counted_for_its_account(self):
        aws = Aws()
        arrive(aws, record("GetRole", readOnly=True))
        arrive(aws, account=BACK)
        self.assertEqual(aws.metrics, [("Family/Watch", "TrailRead", ("production",)), ("Family/Watch", "TrailRead", ("backup",))])

    def test_a_file_that_cannot_be_read_is_not_silent(self):
        aws = Aws()
        with self.assertRaises(RuntimeError):
            arrive(aws, body=b"not a gzip")
        self.assertEqual(aws.metrics, [])
        aws.files[key_of(BACK)] = gzip.compress(json.dumps({"Records": [record("CreateRole")]}).encode())
        both = [{"s3": {"bucket": {"name": "b"}, "object": {"key": key_of(a)}}} for a in (PROD, BACK)]
        with self.assertRaises(RuntimeError):  # the other one is read all the same
            acc.handler({"Records": both}, make=aws)
        self.assertEqual((len(aws.sent), aws.metrics), (1, [("Family/Watch", "TrailRead", ("backup",))]))
        for body in (b"\x1f\x8b\x08\x00broken", gzip.compress(b"{}")):
            with self.assertRaises(RuntimeError):
                arrive(Aws(), body=body)
        self.assertIn('metric_name         = "ApproximateNumberOfMessagesVisible"', TF)
        self.assertIn("on_failure { destination = aws_sqs_queue.family_watch_accounts_failed.arn }", TF)

    def test_what_waits_is_tried_every_hour_and_leaves_once_done(self):
        aws = Aws()
        aws.files = {key_of(PROD, 1): b"not a gzip", key_of(PROD, 2): gzip.compress(json.dumps({"Records": [record("CreateRole")]}).encode())}
        def waiting(n):
            return json.dumps({"requestPayload": {"Records": [{"s3": {"bucket": {"name": "b"}, "object": {"key": key_of(PROD, n)}}}]}})
        aws.waiting = [waiting(1), waiting(2)]
        self.assertEqual(acc.handler({"retry": True}, make=aws), "failed")  # raises nothing: it would join the queue itself
        self.assertEqual((aws.waiting, len(aws.sent)), ([waiting(1)], 1))
        aws.files[key_of(PROD, 1)] = gzip.compress(b'{"Records": []}')
        aws.hidden = []
        self.assertEqual(acc.handler({"retry": True}, make=aws), "done")
        self.assertEqual(aws.waiting, [])
        aws.waiting, aws.hidden = [json.dumps({"requestPayload": {"mail": True}}), '{"requestPayload": {"other": 1}}', "not JSON"], []
        self.assertEqual(acc.handler({"retry": True}, make=aws), "failed")
        self.assertEqual(len(aws.waiting), 2)  # the mail look is done, and what nobody knows stays for the alarm

    def test_s3_s_own_test_event_is_nothing(self):
        self.assertEqual(acc.handler({"Event": "s3:TestEvent"}, make=Aws()), "done")

    def test_the_collecting_run_is_counted_only_when_a_report_could_go(self):
        for broken in ("sns", "ssm", "dynamodb"):
            aws = Aws(broken=(broken,))
            self.assertEqual(collect(aws), "failed", broken)
            self.assertEqual(aws.metrics, [])


class Mail(Base):
    def look(self, aws):
        acc.handler({"mail": True}, make=aws)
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


def sign_in(name, result, who=ROOT_USER, **more):
    return record(name, "signin", who, asked=None, eventType="AwsConsoleSignIn", responseElements={name: result}, **more)


def sso(name="CreateRole", **more):
    who = role("AWSServiceRoleForSSO")
    who["sessionContext"]["sessionIssuer"]["arn"] = f"arn:aws:iam::{PROD}:role/aws-service-role/sso.amazonaws.com/AWSServiceRoleForSSO"
    who["invokedBy"] = "sso.amazonaws.com"
    return record(name, identity=who, asked={"roleName": "AWSReservedSSO_AdministratorAccess_0"}, **more)


SECRET_ROLE = "AWSReservedSSO_AdministratorAccess_0"


def refusal(target, account=PROD, who="example-dev"):
    """What AWS writes for a refused AssumeRole: often nothing of what was asked."""
    return f"User: arn:aws:sts::{MGMT}:assumed-role/{who}/s is not authorized to perform: sts:AssumeRole on resource: " \
           f"arn:aws:iam::{account}:role/{target}"


def from_main(target=BOOT, account=PROD, who="example-dev", eid="m-1", name="AssumeRole", code="AccessDenied", **more):
    identity = {"type": "AssumedRole", "accountId": MGMT, "principalId": f"AROAEXAMPLE:{more.pop('session', 's')}",
                "sessionContext": {"sessionIssuer": {"userName": who, "accountId": MGMT, "arn": f"arn:aws:iam::{MGMT}:role/{who}"}}}
    detail = record(name, "sts", identity, eid=eid, asked=None, errorCode=code, recipientAccountId=MGMT,
                    errorMessage=refusal(target, account, who), **more)
    return {"source": "aws.sts", "detail-type": "AWS API Call via CloudTrail", "detail": detail}


class Review(Base):
    def test_identity_center_giving_somebody_a_way_in_is_said_at_once(self):
        for name, words in (("CreateRole", "made a new role"), ("AttachRolePolicy", "changed what the role"), ("CreateSAMLProvider", "added a new way to sign in")):
            aws = Aws(announced=[announcement()])
            arrive(aws, sso(name))
            subject, text = one(aws)
            self.assertIn("Somebody in the main account, through IAM Identity Center (which decides who can get in), " + words, text)
            self.assertIn("Family's production account", text)
            self.assertNotIn("Expected", text)
        (text,) = self.told(sso(errorCode="AccessDenied"))
        self.assertIn("tried to make a new role", text)
        self.assertEqual(self.told(sso("GetRole", readOnly=True)), [])

    def test_taking_a_role_that_identity_center_gives_a_person(self):
        asked = {"roleArn": f"arn:aws:iam::{PROD}:role/aws-reserved/sso.amazonaws.com/us-west-1/{SECRET_ROLE}"}
        (text,) = self.told(record("AssumeRoleWithSAML", "sts", {"type": "SAMLUser"}, asked=asked, readOnly=True))
        self.assertIn(f'Somebody signing in through IAM Identity Center took on the role "{SECRET_ROLE}", a way in', text)
        self.assertNotIn("which can change everything", text)

    def test_a_queued_run_of_the_clock_s_is_done_with(self):
        aws = Aws()
        aws.waiting = [json.dumps({"requestPayload": {run: True}}) for run in ("collect", "retry", "mail")]
        self.assertEqual(acc.handler({"retry": True}, make=aws), "done")
        self.assertEqual((aws.waiting, aws.sent, aws.assumed), ([], [], []))

    def test_a_refused_try_from_the_main_account(self):
        for target, account, name in ((BOOT, PROD, "production"), ("family-prod-terraform", PROD, "production"), ("family-backup-terraform", BACK, "backup")):
            aws = Aws(announced=[announcement()])
            self.assertEqual(acc.handler(from_main(target, account), make=aws), "done")
            subject, text = one(aws)
            self.assertIn(f'Somebody using "example-dev" (in the main account) tried to take on the role "{target}", which can change everything '
                          f"in Family's {name} account", text)
            self.assertIn("AWS refused it.", text)
            self.assertNotIn("Expected", text)
        for event in (from_main("family-terraform", "100000000002"), from_main("family-prod-task"), from_main(BOOT, STRANGE),
                      from_main(who="example-jumpbox", session="i-primary", code="Throttling")):
            aws = Aws()
            acc.handler(event, make=aws)
            self.assertEqual(aws.sent, [], event)
        aws = Aws()
        acc.handler(from_main(who="example-jumpbox", session="i-primary"), make=aws)
        self.assertIn("The owner's jumpbox (in the main account) tried to", texts(aws)[0])

    def test_what_us_east_1_could_not_forward_comes_home_and_is_sent(self):
        aws = Aws()
        aws.east = [json.dumps(from_main())]
        self.assertEqual(acc.handler({"retry": True}, make=aws), "done")
        self.assertEqual((aws.east, aws.waiting, len(aws.sent)), ([], [], 1))
        aws = Aws(broken=("publish",))
        aws.east = [json.dumps(from_main())]
        self.assertEqual(acc.handler({"retry": True}, make=aws), "failed")
        self.assertEqual((aws.east, len(aws.waiting)), ([], 1))  # in the queue that has the alarm

    def test_a_flood_is_one_message_and_then_how_many_more(self):
        def tries(first, last, session="s"):
            return [record("CreateUser", identity=role("example-stranger", session=f"{session}{n}"), eid=f"t-{n}", errorCode="AccessDenied") for n in range(first, last)]
        aws = Aws()
        arrive(aws, *tries(0, 400))
        arrive(aws, *tries(400, 1000), n=2)
        arrive(aws, *tries(0, 400), n=3)  # the same again is not counted again
        self.assertEqual(len(aws.sent), 1)
        arrive(aws, record("CreateUser", identity=role("example-other"), eid="o-1", errorCode="AccessDenied"),
               record("DeleteRole", eid="o-2", errorCode="AccessDenied"), record("CreateUser", eid="o-3", errorCode="AccessDenied"), account=BACK)
        self.assertEqual(len(aws.sent), 4)  # another caller, another call, another account
        aws.sent.clear()
        collect(aws)
        self.assertEqual(aws.sent, [])  # the hour isn't over
        clock_at("21:00:00")
        real = aws.publish
        aws.publish = busy
        self.assertEqual(collect(aws), "failed")
        aws.publish = real
        self.assertEqual(collect(aws), "done")
        subject, text = one(aws)
        self.assertEqual(subject, "Family: more refused or failed tries in production. Nobody announced this")
        self.assertIn('Somebody using "example-stranger" tried 999 more times in Family\'s production account, in the hour from Monday 28 '
                      "December at 12:00 Pacific time, at 1 thing: \"example-role\". The first of these was to make a new user "
                      "(AWS's record doesn't say which).", text)
        self.assertFalse([k for k in aws.table if k[0] == "tries"])
        arrive(aws, *tries(2000, 2002))
        self.assertEqual(len(aws.sent), 2)  # a new hour: the first goes at once again

    def test_the_role_is_read_from_the_refusal_and_only_what_matters_is_said(self):
        refused = dict(source="sts", asked=None, errorCode="AccessDenied")
        (text,) = self.told(record("AssumeRole", identity=STRANGER, errorMessage=refusal(BOOT), **refused))
        self.assertIn(f'tried to take on the role "{BOOT}", which can change everything', text)
        self.assertEqual(self.told(record("AssumeRole", identity=STRANGER, errorMessage=refusal("family-prod-task"), **refused)), [])
        (text,) = self.told(record("AssumeRole", identity=STRANGER, errorMessage=refusal(SECRET_ROLE), **refused))
        self.assertNotIn("which can change everything", text)
        (text,) = self.told(record("AssumeRole", identity=STRANGER, **refused))
        self.assertNotIn("which can change everything", text)

    def test_a_thousand_changes_are_done_in_time(self):
        limit = int(re.search(r"^  timeout\s+= (\d+)", TF, re.M)[1])
        slow = 0.25  # a second for four calls of the table
        changes = [record("PutRolePolicy", identity=APPLY, eid=f"e-{n}", asked={"roleName": f"role-{n}"}) for n in range(1000)]
        aws = Aws()
        took(aws)
        aws.calls, aws.made, aws.page, aws.left = [], [], 500, 3
        arrive(aws, *changes)
        self.assertLess(len(aws.calls) * slow, limit / 2, len(aws.calls))
        aws.calls, aws.made, aws.left = [], [], 3
        clock_at("20:30:00")
        self.assertEqual(collect(aws), "done")
        self.assertLess(len(aws.calls) * slow, limit / 2, len(aws.calls))
        self.assertEqual((len(aws.sent), len([k for k in aws.table if k[0] == "sent"]), [k for k in aws.table if k[0].startswith("apply#")]), (1, 1000, []))
        services = [service for service, _, _ in aws.made]
        self.assertEqual(sorted(services), sorted(set(services)), "one client for each service")

    def test_what_a_busy_table_leaves_undone_is_asked_for_again(self):
        aws = Aws()
        aws.left = 2  # a write: the last of each of the first two batches is left out
        with mock.patch.object(acc.time, "sleep"):
            aws.batch_get_item = lambda RequestItems: {"Responses": {}, "UnprocessedKeys": {}}
            arrive(aws, *[record("CreateRole", identity=APPLY, eid=f"e-{n}") for n in range(30)])
        self.assertEqual(len([k for k in aws.table if k[0] == "apply#production"]), 30)
        aws = Aws()
        aws.table[("sent", "e-1")] = {"pk": {"S": "sent"}, "sk": {"S": "e-1"}}
        aws.left = 1  # a lookup: what was sent before is in the part left out
        with mock.patch.object(acc.time, "sleep"):
            arrive(aws, record("CreateRole", eid="e-1"))
        self.assertEqual(aws.sent, [])
        aws = Aws()
        aws.left = 100  # never done: say so, and try the file again
        with mock.patch.object(acc.time, "sleep"), self.assertRaises(RuntimeError):
            arrive(aws, record("CreateRole", identity=APPLY))

    def test_a_group_is_marked_as_sent_before_it_is_let_go(self):
        aws = Aws()
        arrive(aws, *[record("CreateRole", identity=APPLY, eid=f"e-{n}") for n in range(30)])
        order = []
        real = aws.batch_write_item
        aws.batch_write_item = lambda RequestItems: order.append(next(iter(list(RequestItems.values())[0][0]))) or real(RequestItems)
        aws.publish = lambda **_: order.append("sent")
        clock_at("20:30:00")
        collect(aws)
        self.assertEqual(order, ["PutRequest", "PutRequest", "sent", "PutRequest", "PutRequest", "DeleteRequest", "DeleteRequest"])

    def test_a_failed_root_sign_in_does_not_say_that_root_is_signed_in(self):
        (text,) = self.told(sign_in("ConsoleLogin", "Failure", errorMessage="Failed authentication"))
        self.assertTrue(text.startswith("Somebody tried to sign in to AWS's website as the root user in Family's production account"), text)
        self.assertNotIn("signed in", text)

    def test_each_sign_in_event_has_its_words_and_its_own_result(self):
        for name, words in (("ConsoleLogin", "sign in"), ("CheckMfa", "enter a second"), ("GetSigninToken", "get a way"), ("SwitchRole", "switch to another"),
                            ("PasswordRecoveryRequested", "ask to reset"), ("PasswordRecoveryCompleted", "reset the root password"),
                            ("PasswordUpdated", "change a password"), ("SomethingNew", 'make the call "SomethingNew" (signing in)')):
            (text,) = self.told(sign_in(name, "Failure"))
            self.assertIn(f"tried to {words}", text, name)
            self.assertIn("AWS refused it.", text, name)
            (text,) = self.told(sign_in(name, "Success", STRANGER))
            self.assertNotIn("tried", text, name)

    def test_taking_root_s_powers_is_always_said(self):
        asked = {"targetPrincipal": PROD}
        for who, more in ((caller(), {}), (STRANGER, {"readOnly": True}), (SERVICE, {}), (APPLY, {"errorCode": "Throttling"}), (caller(), {"errorCode": "AccessDenied"})):
            aws = Aws(announced=[announcement()])
            arrive(aws, record("AssumeRoot", "sts", who, asked=asked, **more))
            subject, text = one(aws)
            self.assertRegex(text, "(took|take) on the root user's powers in Family's production account")
            self.assertNotIn("Expected", text)
        event = from_main(name="AssumeRoot")
        event["detail"]["errorMessage"] = f"is not authorized to perform: sts:AssumeRoot on resource: arn:aws:iam::{BACK}:root"
        aws = Aws()
        acc.handler(event, make=aws)
        self.assertIn("tried to take on the root user's powers in Family's backup account", texts(aws)[0])

    def test_closing_or_leaving_by_an_apply_s_role_whatever_the_error(self):
        for name in ("CloseAccount", "LeaveOrganization"):
            for who in (APPLY, caller()):
                for error in ("ConstraintViolationException", "AccessDenied"):
                    self.assertEqual(len(self.told(record(name, "organizations", who, asked=None, errorCode=error))), 1, (name, error))

    def test_the_daily_look_reports_what_could_keep_mail_or_pass_it_on(self):
        reports = lambda name, *kinds, on=True: {"Name": name, "Enabled": on, "MatchingEventTypes": list(kinds)}
        aws = Aws(sets={"production": {"family-prod-sign-in": None}})
        aws.destinations = {"family-prod-sign-in": [reports("feedback", "BOUNCE", "COMPLAINT"), reports("off", "CLICK", on=False)]}
        acc.handler({"mail": True}, make=aws)
        self.assertEqual(aws.sent, [])
        aws.destinations["family-prod-sign-in"].append(reports("elsewhere", "BOUNCE", "SEND"))
        aws.receiving, aws.active = {"production": ["in", "spare"]}, "in"
        aws.manager = {("production", "RuleSets"): ["example-rules"], ("production", "Relays"): ["example-relay"],
                       ("production", "IngressPoints"): ["example-way-in"]}
        acc.handler({"mail": True}, make=aws)
        (text,) = texts(aws)
        for words in ('send reports about more than bounces and complaints to "elsewhere"', 'rules for mail that comes in, called "in", which is the one at work',
                      'called "spare"\n', 'a set of rules that acts on mail, called "example-rules"', 'a relay that passes mail to another server, called "example-relay"',
                      'a way for mail to come in, called "example-way-in"'):
            self.assertIn(words, text)
        self.assertNotIn('"feedback"', text)
        self.assertNotIn('"off"', text)


class SecondReview(Base):
    def test_one_run_at_a_time_and_what_waits_is_not_given_up(self):
        function = block("aws_lambda_function", "family_watch_accounts")
        self.assertIn("reserved_concurrent_executions = 1\n", function)
        self.assertIn("maximum_event_age_in_seconds = 21600", block("aws_lambda_function_event_invoke_config", "family_watch_accounts"))
        timeout = int(re.search(r"timeout\s+= (\d+)", function)[1])
        every = {"minutes": 60, "minute": 60, "hour": 3600, "day": 86400}
        runs = re.findall(r'= "rate\((\d+) (\w+)\)"', TF)
        self.assertEqual(len(runs), 3)
        self.assertLess(sum(timeout / (int(n) * every[unit]) for n, unit in runs), 0.5)  # the files get most of the time

    def test_a_count_without_its_words_is_still_said(self):
        aws = Aws()
        hour = int(NOW[0].timestamp()) // 3600
        for name, row in (("a", {"more": 3}), ("b", None)):
            aws.table[("tries", f"production#{hour - 1}#{name}")] = {
                "pk": {"S": "tries"}, "sk": {"S": f"production#{hour - 1}#{name}"}, **({"row": {"S": json.dumps(row)}} if row else {})}
        self.assertEqual(collect(aws), "done")
        (text,) = texts(aws)
        self.assertIn("Somebody we cannot name tried 3 more times", text)
        self.assertFalse([k for k in aws.table if k[0] == "tries"])
        aws = Aws()
        arrive(aws, record("CreateRole", errorCode="AccessDenied"))
        (row,) = [v for k, v in aws.table.items() if k[0] == "tries"]
        self.assertEqual(int(row["expires"]["N"]) - int(NOW[0].timestamp()), 14 * 86400)

    def test_a_flood_holds_up_no_real_change_and_costs_little(self):
        flood = [record("DeleteRole", eid=f"f-{n}", errorCode="AccessDenied") for n in range(3000)]
        aws = Aws(announced=[announcement()])
        with mock.patch.object(acc, "single", wraps=acc.single) as built:
            arrive(aws, *flood, record("StopLogging", "cloudtrail", eid="real", asked={}))
        self.assertEqual(built.call_count, 2)  # words only for what is published
        self.assertIn("STOPPED AWS's record", texts(aws)[0])
        self.assertEqual(len(aws.sent), 2)  # the change, then the first of the flood
        self.assertEqual(aws.asked_history, 1)
        self.assertLess(len(aws.calls), 180, aws.calls[:10])  # 31 lookups' batches and 120 of notes, not one a record
        self.assertEqual(len([k for k in aws.table if k[0] == "sent"]), 3001)

    def test_one_reading_of_the_announcements_for_a_run(self):
        aws = Aws()
        arrive(aws, *[record("CreateRole", eid=f"e-{n}") for n in range(20)])
        self.assertEqual((len(aws.sent), aws.asked_history), (20, 1))

    def test_each_new_thing_tried_is_said_up_to_five_and_then_counted(self):
        def tried(n, name, call="DeleteRole"):
            return record(call, eid=f"{call}-{name}-{n}", asked={"roleName": name}, errorCode="AccessDenied")
        aws = Aws()
        arrive(aws, tried(1, "a"), tried(2, "b"), tried(3, "a"), tried(4, "c"))
        self.assertEqual([re.search(r'the role "(\w+)"', t)[1] for t in texts(aws)], ["a", "b", "c"])
        arrive(aws, *[tried(5, name) for name in "defghijklm"], tried(6, "a", "PutRolePolicy"), n=2)
        self.assertEqual(len(aws.sent), 5)  # d and e, and no more this hour
        clock_at("21:00:00")
        aws.sent.clear()
        collect(aws)
        (text,) = texts(aws)
        self.assertIn('tried 10 more times in Family\'s production account, in the hour from Monday 28 December at 12:00 Pacific time, '
                      'at 9 things: "a", "f", "g", "h", "i" and 4 others. The first of these was to delete the role "a".', text)

    def test_a_refusal_that_says_nothing_of_the_call_is_told_apart_by_what_aws_names(self):
        aws = Aws()
        arrive(aws, *[record("DeleteRole", eid=name, asked=None, errorCode="AccessDenied",
                             errorMessage=f"not authorized on resource: arn:aws:iam::{PROD}:role/{name}") for name in ("a", "b")])
        self.assertEqual(len(aws.sent), 2)

    def test_messages_that_will_not_go_are_left_for_the_next_try(self):
        aws = Aws(broken=("publish",))
        tries = []
        real = aws.publish
        aws.publish = lambda **kw: tries.append(kw) or real(**kw)
        with self.assertRaises(RuntimeError):
            arrive(aws, *[record("DeleteRole", eid=f"f-{n}", errorCode="AccessDenied") for n in range(100)])
        self.assertEqual((len(tries), [k for k in aws.table if k[0] == "sent"]), (3, []))

    def test_taking_root_s_powers_from_the_main_account_is_told_once(self):
        def taking(account_id, **more):
            event = from_main(name="AssumeRoot", code="", eid="main-1", **more)
            detail = event["detail"]
            del detail["errorMessage"]
            detail.update(requestParameters={"targetPrincipal": account_id}, errorCode=None)
            return event
        for named in (PROD, f"arn:aws:iam::{PROD}:root"):
            aws = Aws()
            acc.handler(taking(named), make=aws)
            (text,) = texts(aws)
            self.assertIn("(in the main account) took on the root user's powers in Family's production account", text)
        # and the account's own record of the same taking, under another id, says nothing more
        session = caller("AROAEXAMPLE", "s")
        arrive(aws, record("AssumeRoot", "sts", session, eid="member-1", asked={"targetPrincipal": PROD}))
        self.assertEqual(len(aws.sent), 1)
        for other in (record("AssumeRoot", "sts", session, eid="m-2", at="20:06:00", asked={"targetPrincipal": PROD}),
                      record("AssumeRoot", "sts", caller("AROAEXAMPLE", "t"), eid="m-3", asked={"targetPrincipal": PROD})):
            arrive(aws, other)
        self.assertEqual(len(aws.sent), 3)
        arrive(aws, record("AssumeRoot", "sts", session, eid="m-4", asked={"targetPrincipal": BACK}), account=BACK)
        self.assertEqual(len(aws.sent), 4)

    def test_a_call_made_on_a_jumpbox_is_said_to_be_the_jumpbox_s(self):
        (text,) = self.told(record("AssumeRoot", "sts", caller(), asked={"targetPrincipal": PROD}))
        self.assertTrue(text.startswith("The owner's jumpbox took on the root user's powers"), text)
        self.assertNotIn("not on one", text)

    def test_a_table_that_can_be_read_but_not_written_repeats_once_an_hour(self):
        aws = Aws()
        arrive(aws, record("CreateRole", identity=APPLY))
        aws.batch_write_item = busy
        def at(time):
            clock_at(time)
            collect(aws)
            return len(aws.sent)
        self.assertEqual([at(t) for t in ("20:30:00", "20:35:00", "21:25:00")], [1, 1, 1])
        self.assertEqual(at("21:31:00"), 2)
        # the mark in the table holds it too, for a new copy of the function
        clock_at("20:06:00")
        aws = Aws()
        arrive(aws, record("CreateRole", identity=APPLY))
        aws.batch_write_item = lambda RequestItems: (
            Aws.batch_write_item(aws, RequestItems)
            if next(iter(RequestItems.values()))[0].get("PutRequest", {}).get("Item", {}).get("pk") == {"S": "sending"} else busy())
        clock_at("20:30:00")
        collect(aws)
        acc.SENDING.clear()
        clock_at("20:35:00")
        collect(aws)
        self.assertEqual(len(aws.sent), 1)

    def test_a_send_that_failed_is_tried_again_at_once(self):
        aws = Aws()
        arrive(aws, record("CreateRole", identity=APPLY))
        aws.broken = {"publish"}
        clock_at("20:30:00")
        self.assertEqual(collect(aws), "failed")
        self.assertFalse([k for k in aws.table if k[0] == "sending"])
        aws.broken = set()
        clock_at("20:35:00")
        self.assertEqual((collect(aws), len(aws.sent)), ("done", 1))

    def test_a_count_is_not_said_every_five_minutes_either(self):
        aws = Aws()
        arrive(aws, *[record("CreateRole", eid=f"e-{n}", errorCode="AccessDenied") for n in range(3)])
        aws.sent.clear()
        aws.batch_write_item = busy
        clock_at("21:00:00")
        collect(aws)
        clock_at("21:05:00")
        collect(aws)
        self.assertEqual(len(aws.sent), 1)
        clock_at("20:06:00")
        aws = Aws()
        arrive(aws, *[record("CreateRole", eid=f"e-{n}", errorCode="AccessDenied") for n in range(3)])
        aws.broken = {"publish"}
        clock_at("21:00:00")
        self.assertEqual(collect(aws), "failed")
        aws.broken = set()
        aws.sent.clear()
        clock_at("21:05:00")
        collect(aws)
        self.assertEqual(len(aws.sent), 1)

    def test_a_send_begun_and_never_finished_loses_nothing(self):
        aws = Aws()
        arrive(aws, *[record("CreateRole", eid=f"e-{n}", errorCode="AccessDenied") for n in range(3)])
        arrive(aws, record("CreateRole", identity=APPLY, eid="apply"), n=2)
        aws.sent.clear()
        clock_at("21:00:00")
        counted = next(k[1] for k in aws.table if k[0] == "tries")
        acc.begin(aws, [counted, "apply"])  # and there the run ends
        clock_at("21:05:00")
        collect(aws)
        self.assertEqual(aws.sent, [])
        clock_at("22:01:00")
        collect(aws)
        self.assertEqual(len(aws.sent), 2)

    def test_an_odd_record_is_counted_like_any_other(self):
        aws = Aws()
        arrive(aws, record("CreateRole", asked="not a dictionary", errorCode="AccessDenied"))
        self.assertEqual(len(aws.sent), 1)


def matches(pattern, event):
    """What these EventBridge patterns use: lists of values, wildcard, exists and $or."""
    for key, wanted in pattern.items():
        if key == "$or":
            if not any(matches(one, event) for one in wanted):
                return False
        elif isinstance(wanted, dict):
            if not matches(wanted, event.get(key) or {}):
                return False
        else:
            value = event.get(key)
            if not any(value == w if isinstance(w, str) else
                       (value is not None) == w["exists"] if "exists" in w else
                       value is not None and fnmatchcase(value, w["wildcard"]) for w in wanted):
                return False
    return True


class MainAccountRules(unittest.TestCase):
    def test_the_pattern_takes_exactly_the_refused_tries_at_the_applying_roles_and_root(self):
        locals_ = re.search(r"^locals \{\n(  family_watch_trail = .*?)^\}", TF, re.M | re.S)[1]
        wanted = "".join(re.findall(r"^  family_watch_(?:applying_role_arns|root_arns|tries_pattern) =.*?(?=^  [#\w]|\Z)", locals_, re.M | re.S))
        stub = 'locals {\n  family_watch_trail = { production = "%s", backup = "%s" }\n' % (PROD, BACK)
        stub += "  family_watch_appliers = %s\n%s}\n" % (os.environ["APPLIERS"].replace('":', '" ='), wanted)
        with tempfile.TemporaryDirectory(prefix="family-watch-tries-test-") as tmp:
            Path(tmp, "main.tf").write_text(stub)
            out = subprocess.run(["terraform", "console", "-no-color"], capture_output=True, text=True, cwd=tmp, check=True, timeout=120,
                                 input="local.family_watch_tries_pattern\n")
        printed = json.loads(out.stdout.strip())
        self.assertLess(len(printed), 2048)  # EventBridge's limit for a pattern
        pattern = json.loads(printed)
        for event in (from_main(), from_main("family-backup-terraform", BACK)):
            self.assertTrue(matches(pattern, event))
        asked = from_main(code="ValidationError")
        del asked["detail"]["errorMessage"]
        asked["detail"]["requestParameters"] = {"roleArn": f"arn:aws:iam::{PROD}:role/family-prod-terraform"}
        self.assertTrue(matches(pattern, asked))
        root = from_main(name="AssumeRoot")
        root["detail"]["errorMessage"] = f"on resource: arn:aws:iam::{PROD}:root"
        self.assertTrue(matches(pattern, root))
        done = from_main()
        del done["detail"]["errorCode"]
        for event in (done, from_main("family-terraform", "100000000002"), from_main("family-prod-task"), {**from_main(), "source": "aws.iam"}):
            self.assertFalse(matches(pattern, event), event)
        # a taking of root's powers that AWS allowed, of either account however it is named, and of no other
        for named in (PROD, BACK, f"arn:aws:iam::{PROD}:root"):
            self.assertTrue(matches(pattern, {**done, "detail": {"eventName": "AssumeRoot", "requestParameters": {"targetPrincipal": named}}}), named)
        self.assertFalse(matches(pattern, {**done, "detail": {"eventName": "AssumeRoot", "requestParameters": {"targetPrincipal": STRANGE}}}))

    def test_the_rules_and_where_what_they_miss_waits(self):
        for name in ("family_watch_tries_east", "family_watch_tries_home", "family_watch_tries"):
            rule = block("aws_cloudwatch_event_rule", name)
            self.assertIn("state         = local.family_watch_tries_state" if name != "family_watch_tries" else "state          = local.family_watch_tries_state", rule)
            self.assertIn("local.family_watch_tries_pattern", rule)
        self.assertIn('family_watch_tries_state = "ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS"', TF)
        self.assertIn("provider      = aws.dr", block("aws_cloudwatch_event_rule", "family_watch_tries_east"))
        self.assertIn("event_bus_name = aws_cloudwatch_event_bus.family_watch.name", block("aws_cloudwatch_event_rule", "family_watch_tries"))
        for name, queue in (("east", "east"), ("home", "failed")):
            target = block("aws_cloudwatch_event_target", f"family_watch_tries_{name}")
            self.assertIn("arn       = aws_cloudwatch_event_bus.family_watch.arn", target)
            self.assertIn(f"dead_letter_config {{ arn = aws_sqs_queue.family_watch_accounts_{queue}.arn }}", target)
        self.assertIn("arn            = aws_lambda_function.family_watch_accounts.arn", block("aws_cloudwatch_event_target", "family_watch_tries"))
        self.assertIn("EAST_QUEUE          = aws_sqs_queue.family_watch_accounts_east.url", TF)

    def test_the_trail_is_being_read_before_the_roles_are_made_in_production(self):
        for name in ("production", "staging"):
            self.assertIn("name               = local.family_watch_mail_reader_name", block("aws_iam_role", f"family_watch_mail_read_{name}"))
        self.assertIn("depends_on = [aws_s3_bucket_notification.security_audit]", block("aws_iam_role", "family_watch_mail_read_production"))
        # and nothing the notification waits for waits for them
        readers = re.search(r"family_watch_mail_readers = \{(.*?)\n  \}", TF, re.S)[1]
        self.assertNotIn("aws_iam_role", readers)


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
        for action in ("CreateConfigurationSetEventDestination", "UpdateConfigurationSetEventDestination", "PutAccountVdmAttributes", "PutConfigurationSetVdmOptions"):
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
        self.assertIn("bucket = aws_s3_bucket.security_audit.id", notification)
        everywhere = "".join(p.read_text() for p in ROOT.glob("*.tf"))
        self.assertEqual(everywhere.count('resource "aws_s3_bucket_notification" "security_audit"'), 1)

    def test_it_may_read_those_and_nothing_wider(self):
        rights = block("aws_iam_role_policy", "family_watch_accounts")
        self.assertIn('Resource = [for prefix in values(local.family_watch_trail_prefixes) : "${aws_s3_bucket.security_audit.arn}/${prefix}*"]', rights)
        self.assertEqual(set(re.findall(r'"(s3:\w+|kms:[\w*]+|sts:\w+|organizations:\w+|iam:\w+|ses:\w+)"', rights)), {"s3:GetObject", "kms:Decrypt", "kms:ViaService", "sts:AssumeRole"})
        self.assertIn("Resource  = aws_kms_key.security_cloudtrail.arn", rights)
        self.assertIn("Resource = values(local.family_watch_mail_readers)", rights)

    def test_the_reading_roles_are_the_function_s_alone_and_only_read(self):
        self.assertIn("Principal = { AWS = aws_iam_role.family_watch_accounts.arn }", TF)
        self.assertEqual(TF.count("assume_role_policy = local.family_watch_mail_read_trust"), 2)
        for name, provider in (("production", "aws.family_prod"), ("staging", "aws.family")):
            self.assertIn(f"provider           = {provider}\n", block("aws_iam_role", f"family_watch_mail_read_{name}"))
            self.assertIn("policy   = local.family_watch_mail_read_policy", block("aws_iam_role_policy", f"family_watch_mail_read_{name}"))
        given = re.search(r"family_watch_mail_read_policy = jsonencode\((.*?)\n  \}\)", TF, re.S)[1]
        self.assertEqual(re.findall(r'"(\w+:\w+)"', given), [
            "ses:DescribeActiveReceiptRuleSet", "ses:GetConfigurationSet", "ses:GetConfigurationSetEventDestinations", "ses:ListArchives",
            "ses:ListConfigurationSets", "ses:ListIngressPoints", "ses:ListReceiptRuleSets", "ses:ListRelays", "ses:ListRuleSets"])
        for call in re.findall(r'"ses:(\w+)"', given):
            self.assertRegex(call, r"^(List|Describe|Get(ConfigurationSet|ConfigurationSetEventDestinations)$)")

    def test_the_zip_is_both_files_and_nothing_is_copied(self):
        self.assertRegex(TF, r'filename = "index.py"\s+content  = file\("\$\{path.module\}/scripts/family-watch-accounts.py"\)')
        self.assertRegex(TF, r'filename = "family_watch.py"\s+content  = file\("\$\{path.module\}/scripts/family-watch.py"\)')
        own = (ROOT / "scripts/family-watch-accounts.py").read_text()
        for name in ("clock", "when", "announced", "client", "drain", "who"):
            self.assertNotRegex(own, rf"(?m)^def {name}\(")

    def test_alarms_and_the_clock(self):
        unread = block("aws_cloudwatch_metric_alarm", "family_watch_accounts_unread")
        self.assertIn("for_each            = local.family_watch_trail", unread)
        self.assertIn("period              = 3600\n  evaluation_periods  = 6\n  datapoints_to_alarm = 6", unread)
        for name in ("unread", "collect", "failed"):
            alarm = block("aws_cloudwatch_metric_alarm", f"family_watch_accounts_{name}")
            self.assertIn("alarm_actions       = [aws_sns_topic.cost_alerts.arn]", alarm)
            self.assertIn('treat_missing_data  = "%s"' % ("notBreaching" if name == "failed" else "breaching"), alarm)
            if name == "failed":  # only a failure fills the queue, so it is on from the start, and says nothing when it clears
                self.assertNotIn("actions_enabled", alarm)
                self.assertNotIn("ok_actions", alarm)
            else:  # silent until data has arrived once
                self.assertRegex(alarm, r"actions_enabled\s+= local\.family_watch_accounts_armed\n")
        for run, every in (("collect", "rate(5 minutes)"), ("retry", "rate(1 hour)"), ("mail", "rate(1 day)")):
            self.assertRegex(TF, rf'{run}\s+= "{re.escape(every)}"')
        hidden = int(re.search(r"VisibilityTimeout=(\d+)", (ROOT / "scripts/family-watch.py").read_text())[1])
        self.assertGreater(hidden, int(re.search(r"^  timeout\s+= (\d+)", TF, re.M)[1]))


if __name__ == "__main__":
    unittest.main(buffer=True)
