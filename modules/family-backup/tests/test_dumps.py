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
import dumps  # noqa: E402 - load the Lambda module from its deployment directory

NOW = datetime(2026, 1, 31, 13, tzinfo=timezone.utc)  # in the look that tells
LOCK = timedelta(days=21)


class S3:
    """One bucket's versions, by id: the age in days, and whether it is current. A locked one is refused, as S3 does."""

    def __init__(self, name, ages, stuck=(), listed=True, elsewhere=None, begun=(), manifests=None):
        self.manifests = manifests or {}  # by key. One that isn't here can't be read
        self.begun = begun  # unfinished uploads, by age in days. None: they cannot be listed
        self.name, self.kept, self.stuck, self.listed = name, dict(ages), stuck, listed
        self.elsewhere = elsewhere or {}

    def get_paginator(self, name):
        if name == "list_multipart_uploads":
            return mock.Mock(paginate=self.uploads)
        assert name == "list_object_versions"
        return self

    def uploads(self, *, Bucket):
        assert Bucket == self.name
        if self.begun is None:
            raise PermissionError("no")
        for age in self.begun:
            yield {"Uploads": [{"Key": "dumps/begun", "UploadId": "u", "Initiated": NOW - timedelta(days=age)}]}
        yield {}  # a page with none has no such list

    def paginate(self, *, Bucket, Prefix):
        assert Bucket == self.name
        if not self.listed:
            raise PermissionError("no")
        # One to a page, so a reader of the first page alone fails. A page may have markers and no version.
        yield {"DeleteMarkers": [{"Key": "dumps/gone", "VersionId": "m", "LastModified": NOW - timedelta(days=90)}]}
        for version, age in list(self.kept.items()):
            # the plain case is a current version: a dump is written once, under a name of its own
            key = self.elsewhere.get(version, f"dumps/{version}")
            if not key.startswith(Prefix):
                continue
            yield {"Versions": [{"Key": key, "VersionId": version, "IsLatest": not version.startswith("old"),
                                 "LastModified": NOW - timedelta(days=age)}]}

    def get_object(self, *, Bucket, Key):
        assert Bucket == self.name and Key.endswith(".json"), Key  # no dump is ever read
        return {"Body": io.BytesIO(json.dumps(self.manifests[Key]).encode())}

    def delete_object(self, *, Bucket, Key, VersionId):
        assert (Bucket, Key) == (self.name, f"dumps/{VersionId}")
        if VersionId in self.stuck or timedelta(days=self.kept[VersionId]) < LOCK:
            raise PermissionError("locked")
        del self.kept[VersionId]


def reports(run, *buckets, now=NOW):
    """What `run` reported, and what it raised."""
    said, raised = [], None
    try:
        run([(b, b.name) for b in buckets], now, lambda *what: said.append(what))
    except RuntimeError as error:
        raised = str(error)
    return said, raised


class PurgeTests(unittest.TestCase):
    def test_each_version_goes_by_its_id_when_its_lock_is_over_in_both_regions(self):
        one = S3("one", {"a": 40, "old-b": 21.1, "c": 20.9, "old-d": 20.9, "e": 0})
        two = S3("two", {"a": 21.1, "c": 20.9})
        self.assertEqual(dumps.purge([(one, "one"), (two, "two")], NOW), {"deleted": 3})
        self.assertEqual((set(one.kept), set(two.kept)), ({"c", "old-d", "e"}, {"c"}))

    def test_what_will_not_go_is_said_and_keeps_nothing_else(self):
        one = S3("one", {"a": 30, "b": 30}, stuck=["a"])
        two, three = S3("two", {}, listed=False), S3("three", {"a": 30})
        _, raised = reports(dumps.purge, one, two, three)
        self.assertRegex(raised, "dumps/a in one was not deleted.*two was not listed")
        self.assertEqual((set(one.kept), set(three.kept)), ({"a"}, set()))

    def test_a_late_purge_says_what_was_overdue_before_it_deletes_it(self):
        one, two = S3("one", {"a": 22, "b": 21.9}), S3("two", {"a": 21.1})
        said, _ = reports(dumps.purge, one, two)
        self.assertEqual(said, [("one", "OverdueDumps", 1)])
        self.assertEqual((one.kept, two.kept), ({}, {}))


class WatchTests(unittest.TestCase):
    def test_it_counts_the_overdue_current_or_not_and_says_it_looked(self):
        said, raised = reports(dumps.watch, S3("one", {"a": 25, "old-b": 22, "c": 21.9}), S3("two", {}))
        self.assertEqual(said, [("one", "OverdueDumps", 2), ("one", "Looked", 1), ("two", "OverdueDumps", 0), ("two", "Looked", 1)])
        self.assertIsNone(raised)

    def test_it_counts_an_upload_that_never_finished_and_that_lifecycle_left(self):
        said, _ = reports(dumps.watch, S3("one", {"a": 25}, begun=[40, 3, 2.9]), S3("two", {}, begun=None))
        self.assertEqual(said, [("one", "OverdueDumps", 3), ("one", "Looked", 1)])

    def test_it_sees_a_copy_that_somebody_put_outside_the_dumps(self):
        bucket = S3("one", {"a": 25}, elsewhere={"a": "drill/family.dump"})
        self.assertEqual(reports(dumps.watch, bucket)[0][0], ("one", "OverdueDumps", 1))

    def test_it_says_how_old_the_newest_finished_dump_is(self):
        def hours(ages, names):
            said, _ = reports(dumps.watch, S3("one", ages, elsewhere=names))
            return [value for _, name, value in said if name == "NewestDumpHours"]
        names = {"a": "dumps/a.dump", "aj": "dumps/a.json", "b": "dumps/b.dump", "bj": "dumps/b.json"}
        self.assertEqual(hours({"a": 2, "aj": 2, "b": 1, "bj": 1}, names), [24.0])
        # the newer one was never finished: its manifest is not there
        self.assertEqual(hours({"a": 2, "aj": 2, "b": 1}, names), [48.0])
        # a manifest alone, a dump elsewhere, a version that is no longer current, and none at all: nothing is said
        self.assertEqual(hours({"bj": 1}, names), [])
        self.assertEqual(hours({"a": 1, "aj": 1}, {"a": "drill/a.dump", "aj": "drill/a.json"}), [])
        self.assertEqual(hours({"old-a": 1, "aj": 1}, {"old-a": "dumps/a.dump", "aj": "dumps/a.json"}), [])
        self.assertEqual(hours({}, names), [])

    def test_it_tells_a_copy_of_an_emptied_or_another_database_from_the_one_before(self):
        rows = {"households": 2, "members": 5, "events": 93}
        good = {"rows": rows, "ledger": {"last": 4, "lineage": "l"}}

        def hollow(new, old=good, order=("a", "b")):
            names = {"a": "dumps/a.dump", "aj": "dumps/a.json", "b": "dumps/b.dump", "bj": "dumps/b.json"}
            newer, older = order
            ages = {newer: 1, newer + "j": 1, older: 2, older + "j": 2}
            manifests = {f"dumps/{newer}.json": new, f"dumps/{older}.json": old}
            said, raised = reports(dumps.watch, S3("one", ages, elsewhere=names, manifests=manifests), S3("two", ages, elsewhere=names))
            self.assertIsNone(raised)
            self.assertNotIn(("two", "HollowDump"), [what[:2] for what in said])  # it's a copy of the first
            [value] = [value for _, name, value in said if name == "HollowDump"]
            return value

        # The newest is the last upload, whatever the names say.
        for order in (("a", "b"), ("b", "a")):
            self.assertEqual(hollow(good, order=order), 0)
            self.assertEqual(hollow({**good, "rows": {**rows, "events": 70}}, order=order), 0)  # what ends by itself
            self.assertEqual(hollow({**good, "rows": {**rows, "events": 10}}, order=order), 1)
            self.assertEqual(hollow({**good, "rows": {**rows, "households": 1}}, order=order), 1)
            self.assertEqual(hollow({**good, "rows": {"households": 2, "members": 98}}, order=order), 1)
            self.assertEqual(hollow({**good, "ledger": {"last": 3, "lineage": "l"}}, order=order), 1)
            self.assertEqual(hollow({**good, "ledger": {"last": 9, "lineage": "other"}}, order=order), 1)
            self.assertEqual(hollow({**good, "ledger": None}, order=order), 1)
            self.assertEqual(hollow({"no": "rows"}, order=order), 1)  # it can't be compared
        # A table that no household is without, empty; and one that may well be.
        many = {"rows": {**rows, "boards": 1, "lists": 1}, "ledger": good["ledger"]}
        self.assertEqual(hollow({**many, "rows": {**many["rows"], "boards": 0}}, many), 1)
        self.assertEqual(hollow({**many, "rows": {**many["rows"], "lists": 0}}, many), 0)
        # A second bad night is no better for the first: it's compared with all that are kept, until somebody accepts the new level.
        small = {**good, "rows": {**rows, "events": 10}}
        nights = {"a": good, "b": small, "c": small}
        names = {f"{n}{j}": f"dumps/{n}.{'json' if j else 'dump'}" for n in nights for j in ("", "j")}
        ages = {f"{n}{j}": 3 - i for i, n in enumerate(nights) for j in ("", "j")}
        bucket = S3("one", ages, elsewhere=names, manifests={f"dumps/{n}.json": m for n, m in nights.items()})
        for accepted, says in ((None, 1), (NOW - timedelta(days=3), 1), (NOW - timedelta(days=2.5), 0)):
            said, _ = reports(lambda *args: dumps.watch(*args, accepted=accepted), bucket)
            self.assertEqual([value for _, name, value in said if name == "HollowDump"], [says], accepted)
        # Told once a day, and withdrawn in the other looks, or the alarm would ring once and never again.
        by_look = [dict((name, value) for _, name, value in reports(dumps.watch, bucket, now=NOW.replace(hour=1) + timedelta(hours=6 * look))[0]) for look in range(8)]
        self.assertEqual([look["HollowDump"] for look in by_look], [0, 0, 1, 0] * 2)
        # A mistyped time that is still to come would leave nothing to compare: that is a finding too.
        said, _ = reports(lambda *args: dumps.watch(*args, accepted=NOW + timedelta(days=300)), bucket)
        self.assertEqual([value for _, name, value in said if name == "HollowDump"], [1])
        # One alone has nothing to be compared with.
        said, _ = reports(dumps.watch, S3("one", {"a.dump": 1, "a.json": 1}))
        self.assertNotIn("HollowDump", [name for _, name, _ in said])

    def test_each_alarm_of_the_dumps_reaches_the_owner_in_words(self):
        sys.path.insert(0, str(HERE.parent / "family-alerts"))
        import delivery

        names = re.findall(r'alarm_name\s*= "([^"]+)"', (HERE / "expiry.tf").read_text())
        self.assertGreater(len(names), 4)
        for name in names:
            for region in ("us-west-1", "us-west-2"):
                self.assertIn(name.replace("${each.key}", region), delivery.CATEGORIES)

    def test_a_bucket_it_cannot_list_does_not_hide_the_other_and_is_not_called_looked_at(self):
        bad, good = S3("bad", {}, listed=False), S3("good", {"a": 25})
        for order in ((bad, good), (good, bad)):
            said, raised = reports(dumps.watch, *order)
            self.assertEqual(said, [("good", "OverdueDumps", 1), ("good", "Looked", 1)])
            self.assertIn("bad was not listed", raised)

    def test_the_metrics_are_the_ones_the_alarms_read(self):
        alarm = (HERE / "expiry.tf").read_text()
        for handler, names in ((dumps.purge_handler, ["OverdueDumps"]), (dumps.watch_handler, ["OverdueDumps", "NewestDumpHours", "HollowDump", "Looked"])):
            out = io.StringIO()
            clock = mock.Mock(wraps=datetime)
            clock.now.return_value = NOW
            with mock.patch.object(dumps, "datetime", clock), mock.patch.object(dumps, "_buckets", return_value=[(S3("one", {"x.dump": 22, "x.json": 22, "y.dump": 23, "y.json": 23}), "one")]), contextlib.redirect_stdout(out):
                handler({}, None)
            lines = [json.loads(line) for line in out.getvalue().splitlines() if line.startswith("{")]
            metrics = [line["_aws"]["CloudWatchMetrics"][0] for line in lines]
            self.assertEqual([m["Metrics"][0]["Name"] for m in metrics], names)
            for metric, line in zip(metrics, lines):
                self.assertEqual((metric["Dimensions"], line["Bucket"]), ([["Bucket"]], "one"))
                self.assertIn(metric["Metrics"][0]["Name"], line)
                self.assertIn(f'metric_name = "{metric["Metrics"][0]["Name"]}"', re.sub(" +", " ", alarm))
                self.assertIn(f'namespace = "{metric["Namespace"]}"', re.sub(" +", " ", alarm))


class LimitTests(unittest.TestCase):
    def test_the_days_agree_and_fit_the_37(self):
        bucket = (HERE / "modules/dump-bucket/main.tf").read_text()
        self.assertEqual(int(re.search(r"default\s+= (\d+)", bucket)[1]), dumps.LOCKED.days)
        waiting, last_dump, each_run = timedelta(days=7), timedelta(days=1), timedelta(hours=6)
        # a week or more is left when an alarm fires, for the last dump made before the rows went
        self.assertLessEqual(waiting + dumps.OVERDUE, timedelta(days=30))
        self.assertLess(dumps.LOCKED + each_run, dumps.OVERDUE)
        self.assertLess(waiting + last_dump + dumps.LOCKED + each_run, timedelta(days=30))


if __name__ == "__main__":
    unittest.main(buffer=True)
