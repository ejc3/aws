import contextlib
import copy
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("watch", HERE / "watch.py")
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)

NAME = "family-weekly-restore"
NOW = datetime(2027, 1, 10, 20, 0, tzinfo=timezone.utc)
ENDED = {
    "source": "aws.ecs", "detail-type": "ECS Task State Change", "time": "2027-01-10T15:02:03Z",
    "detail": {
        "lastStatus": "STOPPED", "stopCode": "EssentialContainerExited",
        "taskDefinitionArn": f"arn:aws:ecs:us-west-1:444455556666:task-definition/{NAME}:3",
        "containers": [{"name": "restore", "exitCode": 0}, {"name": "fetch", "exitCode": 0}],
        "overrides": {"containerOverrides": [{"name": "restore"}, {"name": "fetch"}]},
    },
}


# As the program printed it, inside its image (dolphin-labs, apps/family/scripts/dump-image-test.sh).
SAID = '{"family":"weekly-restore","ok":true,"tables":70,"rows":4,"households":1,"encrypted":0,"ageHours":0,"by":"f298ffb43e12","dumpBy":"f298ffb43e12"}'


class Metrics:
    def __init__(self, *points):
        self.points = [{"Timestamp": NOW - timedelta(hours=h), "Sum": s} for h, s in points]

    def get_metric_statistics(self, **asked):
        self.asked = asked
        return {"Datapoints": self.points}


class Log:
    """The task's log, a page for each line: (hours ago, what the program said of the two)."""

    def __init__(self, *runs):
        self.lines = [{"timestamp": int((NOW - timedelta(hours=h)).timestamp() * 1000), "message": SAID.replace('"dumpBy":"f298ffb43e12"', '"dumpBy":"0123456789ab"') if p == "differ" else SAID if p else SAID.replace(',"dumpBy":"f298ffb43e12"', "")}
                      for h, p in runs]

    def filter_log_events(self, logGroupName, filterPattern, startTime, nextToken="0"):
        assert (logGroupName, filterPattern) == ("example-log", '{ $.family = "weekly-restore" }')
        n = int(nextToken)
        kept = [line for line in self.lines if line["timestamp"] >= startTime]
        return {"events": kept[n:n + 1], **({"nextToken": str(n + 1)} if n + 1 < len(kept) else {})}


def call(event, metrics=None, log=None):
    out = io.StringIO()
    with patch.dict(os.environ, {"TASK": NAME, "TASK_DEFINITION": ENDED["detail"]["taskDefinitionArn"], "LOG_GROUP": "example-log"}), redirect_stdout(out):
        answer = watch.handler(event, None, cloudwatch=metrics, logs=log or Log(), now=NOW)
    return answer, [json.loads(line) for line in out.getvalue().splitlines()]


class Watch(unittest.TestCase):
    def test_a_program_that_ended_by_itself_with_0_is_a_pass(self):
        answer, said = call(ENDED)
        self.assertEqual(answer, {"passed": True})
        self.assertEqual((said[0]["WeeklyRestorePassed"], said[0]["Task"]), (1, NAME))
        self.assertEqual(said[0]["_aws"]["Timestamp"], 1799593323000)

    def test_a_setting_that_is_said_and_empty_changes_nothing(self):
        event = copy.deepcopy(ENDED)
        event["detail"]["overrides"] = {"containerOverrides": [{"name": "restore", "command": [], "environment": []}], "inferenceAcceleratorOverrides": []}
        self.assertEqual(call(event)[0], {"passed": True})

    def test_nothing_else_is(self):
        def changed(**detail):
            event = copy.deepcopy(ENDED)
            event["detail"].update(detail)
            return event

        for name, event in {
            "the program failed after the copy was fetched": changed(containers=[{"name": "fetch", "exitCode": 0}, {"name": "restore", "exitCode": 1}]),
            "the copy was not fetched, so the program never ran": changed(containers=[{"name": "fetch", "exitCode": 1}, {"name": "restore"}]),
            "no program at all": changed(containers=[{"name": "fetch", "exitCode": 0}]),
            "somebody stopped it": changed(stopCode="UserInitiated"),
            "it never started": changed(stopCode="TaskFailedToStart"),
            "another command": changed(overrides={"containerOverrides": [{"name": "restore", "command": ["true"]}]}),
            "another setting": changed(overrides={"containerOverrides": [{"name": "restore", "environment": [{"name": "A", "value": "b"}]}]}),
            "another revision of the task": changed(taskDefinitionArn=f"arn:aws:ecs:us-west-1:444455556666:task-definition/{NAME}:2"),
            "another role": changed(overrides={"containerOverrides": [{"name": "restore"}], "taskRoleArn": "example"}),
            "another task": changed(taskDefinitionArn="arn:aws:ecs:us-west-1:444455556666:task-definition/example:3"),
            "still running": changed(lastStatus="RUNNING"),
        }.items():
            with self.subTest(name):
                self.assertEqual(call(event), ({"passed": False}, []))

    def test_it_says_how_long_ago_the_last_pass_was(self):
        metrics = Metrics((200, 1), (30, 1), (2, 0))
        answer, said = call({"source": "aws.events"}, metrics)
        self.assertEqual((answer["hours"], said[1]["HoursSinceWeeklyRestore"]), (30, 30))
        self.assertEqual(metrics.asked["Dimensions"], [{"Name": "Task", "Value": NAME}])
        self.assertEqual((metrics.asked["MetricName"], metrics.asked["Namespace"]), ("WeeklyRestorePassed", "Family/Backup"))
        # further back than the alarm waits, within what one request may ask for
        self.assertGreater(metrics.asked["EndTime"] - metrics.asked["StartTime"], timedelta(hours=192))
        self.assertLessEqual((metrics.asked["EndTime"] - metrics.asked["StartTime"]) / timedelta(seconds=metrics.asked["Period"]), 1440)

    def test_without_a_pass_it_gives_no_number(self):
        answer, said = call({"source": "aws.events"}, Metrics())
        self.assertEqual((answer["hours"], [line for line in said if "HoursSinceWeeklyRestore" in line]), (None, []))

    def test_programs_that_differ_twice_running_are_told_and_once_is_not(self):
        week = 7 * 24
        for name, runs, twice in (
            ("none yet", [], 0), ("once", [(5, "differ")], 0), ("twice", [(week + 5, "differ"), (5, "differ")], 1), ("in any order", [(5, "differ"), (week + 5, "differ")], 1),
            ("not running", [(2 * week + 5, "differ"), (week + 5, "same"), (5, "differ")], 0), ("put right", [(2 * week + 5, "differ"), (week + 5, "differ"), (5, None)], 0),
            ("the same day, by hand", [(week + 5, "same"), (6, "differ"), (5, "differ")], 0), ("a later run that day is right", [(week + 5, "differ"), (6, "differ"), (5, "same")], 0)):
            with self.subTest(name):
                answer, said = call({"source": "aws.events"}, Metrics((5, 1)), Log(*runs))
                self.assertEqual((answer["differ_twice"], said[0]["WeeklyProgramsDiffer"], said[0]["Task"]), (bool(twice), twice, NAME))

    def test_a_log_that_can_t_be_read_is_noticed_by_the_other_alarm(self):
        class Shut:
            def filter_log_events(self, **_):
                raise PermissionError("example")

        with self.assertRaises(PermissionError), contextlib.redirect_stdout(io.StringIO()) as out:
            with patch.dict(os.environ, {"TASK": NAME, "LOG_GROUP": "example-log"}):
                watch.handler({"source": "aws.events"}, None, cloudwatch=Metrics((5, 1)), logs=Shut(), now=NOW)
        self.assertEqual(out.getvalue(), "")


class Told(unittest.TestCase):
    def test_the_alarm_reaches_the_owner_in_words(self):
        names = re.findall(r'alarm_name\s*= "([^"]+)"', (HERE / "main.tf").read_text())
        self.assertEqual(len(names), 2)
        found = importlib.util.spec_from_file_location("delivery", HERE.parent / "family-alerts/delivery.py")
        delivery = importlib.util.module_from_spec(found)
        found.loader.exec_module(delivery)
        for name in names:
            self.assertIn("weekly test restore", delivery.CATEGORIES[name])


FAKE_AWS = r'''#!/usr/bin/env bash
echo "$*" >> "$LOG"
case "$1 $2" in
  "s3api list-objects-v2") cat "$LISTED" ;;
  "s3 cp") [[ "$4" != *"$REFUSE" ]] || exit 1; echo copy > "$5$(basename "$4")" ;;
  *) exit 9 ;;
esac
'''


class Fetch(unittest.TestCase):
    def run_(self, listed, refuse="nothing"):
        self.dir = Path(tempfile.mkdtemp(prefix="weekly-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", "--", str(self.dir)])
        (self.dir / "bin").mkdir()
        (self.dir / "bin/aws").write_text(FAKE_AWS)
        (self.dir / "bin/aws").chmod(0o755)
        (self.dir / "listed").write_text(listed)
        return subprocess.run(["bash", "-c", (HERE / "fetch.sh").read_text()], capture_output=True, text=True, timeout=30, env={
            "PATH": f"{self.dir}/bin:/usr/bin:/bin", "BUCKET": "example-copies", "WORK": f"{self.dir}/work", "OWNER": f"{os.getuid()}:{os.getgid()}",
            "LOG": f"{self.dir}/log", "LISTED": f"{self.dir}/listed", "REFUSE": refuse})

    def test_it_fetches_the_newest_finished_copy_and_its_manifest(self):
        ran = self.run_('"dumps/20270110T113000Z-0a1b2c3d.json"\n')
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(sorted(p.name for p in (self.dir / "work/copy").iterdir()), ["20270110T113000Z-0a1b2c3d.dump", "20270110T113000Z-0a1b2c3d.json"])
        self.assertEqual(list((self.dir / "work/db").iterdir()), [])
        for folder in ("copy", "db"):
            self.assertEqual((self.dir / "work" / folder).stat().st_mode & 0o777, 0o700)

    def test_without_one_it_fails_and_fetches_nothing(self):
        for listed in ("null\n", "", '"dumps/other.json"\n', '"dumps/20270110T113000Z-0a1b2c3d.json/../x.json"\n'):
            ran = self.run_(listed)
            self.assertNotEqual(ran.returncode, 0, listed)
            self.assertNotIn("s3 cp", (self.dir / "log").read_text())

    def test_half_a_copy_is_a_failure(self):
        for part in (".dump", ".json"):
            self.assertNotEqual(self.run_('"dumps/20270110T113000Z-0a1b2c3d.json"\n', refuse=part).returncode, 0)


if __name__ == "__main__":
    unittest.main()
