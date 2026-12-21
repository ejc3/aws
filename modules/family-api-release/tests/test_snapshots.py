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

    def get_paginator(self, name):
        assert name == "describe_db_snapshots"
        return self

    def paginate(self, *, DBInstanceIdentifier, SnapshotType):
        assert (DBInstanceIdentifier, SnapshotType) == ("family-prod", "manual")
        # One to a page, so a reader of the first page alone fails.
        for name, age in list(self.kept.items()):
            made = {} if age is None else {"SnapshotCreateTime": NOW - timedelta(days=age)}
            yield {"DBSnapshots": [{"DBSnapshotIdentifier": name, **made}]}

    def delete_db_snapshot(self, *, DBSnapshotIdentifier):
        if DBSnapshotIdentifier in self.stuck:
            raise PermissionError("no")
        del self.kept[DBSnapshotIdentifier]


class SnapshotTests(unittest.TestCase):
    def test_pre_deploy_snapshots_go_after_the_rollback_window(self):
        rds = Rds({"family-prod-predeploy-1-a": 40, "family-prod-predeploy-2-b": 8, "family-prod-predeploy-3-c": 6,
                   "family-prod-predeploy-4-d": None})
        self.assertEqual(snapshots.clean(rds, NOW)["deleted"], ["family-prod-predeploy-1-a", "family-prod-predeploy-2-b"])
        self.assertEqual(set(rds.kept), {"family-prod-predeploy-3-c", "family-prod-predeploy-4-d"})

    def test_a_snapshot_a_person_made_is_never_deleted_but_is_reported_in_time(self):
        rds = Rds({"before-the-move": 27})
        snapshots.clean(rds, NOW)
        rds.kept["before-the-move"] = 29
        with self.assertRaisesRegex(RuntimeError, "older than 28 days: before-the-move"):
            snapshots.clean(rds, NOW)
        self.assertIn("before-the-move", rds.kept)

    def test_one_that_will_not_go_does_not_keep_the_others_and_is_reported_before_the_promise_breaks(self):
        rds = Rds({"family-prod-predeploy-1-a": 29, "family-prod-predeploy-2-b": 8}, stuck=["family-prod-predeploy-1-a"])
        with self.assertRaisesRegex(RuntimeError, "family-prod-predeploy-1-a"):
            snapshots.clean(rds, NOW)
        self.assertEqual(set(rds.kept), {"family-prod-predeploy-1-a"})

    def test_the_limits_fit_the_37_days(self):
        waiting, days = timedelta(days=7), timedelta(days=37)
        self.assertLess(waiting + snapshots.LONGEST + timedelta(days=1), days)
        self.assertLess(snapshots.ROLLBACK_WINDOW, snapshots.LONGEST)


if __name__ == "__main__":
    unittest.main()
