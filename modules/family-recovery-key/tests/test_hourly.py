"""The hourly look (check.py) against a made-up AWS. Offline: python3 -S -B modules/family-recovery-key/tests/test_hourly.py"""
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import unittest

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

    @staticmethod
    def rules(state, **changed):
        return {"v": 1, "environment": "stage", "account": "111122223333", "key": SETTINGS["key"], "rules": state,
                "since": "2027-01-05T10:00:00Z" if state == "on" else None, "written_at": "2027-01-05T10:05:00Z", **changed}

    def get_parameter(self, Name):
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
        settings = {"ENVIRONMENT": "stage", "ACCOUNT": "111122223333", "KEY": SETTINGS["key"], "RULES": "/example/rules", "LOG_GROUP": "/aws/lambda/example-handout",
                    "KEPT_DAYS": "365", "APPROVALS": "approvals", "USES": "uses", "EXPECTED": expected}
        return check.look({"ssm": self, "logs": self, "dynamodb": self}, settings, now)


class HourlyTests(unittest.TestCase):
    def setUp(self):
        self.aws = Aws()

    def found(self, words, **how):
        found = self.aws.look(**how)
        self.assertTrue(any(words in one for one in found), (words, found))

    def test_rules_that_refuse_and_a_statement_that_says_so_are_the_only_all_clear(self):
        self.assertEqual(self.aws.look(), [])
        self.assertEqual(self.aws.asked, [{"logGroupName": "/aws/lambda/example-handout", "retentionInDays": 365}])

    def test_a_change_that_goes_through_is_found(self):
        self.aws.refusal = None
        self.found("don't hold")
        self.found("the rules are off")

    def test_a_refusal_for_another_reason_tells_nothing(self):
        for error in (Failed("AccessDeniedException", "no identity-based policy allows the logs:PutRetentionPolicy action"), Failed("ThrottlingException"), TimeoutError("x"),
                      Failed("AccessDeniedException", "with an explicit deny in an identity-based policy")):
            self.aws.refusal = error
            self.found("can't be told")

    def test_before_a_copy_was_opened_no_rules_are_missed(self):
        self.aws.said, self.aws.refusal = Aws.rules("off"), None
        self.assertEqual(self.aws.look(expected="off"), [])
        self.found("the rules are off", expected="on")

    def test_a_statement_that_is_missing_wrong_or_left_over_is_found(self):
        for said, words in ((Failed("ParameterNotFound"), "is missing"), (Failed("AccessDeniedException"), "could not be read"), ("not json", "could not be read"), ("[]", "doesn't read"),
                            (Aws.rules("on", key="arn:another"), "another key"), (Aws.rules("on", environment="production"), "another environment"), (Aws.rules("on", account="444455556666"), "another account"),
                            (Aws.rules("on", since="2027-01-06T00:00:00Z"), "doesn't read"), (Aws.rules("on", since=None), "doesn't read"), (Aws.rules("off", since="2027-01-01T00:00:00Z"), "doesn't read"),
                            (Aws.rules("on", written_at="2027-01-06T00:00:00Z"), "doesn't read"), (Aws.rules("perhaps"), "doesn't read"), (Aws.rules("off"), "said to be off")):
            self.aws.said = said
            self.found(words)

    def test_what_the_functions_write_is_known(self):
        for ask in (lambda code: code, lambda code: "ABCDEFGH" if code != "ABCDEFGH" else "ABCDEFGJ"):  # given, and spent by a wrong code
            self.aws.account.ask(ask(self.aws.account.approve()))
        self.aws.account.approve(restore="r_second")
        self.assertEqual({item["how"]["S"] for item in self.aws.account.dynamodb.items["uses"].values() if "how" in item}, {"given", "wrong code"})
        self.assertEqual(self.aws.look(), [])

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
        self.assertEqual(self.aws.look(), [])

    def test_a_use_outlives_the_approval_that_a_later_one_replaced(self):
        self.aws.account.ask(self.aws.account.approve())
        self.aws.account.approve(now=NOW + 60)
        self.assertEqual(self.aws.look(now=NOW + 60), [])

    def test_tables_that_cannot_be_read_are_said_and_the_rest_is_still_looked_at(self):
        self.aws.unread, self.aws.refusal = Failed("AccessDeniedException"), None
        self.found("could not be read")
        self.found("don't hold")


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
