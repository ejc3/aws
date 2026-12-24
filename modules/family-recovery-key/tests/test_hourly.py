"""The hourly look (check.py) against a made-up AWS. Offline: python3 -S -B modules/family-recovery-key/tests/test_hourly.py"""
import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check  # noqa: E402
from made_up import Account, NOW, SETTINGS, Tables  # noqa: E402

BY_A_RULE = ("User: arn:aws:sts::111122223333:assumed-role/example/example is not authorized to perform: logs:PutRetentionPolicy on resource: example "
             "with an explicit deny in a service control policy")


class Failed(Exception):
    def __init__(self, code, says=""):
        super().__init__(says or code)
        self.response = {"Error": {"Code": code}}


class Aws:
    """The parameter, the log group and the two tables. What the functions wrote is written by the functions."""

    def __init__(self):
        self.account = Account()
        self.account.accept()
        self.said, self.refusal, self.asked, self.unread = self.rules("on"), Failed("AccessDeniedException", BY_A_RULE), [], None

    ready = '{"v": 1, "opened": "2027-01-05T10:30:00Z"}'

    @staticmethod
    def rules(state, **changed):
        return {"v": 1, "environment": "stage", "account": "111122223333", "key": SETTINGS["key"], "rules": state,
                "since": "2027-01-05T10:00:00Z" if state == "on" else None, "written_at": "2027-01-05T10:05:00Z", **changed}

    def put_parameter(self, Name, Type, Overwrite, Value):
        assert (Name, Type, Overwrite) == ("/example/ready", "String", True)
        if self.refusal:
            raise Failed("AccessDeniedException")
        self.ready = Value

    def get_parameter(self, Name):
        if Name == "/example/ready":
            if isinstance(self.ready, Exception):
                raise self.ready
            return {"Parameter": {"Value": self.ready}}
        assert Name == "/example/rules"
        if isinstance(self.said, Exception):
            raise self.said
        return {"Parameter": {"Value": self.said if isinstance(self.said, str) else json.dumps(self.said)}}

    def put_retention_policy(self, **asked):
        self.asked.append(asked)
        if self.refusal:
            raise self.refusal

    def scan(self, TableName, ConsistentRead, ExclusiveStartKey=None):
        assert ConsistentRead
        if self.unread:
            raise self.unread
        rows = list(self.account.dynamodb.items[TableName].values())
        at = ExclusiveStartKey or 0  # one entry a page
        return {"Items": rows[at:at + 1], **({"LastEvaluatedKey": at + 1} if at + 1 < len(rows) else {})}

    def look(self, expected="on", now=NOW):
        settings = {"ENVIRONMENT": "stage", "ACCOUNT": "111122223333", "KEY": SETTINGS["key"], "RULES": "/example/rules", "READY": "/example/ready", "LOG_GROUP": "/aws/lambda/example-handout",
                    "KEPT_DAYS": "365", "APPROVALS": "approvals", "USES": "uses", "EXPECTED": expected}
        return check.look({"ssm": self, "logs": self, "dynamodb": self}, settings, now)


class HourlyTests(unittest.TestCase):
    def setUp(self):
        self.aws = Aws()

    def found(self, words, off=False, **how):
        said, found = self.aws.look(**how)
        self.assertTrue(any(words in one for one in found), (words, found))
        self.assertEqual(said, off)

    def test_rules_that_refuse_and_a_statement_that_says_so_are_the_only_all_clear(self):
        self.assertEqual(self.aws.look(), (False, []))
        self.assertEqual(self.aws.asked, [{"logGroupName": "/aws/lambda/example-handout", "retentionInDays": 365}])

    def test_a_change_that_goes_through_is_found(self):
        self.aws.refusal = None
        self.found("don't hold", off=True)

    def test_the_releases_statement_goes_with_the_rules_also_if_an_apply_left_it(self):
        self.aws.look()
        self.assertIn("opened", self.aws.ready)  # they hold: it isn't touched
        self.aws.refusal = Failed("ThrottlingException")
        self.aws.look()
        self.assertIn("opened", self.aws.ready)  # nobody can tell
        self.aws.refusal = None
        self.aws.look()
        self.assertEqual(json.loads(self.aws.ready), {"v": 1, "being": "looked at"})
        self.aws.ready = Failed("ParameterNotFound")
        self.assertEqual(len(self.aws.look()[1]), 1)  # the rules' own statement, and nothing about this
        self.aws.ready = Failed("AccessDeniedException")
        self.found("the release checks may still read", off=True)

    def test_a_refusal_for_another_reason_tells_nothing(self):
        for error in (Failed("AccessDeniedException", "no identity-based policy allows the logs:PutRetentionPolicy action"), Failed("ThrottlingException"), TimeoutError("x"),
                      Failed("AccessDeniedException", "with an explicit deny in an identity-based policy")):
            self.aws.refusal = error
            self.found("can't be told")

    def test_before_a_copy_was_opened_no_rules_are_missed(self):
        self.aws.said, self.aws.refusal = Aws.rules("off"), None
        self.assertEqual(self.aws.look(expected="off"), (False, []))
        self.assertEqual(self.aws.look(expected="on"), (True, []))  # a lift that was said: off, and nothing else is wrong

    def test_a_statement_that_is_missing_wrong_or_left_over_is_found(self):
        for said, words in ((Failed("ParameterNotFound"), "is missing"), (Failed("AccessDeniedException"), "could not be read"), ("not json", "could not be read"), ("[]", "doesn't read"),
                            (Aws.rules("on", key="arn:another"), "another key"), (Aws.rules("on", environment="production"), "another environment"), (Aws.rules("on", account="444455556666"), "another account"),
                            (Aws.rules("on", since="2027-01-06T00:00:00Z"), "doesn't read"), (Aws.rules("on", since=None), "doesn't read"), (Aws.rules("off", since="2027-01-01T00:00:00Z"), "doesn't read"),
                            (Aws.rules("on", written_at="2027-01-06T00:00:00Z"), "doesn't read"), (Aws.rules("perhaps"), "doesn't read"), (Aws.rules("off"), "said to be off")):
            self.aws.said = said
            self.found(words, off=words == "said to be off")

    def test_what_the_functions_write_is_known(self):
        for ask in (lambda code: code, lambda code: "ABCDEFGH" if code != "ABCDEFGH" else "ABCDEFGJ"):  # given, and spent by a wrong code
            self.aws.account.ask(ask(self.aws.account.approve()))
        self.aws.account.approve(restore="r_second")
        self.assertEqual({item["how"]["S"] for item in self.aws.account.dynamodb.items["uses"].values() if "how" in item}, {"given", "wrong code"})
        self.assertEqual(self.aws.look(), (False, []))

    def test_what_no_function_wrote_is_found(self):
        self.aws.account.ask(self.aws.account.approve())
        later, tables = {"N": str(int(NOW) + 3600)}, self.aws.account.dynamodb.items
        approval = next(item for item in tables["approvals"].values() if item["entry"]["S"].startswith("approval#"))
        accepted = next(item for item in tables["approvals"].values() if item["entry"]["S"].startswith("accepted#"))
        use = next(item for item in tables["uses"].values() if "how" in item)
        line, asked = (next(item for item in tables["uses"].values() if item["id"]["S"].startswith(kind)) for kind in ("restore#", "request#"))
        for table, item in (("approvals", {**approval, "made": later}), ("approvals", {**accepted, "made": later}), ("approvals", {**approval, "entry": {"S": "accepted"}}), ("approvals", {"about": {"S": "x"}, "entry": {"S": "x"}}),
                            ("uses", {**use, "at": later}), ("uses", {**use, "how": {"S": "x"}}), ("uses", {**line, "first": later}), ("uses", {**line, "ends": {"N": str(int(NOW) + 7200)}}),
                            ("uses", {**asked, "at": later}), ("uses", {"id": {"S": "x"}, "at": {"N": "1"}}), ("uses", {"id": {"S": "x"}})):
            tables[table]["stranger"] = item
            self.found("1 entries in the tables")
            del tables[table]["stranger"]
        self.assertEqual(self.aws.look(), (False, []))

    def test_a_use_outlives_the_approval_that_a_later_one_replaced(self):
        self.aws.account.ask(self.aws.account.approve())
        self.aws.account.approve(now=NOW + 60)
        self.assertEqual(self.aws.look(now=NOW + 60), (False, []))

    def test_tables_that_cannot_be_read_are_said_and_the_rest_is_still_looked_at(self):
        self.aws.unread, self.aws.refusal = Failed("AccessDeniedException"), None
        self.found("could not be read", off=True)
        self.found("don't hold", off=True)

    def test_what_is_wrong_is_told_also_while_the_rules_are_off(self):
        self.aws.said, self.aws.refusal = Aws.rules("off"), None
        self.aws.account.dynamodb.items["approvals"]["stranger"] = {"about": {"S": "x"}, "entry": {"S": "x"}}
        self.found("1 entries in the tables", off=True)

    def run_handler(self, event):
        boto3 = types.ModuleType("boto3")
        boto3.client = lambda name: self.aws
        settings = {"ENVIRONMENT": "stage", "ACCOUNT": "111122223333", "KEY": SETTINGS["key"], "RULES": "/example/rules", "READY": "/example/ready", "LOG_GROUP": "/aws/lambda/example-handout",
                    "KEPT_DAYS": "365", "APPROVALS": "approvals", "USES": "uses", "EXPECTED": "on"}
        with mock.patch.dict(sys.modules, boto3=boto3), mock.patch.dict(os.environ, settings), mock.patch("time.time", lambda: NOW), contextlib.redirect_stdout(io.StringIO()) as out:
            return check.handler(event, None), out.getvalue()

    def test_its_numbers_are_the_ones_the_alarms_read(self):
        self.aws.refusal = None
        _, said = self.run_handler({"source": "aws.events"})
        numbers = json.loads(said)
        self.assertEqual((numbers["RulesOff"], numbers["Wrong"], numbers["Environment"]), (1, 1, "stage"))
        metrics = numbers["_aws"]["CloudWatchMetrics"][0]
        alarms = (Path(__file__).resolve().parents[1] / "alarms.tf").read_text()
        self.assertIn(f'namespace           = "{metrics["Namespace"]}"', alarms)
        for metric in metrics["Metrics"]:
            self.assertIn(f'= "{metric["Name"]}"', alarms)

    def test_asked_for_the_tables_alone_it_allows_nothing_later_than_that_moment(self):
        self.assertEqual(self.run_handler({"tables_after": NOW}), ({"entries": 0}, ""))
        self.aws.account.accept(NOW + 30)  # within the hourly look's slack, and not here
        self.assertEqual(self.aws.look()[1], [])
        self.assertEqual(self.run_handler({"tables_after": NOW})[0], {"entries": 1})
        self.assertEqual(self.aws.asked, [{"logGroupName": "/aws/lambda/example-handout", "retentionInDays": 365}])  # the look's alone


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
