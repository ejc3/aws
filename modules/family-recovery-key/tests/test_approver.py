"""The approval function (approver.py) against a made-up table and STS. Offline:
python3 -S -B modules/family-recovery-key/tests/test_approver.py"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import approver  # noqa: E402

NOW = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
ROLE = "arn:aws:iam::111122223333:role/family-stage-key-copies-restore"


class Conditional(Exception):
    response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class Table:
    """DynamoDB as far as the function uses it: one item, one condition, one step."""

    def __init__(self):
        self.items, self.lock = {}, threading.Lock()

    def put_item(self, Item, ConditionExpression):
        assert ConditionExpression == "attribute_not_exists(id)"
        if Item["id"] in self.items:
            raise Conditional
        self.items[Item["id"]] = {k: Decimal(v) if type(v) is int else v for k, v in Item.items()}

    def update_item(self, Key, UpdateExpression, ReturnValues, ConditionExpression, ExpressionAttributeValues):
        assert UpdateExpression == "SET used = :now" and ReturnValues == "ALL_NEW"
        assert ConditionExpression == "attribute_exists(id) AND attribute_not_exists(used) AND purpose = :purpose AND ends > :now"
        with self.lock:
            item, now = self.items.get(Key["id"]), ExpressionAttributeValues[":now"]
            if not item or "used" in item or item["purpose"] != ExpressionAttributeValues[":purpose"] or not item["ends"] > now:
                raise Conditional
            item["used"] = Decimal(now)
            return {"Attributes": dict(item)}


class ApproverTests(unittest.TestCase):
    def setUp(self):
        self.table, self.said, self.sts = Table(), [], mock.Mock()
        self.sts.assume_role.side_effect = lambda **_: {"Credentials": {
            "AccessKeyId": "made-up-id", "SecretAccessKey": "made-up-secret", "SessionToken": "made-up-token", "Expiration": NOW + timedelta(hours=1)}}

    def call(self, event, now=NOW):
        return approver.answer(event, self.table, self.sts, ROLE, now, self.said.append)

    def test_an_approval_gives_one_session_that_names_it_and_ends_with_it(self):
        made = self.call({"op": "approve", "minutes": 30})
        self.assertEqual(made["ends"], "2026-12-30T12:30:00+00:00")
        session = self.call({"op": "take", "id": made["id"]}, NOW + timedelta(minutes=29))
        self.assertEqual(session["SessionToken"], "made-up-token")
        asked = self.sts.assume_role.call_args.kwargs
        name = f"approval-{made['id']}"
        self.assertEqual((asked["RoleArn"], asked["RoleSessionName"], asked["SourceIdentity"], asked["DurationSeconds"]), (ROLE, name, name, 3600))
        allow, deny = json.loads(asked["Policy"])["Statement"]
        self.assertEqual(allow, {"Effect": "Allow", "Action": "*", "Resource": "*"})  # never more than the role has
        self.assertEqual(deny, {"Effect": "Deny", "Action": "*", "Resource": "*",
                                "Condition": {"DateGreaterThanEquals": {"aws:CurrentTime": "2026-12-30T12:30:00Z"}}})
        self.assertLessEqual(len(asked["Policy"]), 2048)

    def refused(self, event, now=NOW):
        before = self.sts.assume_role.call_count
        with self.assertRaises(approver.Refused):
            self.call(event, now)
        self.assertEqual(self.sts.assume_role.call_count, before, "a refusal makes no session")

    def test_used_ended_unknown_and_another_purpose_are_refused(self):
        made = self.call({"op": "approve"})
        self.call({"op": "take", "id": made["id"]})
        self.refused({"op": "take", "id": made["id"]})
        ended = self.call({"op": "approve", "minutes": 15})
        self.refused({"op": "take", "id": ended["id"]}, NOW + timedelta(minutes=15))
        self.refused({"op": "take", "id": "0" * 32})
        self.table.items["1" * 32] = {"id": "1" * 32, "purpose": "drill", "ends": Decimal(int(NOW.timestamp()) + 900)}
        self.refused({"op": "take", "id": "1" * 32})
        for odd in (None, "", 7, {"id": 1}, "x" * 32, made["id"] + "0"):
            self.refused({"op": "take", "id": odd})

    def test_an_approval_has_an_end_within_hours(self):
        for minutes in (0, 14, 241, -1, 1.5, "60", True, None):
            self.refused({"op": "approve", "minutes": minutes})
        self.assertEqual(self.table.items, {})
        for odd in ({}, {"op": "approved"}, None, [], "approve"):
            self.refused(odd)

    def test_of_many_calls_at_once_one_gets_it(self):
        made, got = self.call({"op": "approve"}), []

        def one():
            try:
                got.append(self.call({"op": "take", "id": made["id"]}))
            except approver.Refused:
                pass
        threads = [threading.Thread(target=one) for _ in range(20)]
        [t.start() for t in threads]
        [t.join(120) for t in threads]
        self.assertEqual((len(got), self.sts.assume_role.call_count), (1, 1))

    def test_an_approval_is_spent_before_the_session_is_asked_for(self):
        made = self.call({"op": "approve"})
        self.sts.assume_role.side_effect = RuntimeError("AWS didn't answer")
        with self.assertRaises(RuntimeError):
            self.call({"op": "take", "id": made["id"]})
        self.refused({"op": "take", "id": made["id"]})

    def test_a_table_that_fails_gives_nothing(self):
        self.table.update_item = mock.Mock(side_effect=RuntimeError("no table"))
        with self.assertRaises(RuntimeError):
            self.call({"op": "take", "id": "0" * 32})
        self.sts.assume_role.assert_not_called()

    def test_no_session_reaches_the_log(self):
        made = self.call({"op": "approve"})
        self.call({"op": "take", "id": made["id"]})
        self.refused({"op": "take", "id": made["id"]})
        self.assertEqual([sorted(json.loads(line))[0] for line in self.said], ["approved", "purpose", "refused"])
        self.assertNotRegex(" ".join(self.said), "made-up")
        for way in ("print(", "logging", "sys.", "stdout", "stderr", "warnings"):  # one way out, and it is the one checked here
            self.assertNotIn(way, Path(approver.__file__).read_text())


if __name__ == "__main__":
    unittest.main(verbosity=2)
