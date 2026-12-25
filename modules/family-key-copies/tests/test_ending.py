"""What ends the copies of Family's keys on time, and what looks whether it does (purge.py, watch.py), against a made-up
bucket that locks as S3 does. Offline: python3 -S -B modules/family-key-copies/tests/test_ending.py"""
from datetime import datetime, timedelta, timezone
import gzip
import io
import json
from pathlib import Path
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import purge  # noqa: E402
import watch  # noqa: E402

NOW = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
G1, G2 = "g000001", "g000002"
hours = lambda n: timedelta(hours=n)  # noqa: E731
days = lambda n: timedelta(days=n)  # noqa: E731


class Refused(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class Bucket:
    """Versions, markers, and a lock of 10 days that nothing gets past."""

    def __init__(self, now=NOW):
        self.now, self.objects, self.made, self.stuck, self.page = now, {}, 0, set(), 2

    def put(self, name, age, marker=False):
        self.made += 1
        version = f"v{self.made:05}"
        self.objects[version] = (name, self.now - age, marker)
        return version

    def names(self):
        return sorted(name for name, _, marker in self.objects.values() if not marker)

    def _pages(self, prefix):
        rows = sorted((name, version, date, marker) for version, (name, date, marker) in self.objects.items() if name.startswith(prefix))
        for i in range(0, max(len(rows), 1), self.page):
            piece = rows[i:i + self.page]
            made = lambda marker: [{"Key": n, "VersionId": v, "LastModified": d} for n, v, d, m in piece if m == marker]  # noqa: E731
            yield {"Versions": made(False), "DeleteMarkers": made(True), "IsTruncated": i + self.page < len(rows),
                   "NextKeyMarker": str(i + self.page), "NextVersionIdMarker": "x"}

    def get_paginator(self, call):
        assert call == "list_object_versions"
        return mock.Mock(paginate=lambda Bucket, Prefix: self._pages(Prefix))

    def list_object_versions(self, Bucket, KeyMarker="0", VersionIdMarker=None):
        return list(self._pages(""))[int(KeyMarker) // self.page]

    def delete_object(self, Bucket, Key, VersionId):
        name, date, marker = self.objects[VersionId]
        assert name == Key
        if VersionId in self.stuck or (not marker and self.now - date < days(10)):
            raise Refused("AccessDenied")
        del self.objects[VersionId]

    # what the generations' names look like (dolphin-labs services/identity)
    def entry(self, first, last, age, g=G1):
        return self.put(f"copies/{g}/entry/{first:012}-{last:012}-{self.made:032x}", age)

    def whole_set(self, first, last, age, g=G1, manifest=True, parts=2):
        own = f"{self.made + 1:032x}"
        for part in range(1, parts + 1):
            self.put(f"copies/{g}/part/{first:012}-{own}/{part:04}-{self.made:032x}", age + timedelta(minutes=parts - part + 1))
        if manifest:
            self.put(f"copies/{g}/set/{first:012}-{last:012}-{own}", age)
        return own

    def serves(self, age, g=G1):
        return self.put(f"copies/{g}/serves/{self.made:032x}", age)

    def record(self, state, due, age, target="group.g1"):
        return self.put(f"deletions/{due:%Y%m%dT%H%M%SZ}/{state}/{target}/{self.made:032x}", age)


def run(bucket):
    with mock.patch("builtins.print"):
        return purge.purge(bucket, "b", bucket.now)


class PurgeTests(unittest.TestCase):
    def test_a_copy_ends_after_its_eleventh_day_and_not_before(self):
        b = Bucket()
        b.whole_set(1, 9, hours(1))
        young = b.entry(1, 2, days(11))
        old = b.entry(1, 2, days(11) + timedelta(seconds=1))
        gone_set = b.whole_set(1, 5, days(12))
        unknown = b.put("copies/something-else", days(12))
        self.assertEqual(run(b)["ended"], 5)
        self.assertIn(young, b.objects)
        self.assertFalse({old, unknown} & set(b.objects) or any(gone_set in n for n in b.names()))

    def test_every_version_and_marker_goes_by_its_own_date(self):
        b = Bucket()
        b.whole_set(1, 9, hours(1))
        name = f"copies/{G1}/entry/{1:012}-{2:012}-{7:032x}"
        old, hidden, fresh = b.put(name, days(12)), b.put(name, days(12), marker=True), b.put(name, days(3), marker=True)
        run(b)
        self.assertEqual({old, hidden, fresh} & set(b.objects), {fresh})

    def test_when_sets_stop_the_last_whole_one_stays_with_what_goes_on_from_it(self):
        b = Bucket()
        own = b.whole_set(100, 120, days(15))
        given_up = b.whole_set(130, 0, days(14), manifest=False)
        before, across, after = b.entry(90, 100, days(15)), b.entry(95, 101, days(15)), b.entry(120, 130, days(12))
        serves = b.serves(days(30))
        run(b)
        self.assertEqual(sum(own in n for n in b.names()), 3)
        self.assertFalse(any(given_up in n for n in b.names()))
        self.assertEqual({before, across, after, serves} & set(b.objects), {across, after, serves})

    def test_and_ends_all_the_same_after_twenty_days(self):
        b = Bucket()
        b.whole_set(100, 120, days(20))
        b.entry(120, 130, days(19))
        run(b)
        self.assertEqual(len(b.objects), 4)
        b.now += timedelta(seconds=1)
        run(b)
        self.assertEqual(b.objects, {})

    def test_a_new_set_lets_go_of_the_old_one(self):
        b = Bucket()
        old = b.whole_set(100, 120, days(15))
        b.whole_set(200, 220, hours(3))
        run(b)
        self.assertFalse(any(old in n for n in b.names()))
        self.assertEqual(len(b.objects), 3)

    def test_a_generation_keeps_its_newest_serves_as_long_as_it_has_a_set(self):
        b = Bucket()
        old, newest = b.serves(days(13)), b.serves(days(12))
        b.whole_set(1, 9, hours(1))  # the first after 12 days without: the service writes the next `serves` only after it
        run(b)
        self.assertEqual({old, newest} & set(b.objects), {newest})
        self.assertEqual(watch.overdue(watch.listing(b, "b"), b.now + days(3)), 0)
        b.now += days(21)
        run(b)
        self.assertEqual(b.objects, {})  # and not a run longer than the last set, or the watcher would call it overdue
        b.serves(days(13))
        self.assertEqual(watch.overdue(watch.listing(b, "b"), b.now), 1)

    def test_nothing_is_kept_past_21_days_of_its_own(self):
        b = Bucket()
        own = b.whole_set(100, 120, days(19))
        late_part = b.put(f"copies/{G1}/part/{100:012}-{own}/0009-{9:032x}", days(21) + hours(1))
        late_entry, kept = b.entry(120, 130, days(25)), b.entry(120, 130, days(19))
        self.assertEqual(watch.overdue(watch.listing(b, "b"), b.now), 1)
        self.assertEqual(watch.overdue(watch.listing(b, "b"), b.now + hours(24)), 2)
        run(b)
        self.assertEqual({late_part, late_entry, kept} & set(b.objects), {kept})

    def test_each_generation_is_judged_by_itself(self):
        b = Bucket()
        old = b.whole_set(100, 120, days(15), g=G1)
        b.entry(120, 130, days(15), g=G1)
        b.whole_set(131, 140, hours(1), g=G2)
        stray = b.entry(131, 132, days(12), g=G2)
        run(b)
        self.assertTrue(any(old in n for n in b.names()))
        self.assertEqual(len(b.objects), 7)
        self.assertNotIn(stray, b.objects)

    def test_records_last_forty_five_days_and_the_watchers_object_is_left(self):
        b = Bucket()
        kept, ended = b.record("asked", NOW, days(45)), b.record("done", NOW, days(46))
        canary = b.put("canary/20261101", days(59))
        run(b)
        self.assertEqual(set(b.objects) & {kept, ended, canary}, {kept, canary})

    def test_what_did_not_go_is_said(self):
        b = Bucket()
        b.whole_set(1, 9, hours(1))
        stays, goes = b.entry(1, 2, days(12)), b.entry(1, 2, days(12))
        b.stuck.add(stays)
        with self.assertRaisesRegex(RuntimeError, "1 copies or records.*AccessDenied"):
            run(b)
        self.assertNotIn(goes, b.objects)  # one that is refused holds up no other

    def test_an_answer_that_says_nothing_is_not_believed(self):
        b = Bucket()
        b.entry(1, 2, days(12))
        b.delete_object = lambda **_: {}
        with self.assertRaisesRegex(RuntimeError, "1 copies"):
            run(b)

    def test_many_at_once(self):
        b = Bucket()
        b.page = 500
        for _ in range(1001):
            b.entry(1, 2, days(12))
        self.assertEqual(run(b)["ended"], 1001)


class Inventory:
    """What S3 makes by itself: a gzipped list with a manifest."""
    FLAG = str.lower
    SCHEMA = "Bucket, Key, VersionId, IsLatest, IsDeleteMarker, LastModifiedDate"

    def __init__(self, source, made=None, lacks=()):
        made = made or source.now - hours(12)
        stamp = f"{made:%Y-%m-%dT%H-%MZ}"
        rows = "".join(f'"copies","{name.replace(":", "%3A")}","{v}","true","{type(self).FLAG(str(marker))}","{date:%Y-%m-%dT%H:%M:%S}.000Z"\n'
                       for v, (name, date, marker) in source.objects.items() if date <= made and v not in lacks)
        self.files = {"copies/all/data/x.csv.gz": gzip.compress(rows.encode()), f"copies/all/{stamp}/manifest.json": json.dumps({
            "creationTimestamp": str(int(made.timestamp() * 1000)), "fileSchema": self.SCHEMA, "files": [{"key": "copies/all/data/x.csv.gz"}]}).encode(),
            "copies/all/2026-12-01T01-00Z/manifest.json": b"not the newest"}

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
        names = sorted(n for n in self.files if n.startswith(Prefix))
        i = int(ContinuationToken or 0)
        return {"Contents": [{"Key": n} for n in names[i:i + 1]], "IsTruncated": i + 1 < len(names), "NextContinuationToken": str(i + 1)}

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.files[Key])}


def look(bucket, **inventory):
    both = mock.Mock(list_object_versions=bucket.list_object_versions)
    listed = Inventory(bucket, **inventory)
    both.list_objects_v2, both.get_object = listed.list_objects_v2, listed.get_object
    numbers, problems = watch.watch(both, "copies", "inventory", bucket.now)
    if problems:
        raise Doubt(numbers, "; ".join(problems))
    return numbers


class Doubt(Exception):
    """The numbers were told all the same, and then the function fails."""


class WatchTests(unittest.TestCase):
    def healthy(self):
        b = Bucket()
        for day in range(11):
            b.whole_set(day * 10 + 1, day * 10 + 9, days(10 - day) + hours(2))
            b.entry(day * 10 + 1, day * 10 + 9, days(10 - day) + hours(1))
            b.put(f"canary/202612{day + 10}", days(10 - day))
            b.serves(days(10 - day) + hours(2))
        return b

    def test_a_healthy_bucket_is_quiet(self):
        self.assertEqual(look(self.healthy()), {"OverdueCopies": 0, "LateDeletions": 0, "LifecycleLate": 0, "NewestSetHours": 2.0})

    def test_a_purge_that_stopped_is_seen_on_the_thirteenth_day(self):
        b = self.healthy()
        b.entry(1, 2, days(13) - hours(1))
        self.assertEqual(look(b)["OverdueCopies"], 0)
        b.entry(1, 2, days(13))
        b.put(f"copies/{G1}/serves/{7:032x}", days(13), marker=True)
        b.record("done", NOW, days(47))
        self.assertEqual(look(b)["OverdueCopies"], 3)
        b.put("somewhere/else", days(13))  # nothing ends it, and its name is odd: both are said
        with self.assertRaises(Doubt) as doubt:
            look(b)
        self.assertEqual(doubt.exception.args[0]["OverdueCopies"], 4)

    def test_a_set_kept_on_purpose_is_told_from_a_purge_that_failed(self):
        b = Bucket()
        b.whole_set(100, 120, days(15))
        b.entry(120, 130, days(14))
        self.assertEqual(look(b)["OverdueCopies"], 0)
        b.entry(90, 100, days(14))  # from before the set: nothing needs it
        self.assertEqual(look(b)["OverdueCopies"], 1)
        late = Bucket()
        late.whole_set(100, 120, days(21))
        self.assertEqual(look(late)["OverdueCopies"], 0)
        late.now += timedelta(seconds=1)
        self.assertEqual(look(late)["OverdueCopies"], 3)

    def test_a_new_set_gives_the_purge_a_day_to_end_the_old_one(self):
        for age, count in ((hours(20), 0), (hours(30), 3)):
            b = Bucket()
            b.whole_set(100, 120, days(15))
            b.whole_set(200, 220, age)
            self.assertEqual(look(b)["OverdueCopies"], count, age)

    def test_the_purge_leaves_nothing_that_the_watcher_calls_overdue(self):
        # the two were written apart: on each day of a store whose sets stop and start again, they agree
        for stopped in (0, 1, 3, 9, 14, 19, 25):
            for resumed in (True, False):
                b = Bucket()
                for day in range(45, stopped, -1):
                    b.whole_set(1000 - day * 10, 1005 - day * 10, days(day))
                for day in range(45, 0, -1):
                    b.entry(1000 - day * 10, 1008 - day * 10, days(day) - hours(1))
                if resumed:
                    b.whole_set(2000, 2001, hours(2))
                run(b)
                self.assertEqual(watch.overdue(watch.listing(b, "b"), b.now), 0, (stopped, resumed))
                self.assertEqual(watch.overdue(watch.listing(b, "b"), b.now + hours(6)), 0, (stopped, resumed))

    def test_a_late_deletion_is_known_from_the_records_alone(self):
        b = self.healthy()
        due = NOW - hours(1)
        b.record("asked", due, days(7), "group.on-time")
        self.assertEqual(look(b)["LateDeletions"], 0)
        late = NOW - hours(2)
        b.record("asked", late, days(7), "group.late")
        b.record("asked", late, days(7), "group.late")  # two tries of one record
        self.assertEqual(look(b)["LateDeletions"], 1)
        for state in ("cancelled", "done"):
            b.record("asked", late, days(7), f"account.{state}")
            b.record(state, late, days(1), f"account.{state}")
        b.record("done", late, days(1), "app.g1.family")  # another target's end doesn't count
        self.assertEqual(look(b)["LateDeletions"], 1)
        # asked again after it was called off: another due time, so another deletion
        b.record("asked", NOW - hours(3), days(7), "account.cancelled")
        self.assertEqual(look(b)["LateDeletions"], 2)
        # a marker hides a record and doesn't answer it
        b.put(f"deletions/{late:%Y%m%dT%H%M%SZ}/done/group.late/{7:032x}", days(1), marker=True)
        self.assertEqual(look(b)["LateDeletions"], 2)

    def test_one_odd_name_is_said_and_hides_nothing_else(self):
        for name in ("deletions/tomorrow/asked/group.g1/x", f"deletions/20261230T101500Z/postponed/group.g1/{7:032x}", "deletions/x", "copies/g000001/set/x",
                     "copies", "copies/g000001", f"copies/{G1}/serves-{7:032x}", f"copies/{G1}/set/{1:012}-{2:012}/{7:032x}",
                     f"copies/{G1}/entry/{1:012}-{2:012}/{7:032x}", f"copies/{G1}/part/{1:012}-{7:032x}/0001/{7:032x}",
                     f"deletions/20261399T999999Z/asked/group.g1/{7:032x}", f"deletions/２０２６1230T101500Z/asked/group.g1/{7:032x}"):
            b = self.healthy()
            b.put(name, days(1))
            b.record("asked", NOW - hours(2), days(7), "group.late")
            b.entry(1, 2, days(14))
            with self.assertRaisesRegex(Doubt, "1 objects") as doubt:
                look(b)
            self.assertEqual(doubt.exception.args[0], {"OverdueCopies": 1, "LateDeletions": 1, "LifecycleLate": 0, "NewestSetHours": 2.0}, name)

    def test_a_set_that_no_restore_could_use_is_no_new_set(self):
        # sets go on, and the object that says the generation serves is no longer written: it ends on day 11
        b = self.healthy()
        for version in [v for v, (name, date, _) in b.objects.items() if "/serves/" in name and NOW - date < days(3)]:
            del b.objects[version]
        self.assertGreater(look(b)["NewestSetHours"], 26)

    def test_a_restore_that_was_given_up_quiets_nothing(self):
        b = Bucket()
        b.whole_set(1, 9, days(5))
        b.serves(days(5))
        b.whole_set(10, 19, hours(1), g=G2)
        self.assertEqual(look(b)["NewestSetHours"], 120)
        b.serves(hours(1), g=G2)
        self.assertEqual(look(b)["NewestSetHours"], 1)

    def test_lifecycle_has_the_days_that_a_working_rule_needs(self):
        b = self.healthy()
        b.put("canary/20261101", days(28) - hours(1))
        self.assertEqual(look(b)["LifecycleLate"], 0)
        b.put("canary/20261102", days(28))
        self.assertEqual(look(b), {**look(b), "LifecycleLate": 1, "OverdueCopies": 0})

    def test_no_set_is_as_bad_as_an_old_one(self):
        self.assertGreater(look(Bucket())["NewestSetHours"], 26)
        b = Bucket()
        b.whole_set(1, 9, hours(1), manifest=False)
        b.serves(hours(1))
        self.assertGreater(look(b)["NewestSetHours"], 26)

    def test_the_inventory_finds_what_a_blind_listing_misses(self):
        b = self.healthy()
        hidden = b.entry(1, 2, days(5))
        listing = watch.listing
        with mock.patch.object(watch, "listing", lambda s3, name: [o for o in listing(s3, name) if o[1] != hidden]):
            with self.assertRaisesRegex(Doubt, "lacks"):
                look(b)
        # and an overdue one too, by S3's own list
        old = b.entry(1, 2, days(14))
        with mock.patch.object(watch, "listing", lambda s3, name: [o for o in listing(s3, name) if o[1] != old]):
            self.assertEqual(look(b)["OverdueCopies"], 1)

    def test_what_ended_since_the_inventory_is_no_fault(self):
        b = self.healthy()
        ended = b.entry(1, 2, days(11) + hours(1))
        made = Inventory(b)
        del b.objects[ended]
        with mock.patch.object(sys.modules[__name__], "Inventory", lambda *_: made):
            self.assertEqual(look(b)["OverdueCopies"], 0)

    def test_without_a_fresh_inventory_it_tells_what_it_sees_and_fails(self):
        b = self.healthy()
        b.entry(1, 2, days(14))
        with self.assertRaisesRegex(Doubt, "3 days") as doubt:
            look(b, made=NOW - days(4))
        self.assertEqual(doubt.exception.args[0]["OverdueCopies"], 1)
        for answer, words in (({"return_value": {"IsTruncated": False}}, "no inventory"), ({"side_effect": Refused("AccessDenied")}, "could not be read .Refused")):
            both = mock.Mock(list_object_versions=b.list_object_versions, list_objects_v2=mock.Mock(**answer))
            numbers, problems = watch.watch(both, "copies", "inventory", NOW)
            self.assertEqual(numbers["OverdueCopies"], 1)
            self.assertRegex(problems[0], words)

    def test_the_function_tells_first_and_then_fails(self):
        order, b = [], self.healthy()
        s3 = mock.Mock(list_object_versions=b.list_object_versions, list_objects_v2=lambda **_: {"IsTruncated": False})
        s3.put_object.side_effect = lambda **_: order.append("object")
        boto3 = mock.Mock(client=lambda which: s3 if which == "s3" else Record())
        with mock.patch.dict(sys.modules, boto3=boto3), mock.patch.dict("os.environ", BUCKET="copies", INVENTORY_BUCKET="inventory", ENVIRONMENT="family-stage", OPENED=OPENED), \
                mock.patch.object(watch, "report", lambda *_: order.append("told")), self.assertRaises(watch.CannotTell):
            watch.handler({}, None)
        self.assertEqual(order, ["told", "object"])

    def test_s3_may_write_its_flags_either_way(self):
        b = self.healthy()
        b.put("canary/20261220", days(2), marker=True)
        with mock.patch.object(Inventory, "FLAG", str.capitalize):
            self.assertEqual(look(b)["OverdueCopies"], 0)
            made = Inventory(b)
            self.assertIn(True, [marker for _, _, _, marker in watch.inventory(made, "inventory", "copies", NOW)[0]])

    def test_its_own_object_is_made_once_a_day_and_asks_for_a_new_name(self):
        s3 = mock.Mock()
        watch.leave_todays_object(s3, "b", NOW)
        self.assertEqual(s3.put_object.call_args.kwargs, {"Bucket": "b", "Key": "canary/20261230", "Body": b"", "IfNoneMatch": "*", "ChecksumAlgorithm": "SHA256"})
        s3.put_object.side_effect = Refused("PreconditionFailed")
        watch.leave_todays_object(s3, "b", NOW)
        s3.put_object.side_effect = Refused("AccessDenied")
        with self.assertRaises(Refused):
            watch.leave_todays_object(s3, "b", NOW)

    def test_the_numbers_are_what_the_alarms_read(self):
        with mock.patch("builtins.print") as said:
            watch.report("family-stage", NOW, look(self.healthy()))
        line = json.loads(said.call_args.args[0])
        alarms = (Path(__file__).resolve().parents[1] / "alarms.tf").read_text()
        for metric in line["_aws"]["CloudWatchMetrics"][0]["Metrics"]:
            self.assertIn(metric["Name"], line)
            self.assertIn(f'metric = "{metric["Name"]}"', alarms)

    def test_the_owner_reads_what_each_alarm_is_about(self):
        root = Path(__file__).resolve().parents[3]
        sys.path.insert(0, str(root / "modules/family-alerts"))
        import delivery
        listed = (Path(__file__).resolve().parent / "copies.tftest.hcl").read_text()
        names = re.findall(r'"([a-z-]+)"', re.search(r"for n in \[(.*?)\] :", listed)[1])
        self.assertEqual(len(names), 12)
        for environment in ("stage", "prod"):
            words = [delivery.CATEGORIES[f"family-{environment}-key-copies-{name}"] for name in names]
            self.assertEqual(len(set(words)), 12)


class TimelineTests(unittest.TestCase):
    def test_a_deleted_key_ends_by_day_nineteen_or_twenty_eight_when_sets_have_stopped(self):
        """Hour by hour from the last copy that holds the key, with the purge four times a day."""
        for sets_stop, last_day in ((False, 19), (True, 28)):
            start = datetime(2026, 12, 7, tzinfo=timezone.utc)  # day 7 of a deletion asked for on day 0
            b = Bucket(start)
            b.whole_set(1, 9, timedelta(0))
            holding = set(b.objects) | {b.entry(9, 10, timedelta(0))}
            day = 7
            while holding & set(b.objects):
                b.now += hours(6)
                day += 0.25
                if not sets_stop and day == int(day):
                    b.whole_set(int(day) * 10, int(day) * 10 + 5, timedelta(0))
                run(b)
                self.assertLess(day, 37)
            self.assertLessEqual(day, last_day)


OPENED = "/family/family-stage-recovery/opened-set"


class Record:
    """The parameter that says which set was opened. said: its text, an error, or nothing."""

    def __init__(self, said=None):
        self.said = Refused("ParameterNotFound") if said is None else said

    def get_parameter(self, Name):
        assert Name == OPENED
        if isinstance(self.said, Exception):
            raise self.said
        return {"Parameter": {"Value": self.said if isinstance(self.said, str) else json.dumps(self.said)}}

    def opened(self, name, at):
        """As scripts/family-recovery-key-say.py writes it."""
        said, stamp = self.said if isinstance(self.said, dict) else {"sets": {}, "before": []}, f"{at:%Y-%m-%dT%H:%M:%SZ}"
        generation = name.split("/")[1]
        gone = [[said["sets"][generation], stamp]] if said["sets"].get(generation, name) != name else []
        self.said = {"v": 1, "at": stamp, "sets": {**said["sets"], generation: name}, "restores": {}, "before": said["before"] + gone}


def manifests(bucket):
    """The names of the whole sets, the oldest first."""
    return [name for name, _, marker in sorted(bucket.objects.values(), key=lambda one: one[1]) if "/set/" in name and not marker]


class OpenedTests(unittest.TestCase):
    """The set that somebody opened last stays until a newer one was opened, for at most 20 days."""

    def purged(self, bucket, record):
        with mock.patch("builtins.print"):
            return purge.purge(bucket, "b", bucket.now, purge.opened_sets(record, OPENED, bucket.now))

    def overdue(self, bucket, record):
        return watch.overdue(watch.listing(bucket, "b"), bucket.now, watch.named_sets(record, OPENED, bucket.now))

    def daily(self, bucket, day):
        bucket.whole_set(day * 10, day * 10 + 5, timedelta(0))
        bucket.entry(day * 10 + 5, day * 10 + 10, timedelta(0))

    def test_it_stays_with_what_goes_on_from_it_though_new_sets_come(self):
        b, record = Bucket(), Record()
        for day in range(30, 0, -1):
            b.whole_set(1000 - day * 10, 1005 - day * 10, days(day))
            b.entry(1000 - day * 10, 1008 - day * 10, days(day) - hours(1))
        opened = next(name for name in manifests(b) if f"/set/{1000 - 15 * 10:012}-" in name)
        record.opened(opened, b.now)
        self.purged(b, record)
        left = manifests(b)
        self.assertEqual(left[0], opened)
        self.assertEqual(len(left), 1 + 11 - 0)  # it, and those of eleven days
        self.assertEqual(self.overdue(b, record), 0)
        entries = [name for name in b.names() if "/entry/" in name]
        self.assertEqual(len(entries), 15)  # each since that set, and none from before it

    def test_a_record_that_is_no_good_changes_nothing(self):
        """Missing, wrong, from a time still to come, or naming a set that isn't there: all ends as if nobody had opened one."""
        def store():
            b = Bucket()
            for day in (25, 19, 15, 12, 3, 1):
                b.whole_set(1000 - day * 10, 1005 - day * 10, days(day))
                b.entry(1000 - day * 10, 1008 - day * 10, days(day) - hours(1))
            return b
        plain = store()
        run(plain)
        old = next(name for name in manifests(store()) if f"{1000 - 150:012}-" in name)
        good = {"v": 1, "at": "2026-12-30T11:00:00Z", "sets": {G1: old}, "restores": {G1: "r_1"}, "before": []}
        b = store()
        self.purged(b, Record(good))
        self.assertGreater(len(b.names()), len(plain.names()))  # it is a good one that keeps it
        there = "copies/" + G1 + "/set/" + "9" * 12 + "-" + "9" * 12 + "-" + "a" * 32
        for wrong in (None, "x", "[]", "null", "{}", {**good, "v": 2}, {**good, "at": "2026-12-30T12:02:00Z"}, {**good, "at": "2099-01-01T00:00:00Z"}, {**good, "at": "yesterday"}, {**good, "at": None}, {**good, "at": 5},
                      {"v": 1, "sets": {G1: old}}, {**good, "sets": {G1: there}}, {**good, "sets": {G2: old}}, {**good, "sets": {G1: old + "x"}}, {**good, "sets": {G1: "copies/"}}, {**good, "sets": {G1: None}},
                      {**good, "sets": {G1: [old]}}, {**good, "sets": [old]}, {**good, "sets": None}, {k: v for k, v in good.items() if k != "sets"}):
            with self.subTest(record=wrong):
                b = store()
                self.purged(b, Record(wrong))
                self.assertEqual(b.names(), plain.names())
                self.assertEqual(self.overdue(b, Record(wrong)), 0)
                # and the watcher, with its own code, believes no more than the purge
                there_too = [name for name, _ in watch.named_sets(Record(wrong), OPENED, b.now) if name != there]
                self.assertEqual(there_too, [])

    def test_none_stays_past_twenty_days_whatever_the_record_says(self):
        for said in ("good", "unreadable"):
            b, record = Bucket(), Record()
            b.whole_set(100, 105, timedelta(0))
            opened, first = manifests(b)[0], set(b.objects)
            for quarter in range(1, 4 * 25):
                b.now += hours(6)
                if quarter % 4 == 0:
                    self.daily(b, 100 + quarter)
                record.opened(opened, b.now)  # said anew each time, and it's no newer for that
                if said == "unreadable":
                    record.said = Refused("ThrottlingException")
                    with self.assertRaisesRegex(RuntimeError, "could not be read"):
                        self.purged(b, record)
                else:
                    self.purged(b, record)
                there = bool(first & set(b.objects))
                self.assertEqual(there, quarter <= 4 * 20, (said, quarter / 4))

    def test_two_newer_openings_within_the_hour_alarm_nobody(self):
        b, record = Bucket(), Record()
        for day in (14, 13, 2, 1):
            b.whole_set(1000 - day * 10, 1005 - day * 10, days(day))
        record.opened(manifests(b)[0], b.now - days(13))
        self.purged(b, record)
        self.assertEqual(len(manifests(b)), 3)  # the opened one and the two young ones
        for name in manifests(b)[-2:]:
            record.opened(name, b.now)
            b.now += hours(1)
        self.assertEqual(self.overdue(b, record), 0)  # the purge has a day for them
        b.now += days(1) + hours(1)
        self.assertGreater(self.overdue(b, record), 0)

    def test_a_list_of_s3s_from_before_the_newer_opening_is_judged_by_what_stood_then(self):
        """It may be 3 days old. The set that was opened first was kept on purpose when it was made, and has rightly gone since."""
        for since, count in ((hours(20), 0), (hours(26), 0), (days(2) + hours(12), 0), (days(5), 1)):  # after 5 days it stood in no list that is taken, and is one that should have gone
            b, record = Bucket(), Record()
            for day in (17, 16, 5, 4):
                b.whole_set(1000 - day * 10, 1005 - day * 10, days(day))
            first, newer = manifests(b)[0], manifests(b)[-1]
            record.opened(first, b.now - days(10))
            self.purged(b, record)
            made = b.now - min(since + hours(1), days(3) - hours(1))
            if count:
                made = b.now - since + days(2) + hours(12)  # one from after the newer opening, that still had the old set in it
            listed = Inventory(b, made=made)
            record.opened(newer, b.now - since)
            self.purged(b, record)
            both = mock.Mock(list_object_versions=b.list_object_versions, list_objects_v2=listed.list_objects_v2, get_object=listed.get_object)
            numbers, problems = watch.watch(both, "copies", "inventory", b.now, lambda: watch.named_sets(record, OPENED, b.now))
            self.assertEqual(problems, [], since)
            self.assertEqual(numbers["OverdueCopies"] > 0, count > 0, (since, numbers))

    def test_the_watcher_counts_one_that_should_have_gone_after_twenty_days(self):
        for age, count in ((days(21), 0), (days(21) + hours(1), 4)):  # nobody purges here, and a purge has a day
            b, record = Bucket(), Record()
            b.whole_set(100, 105, age)
            b.entry(105, 110, days(18))  # it goes on from that set, and has to go with it
            b.whole_set(900, 905, hours(1))
            record.opened(manifests(b)[0], b.now - days(9))
            self.assertEqual(self.overdue(b, record), count, age)

    def test_a_record_that_cannot_be_read_ends_nothing_that_may_be_it(self):
        b = Bucket()
        for day in (22, 21, 19, 12, 1):
            b.whole_set(1000 - day * 10, 1005 - day * 10, days(day))
        with self.assertRaisesRegex(RuntimeError, "could not be read"):
            self.purged(b, Record(Refused("AccessDeniedException")))
        self.assertEqual(len(manifests(b)), 3)
        with self.assertRaisesRegex(watch.CannotTell, "could not be read"):
            watch.named_sets(Record(Refused("AccessDeniedException")), OPENED, b.now)
        numbers, problems = watch.watch(mock.Mock(list_object_versions=b.list_object_versions, list_objects_v2=lambda **_: {"IsTruncated": False}), "b", "i", b.now,
                                        lambda: watch.named_sets(Record(Refused("AccessDeniedException")), OPENED, b.now))
        self.assertTrue(any("which set was opened last" in one for one in problems))
        self.assertIn("OverdueCopies", numbers)

    def test_with_an_opening_each_week_all_ends_on_the_eleventh_day_and_the_watcher_agrees(self):
        """Hour by hour: the purge four times a day, the watcher each hour. In one week of them the opening fails, or two do."""
        for failed in ((), (3,), (3, 4), (2, 5)):
            b, record, oldest = Bucket(datetime(2026, 12, 1, tzinfo=timezone.utc)), Record(), []
            for hour in range(24 * 7 * 8):
                b.now += hours(1)
                if hour % 24 == 0:
                    self.daily(b, 100 + hour // 24)
                week, rest = divmod(hour, 24 * 7)
                if rest == 30 and week not in failed and manifests(b):
                    record.opened(manifests(b)[-1], b.now)
                if hour % 6 == 2:
                    self.purged(b, record)
                if hour % 6 == 2 or hour % 5 == 0:
                    self.assertEqual(self.overdue(b, record), 0, (failed, hour))
                    oldest.append(max((b.now - date for _, date, _ in b.objects.values()), default=timedelta(0)))
            self.assertLessEqual(max(oldest), days(11) + hours(6) if not failed else days(20) + hours(6), failed)

    def test_the_promises_of_37_and_44_days_hold_with_it(self):
        """A key that is destroyed on day 7 or on day 14 of the asking: the last copy with it, in the worst case, which is that no opening works again."""
        for destroyed, promise in ((7, 37), (14, 44)):
            b, record = Bucket(datetime(2026, 12, 7, tzinfo=timezone.utc)), Record()
            b.whole_set(1, 9, timedelta(0))
            holding = set(b.objects) | {b.entry(9, 10, timedelta(0))}
            record.opened(manifests(b)[0], b.now)
            day = destroyed
            while holding & set(b.objects):
                b.now += hours(6)
                day += 0.25
                if day == int(day):
                    self.daily(b, int(day) * 10)
                self.purged(b, record)
                self.assertLess(day, promise)
            self.assertLessEqual(day, destroyed + 21)
            self.assertGreater(day, destroyed + 19)  # it was kept, so this is the worst case and not an ordinary one

    def test_what_the_script_writes_is_what_they_read(self):
        root = Path(__file__).resolve().parents[3]
        said = (root / "scripts/family-recovery-key-say.py").read_text()
        self.assertIn('json.dumps({"v": 1, "at": written(now), "sets": {g: one for g, (one, _) in held.items()}, "restores": {g: restore for g, (_, restore) in held.items()}, "before": gone})', said)
        self.assertIn('"set": f"/family/{name}-recovery/opened-set"', said)
        self.assertRegex((root / "modules/family-key-copies/policies.tf").read_text(), r'opened_name\s+= "/family/\$\{var\.name\}-recovery/opened-set"')


if __name__ == "__main__":
    unittest.main(verbosity=2)
