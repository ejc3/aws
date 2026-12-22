from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import snapshots  # noqa: E402 - load the Lambda module from its deployment directory

NOW = datetime(2026, 1, 31, tzinfo=timezone.utc)


class Rds:
    def __init__(self, ages, stuck=()):
        self.kept = {name: age for name, age in ages.items()}
        self.stuck = stuck
        self.original_age = {}
        self.source = {}
        self.of = {}

    def get_paginator(self, name):
        assert name == "describe_db_snapshots"
        return self

    def paginate(self, *, SnapshotType):
        assert SnapshotType == "manual"
        # One to a page, so a reader of the first page alone fails.
        for name, age in list(self.kept.items()):
            made = {} if age is None else {"SnapshotCreateTime": NOW - timedelta(days=age)}
            original = self.original_age.get(name, age)
            if original is not None:
                made["OriginalSnapshotCreateTime"] = NOW - timedelta(days=original)
            if name in self.source:
                made["SourceDBSnapshotIdentifier"] = self.source[name]
            instance = self.of.get(name, "family-prod")
            yield {"DBSnapshots": [{"DBSnapshotIdentifier": name, "DBInstanceIdentifier": instance, **made}]}

    def delete_db_snapshot(self, *, DBSnapshotIdentifier):
        if DBSnapshotIdentifier in self.stuck:
            raise PermissionError("no")
        del self.kept[DBSnapshotIdentifier]


class SnapshotTests(unittest.TestCase):
    def test_pre_deploy_snapshots_go_after_the_rollback_window(self):
        rds = Rds({"family-prod-predeploy-1-1": 40, "family-prod-predeploy-2-1": 8, "family-prod-predeploy-3-1": 6,
                   "family-prod-predeploy-4-1": None})
        self.assertEqual(snapshots.clean(rds, NOW)["deleted"], ["family-prod-predeploy-1-1", "family-prod-predeploy-2-1"])
        self.assertEqual(set(rds.kept), {"family-prod-predeploy-3-1", "family-prod-predeploy-4-1"})

    def test_a_snapshot_a_person_made_is_never_deleted_but_is_reported_in_time(self):
        rds = Rds({"before-the-move": 27})
        snapshots.clean(rds, NOW)
        rds.kept["before-the-move"] = 29
        with self.assertRaisesRegex(RuntimeError, "before-the-move is older than 28 days"):
            snapshots.clean(rds, NOW)
        self.assertIn("before-the-move", rds.kept)

    def test_one_that_will_not_go_is_reported_at_once_and_does_not_keep_the_others(self):
        rds = Rds({"family-prod-predeploy-1-1": 8, "family-prod-predeploy-2-1": 8}, stuck=["family-prod-predeploy-1-1"])
        with self.assertRaisesRegex(RuntimeError, "family-prod-predeploy-1-1 was not deleted"):
            snapshots.clean(rds, NOW)
        self.assertEqual(set(rds.kept), {"family-prod-predeploy-1-1"})

    def test_a_copy_is_as_old_as_what_it_was_copied_from(self):
        rds = Rds({"before-the-move": 1})
        rds.original_age = {"before-the-move": 29}
        with self.assertRaisesRegex(RuntimeError, "older than 28 days"):
            snapshots.clean(rds, NOW)

    def test_a_snapshot_of_a_restored_copy_is_reported_at_once(self):
        rds = Rds({"after-the-restore": 0})
        rds.of = {"after-the-restore": "family-prod-restored"}
        with self.assertRaisesRegex(RuntimeError, "after-the-restore is of family-prod-restored"):
            snapshots.clean(rds, NOW)

    def test_restored_instance_with_a_release_name_is_reported_and_retained(self):
        name = "family-prod-predeploy-1-1"
        rds = Rds({name: 8})
        rds.of[name] = "family-prod-restored"
        with self.assertRaisesRegex(RuntimeError, "family-prod-restored"):
            snapshots.clean(rds, NOW)
        self.assertIn(name, rds.kept)

    def test_copies_with_release_names_are_retained_and_reported_at_original_age(self):
        name = "family-prod-predeploy-1-1"
        for cross_region in (False, True):
            with self.subTest(cross_region=cross_region):
                rds = Rds({name: 1})
                rds.original_age[name] = 10
                if cross_region:
                    rds.source[name] = "arn:aws:rds:us-east-1:example:snapshot:source"
                    rds.kept[name] = 10
                self.assertEqual(snapshots.clean(rds, NOW)["deleted"], [])
                rds.original_age[name] = 29
                with self.assertRaisesRegex(RuntimeError, "older than 28 days"):
                    snapshots.clean(rds, NOW)
                self.assertIn(name, rds.kept)

    def test_missing_original_creation_time_is_reported_and_retained(self):
        name = "family-prod-predeploy-1-1"
        rds = Rds({name: 10})
        rds.original_age[name] = None
        with self.assertRaisesRegex(RuntimeError, "no original snapshot creation time"):
            snapshots.clean(rds, NOW)
        self.assertIn(name, rds.kept)

    def test_a_person_who_uses_the_prefix_keeps_their_snapshot(self):
        rds = Rds({"family-prod-predeploy-emergency": 20})
        self.assertEqual(snapshots.clean(rds, NOW)["deleted"], [])
        rds.kept["family-prod-predeploy-emergency"] = 29
        self.assertRaises(RuntimeError, snapshots.clean, rds, NOW)
        self.assertEqual(set(rds.kept), {"family-prod-predeploy-emergency"})

    def test_the_limits_fit_the_37_days(self):
        waiting, days = timedelta(days=7), timedelta(days=37)
        self.assertLess(waiting + snapshots.LONGEST + timedelta(days=1), days)
        self.assertLess(snapshots.ROLLBACK_WINDOW, snapshots.LONGEST)


if __name__ == "__main__":
    unittest.main()
