from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
import contextlib
import io
import json
import re
import sys
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import scratch  # noqa: E402 - load the Lambda module from its deployment directory

START = datetime(2026, 1, 31, tzinfo=timezone.utc)
hours = lambda n: timedelta(hours=n)  # noqa: E731


class Rds:
    """Databases by name, as RDS describes them, and backups kept after a deletion."""

    def __init__(self, listed=True, stuck=(), retained=(), backups_listed=True, days=7, oldest=0, **made):
        self.oldest = START - timedelta(days=oldest)
        self.days = days  # how far automated backups go back
        self.listed, self.stuck, self.retained, self.backups_listed = listed, stuck, list(retained), backups_listed
        self.kept = {name.replace("_", "-"): {"InstanceCreateTime": START + hours(at)} for name, at in made.items()}

    def get_paginator(self, name):
        return mock.Mock(paginate=lambda: self.pages(name))

    def pages(self, name):
        if not self.listed:
            raise PermissionError("no")
        if name == "describe_db_instance_automated_backups":
            if not self.backups_listed:
                raise PermissionError("no")
            for of, status in list(self.retained):
                yield {"DBInstanceAutomatedBackups": [{"DBInstanceIdentifier": of, "Status": status, "DBInstanceAutomatedBackupsArn": f"arn:ab-{of}",
                                                       "BackupRetentionPeriod": self.days, "RestoreWindow": {"EarliestTime": self.oldest}}]}
            return
        assert name == "describe_db_instances"
        for db, said in list(self.kept.items()):  # One to a page
            yield {"DBInstances": [{"DBInstanceIdentifier": db, "DBInstanceArn": f"arn:{db}", "DBInstanceStatus": "available",
                                    "DbiResourceId": f"id-{db}", "BackupRetentionPeriod": 0, "DeletionProtection": False, **said}]}

    def add_tags_to_resource(self, *, ResourceName, Tags):
        self.kept[ResourceName.removeprefix("arn:")]["TagList"] = [{"Key": "Other", "Value": "x"}, *Tags]

    def delete_db_instance(self, *, DBInstanceIdentifier, SkipFinalSnapshot, DeleteAutomatedBackups):
        # a final snapshot or kept backups would be another copy of what this is here to end
        assert SkipFinalSnapshot and DeleteAutomatedBackups
        if DBInstanceIdentifier in self.stuck:
            raise PermissionError("no")
        del self.kept[DBInstanceIdentifier]


    def delete_db_instance_automated_backup(self, *, DBInstanceAutomatedBackupsArn):
        name = DBInstanceAutomatedBackupsArn.removeprefix("arn:ab-")
        if name in self.stuck:
            raise PermissionError("no")
        self.retained = [(of, status) for of, status in self.retained if of != name]


def run(at, *regions, **may):
    """At hour `at`: what it reported by Region (left, ending), what it said, and what it failed on."""
    numbers, said, raised = {}, [], ""
    try:
        scratch.expire([(rds, f"r{n}") for n, rds in enumerate(regions)], {"r0": "family-prod"}, START + hours(at),
                       lambda region, name, value: numbers.setdefault(region, Counter()).update({name: value}), said.append, **may)
    except RuntimeError as error:
        raised = str(error)
    looked = {r: n for r, n in numbers.items() if n["Looked"] == 1}
    return {r: (n["DatabasesLeft"], n["DatabasesEnding"]) for r, n in looked.items()}, " ".join(said), raised


class ScratchTests(unittest.TestCase):
    def test_a_drills_database_is_marked_at_twelve_hours_and_gone_at_a_day_in_every_region(self):
        one, two = Rds(family_scratch_a=0), Rds(family_scratch_a=0)
        seen = [run(at, one, two)[0] for at in range(0, 26)]
        self.assertEqual(seen[11], {"r0": (0, 0), "r1": (0, 0)})
        self.assertEqual(seen[12], {"r0": (0, 1), "r1": (0, 1)})
        self.assertEqual(seen[13], seen[12], "said once more")
        self.assertEqual(seen[14:24], [{"r0": (0, 0), "r1": (0, 0)}] * 10)
        self.assertEqual(seen[24:], [{"r0": (1, 0), "r1": (1, 0)}, {"r0": (0, 0), "r1": (0, 0)}])
        self.assertEqual((one.kept, two.kept), ({}, {}))

    def test_nobody_loses_one_without_twelve_hours_notice_however_late_it_looks(self):
        rds = Rds(family_scratch_a=0)
        run(11, rds)
        numbers, said, _ = run(300, rds)
        self.assertEqual(numbers, {"r0": (0, 1)})
        self.assertIn("family-scratch-a will be deleted in 12:00:00", said)
        run(311.9, rds)
        self.assertEqual(set(rds.kept), {"family-scratch-a"})
        run(312, rds)
        self.assertEqual(rds.kept, {})

    def test_a_run_that_ends_before_its_mark_has_said_so_and_says_it_again(self):
        rds, said = Rds(family_scratch_a=0), []
        with mock.patch.object(rds, "add_tags_to_resource", side_effect=SystemExit), self.assertRaises(SystemExit):
            scratch.expire([(rds, "r0")], {}, START + hours(12), lambda *what: said.append(what), lambda _: None)
        self.assertEqual(said, [("r0", "DatabasesEnding", 1)])
        self.assertEqual(run(13, rds)[0], {"r0": (0, 1)})
        run(24, rds)
        self.assertEqual(set(rds.kept), {"family-scratch-a"}, "twelve hours from the notice that was marked")

    def test_one_marked_by_a_second_try_gets_a_message_of_its_own_in_the_next_run(self):
        rds = Rds(family_scratch_a=0, family_scratch_b=1 / 60)
        self.assertEqual([run(at, rds)[0]["r0"][1] for at in (12, 12 + 1 / 60, 13, 14)], [1, 2, 2, 0])

    def test_backups_that_really_go_back_further_than_they_should_are_reported(self):
        for oldest, left in ((8, 0), (10, 1), (38, 1)):
            rds = Rds(retained=[("family-prod", "active")], oldest=oldest)
            self.assertEqual(run(0, rds)[0], {"r0": (left, 0)}, oldest)

    def test_productions_own_backups_may_go_back_seven_days_and_no_more(self):
        for days, left in ((0, 0), (7, 0), (8, 1), (35, 1), (None, 1)):
            here, there = Rds(family_prod=0), Rds(retained=[("family-prod", "replicating")], days=days)
            here.kept["family-prod"]["BackupRetentionPeriod"] = days
            self.assertEqual(run(1, here, there)[0], {"r0": (left, 0), "r1": (left, 0)}, days)
            self.assertEqual(set(here.kept), {"family-prod"})
        module = (HERE.parent / "family-backup/rds.tf").read_text()
        self.assertEqual({int(days) for days in re.findall(r"retention_period\s+==? (\d+)", module)}, {scratch.BACKUPS})

    def test_two_drills_an_hour_apart_are_two_messages(self):
        tf = (HERE / "main.tf").read_text()
        ending = tf[tf.index('"aws_cloudwatch_metric_alarm" "ending"'):]
        seconds = int(re.search(r"period\s+= (\d+)", ending)[1])
        # OK again well before the next hourly run, with the older points that CloudWatch may look back at
        self.assertLess(seconds * 5, 3600)
        self.assertIn('"rate(1 hour)"', tf)

    def test_two_drills_that_overlap_each_get_their_own_notice(self):
        rds = Rds(family_scratch_a=0, family_scratch_b=10)
        said = [at for at in range(0, 25) if run(at, rds)[0]["r0"][1]]
        self.assertEqual(said, [12, 13, 22, 23], "each in hours of its own")
        self.assertEqual(set(rds.kept), {"family-scratch-b"})
        for at in range(25, 35):
            run(at, rds)
        self.assertEqual(rds.kept, {})

    def test_a_mark_that_cannot_be_its_own_is_no_notice(self):
        for mark in ("yes", "2026-01-31T13:00:00+00:00", "2026-01-31T13:00:00+00:00 id-another", "2026-01-31T13:00:00 id-family-scratch-a",
                     "2027-01-31T13:00:00+00:00 id-family-scratch-a", "2026-01-01T13:00:00+00:00 id-family-scratch-a"):
            rds = Rds(family_scratch_a=0)
            rds.kept["family-scratch-a"]["TagList"] = [{"Key": scratch.MARK, "Value": mark}]
            self.assertEqual(run(300, rds)[::2], ({"r0": (0, 1)}, ""), mark)
            self.assertEqual(len(rds.kept), 1)

    def test_a_notice_is_reported_though_the_backups_cannot_be_listed(self):
        rds, said = Rds(backups_listed=False, family_scratch_a=0), {}
        with self.assertRaisesRegex(RuntimeError, "backups in r0 were not listed"):
            scratch.expire([(rds, "r0")], {}, START + hours(12), lambda region, name, value: said.update({name: value}), lambda _: None)
        self.assertEqual(said, {"DatabasesEnding": 1})

    def test_one_that_keeps_backups_is_reported_at_once_and_still_goes(self):
        rds = Rds(family_scratch_a=0)
        rds.kept["family-scratch-a"]["BackupRetentionPeriod"] = 7
        numbers, said, _ = run(1, rds)
        self.assertEqual(numbers, {"r0": (1, 0)})
        self.assertIn("keeps automated backups", said)
        run(12, rds)
        run(24, rds)
        self.assertEqual(rds.kept, {})

    def test_nothing_but_scratch_is_ever_deleted_and_one_left_is_no_error(self):
        rds = Rds(family_prod=0, family_restored=0, prod_family_scratch_a=0)
        for at in range(0, 60):
            numbers, said, raised = run(at, rds)
        self.assertEqual(set(rds.kept), {"family-prod", "family-restored", "prod-family-scratch-a"})
        self.assertEqual((numbers, raised), ({"r0": (2, 0)}, ""))
        self.assertIn("family-restored", said)
        self.assertNotIn("r0: family-prod ", said)
        self.assertFalse(any("TagList" in db for db in rds.kept.values()))

    def test_productions_name_in_the_other_region_is_a_copy(self):
        numbers, said, _ = run(30, Rds(family_prod=0), Rds(family_prod=0))
        self.assertEqual(numbers, {"r0": (0, 0), "r1": (1, 0)})
        self.assertIn("r1: family-prod", said)

    def test_one_that_somebody_protected_or_that_rds_says_nothing_of_is_kept(self):
        for protection in (True, None):
            rds = Rds(family_scratch_a=0)
            run(12, rds)
            rds.kept["family-scratch-a"]["DeletionProtection"] = protection
            self.assertEqual(run(60, rds)[0], {"r0": (1, 0)})
            self.assertEqual(len(rds.kept), 1)

    def test_removing_protection_starts_a_new_notice_period(self):
        rds = Rds(family_scratch_a=0)
        run(12, rds)
        db = rds.kept["family-scratch-a"]
        db["DeletionProtection"] = True
        run(15, rds)
        db["DeletionProtection"] = False
        self.assertEqual(run(40, rds)[0]["r0"], (0, 1))
        run(51, rds)
        self.assertIn("family-scratch-a", rds.kept)
        run(52, rds)
        self.assertNotIn("family-scratch-a", rds.kept)

    def test_one_with_no_date_is_reported_and_kept_unless_it_is_being_made(self):
        rds = Rds(family_scratch_a=0, family_scratch_b=0)
        rds.kept["family-scratch-a"] = {"DBInstanceStatus": "creating"}
        rds.kept["family-scratch-b"] = {"DBInstanceStatus": "failed"}
        for at in (0, 60):
            self.assertEqual(run(at, rds)[0], {"r0": (1, 0)})
        self.assertEqual(len(rds.kept), 2)

    def test_backups_kept_after_a_deletion_are_reported_and_kept_beside_production(self):
        rds = Rds(retained=[("family-scratch-a", "retained"), ("family-prod", "active")])
        numbers, said, raised = run(0, rds)
        self.assertEqual((numbers, raised, len(rds.retained)), ({"r0": (1, 0)}, "", 2))
        self.assertIn("backups of family-scratch-a", said)

    def test_elsewhere_those_of_a_scratch_database_go_at_once_and_no_others(self):
        rds = Rds(retained=[("family-scratch-a", "retained"), ("family-scratch-b", "active"), ("family-restored", "retained")])
        self.assertEqual(run(0, rds, may_end_kept=True)[0], {"r0": (2, 0)})
        self.assertEqual([of for of, _ in rds.retained], ["family-scratch-b", "family-restored"])
        self.assertEqual(run(1, rds, may_end_kept=True)[0], {"r0": (1, 0)})

    def test_retained_local_backup_uses_its_instance_resource_id_without_a_replication_arn(self):
        rds = mock.Mock()
        backup = {"DBInstanceIdentifier": "family-scratch-a", "Status": "retained", "DbiResourceId": "db-source"}
        self.assertEqual(scratch.kept(rds, backup, True, START, lambda _: None), "left")
        rds.delete_db_instance_automated_backup.assert_called_once_with(DbiResourceId="db-source")

    def test_kept_backups_that_will_not_go_are_an_error_and_keep_no_others(self):
        rds = Rds(stuck=["family-scratch-a"], retained=[("family-scratch-a", "retained"), ("family-scratch-b", "retained")])
        numbers, _, raised = run(0, rds, may_end_kept=True)
        self.assertEqual((numbers, [of for of, _ in rds.retained]), ({"r0": (2, 0)}, ["family-scratch-a"]))
        self.assertIn("backups of family-scratch-a in r0 were not deleted", raised)

    def test_only_an_account_with_no_production_database_may_end_kept_backups(self):
        tf = re.sub(r"\s+", " ", (HERE / "main.tf").read_text())
        self.assertRegex(tf, r'length\(var\.production\) > 0 \? \[\] : \[[^\]]*rds:DeleteDBInstanceAutomatedBackup')
        self.assertEqual(tf.count("rds:DeleteDBInstanceAutomatedBackup"), 1)
        for production, left in (("{}", 0), ('{"us-west-1": "family-prod"}', 1)):
            rds = Rds(retained=[("family-scratch-a", "retained")])
            with (mock.patch.object(scratch, "clients", return_value=[(rds, "us-west-1")]), contextlib.redirect_stdout(io.StringIO()),
                  mock.patch.dict("os.environ", {"PRODUCTION": production})):
                scratch.handler({}, None)
            self.assertEqual(len(rds.retained), left)

    def test_one_that_will_not_go_or_a_region_that_will_not_answer_keeps_nothing_else(self):
        one, two = Rds(listed=False), Rds(stuck=["family-scratch-a"], family_scratch_a=0, family_scratch_b=0)
        three = Rds(family_scratch_a=0)
        run(12, one, two, three)
        numbers, _, raised = run(24, one, two, three)
        self.assertEqual(numbers, {"r1": (2, 0), "r2": (1, 0)})
        self.assertRegex(raised, "backups in r0 were not listed.*family-scratch-a in r1 was not ended.*r0 was not listed")
        self.assertEqual((set(two.kept), set(three.kept)), ({"family-scratch-a"}, set()))

    def test_one_already_going_is_left_alone_and_still_counted(self):
        rds = Rds(family_scratch_a=0)
        run(12, rds)
        rds.kept["family-scratch-a"]["DBInstanceStatus"] = "deleting"
        self.assertEqual(run(24, rds), ({"r0": (1, 0)}, "", ""))
        self.assertEqual(len(rds.kept), 1)

    def test_the_alarms_read_what_the_handler_prints(self):
        tf = re.sub(" +", " ", (HERE / "main.tf").read_text())
        out = io.StringIO()
        with (mock.patch.object(scratch, "clients", return_value=[(Rds(family_scratch_a=-10000), "us-west-1")]), contextlib.redirect_stdout(out),
              mock.patch.dict("os.environ", {"PRODUCTION": "{}"})):
            scratch.handler({}, None)
        names = set()
        for line in (json.loads(text) for text in out.getvalue().splitlines() if text.startswith("{")):
            metric = line["_aws"]["CloudWatchMetrics"][0]
            name = metric["Metrics"][0]["Name"]
            names.add(name)
            self.assertEqual((metric["Dimensions"], line["Region"], type(line[name])), ([["Region"]], "us-west-1", int))
            self.assertIn(f'metric_name = "{name}"', tf)
            self.assertIn(f'namespace = "{metric["Namespace"]}"', tf)
        self.assertEqual(names, {"DatabasesLeft", "DatabasesEnding", "Looked"})
        self.assertIn(f":db:{scratch.SCRATCH}*", tf)


if __name__ == "__main__":
    unittest.main(buffer=True)
