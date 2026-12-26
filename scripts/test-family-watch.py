#!/usr/bin/env python3
"""scripts/family-watch.py and family-watch.tf: a change to a protection of Family's reaches the owner as one plain sentence.

Offline: AWS is a stand-in. That a real change arrives is checked after an apply (README.md, "Family's protections are watched").

Run from the repo root:  python3 -S -B scripts/test-family-watch.py
"""
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PLACES = {"111111111111": "staging", "ou-ex-stag": "staging", "222222222222": "production", "ou-ex-prod": "production",
          "333333333333": "backup", "ou-ex-back": "backup"}
os.environ.update(SNS_TOPIC_ARN="arn:example:topic", ANNOUNCED_PARAMETER="/example/announced", FAMILY=json.dumps(PLACES),
                  PEOPLE=json.dumps({"example-jumpbox": "the owner's jumpbox"}), A_RULE="p-stay",
                  OURS=json.dumps({"p-keys": "family-prod-key-broker-key-guard", "p-stay": "family-snapshots-stay"}),
                  QUEUES=json.dumps([["us-east-1", "east"], ["us-west-1", "west"], ["us-west-1", "failed"]]))
spec = importlib.util.spec_from_file_location("family_watch", ROOT / "scripts" / "family-watch.py")
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)
TF = (ROOT / "family-watch.tf").read_text()
AT = "2026-12-28T20:05:00Z"  # 12:05 in California, a Monday
NOW = [watch.when("2026-12-28T20:08:00Z")]


class Clock(watch.datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW[0]


watch.datetime = type("datetime", (), {**vars(watch.datetime), "datetime": Clock})


def version(value, at, number=1):
    return {"Version": number, "Value": value, "LastModifiedDate": watch.when(at)}


class Aws:
    """Every client in one: what it is told is kept. `announced` is the parameter's history."""

    def __init__(self, policies=None, targets=None, announced=(), broken=(), waiting=None):
        self.policies, self.targets, self.history, self.broken = policies or {}, targets or {}, list(announced), broken
        self.waiting = {k: list(v) for k, v in (waiting or {}).items()}
        self.sent, self.metrics, self.entries, self.regions, self.hidden = [], [], [], [], []

    def __call__(self, service, region=None):
        if service in self.broken:
            raise RuntimeError("AWS doesn't answer")
        self.regions.append((service, region))
        return self

    def describe_policy(self, PolicyId):
        return {"Policy": {"PolicySummary": {"Name": self.policies[PolicyId]}}}

    def list_targets_for_policy(self, PolicyId, MaxResults):
        return {"Targets": []}

    def get_topic_attributes(self, TopicArn):
        return {}

    def get_parameter_history(self, Name, MaxResults):
        return {}

    def get_paginator(self, name):
        self.asked = name
        return self

    def paginate(self, PolicyId=None, Name=None):
        if self.asked == "get_parameter_history":
            assert Name == "/example/announced"
            return [{"Parameters": [v]} for v in self.history]
        assert self.asked == "list_targets_for_policy"
        return [{"Targets": [{"TargetId": t}]} for t in self.targets[PolicyId]]

    def publish(self, **kw):
        self.sent.append(kw)

    def put_metric_data(self, **kw):
        self.metrics.append(kw)

    def put_events(self, Entries):
        self.entries += Entries
        return {"FailedEntryCount": 0}

    def receive_message(self, QueueUrl, WaitTimeSeconds=0, **_):
        if not WaitTimeSeconds:
            return {}  # as SQS may, with messages there
        shown = [b for b in self.waiting.get(QueueUrl, []) if b not in self.hidden][:10]
        self.hidden += shown
        return {"Messages": [{"Body": b, "ReceiptHandle": b, "MessageId": "example-message"} for b in shown]}

    def delete_message(self, QueueUrl, ReceiptHandle):
        self.waiting[QueueUrl].remove(ReceiptHandle)


JUMPBOX = {"type": "AssumedRole", "sessionContext": {"sessionIssuer": {"userName": "example-jumpbox"}}}
POLICIES = {"p-keys": "family-prod-key-broker-key-guard", "p-stay": "family-snapshots-stay", "p-else": "example-other"}


def event(name, asked=None, who=JUMPBOX, **more):
    detail = {"eventName": name, "eventTime": AT, "eventID": "example-event", "userIdentity": who, "requestParameters": asked, **more}
    return {"source": "aws.organizations", "detail-type": "AWS API Call via CloudTrail", "detail": detail}


def said(aws):
    (one,) = aws.sent
    return one["Subject"], one["Message"]


class Watch(unittest.TestCase):
    def test_a_rule_taken_off_is_one_sentence_with_who_what_and_when(self):
        aws = Aws(POLICIES)
        self.assertEqual(watch.handler(event("DetachPolicy", {"policyId": "p-keys", "targetId": "222222222222"}), make=aws), "reported")
        subject, text = said(aws)
        self.assertEqual(text.split("\n\n")[0], "The owner's jumpbox TOOK OFF the rule that nobody can delete or switch off the encryption keys, "
                                                "from Family's production account, Monday 28 December at 12:05 Pacific time.")
        self.assertIn("NOBODY ANNOUNCED THIS", text)
        self.assertEqual(subject, "Family production: a rule was taken off, and nobody announced it")
        self.assertIn("DetachPolicy family-prod-key-broker-key-guard, event example-event", text)
        self.assertEqual(aws.sent[0]["TopicArn"], "arn:example:topic")

    def told(self, start, end, what="the new key guard, #1", said_at=None, name="AttachPolicy", later=(), **more):
        asked = {"policyId": "p-keys", "targetId": "ou-ex-prod", "accountId": "222222222222"}
        aws = Aws(POLICIES, {"p-keys": ["ou-ex-prod"]}, announced=[version(json.dumps({"what": what, "from": start, "until": end}), said_at or "2026-12-28T20:00:00Z"), *later])
        watch.handler(event(name, asked, **more), make=aws)
        return said(aws)

    def test_what_somebody_announced_is_expected_and_says_what(self):
        subject, text = self.told("2026-12-28T20:00:00Z", "2026-12-28T20:30:00Z")
        self.assertEqual(subject, "Family production: a rule was put on. Announced: the new key guard, #1")
        self.assertIn("Expected: the new key guard, #1", text)
        self.assertNotIn("NOBODY", text)
        for start, end, what in (("2026-12-28T19:00:00Z", "2026-12-28T20:04:59Z", "over by then"), ("2026-12-28T20:05:01Z", "2026-12-28T20:30:00Z", "from later on"),
                                 ("2026-12-28T19:00:00Z", "2026-12-28T21:00:01Z", "for longer than two hours"), ("2026-12-28T20:00:00Z", "2026-12-28T20:30:00Z", "  "),
                                 ("not a time", "2026-12-28T20:30:00Z", "broken")):
            with self.subTest(what):
                self.assertIn("NOBODY ANNOUNCED THIS", self.told(start, end, what)[1])

    def test_the_announcement_that_counts_is_the_one_of_that_moment(self):
        window = ("2026-12-28T20:00:00Z", "2026-12-28T20:30:00Z")
        cleared = version(json.dumps({"what": "", "from": "2026-12-28T20:06:00Z", "until": "2026-12-28T20:06:00Z"}), "2026-12-28T20:06:00Z", 2)
        self.assertIn("Expected: the new key guard", self.told(*window, later=[cleared])[1])  # ended before the event came
        self.assertIn("NOBODY ANNOUNCED THIS", self.told(*window, said_at="2026-12-28T20:05:01Z")[1])  # said after the change, dated back
        earlier = version(cleared["Value"], "2026-12-28T20:04:00Z", 2)
        self.assertIn("NOBODY ANNOUNCED THIS", self.told(*window, later=[earlier])[1])  # ended before the change

    def test_an_announcement_covers_only_what_the_jumpbox_did(self):
        window = ("2026-12-28T20:00:00Z", "2026-12-28T20:30:00Z")
        stranger = {"type": "AssumedRole", "sessionContext": {"sessionIssuer": {"userName": "example-dev"}}}
        cases = [dict(name="DetachPolicy", who=stranger), dict(name="DetachPolicy", who={"type": "Root"}), dict(name="DetachPolicy", errorCode="AccessDenied")]
        cases += [dict(name=n) for n in ("CloseAccount", "MoveAccount", "RemoveAccountFromOrganization", "DisablePolicyType", "PutResourcePolicy", "DeleteResourcePolicy",
                                          "EnableOrganizationsRootSessions", "EnableOrganizationsRootCredentialsManagement")]
        for case in cases:
            with self.subTest(case=case):
                subject, text = self.told(*window, **case)
                self.assertIn(", and not as announced", subject)
                self.assertNotIn("Expected", text)
                self.assertIn("Something else was announced for that time: the new key guard, #1", text)

    def test_only_what_concerns_family_is_reported(self):
        for asked in ({"policyId": "p-else", "targetId": "999999999999"}, {"policyId": "p-else", "targetId": "ou-ex-other"}):
            for name in ("AttachPolicy", "DetachPolicy"):
                aws = Aws(POLICIES)
                self.assertEqual(watch.handler(event(name, asked), make=aws), "not reported")
                self.assertEqual(aws.sent, [])
        for name in ("MoveAccount", "CloseAccount", "RemoveAccountFromOrganization"):
            self.assertEqual(watch.handler(event(name, {"accountId": "999999999999"}), make=Aws()), "not reported")
        self.assertEqual(watch.handler(event("UpdatePolicy", {"policyId": "p-else"}), make=Aws(POLICIES, {"p-else": ["999999999999"]})), "not reported")

    def test_a_rule_rewritten_while_it_is_off_is_reported(self):
        aws = Aws(POLICIES, {"p-keys": []})
        watch.handler(event("UpdatePolicy", {"policyId": "p-keys"}), make=aws)
        self.assertIn("rewrote the rule that nobody can delete or switch off the encryption keys, which is on no account right now", said(aws)[1])

    def test_each_kind_of_change_in_words(self):
        targets = {"p-stay": ["999999999999", "ou-ex-back", "222222222222"], "p-else": ["r-ex"]}
        for name, asked, words in (
            ("AttachPolicy", {"policyId": "p-stay", "targetId": "ou-ex-stag"}, "put the rule that no copy of the database leaves the account on Family's staging account (known by its name: whether its text still says so wasn't checked)"),
            ("DetachPolicy", {"policyId": "p-else", "targetId": "r-ex"}, "TOOK OFF a rule called \"example-other\", from every account, Family's among them"),
            ("UpdatePolicy", {"policyId": "p-stay"}, "rewrote the rule that no copy of the database leaves the account, which holds for Family's backup account and Family's production account"),
            ("UpdatePolicy", {"policyId": "p-else"}, "which holds for every account, Family's among them"),
            ("DisablePolicyType", {"policyType": "SERVICE_CONTROL_POLICY"}, "SWITCHED OFF a whole kind of rule for every account, Family's among them"),
            ("EnablePolicyType", {"policyType": "TAG_POLICY"}, "switched on a kind of rule"),
            ("MoveAccount", {"accountId": "222222222222"}, "moved Family's production account to another group, where other rules may hold"),
            ("RemoveAccountFromOrganization", {"accountId": "333333333333"}, "TOOK Family's backup account OUT of the organization"),
            ("CloseAccount", {"accountId": "111111111111"}, "CLOSED Family's staging account"),
            ("PutResourcePolicy", {}, "changed who else may change the rules for every account"),
            ("EnableOrganizationsRootSessions", None, "made it possible to take on the root user's powers, from the main account, in every account of the organization, Family's among them"),
            ("EnableOrganizationsRootCredentialsManagement", None, "made it possible to manage, from the main account, how the root user signs in to every account"),
        ):
            with self.subTest(name, asked=asked):
                aws = Aws(POLICIES, targets)
                self.assertEqual(watch.handler(event(name, asked), make=aws), "reported")
                self.assertIn(words, said(aws)[1])

    def test_every_event_the_rule_passes_on_is_understood(self):
        names = re.findall(r'"(\w+)"', re.search(r"family_watch_organization_events = \[(.*?)\]", TF, re.S)[1])
        self.assertGreaterEqual(len(names), 10)
        for name in names:
            aws = Aws(POLICIES, {"p-keys": ["222222222222"]})
            watch.handler(event(name, {"policyId": "p-keys", "targetId": "222222222222", "accountId": "222222222222"}, recipientAccountId="222222222222"), make=aws)
            self.assertNotIn("doesn't know", said(aws)[1], name)

    def test_a_refused_try_is_reported_as_one(self):
        aws = Aws(POLICIES)
        stranger = {"type": "AssumedRole", "sessionContext": {"sessionIssuer": {"userName": "example-dev"}}}
        watch.handler(event("DetachPolicy", {"policyId": "p-keys", "targetId": "222222222222"}, stranger, errorCode="AccessDenied"), make=aws)
        subject, text = said(aws)
        self.assertEqual(subject, "Family production: a refused try to take a rule off, and nobody announced it")
        self.assertTrue(text.startswith('Somebody using "example-dev" tried to take off the rule that nobody can delete'), text)
        self.assertIn("and AWS refused it.", text)
        for name, asked, words in (("CloseAccount", {"accountId": "222222222222"}, "tried to close Family's production account"),
                                   ("RemoveAccountFromOrganization", {"accountId": "222222222222"}, "tried to take Family's production account out of"),
                                   ("UpdatePolicy", {"policyId": "p-keys"}, "tried to rewrite the rule"), ("AttachPolicy", {"policyId": "p-keys", "targetId": "r-ex"}, "tried to put the rule"),
                                   ("DisablePolicyType", {}, "tried to switch off a whole kind"), ("EnableOrganizationsRootSessions", {}, "tried to make it possible"), ("MoveAccount", {"accountId": "222222222222"}, "tried to move Family's")):
            aws = Aws(POLICIES, {"p-keys": ["222222222222"]})
            watch.handler(event(name, asked, errorCode="AccessDenied"), make=aws)
            self.assertIn(words, said(aws)[1])

    def test_a_refused_try_whose_record_says_nothing_is_reported(self):
        """CloudTrail leaves requestParameters empty for many a refused call."""
        for name in re.findall(r'"(\w+)"', re.search(r"family_watch_organization_events = \[(.*?)\]", TF, re.S)[1]):
            for asked in (None, {}):
                aws = Aws(POLICIES)
                self.assertEqual(watch.handler(event(name, asked, errorCode="AccessDenied"), make=aws), "reported", name)
                self.assertRegex(said(aws)[0], r"^Family: a refused try to \w+")
        aws = Aws(POLICIES)
        watch.handler(event("DetachPolicy", None, errorCode="AccessDenied"), make=aws)
        self.assertIn("from an account that AWS's record doesn't name", said(aws)[1])

    def test_who_in_words(self):
        for identity, words in (({"type": "Root"}, "root user"), ({"type": "IAMUser", "userName": "example"}, 'using "example"'), ({}, "can't name"), (None, "can't name"),
                                ({"type": "AssumedRole", "sessionContext": {"sessionIssuer": {"userName": "AWSReservedSSO_Admin_0"}}}, "signed in to AWS's website"),
                                ({"type": "AWSService", "invokedBy": "example.amazonaws.com"}, "AWS itself"), (JUMPBOX, "The owner's jumpbox")):
            self.assertIn(words, watch.who(identity))

    def test_what_cannot_be_looked_up_is_reported_all_the_same(self):
        aws = Aws(broken=("organizations", "ssm"))
        watch.handler(event("DetachPolicy", {"policyId": "p-keys", "targetId": "222222222222"}), make=aws)
        self.assertIn("TOOK OFF the rule that nobody can delete or switch off the encryption keys, from Family's production account", said(aws)[1])
        self.assertIn("couldn't check whether this was announced", said(aws)[1])
        self.assertNotIn("NOBODY", said(aws)[1])
        self.assertLessEqual(len(said(aws)[0]), 99)
        aws = Aws(broken=("organizations",))
        watch.handler(event("DetachPolicy", {"policyId": "p-gone", "targetId": "222222222222"}), make=aws)
        self.assertIn("TOOK OFF a rule, from Family's production account", said(aws)[1])
        aws = Aws(broken=("organizations",))
        watch.handler(event("UpdatePolicy", {"policyId": "p-keys"}), make=aws)
        self.assertIn("we couldn't look up for which accounts it holds", said(aws)[1])

    def test_another_app_s_rule_is_not_ours_whatever_it_is_called(self):
        for name in ("example-guardrails", "example-key-broker-key-guard"):
            aws = Aws({"p-x": name}, {"p-x": ["ou-ex-other"]})
            self.assertEqual(watch.handler(event("UpdatePolicy", {"policyId": "p-x"}), make=aws), "not reported")
        aws = Aws({}, {"p-keys": ["ou-ex-other"]})
        watch.handler(event("UpdatePolicy", {"policyId": "p-keys"}), make=aws)
        self.assertIn("which is on none of Family's accounts right now", said(aws)[1])

    def test_a_call_that_only_failed(self):
        stranger = {"type": "AssumedRole", "sessionContext": {"sessionIssuer": {"userName": "example-dev"}}}
        asked = {"policyId": "p-keys", "targetId": "222222222222"}
        aws = Aws()
        self.assertEqual(watch.handler(event("AttachPolicy", asked, errorCode="ConcurrentModificationException"), make=aws), "not reported")  # Terraform tries again
        watch.handler(event("DetachPolicy", asked, stranger, errorCode="ConcurrentModificationException"), make=aws)
        self.assertIn("and it didn't work.", said(aws)[1])

    def test_a_late_message_says_so(self):
        for now, late in (("2026-12-28T21:04:00Z", False), ("2026-12-28T21:06:00Z", True), ("2027-01-05T08:00:00Z", True)):
            NOW[0] = watch.when(now)
            try:
                aws = Aws()
                watch.handler(event("DetachPolicy", {"policyId": "p-keys", "targetId": "222222222222"}), make=aws)
            finally:
                NOW[0] = watch.when("2026-12-28T20:08:00Z")
            self.assertEqual("THIS MESSAGE IS LATE" in said(aws)[1], late, now)
            self.assertEqual(said(aws)[0].startswith("LATE: Family"), late, now)
            self.assertIn("Monday 28 December", said(aws)[1])

    def test_what_has_no_words_is_reported_as_that(self):
        aws = Aws()
        broken = event("DetachPolicy", {"policyId": "p-keys", "targetId": "222222222222"})
        del broken["detail"]["eventTime"]
        self.assertEqual(watch.handler(broken, make=aws), "reported")
        self.assertIn("couldn't put it into words", said(aws)[1])
        self.assertIn("DetachPolicy, event example-event", said(aws)[1])

    def test_a_message_that_can_t_be_sent_is_not_lost(self):
        with self.assertRaises(RuntimeError):  # Lambda tries again, then the queue has it
            watch.handler(event("DetachPolicy", {"policyId": "p-keys", "targetId": "222222222222"}), make=Aws(POLICIES, broken=("sns",)))

    def known(self, aws):
        aws.policies = POLICIES
        return aws

    ARRIVED = {"source": "family.watch", "detail-type": "probe", "detail": {}}

    def test_the_probe_is_counted_once_everything_answers_and_tells_nobody(self):
        aws = Aws(POLICIES)
        self.assertEqual(watch.handler({"probe": True}, make=aws), "probe sent")
        (entry,) = aws.entries
        self.assertEqual((entry["Source"], aws.regions), ("family.watch", [("events", "us-east-1")]))
        self.assertEqual(watch.handler({**self.ARRIVED, "source": entry["Source"]}, make=aws), "probe counted")
        self.assertEqual([m["MetricName"] for one in aws.metrics for m in one["MetricData"]], ["ProbeArrived"])
        self.assertEqual(aws.sent, [])

    def test_a_probe_doesn_t_count_when_something_doesn_t_answer_and_isn_t_a_lost_change(self):
        for broken in ("sns", "ssm", "organizations", "sqs"):
            aws = Aws(POLICIES, broken=(broken,))
            self.assertEqual(watch.handler(self.ARRIVED, make=aws), "probe failed", broken)  # no error: the queue is for changes
            self.assertEqual(aws.metrics, [])
        self.assertEqual(watch.handler({"probe": True}, make=Aws(broken=("events",))), "probe failed")

    def test_the_rule_it_looks_up_may_be_gone(self):
        class Gone(Exception):
            response = {"Error": {"Code": "PolicyNotFoundException"}}

        def raising(error):
            def call(**_):
                raise error
            return call
        aws = Aws()
        aws.describe_policy = raising(Gone())
        self.assertEqual(watch.handler(self.ARRIVED, make=aws), "probe counted")
        aws.describe_policy = raising(RuntimeError("AWS doesn't answer"))
        self.assertEqual(watch.handler(self.ARRIVED, make=aws), "probe failed")

    def test_services_that_hang_leave_time_for_the_message(self):
        """Four lookups and the message, each tried twice and answered by none, inside the function's time and the queue's."""
        waits, seconds = watch.PATIENCE, int(re.search(r"^  timeout\s+= (\d+)", TF, re.M)[1])
        self.assertLess(5 * waits["retries"]["total_max_attempts"] * (waits["connect_timeout"] + waits["read_timeout"] + 2), seconds)
        hidden = int(re.search(r"VisibilityTimeout=(\d+)", (ROOT / "scripts/family-watch.py").read_text())[1])
        self.assertGreater(hidden, seconds)
        self.assertGreater(waits["read_timeout"], int(re.search(r"WaitTimeSeconds=(\d+)", (ROOT / "scripts/family-watch.py").read_text())[1]))

    def test_what_got_stuck_is_reported_by_the_next_hour(self):
        change = event("DetachPolicy", {"policyId": "p-keys", "targetId": "222222222222"})
        stuck = {"east": [json.dumps(change)], "west": [json.dumps(self.ARRIVED)],
                 "failed": [json.dumps({"requestContext": {}, "requestPayload": {**change, "n": n}}) for n in range(12)]}
        aws = Aws(POLICIES, waiting=stuck)
        self.assertEqual(watch.handler(self.ARRIVED, make=aws), "probe counted")
        self.assertEqual((len(aws.sent), aws.waiting), (13, {"east": [], "west": [], "failed": []}))
        self.assertTrue(all("TOOK OFF" in m["Message"] for m in aws.sent))
        # one that makes no sense holds up nothing
        senseless = {**change, "detail": {"eventName": "DetachPolicy", "requestParameters": {"policyId": "p-keys", "targetId": "222222222222"}}}
        aws = Aws(waiting={"failed": ["not JSON", "[]", json.dumps(senseless)], "east": [json.dumps(change)]})
        self.assertEqual((watch.handler(self.ARRIVED, make=Aws(POLICIES)), watch.handler(self.ARRIVED, make=self.known(aws))), ("probe counted",) * 2)
        self.assertEqual((len(aws.sent), aws.waiting), (4, {"failed": [], "east": []}))
        # a probe that got lost is no change
        lost = [json.dumps({"requestPayload": {"probe": True}}), json.dumps({"requestPayload": self.ARRIVED})]
        aws = Aws(POLICIES, waiting={"failed": lost})
        self.assertEqual(watch.handler(self.ARRIVED, make=aws), "probe counted")
        self.assertEqual((aws.sent, aws.waiting), ([], {"failed": []}))
        # while a lookup fails, what waits is reported all the same
        aws = Aws(broken=("ssm", "organizations"), waiting={"east": [json.dumps(change)]})
        self.assertEqual(watch.handler(self.ARRIVED, make=aws), "probe failed")
        self.assertEqual((len(aws.sent), aws.waiting, aws.metrics), (1, {"east": []}, []))
        # and one that still can't be sent stays, and keeps the probe from counting
        aws = Aws(POLICIES, waiting={"east": [json.dumps(change)]})
        aws.publish = lambda **_: (_ for _ in ()).throw(RuntimeError("refused"))
        self.assertEqual(watch.handler(self.ARRIVED, make=aws), "probe failed")
        self.assertEqual((len(aws.waiting["east"]), aws.metrics), (1, []))

    def test_every_subject_says_what_happened_whole_and_sns_takes_it(self):
        names = re.findall(r'"(\w+)"', re.search(r"family_watch_organization_events = \[(.*?)\]", TF, re.S)[1])
        self.assertEqual(set(names), set(watch.HEADLINES))
        named = {"policyId": "p-keys", "targetId": "222222222222", "accountId": "222222222222"}
        # late, and in the account with the longest name there is
        longest = max(re.findall(r"^    (\w+)\s+= module\.family_\w*account$", TF, re.M), key=len)
        was, watch.FAMILY, NOW[0] = watch.FAMILY, {"222222222222": longest}, watch.when("2027-01-05T08:00:00Z")
        self.addCleanup(lambda: (setattr(watch, "FAMILY", was), NOW.__setitem__(0, watch.when("2026-12-28T20:08:00Z"))))
        ends = (", and nobody announced it", ". Announced? Not known")
        for name in names:
            for error in ({}, {"errorCode": "AccessDenied"}, {"errorCode": "ExampleFailure"}):
                for broken, asked in (((), named), (("ssm",), named), ((), None if error else named), (("ssm",), None if error else named)):
                    aws = Aws(POLICIES, {"p-keys": ["222222222222"]}, broken=broken)
                    who = {"type": "Root"} if error else JUMPBOX
                    watch.handler(event(name, asked, who, **error), make=aws)
                    subject = said(aws)[0]
                    with self.subTest(subject):
                        # SNS takes fewer than 100 characters of plain ASCII: nothing may be cut off
                        self.assertTrue(subject.startswith("LATE: Family") and subject.endswith(ends) and len(subject) <= 99 and subject.isascii())

    def test_the_subject_shows_what_was_announced_beside_what_was_done(self):
        window = ("2026-12-28T20:00:00Z", "2026-12-28T20:30:00Z")
        # somebody announced one thing and did another: both are there to compare
        self.assertEqual(self.told(*window, name="DetachPolicy", what="put on the new key guard")[0],
                         "Family production: a rule was taken off. Announced: put on the new key guard")
        long = self.told(*window, what="caf\u00e9\n\tguard " + "x" * 190)[0]
        self.assertTrue(long.startswith("Family production: a rule was put on. Announced: caf? guard xxx") and long.endswith("x..."), long)
        self.assertEqual((len(long), long.isascii(), long.isprintable()), (99, True, True))
        # SNS refuses a subject with a control character in it, and then nobody would hear of the change
        self.assertEqual(self.told(*window, what="a \x1b[31mred\x00 key\x7f guard\u2028#1")[0],
                         "Family production: a rule was put on. Announced: a [31mred key guard?#1")

    def test_no_subject_says_which_account_where_aws_does_not(self):
        for name, words in (("CloseAccount", "Family: a refused try to close an account (AWS doesn't say where), and nobody announced it"),
                            ("DetachPolicy", "Family: a refused try to take a rule off (AWS doesn't say where), and nobody announced it")):
            aws = Aws(POLICIES)
            watch.handler(event(name, None, {"type": "Root"}, errorCode="AccessDenied"), make=aws)
            self.assertEqual(said(aws)[0], words)

    def test_a_rule_put_on_and_one_taken_off_can_be_told_apart_by_the_subject(self):
        for name, target, words in (("AttachPolicy", "ou-ex-stag", "Family staging: a rule was put on, and nobody announced it"),
                                    ("DetachPolicy", "111111111111", "Family staging: a rule was taken off, and nobody announced it"),
                                    ("DetachPolicy", "r-ex", "Family: a rule was taken off every account, and nobody announced it")):
            aws = Aws(POLICIES)
            watch.handler(event(name, {"policyId": "p-keys", "targetId": target}), make=aws)
            self.assertEqual(said(aws)[0], words)

    def test_every_rule_on_a_family_account_has_words(self):
        """Read from the files that make them, so that a new one can't be forgotten."""
        names = []
        for path in [*ROOT.glob("family*.tf"), *ROOT.glob("modules/family-*/*.tf"), ROOT / "modules/app-account/account.tf"]:
            text = path.read_text()
            table = re.search(r'^  table_name = "(.*?)"', (path.parent / "policies.tf").read_text(), re.M) if (path.parent / "policies.tf").exists() else None
            prefix = re.search(r'^  prefix\s+= "(.*?)"', (path.parent / "policies.tf").read_text(), re.M) if (path.parent / "policies.tf").exists() else None
            for body in re.findall(r'^resource "aws_organizations_policy" "\w+" \{\n(.*?)^\}', text, re.M | re.S):
                name = re.search(r'^  name\s+= "(.*?)"', body, re.M)[1]
                names.append(re.sub(r"\$\{.*?\}", "example", name.replace("${local.table_name}", table[1] if table else "").replace("${local.prefix}", prefix[1] if prefix else "${local.prefix}")))
        self.assertGreaterEqual(len(names), 10)
        for name in names:
            watch.OURS["p"] = name
            text, known, ours = watch.rule("p", lambda: Aws())
            del watch.OURS["p"]
            self.assertTrue(ours)
            self.assertRegex(text, r"^the rule (that|about) ", name)
            self.assertEqual(known, name)
        # and the function gets every one of them by its id
        for path in (ROOT / "modules/app-account", ROOT / "modules/family-database-key", ROOT / "modules/family-key-broker", ROOT / "modules/family-key-copies", ROOT / "modules/family-key-locks",
                     ROOT / "modules/family-owner-sign-in", ROOT / "modules/family-recovery-key", ROOT / "modules/family-restore-rules"):
            made = {n for f in path.glob("*.tf") for n in re.findall(r'^resource "aws_organizations_policy" "(\w+)"', f.read_text(), re.M)}
            given = re.search(r'^output "organization_policies" \{\n(.*?)^\}', (path / "outputs.tf").read_text(), re.M | re.S)[1]
            self.assertEqual(set(re.findall(r"aws_organizations_policy\.(\w+)", given)), made, path.name)
        rules = re.search(r"^  family_watch_rules = merge\((.*?)^  \)\.\.\.\)", TF, re.M | re.S)[1]
        made = {n for f in ROOT.glob("family*.tf") for n in re.findall(r'^resource "aws_organizations_policy" "(\w+)"', f.read_text(), re.M)}
        self.assertEqual(set(re.findall(r"aws_organizations_policy\.(\w+)", rules)), made)
        calls = {n for f in ROOT.glob("family*.tf") for n, src in re.findall(r'^module "(\w+)" \{.*?source\s+= "(.*?)"', f.read_text(), re.M | re.S)
                 if src in ("./modules/family-database-key", "./modules/family-key-broker", "./modules/family-key-copies", "./modules/family-key-locks", "./modules/family-owner-sign-in", "./modules/family-recovery-key", "./modules/family-restore-rules")}
        self.assertEqual(set(re.findall(r"in module\.(\w+)", rules)), calls)
        ends = [max((e for e in watch.RULES if n.endswith(e)), key=len) for n in names]
        self.assertEqual(sorted(set(watch.RULES) - set(ends)), [], "words for a rule there isn't")

    def test_the_wiring(self):
        block = lambda kind, name: re.search(rf'^resource "{kind}" "{name}" \{{\n(.*?)^\}}', TF, re.M | re.S)[1]
        self.assertIn("provider      = aws.dr", block("aws_cloudwatch_event_rule", "family_watch_source"))
        for name in ("family_watch_source", "family_watch"):
            self.assertRegex(block("aws_cloudwatch_event_rule", name), r"event_pattern\s+= local\.family_watch_pattern")
        for account in ("module.family_account", "module.family_prod_account", "module.family_backup_account"):
            self.assertRegex(TF, rf"= {re.escape(account)}\n")
        self.assertIn('source        = ["aws.organizations", "aws.iam"]', TF)  # taking on root's powers is made possible in IAM
        policy = block("aws_iam_role_policy", "family_watch")
        self.assertEqual(set(re.findall(r'"organizations:\w+"', policy)), {'"organizations:DescribePolicy"', '"organizations:ListTargetsForPolicy"'})
        for rule in ("family_watch_forward", "family_watch"):
            self.assertIn("dead_letter_config { arn = aws_sqs_queue.family_watch_undelivered", block("aws_cloudwatch_event_target", rule))
        self.assertIn('treat_missing_data  = "breaching"', block("aws_cloudwatch_metric_alarm", "family_watch_silent"))
        self.assertRegex(block("aws_cloudwatch_metric_alarm", "family_watch_silent"), r"actions_enabled\s+= local\.family_watch_armed\n")
        self.assertIn("on_failure { destination = aws_sqs_queue.family_watch_failed.arn }", block("aws_lambda_function_event_invoke_config", "family_watch"))


class Announce(unittest.TestCase):
    def run_it(self, *args):
        with tempfile.TemporaryDirectory(prefix="family-announce-") as tmp:
            Path(tmp, "aws").write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$OUT"\n')
            Path(tmp, "aws").chmod(0o755)
            out = Path(tmp, "out")
            done = subprocess.run([ROOT / "scripts/family-announce.sh", *args], capture_output=True, text=True,
                                  env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}", "OUT": str(out)}, timeout=30)
            told = out.read_text().split("\n") if out.exists() else None
        return done.returncode, told and json.loads(told[told.index("--value") + 1]), told

    def test_what_it_writes_the_function_takes(self):
        code, value, told = self.run_it('the new "key guard", #1', "45")
        self.assertEqual(code, 0)
        self.assertEqual((value["what"], told[told.index("--name") + 1]), ('the new "key guard", #1', "/security/family-watch/announced"))
        start, end = watch.when(value["from"]), watch.when(value["until"])
        self.assertEqual((end - start).total_seconds(), 45 * 60)
        aws = Aws(announced=[version(json.dumps(value), value["from"])])
        self.assertEqual(watch.announced(start, lambda: aws), 'the new "key guard", #1')
        self.assertIn('name        = "/security/family-watch/announced"', TF)

    def test_clear_and_what_it_refuses(self):
        code, value, _ = self.run_it("--clear")
        self.assertEqual((code, value["what"]), (0, ""))
        self.assertIsNone(watch.announced(watch.when(value["from"]), lambda: Aws(announced=[version(json.dumps(value), value["from"])])))
        for args in ((), ("short",), ("long enough to pass", "121"), ("long enough to pass", "0"), ("long enough to pass", "x"), ("x" * 201,), ("long enough to pass", "5", "more")):
            code, value, _ = self.run_it(*args)
            self.assertEqual((code, value), (64, None), args)


if __name__ == "__main__":
    unittest.main(buffer=True)
