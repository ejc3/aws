from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import snapshots

NOW = datetime(2026, 1, 31, tzinfo=timezone.utc)


class Rds:
    def __init__(self, ages, stuck=()):
        self.kept = {name: age for name, age in ages.items()}
        self.stuck = stuck
        self.copied = {}
        self.of = {}

    def get_paginator(self, name):
        assert name == "describe_db_snapshots"
        return self

    def paginate(self, *, SnapshotType):
        assert SnapshotType == "manual"
        # One to a page, so a reader of the first page alone fails.
        for name, age in list(self.kept.items()):
            made = {} if age is None else {"SnapshotCreateTime": NOW - timedelta(days=age)}
            if name in self.copied:
                made["OriginalSnapshotCreateTime"] = NOW - timedelta(days=self.copied[name])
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
        rds.copied = {"before-the-move": 29}
        with self.assertRaisesRegex(RuntimeError, "older than 28 days"):
            snapshots.clean(rds, NOW)

    def test_a_snapshot_of_a_restored_copy_is_reported_at_once(self):
        rds = Rds({"after-the-restore": 0})
        rds.of = {"after-the-restore": "family-prod-restored"}
        with self.assertRaisesRegex(RuntimeError, "after-the-restore is of family-prod-restored"):
            snapshots.clean(rds, NOW)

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
