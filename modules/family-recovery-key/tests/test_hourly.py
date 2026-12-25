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

    def opened(self, at, **changed):
        return json.dumps({"v": 1, "environment": "stage", "account": "111122223333", "key": SETTINGS["key"], "opened": at, **changed})

    def test_fifteen_days_without_an_opening_are_told_at_once_and_then_daily(self):
        rules_on, opened = check.at("2027-01-05T10:00:00Z"), check.at("2027-01-07T09:00:00Z")
        for ready, begins in ((self.opened("2027-01-07T09:00:00Z"), opened), (Failed("ParameterNotFound"), rules_on), ('{"v": 1, "being": "looked at"}', rules_on), ("x", rules_on), ("[]", rules_on),
                              (self.opened("2027-01-07T09:00:00Z", key="x"), rules_on), (self.opened("2027-01-07T09:00:00Z", environment="production"), rules_on), (self.opened("2027-01-07T09:00:00Z", v=2), rules_on),
                              (self.opened("2027-01-07T09:00:00Z", account="x"), rules_on), (self.opened("2099-01-01T00:00:00Z"), rules_on), (self.opened("2027-01-05T09:00:00Z"), rules_on), (self.opened(5), rules_on),
                              (self.opened(None), rules_on)):
            self.aws.ready = ready
            told = []
            for hour in range(3, 24 * 18):  # each hour, as its schedule has it, once the statement is there
                found = self.aws.look(now=begins + hour * 3600 + 600)[1]
                told += [(hour, found)] if found else []
            with self.subTest(ready=str(ready)):
                self.assertEqual(told, [(24 * days + more, [f"no copy of the keys was opened for {days} days"]) for days in (15, 16, 17) for more in (0, 1)])

    def test_a_look_that_comes_late_misses_no_day(self):
        begins = check.at("2027-01-07T09:00:00Z")
        self.aws.ready = self.opened("2027-01-07T09:00:00Z")
        for offset in (0, 1799, 3590):  # when in the hour the opening was, and a schedule that is up to four minutes late
            ages = [hour * 3600 + offset + (hour * 97) % 240 for hour in range(3, 24 * 17 - 1)]
            days = [age // (24 * 3600) for age in ages if self.aws.look(now=begins + age)[1]]
            self.assertTrue(all(days.count(day) in (2, 3) for day in (15, 16)) and set(days) == {15, 16}, (offset, days))  # so one look may fail

    def test_a_statement_from_the_future_keeps_it_quiet_for_no_longer(self):
        now = check.at("2027-01-20T10:00:05Z")  # fifteen days after the rules went on
        self.aws.ready = self.opened("2027-01-13T10:00:30Z")  # clocks that are apart
        self.assertEqual(self.aws.look(now=now)[1], [])
        self.aws.ready = self.opened("2027-01-13T10:02:00Z")
        self.found("no copy of the keys was opened for 15 days", now=now)

    def test_openings_that_cannot_be_read_are_told_each_hour(self):
        self.aws.ready = Failed("AccessDeniedException")
        self.found("when a copy was last opened can't be told (AccessDeniedException)")

    def test_while_the_rules_are_off_nobody_has_to_open_one(self):
        self.aws.said, self.aws.refusal, self.aws.ready = self.aws.rules("off"), None, Failed("ParameterNotFound")
        self.assertEqual(self.aws.look(expected="off", now=NOW + 20 * 24 * 3600), (False, []))

    def test_what_the_script_says_is_what_the_look_reads(self):
        said = (Path(__file__).resolve().parents[3] / "scripts/family-recovery-key-say.py").read_text()
        self.assertIn('put(clients["ssm"], places(name)["opened"], json.dumps({\n        "v": 1, "environment": ENVIRONMENT[name], "account": key["account"], "key": key["arn"], "opened": written(opened)', said)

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
