from datetime import datetime, timedelta, timezone
from pathlib import Path
import contextlib
import io
import itertools
import json
import re
import sys
import types
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import snapshots  # noqa: E402 - load the Lambda module from its deployment directory

START = datetime(2026, 1, 1, tzinfo=timezone.utc)
RELEASE = "family-prod-predeploy-1-1"


class Rds:
    """Manual snapshots by name, each taken on a day, and what else RDS says of it."""

    def __init__(self, days, stuck=(), **said):
        self.stuck = stuck
        self.kept = {}
        for name, day in days.items():
            taken = {} if day is None else {"SnapshotCreateTime": START + timedelta(days=day),
                                            "OriginalSnapshotCreateTime": START + timedelta(days=day)}
            self.kept[name] = {"DBInstanceIdentifier": "family-prod", "TagList": [], **taken, **said}

    def get_paginator(self, name):
        assert name == "describe_db_snapshots"
        return self

    def paginate(self, *, SnapshotType):
        assert SnapshotType == "manual"
        for name, said in list(self.kept.items()):  # One to a page, so a reader of the first page alone fails.
            yield {"DBSnapshots": [{"DBSnapshotIdentifier": name, "DBSnapshotArn": f"arn:{name}", **said}]}

    def add_tags_to_resource(self, *, ResourceName, Tags):
        assert all("Value" not in tag or 1 <= len(tag["Value"]) <= 256 for tag in Tags), "RDS's own limit"
        name = ResourceName.removeprefix("arn:")
        self.kept[name].setdefault("TagList", [])
        for tag in Tags:
            self.tag(name, tag["Key"], tag.get("Value", ""))

    def delete_db_snapshot(self, *, DBSnapshotIdentifier):
        if DBSnapshotIdentifier in self.stuck:
            raise PermissionError("no")
        del self.kept[DBSnapshotIdentifier]

    def tag(self, name, key, value):
        tags = self.kept[name]["TagList"]
        tags[:] = [t for t in tags if t["Key"] != key] + ([{"Key": key, "Value": value}] if value is not None else [])


def run(rds, day):
    """One run on `day` (a half is the afternoon's): what it reported, and what it failed on."""
    said, raised = {"SnapshotsGivenNotice": 0}, ""
    try:
        snapshots.clean(rds, START + timedelta(days=day), lambda name, value: said.update({name: said.get(name, 0) + value}))
    except RuntimeError as error:
        raised = str(error)
    return said, raised


def halves(first, last):
    """Each run between two days, twice a day."""
    return [half / 2 for half in range(first * 2, last * 2)]


class SnapshotTests(unittest.TestCase):
    def test_it_records_the_hold_it_checked_and_accepts_a_key_only_tag(self):
        rds = Rds({RELEASE: 0}, stuck=[RELEASE])
        rds.kept[RELEASE]["TagList"] = [{"Key": "unrelated"}]
        rds.tag(RELEASE, snapshots.HOLD, "incident")
        rds.tag(RELEASE, snapshots.OWNER_UNTIL, "2026-01-21")
        self.assertIn(RELEASE, run(rds, 29)[1])
        tags = {tag["Key"]: tag.get("Value") for tag in rds.kept[RELEASE]["TagList"]}
        self.assertEqual(tags[snapshots.CHECKED_HOLD], "incident")
        self.assertEqual(tags[snapshots.CHECKED_UNTIL], "2026-01-21")
        rds.stuck = []
        self.assertEqual(run(rds, 30)[1], "")
        self.assertNotIn(RELEASE, rds.kept)

    def test_missing_inline_tags_require_a_successful_hold_check_before_deletion(self):
        rds = Rds({RELEASE: 0})
        del rds.kept[RELEASE]["TagList"]
        rds.list_tags_for_resource = mock.Mock(return_value={"TagList": [{"Key": snapshots.HOLD, "Value": "incident"}]})
        self.assertEqual(run(rds, 7)[0]["SnapshotsHeld"], 1)
        rds.list_tags_for_resource.assert_called_once_with(ResourceName=f"arn:{RELEASE}")
        rds.list_tags_for_resource.return_value = {}
        self.assertIn(RELEASE, run(rds, 7)[1])
        rds.list_tags_for_resource.side_effect = PermissionError()
        self.assertIn(RELEASE, run(rds, 7)[1])
        self.assertIn(RELEASE, rds.kept)
        rds.list_tags_for_resource.side_effect = None
        rds.list_tags_for_resource.return_value = {"TagList": []}
        self.assertEqual(run(rds, 7)[1], "")
        self.assertNotIn(RELEASE, rds.kept)

    def test_retry_overwrites_old_checked_tags_after_a_hold_changes_or_is_removed(self):
        rds = Rds({RELEASE: 0}, stuck=[RELEASE])
        rds.tag(RELEASE, snapshots.HOLD, "old incident")
        rds.tag(RELEASE, snapshots.OWNER_UNTIL, "2026-01-02")
        self.assertIn(RELEASE, run(rds, 8)[1])  # old markers persist after deletion fails
        rds.tag(RELEASE, snapshots.HOLD, "new incident")
        rds.tag(RELEASE, snapshots.OWNER_UNTIL, "2026-02-15")
        self.assertEqual(run(rds, 9)[0]["SnapshotsHeld"], 1)
        rds.tag(RELEASE, snapshots.HOLD, None)
        rds.tag(RELEASE, snapshots.OWNER_UNTIL, None)
        with mock.patch.object(rds, "add_tags_to_resource", wraps=rds.add_tags_to_resource) as write:
            self.assertIn(RELEASE, run(rds, 10)[1])
            write.assert_called_once_with(ResourceName=f"arn:{RELEASE}", Tags=[
                {"Key": snapshots.CHECKED_HOLD}, {"Key": snapshots.CHECKED_UNTIL, "Value": "absent"}])
        tags = {tag["Key"]: tag.get("Value") for tag in rds.kept[RELEASE]["TagList"]}
        self.assertEqual((tags[snapshots.CHECKED_HOLD], tags[snapshots.CHECKED_UNTIL]), ("", "absent"))

    def test_a_releases_snapshot_goes_at_seven_days_without_notice(self):
        rds = Rds({RELEASE: 0, "family-prod-predeploy-2-1": 32, "family-prod-predeploy-3-1": 34, "family-prod-predeploy-4-1": None})
        self.assertEqual(run(rds, 6)[0]["SnapshotsGivenNotice"], 0)
        self.assertIn(RELEASE, rds.kept)
        run(rds, 6.5)
        self.assertNotIn(RELEASE, rds.kept)
        run(rds, 40)
        self.assertEqual(set(rds.kept), {"family-prod-predeploy-3-1", "family-prod-predeploy-4-1"})

    def test_a_persons_snapshot_gets_notice_twice_as_its_fifth_day_begins_and_is_gone_before_its_seventh_ends(self):
        rds = Rds({"before-the-change": 0})
        notices, gone = [], None
        for day in halves(0, 20):
            said, raised = run(rds, day)
            self.assertEqual(raised, "")
            if said["SnapshotsGivenNotice"]:
                notices.append(day)
            if gone is None and not rds.kept:
                gone = day
        self.assertEqual((notices, gone), ([4, 4.5], 6.5))

    def test_an_uneven_clock_takes_neither_a_day_of_notice_nor_the_seventh_day(self):
        off = snapshots.UNEVEN / timedelta(minutes=1)
        patterns = [[1, -1], [-1, 1], [1, 1, -1], [-1, -1, 1], [1, -1, -1], [0]]
        for start, minutes, pattern in itertools.product(range(0, 720, 5), (1, off / 2, off), patterns):
            rds, given = Rds({"before-the-change": 0}), None
            for n in range(0, 20):
                day = (start + n * 720 + minutes * pattern[n % len(pattern)]) / 1440
                if day > 0 and run(rds, day)[0]["SnapshotsGivenNotice"]:
                    given = given or day
                if not rds.kept:
                    break
            self.assertLessEqual(day, 7, (start, minutes, pattern))
            self.assertGreaterEqual(day - given, 2)

    def test_the_longest_name_gets_its_notice_and_goes(self):
        rds = Rds({"a" * 255: 0})
        self.assertEqual(run(rds, 4), ({"SnapshotsGivenNotice": 1, "SnapshotsHeld": 0, "SnapshotsUnknown": 0}, ""))
        run(rds, 6.5)
        self.assertEqual(rds.kept, {})

    def test_nobody_loses_one_without_two_days_notice_however_late_it_looks(self):
        rds = Rds({"before-the-change": 0})
        self.assertEqual(run(rds, 60)[0]["SnapshotsGivenNotice"], 1)
        run(rds, 61.5)
        self.assertEqual(set(rds.kept), {"before-the-change"})
        run(rds, 62)
        self.assertEqual(rds.kept, {})

    def test_one_marked_by_a_second_try_gets_a_message_of_its_own_in_the_next_run(self):
        rds, minute = Rds({"a": 0, "b": 1 / 1440}), 1 / 1440
        first = 4 - 2 * snapshots.UNEVEN / timedelta(days=1)
        self.assertEqual([run(rds, first + n * minute)[0]["SnapshotsGivenNotice"] for n in (0, 1)], [1, 2])
        self.assertEqual(run(rds, first + 0.5)[0]["SnapshotsGivenNotice"], 2)
        self.assertEqual(run(rds, first + 1)[0]["SnapshotsGivenNotice"], 0)

    def test_a_held_one_is_said_in_every_run_and_is_let_go_before_the_promise_would_break(self):
        rds = Rds({"incident": 0, RELEASE: 0})
        for name in rds.kept:
            rds.tag(name, snapshots.HOLD, "example incident")
        said = {day: run(rds, day)[0].get("SnapshotsHeld") for day in halves(0, 28)}
        self.assertEqual(set(said.values()), {2})
        self.assertEqual(len(rds.kept), 2)
        run(rds, 28)
        self.assertEqual(rds.kept, {}, "it had its notice while it was held")

    def test_a_hold_let_go_ends_as_any_other(self):
        rds = Rds({"incident": 0})
        run(rds, 5)
        rds.tag("incident", snapshots.HOLD, "example incident")
        run(rds, 9)
        self.assertEqual(len(rds.kept), 1)
        rds.tag("incident", snapshots.HOLD, None)
        run(rds, 9.5)
        self.assertEqual(rds.kept, {})

    def test_a_hold_with_no_reason_holds_nothing(self):
        for reason in ("", "  "):
            rds = Rds({"incident": 0})
            rds.tag("incident", snapshots.HOLD, reason)
            self.assertEqual(run(rds, 5)[0]["SnapshotsGivenNotice"], 1)
            run(rds, 7)
            self.assertEqual(rds.kept, {})

    def test_only_the_owners_date_keeps_one_longer_and_only_to_that_day(self):
        rds = Rds({"incident": 0})
        run(rds, 5)
        rds.tag("incident", snapshots.OWNER_UNTIL, "2026-02-10")  # day 40
        rds.tag("incident", snapshots.HOLD, "example incident")
        for day in halves(5, 41):
            said, raised = run(rds, day)
            self.assertEqual((len(rds.kept), raised), (1, ""), day)
        self.assertEqual(said["SnapshotsHeld"], 1)
        self.assertEqual(run(rds, 40)[0]["SnapshotsHeld"], 1)
        run(rds, 41)
        self.assertEqual(rds.kept, {})

    def test_the_owners_date_alone_or_one_already_past_holds_nothing(self):
        for hold in (None, "example incident"):
            rds = Rds({"incident": 0})
            run(rds, 5)
            rds.tag("incident", snapshots.HOLD, hold)
            rds.tag("incident", snapshots.OWNER_UNTIL, "2026-01-03" if hold else "2027-01-01")
            run(rds, 7)
            self.assertEqual(rds.kept, {})

    def test_an_owners_date_that_is_none_keeps_it_and_fails_every_run(self):
        rds = Rds({"incident": 0, RELEASE: 0})
        rds.tag("incident", snapshots.HOLD, "example incident")
        rds.tag("incident", snapshots.OWNER_UNTIL, "next week")
        for day in (5, 40, 40.5):
            self.assertIn("incident was not deleted, held", run(rds, day)[1])
        self.assertEqual(set(rds.kept), {"incident"})

    def test_a_copy_is_as_old_as_what_it_was_copied_from(self):
        for name in ("before-the-change", RELEASE):
            rds = Rds({name: 4})
            rds.kept[name]["OriginalSnapshotCreateTime"] = START
            self.assertEqual(run(rds, 5)[0]["SnapshotsGivenNotice"], 1, name)
            run(rds, 7)
            self.assertEqual(rds.kept, {}, name)

    def test_a_restored_instances_release_snapshot_is_known_like_the_first_ones(self):
        rds = Rds({RELEASE: 0}, DBInstanceIdentifier="family-prod-r20261227-0905")
        said, _ = run(rds, 6)
        self.assertEqual(said.get("SnapshotsUnknown", 0), 0)
        run(rds, 6.5)
        self.assertNotIn(RELEASE, rds.kept)
        practice = Rds({RELEASE: 0}, DBInstanceIdentifier="family-scratch-20261227")
        self.assertEqual(run(practice, 0)[0].get("SnapshotsUnknown"), 1)

    def test_one_whose_rows_have_no_known_age_is_said_in_every_run_and_ends_too(self):
        for change in ({"DBInstanceIdentifier": "family-prod-restored"}, {"OriginalSnapshotCreateTime": None}):
            rds = Rds({RELEASE: 0}, **change)
            self.assertEqual([run(rds, day)[0].get("SnapshotsUnknown") for day in (0, 1, 1.5, 3)], [1] * 4)
            self.assertEqual(run(rds, 5)[0]["SnapshotsGivenNotice"], 1, "not taken for a release's own")
            run(rds, 7)
            self.assertEqual(rds.kept, {})

    def test_only_a_dated_owner_decision_extends_a_hold_when_row_age_is_unknown(self):
        for change in ({"DBInstanceIdentifier": "family-prod-restored"}, {"OriginalSnapshotCreateTime": None}):
            rds = Rds({"ordinary": 13, "approved": 13}, **change)
            for name in rds.kept:
                rds.tag(name, snapshots.HOLD, "incident")
            rds.tag("approved", snapshots.OWNER_UNTIL, "2026-01-22")
            self.assertEqual(run(rds, 17)[0]["SnapshotsGivenNotice"], 2)
            run(rds, 20)
            self.assertEqual(set(rds.kept), {"approved"})
            run(rds, 22)
            self.assertEqual(rds.kept, {})

    def test_a_run_that_ends_before_its_mark_has_said_so_and_says_it_again(self):
        rds, said = Rds({"before-the-change": 0}), []
        with mock.patch.object(rds, "add_tags_to_resource", side_effect=SystemExit), self.assertRaises(SystemExit):
            snapshots.clean(rds, START + timedelta(days=4), lambda *what: said.append(what))
        self.assertEqual(said, [("SnapshotsGivenNotice", 1)])
        self.assertEqual(run(rds, 4)[0]["SnapshotsGivenNotice"], 1)

    def test_a_mark_that_cannot_be_its_own_is_no_notice(self):
        def said(at, name="before-the-change"):
            return snapshots.mark(name, datetime.fromisoformat(at))["Value"]

        self.assertIsNotNone(snapshots.noticed({snapshots.NOTICE: said("2026-01-05T00:00:00+00:00")}, "before-the-change", START, START + timedelta(days=60)))
        for mark in ("yes", "2026-01-05T00:00:00+00:00", "2026-01-05T00:00:00+00:00 before-the-change", said("2026-01-05T00:00:00+00:00", "another"),
                     said("2026-01-05T00:00:00"), said("2027-01-01T00:00:00+00:00"), said("2025-12-01T00:00:00+00:00")):
            rds = Rds({"before-the-change": 0})
            rds.tag("before-the-change", snapshots.NOTICE, mark)
            self.assertEqual(run(rds, 60), ({"SnapshotsGivenNotice": 1, "SnapshotsHeld": 0, "SnapshotsUnknown": 0}, ""), mark)
            self.assertEqual(len(rds.kept), 1)

    def test_a_copy_that_took_its_tags_along_gets_a_notice_of_its_own(self):
        rds = Rds({"before-the-change": 0})
        run(rds, 4)
        run(rds, 4.5)
        rds.kept["a-copy"] = {**rds.kept["before-the-change"], "TagList": list(rds.kept["before-the-change"]["TagList"]),
                              "SnapshotCreateTime": START + timedelta(days=6.4)}
        self.assertEqual(run(rds, 6.5)[0]["SnapshotsGivenNotice"], 1)
        self.assertEqual(rds.kept, {})

    def test_late_copies_and_recopies_expire_on_the_original_clock(self):
        rds = Rds({"first-copy": 6})
        rds.kept["first-copy"]["OriginalSnapshotCreateTime"] = START
        self.assertEqual(run(rds, 6)[0]["SnapshotsGivenNotice"], 1)
        rds.kept["second-copy"] = {**rds.kept["first-copy"], "SnapshotCreateTime": START + timedelta(days=6.4),
                                   "TagList": []}
        run(rds, 6.5)
        self.assertEqual(rds.kept, {})
        rds = Rds({"overdue-copy": 9}, OriginalSnapshotCreateTime=START)
        self.assertEqual(run(rds, 9)[0]["SnapshotsGivenNotice"], 1)
        self.assertEqual(rds.kept, {})

    def test_late_copies_respect_holds_and_report_a_missing_source_deadline(self):
        rds = Rds({"held-copy": 9, "unknown-copy": 10}, OriginalSnapshotCreateTime=START)
        rds.tag("held-copy", snapshots.HOLD, "restore")
        rds.kept["unknown-copy"].update(OriginalSnapshotCreateTime=None, SourceDBSnapshotIdentifier="arn:source")
        said, raised = run(rds, 11)
        self.assertEqual((said["SnapshotsHeld"], said["SnapshotsUnknown"]), (1, 1))
        self.assertIn("verify its source deadline", raised)
        self.assertEqual(set(rds.kept), {"held-copy", "unknown-copy"})
        rds.kept["unknown-copy"]["OriginalSnapshotCreateTime"] = START
        rds.tag("held-copy", snapshots.HOLD, None)
        self.assertEqual(run(rds, 11.5)[1], "")
        self.assertEqual(rds.kept, {})

    def test_a_missed_second_notice_is_retried_without_resetting_the_first(self):
        rds = Rds({"ordinary": 0})
        self.assertEqual([run(rds, day)[0]["SnapshotsGivenNotice"] for day in (4, 5.5, 6, 6.5)], [1, 1, 0, 0])
        self.assertEqual(rds.kept, {})

    def test_one_that_will_not_go_is_reported_at_once_and_does_not_keep_the_others(self):
        rds = Rds({RELEASE: 0, "family-prod-predeploy-2-1": 0}, stuck=[RELEASE])
        self.assertIn(f"{RELEASE} was not deleted", run(rds, 8)[1])
        self.assertEqual(set(rds.kept), {RELEASE})

    def test_a_person_who_uses_the_prefix_gets_the_same_notice(self):
        rds = Rds({"family-prod-predeploy-emergency": 0})
        self.assertEqual(run(rds, 5)[0]["SnapshotsGivenNotice"], 1)

    def test_the_limits_fit_the_promises(self):
        waiting, each_run = timedelta(days=7), timedelta(hours=12)
        self.assertLessEqual(waiting + snapshots.LONGEST, timedelta(days=14))  # a connected calendar's events
        tf = (HERE / "snapshots.tf").read_text()
        self.assertIn('schedule_expression = "cron(30 3,15 * * ? *)"', tf)
        self.assertEqual(snapshots.EACH_RUN, each_run)
        self.assertLess(waiting + snapshots.HOLD_ENDS + each_run, timedelta(days=37))
        self.assertLessEqual(snapshots.NOTICE_AT + each_run + snapshots.LEAST_NOTICE + 4 * snapshots.UNEVEN, snapshots.LONGEST)

    def test_the_alarms_read_what_the_handler_prints(self):
        tf = re.sub(" +", " ", (HERE / "snapshots.tf").read_text())
        out = io.StringIO()
        clock = mock.Mock(wraps=datetime, now=lambda _: START)
        with (mock.patch.dict(sys.modules, boto3=types.SimpleNamespace(client=lambda _: Rds({"before-the-change": -5}))),
              mock.patch.object(snapshots, "datetime", clock), contextlib.redirect_stdout(out)):
            snapshots.handler({}, None)
        lines = [json.loads(line) for line in out.getvalue().splitlines() if line.startswith("{")]
        names = {line["_aws"]["CloudWatchMetrics"][0]["Metrics"][0]["Name"] for line in lines}
        self.assertEqual(names, {"SnapshotsGivenNotice", "SnapshotsHeld", "SnapshotsUnknown"})
        for line in lines:
            metric = line["_aws"]["CloudWatchMetrics"][0]
            self.assertEqual((metric["Dimensions"], type(line[metric["Metrics"][0]["Name"]])), ([[]], int))
            self.assertIn(f'"{metric["Metrics"][0]["Name"]}"', tf)
            self.assertIn(f'namespace = "{metric["Namespace"]}"', tf)


if __name__ == "__main__":
    unittest.main(buffer=True)
