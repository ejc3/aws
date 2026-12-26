#!/usr/bin/env python3
"""Offline contracts for scripts/family-lock-tables-refuse.py, with a stand-in for DynamoDB: what it calls refused, that it takes back what went through, and that it never touches a lock.

Run from the repo root:  python3 -S -B scripts/test-family-lock-tables-refuse.py
"""
import contextlib
import importlib.util
import io
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location("refuse", Path(__file__).with_name("family-lock-tables-refuse.py"))
refuse = importlib.util.module_from_spec(spec)
spec.loader.exec_module(refuse)
TABLE, ACCOUNT = "family-stage-key-locks", "111122223333"


class Answer(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class Dynamo:
    """Refuses every call but those in `opens`; what those answer is taken back."""

    def __init__(self, opens=(), other=None, there=True):
        self.opens, self.other, self.there, self.calls, self.region = opens, other or {}, there, [], None

    def __call__(self, name, region):
        assert name == "dynamodb"
        self.region = region
        return self

    def __getattr__(self, call):
        def do(**given):
            self.calls.append((self.region, call, given))
            if call == "describe_table":
                if not self.there:
                    raise Answer("ResourceNotFoundException")
                return {}
            if call in self.other:
                raise Answer(self.other[call])
            if call in self.opens:
                return {"BackupDetails": {"BackupArn": "arn:example-backup"}}
            raise Answer("AccessDeniedException")
        return do


class Refusals(unittest.TestCase):
    def look(self, dynamo):
        said = []
        return refuse.look(dynamo, TABLE, ACCOUNT, said.append), said

    def test_all_refused_is_said_for_each_way_and_region(self):
        dynamo = Dynamo()
        wrong, said = self.look(dynamo)
        self.assertEqual((wrong, len(said)), (0, 12))
        self.assertTrue(all(line.startswith("refused ") for line in said))
        for words in ("history", "backup of it", "earlier state", "export", "fill it"):
            for region in refuse.REGIONS:
                self.assertTrue(any(words in line and region in line for line in said), (words, region))

    def test_what_goes_through_is_said_and_taken_back(self):
        for call, back in (("create_backup", ("delete_backup", {"BackupArn": "arn:example-backup"})), ("restore_table_to_point_in_time", ("delete_table", {"TableName": f"{TABLE}-refusal-try"})),
                           ("restore_table_from_backup", ("delete_table", {"TableName": f"{TABLE}-refusal-try"}))):
            dynamo = Dynamo(opens=(call, back[0]))
            wrong, said = self.look(dynamo)
            self.assertEqual(wrong, 2, call)
            self.assertIn((refuse.REGIONS[1], *back), dynamo.calls)
            self.assertTrue(any("taken back" in line and "NOT" not in line for line in said))
        dynamo = Dynamo(opens=("update_continuous_backups",))
        self.look(dynamo)
        self.assertEqual([given["PointInTimeRecoverySpecification"]["PointInTimeRecoveryEnabled"] for region, call, given in dynamo.calls if call == "update_continuous_backups" and region == "us-west-1"], [True, False])

    def test_what_cannot_be_taken_back_is_said_loudly(self):
        self.assertTrue(any("NOT TAKEN BACK" in line for line in self.look(Dynamo(opens=("create_backup",)))[1]))

    def test_any_other_answer_is_no_refusal(self):
        for code in ("ValidationException", "PointInTimeRecoveryUnavailableException", "ThrottlingException", "TableAlreadyExistsException"):
            wrong, said = self.look(Dynamo(other={"restore_table_to_point_in_time": code}))
            self.assertEqual(wrong, 2, code)
            self.assertTrue(any(line.startswith("NOT REFUSED") for line in said))

    def test_a_table_that_is_not_there_proves_nothing(self):
        self.assertRaises(Answer, self.look, Dynamo(there=False))

    def test_no_lock_is_touched_and_only_the_import_names_the_table_as_a_target(self):
        dynamo = Dynamo(opens=("create_backup", "restore_table_to_point_in_time", "restore_table_from_backup", "delete_table", "delete_backup", "update_continuous_backups"))
        self.look(dynamo)
        for _region, call, given in dynamo.calls:
            self.assertNotIn(call, ("get_item", "put_item", "scan", "query", "delete_item", "update_item", "update_table"))
            if call == "delete_table":
                self.assertNotEqual(given["TableName"], TABLE)
            self.assertNotEqual(given.get("TargetTableName"), TABLE)

    def test_it_takes_only_the_two_environments(self):
        with contextlib.redirect_stderr(io.StringIO()):
            for wrong in ([], ["family-stage"], ["family-stage-rehearsal", f"arn:aws:iam::{ACCOUNT}:role/x"], ["family-stage", "x"]):
                self.assertEqual(refuse.main(wrong), 2, wrong)


if __name__ == "__main__":
    unittest.main(buffer=True)
