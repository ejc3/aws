from datetime import datetime, timedelta, timezone
from pathlib import Path
import contextlib
import io
import json
import os
import re
import sys
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import dumps  # noqa: E402 - load the Lambda module from its deployment directory

NOW = datetime(2026, 1, 31, tzinfo=timezone.utc)
LOCK = timedelta(days=21)


class S3:
    """A bucket's versions by id, each with its age in days. A locked one is refused, as compliance mode does."""

    def __init__(self, ages, stuck=(), listed=True):
        self.kept, self.stuck, self.listed = dict(ages), stuck, listed

    def get_paginator(self, name):
        assert name == "list_object_versions"
        return self

    def paginate(self, *, Bucket, Prefix):
        assert Prefix == "dumps/"
        if not self.listed:
            raise PermissionError("no")
        # One to a page, so a reader of the first page alone fails. A page may have markers and no version.
        yield {"DeleteMarkers": [{"Key": "dumps/gone", "VersionId": "m", "LastModified": NOW - timedelta(days=90)}]}
        for version, age in list(self.kept.items()):
            yield {"Versions": [{"Key": "dumps/night", "VersionId": version, "IsLatest": False,
                                 "LastModified": NOW - timedelta(days=age)}]}

    def delete_object(self, *, Bucket, Key, VersionId):
        if VersionId in self.stuck or timedelta(days=self.kept[VersionId]) < LOCK:
            raise PermissionError("locked")
        del self.kept[VersionId]


class PurgeTests(unittest.TestCase):
    def test_each_version_goes_by_its_id_when_its_lock_is_over_in_both_regions(self):
        one, two = S3({"a": 40, "b": 21.1, "c": 20.9, "d": 0}), S3({"a": 21.1, "c": 20.9})
        self.assertEqual(dumps.purge([(one, "one"), (two, "two")], NOW), {"deleted": 3})
        self.assertEqual((set(one.kept), set(two.kept)), ({"c", "d"}, {"c"}))

    def test_what_will_not_go_is_said_and_keeps_nothing_else(self):
        one, two, three = S3({"a": 30, "b": 30}, stuck=["a"]), S3({}, listed=False), S3({"a": 30})
        with self.assertRaisesRegex(RuntimeError, "dumps/night in one was not deleted.*two was not listed"):
            dumps.purge([(one, "one"), (two, "two"), (three, "three")], NOW)
        self.assertEqual((set(one.kept), set(three.kept)), ({"a"}, set()))


class WatchTests(unittest.TestCase):
    def test_it_reports_the_oldest_version_wherever_it_is(self):
        ages = dumps.watch([(S3({"a": 3, "b": 25, "c": 1}), "one"), (S3({}), "two")], NOW)
        self.assertEqual(ages, {"one": 25, "two": 0})

    def test_a_bucket_it_cannot_list_is_no_age_at_all(self):
        with self.assertRaises(PermissionError):
            dumps.watch([(S3({}, listed=False), "one")], NOW)

    def test_the_metric_is_the_one_the_alarm_reads(self):
        out = io.StringIO()
        with mock.patch.object(dumps, "_buckets", return_value=[(S3({}), "one")]), contextlib.redirect_stdout(out):
            dumps.watch_handler({}, None)
        line = json.loads(out.getvalue())
        metric = line["_aws"]["CloudWatchMetrics"][0]
        alarm = (HERE / "expiry.tf").read_text()
        for name in (metric["Namespace"], metric["Metrics"][0]["Name"]):
            self.assertIn(f'"{name}"', alarm)
        self.assertEqual((metric["Dimensions"], line["Bucket"]), ([["Bucket"]], "one"))


class LimitTests(unittest.TestCase):
    def test_the_days_agree_and_fit_the_37(self):
        bucket = (HERE / "modules/dump-bucket/main.tf").read_text()
        self.assertEqual(int(re.search(r"default\s+= (\d+)", bucket)[1]), dumps.LOCKED.days)
        waiting, last_dump, each_run = timedelta(days=7), timedelta(days=1), timedelta(hours=6)
        alarm = int(re.search(r"threshold\s+= (\d+)", (HERE / "expiry.tf").read_text())[1])
        # a week or more is left when the alarm fires, for the last dump made before the rows went
        self.assertLessEqual(waiting + timedelta(days=alarm), timedelta(days=30))
        self.assertLess(dumps.LOCKED + each_run, timedelta(days=alarm))
        self.assertLess(waiting + last_dump + dumps.LOCKED + each_run, timedelta(days=30))


if __name__ == "__main__":
    unittest.main(buffer=True)
