"""Says how long ago Family's weekly test restore last passed.

ECS tells this function of each task that ends. A pass is one whose program ended by itself with exit code 0, as the schedule starts it: a task that
somebody stopped, or started with another command, or from another revision of the task, is none. The program has to be named, because the container that fetches the copy ends
with 0 first. Every six hours it reports the hours since the last pass. CloudWatch can't look back eight days in one alarm, so this
does. With no pass at all, or if this fails, there is no number, and the alarm takes that for a missing pass.

At the same time it reads in the task's own log whether the copy was made by another release's program than the one that tested it. Once is a
release in between. Twice running means that one of the two has stopped following the releases.
"""

from datetime import datetime, timedelta, timezone
import json
import os

NAMESPACE = "Family/Backup"
PASSED = "WeeklyRestorePassed"
HOURS = "HoursSinceWeeklyRestore"
PROGRAM = "restore"
DIFFER = "WeeklyProgramsDiffer"
BACK = timedelta(days=14)


def passed(task, definition):
    said = task.get("overrides", {})
    changed = (any(value for key, value in said.items() if key != "containerOverrides")
               or any(value for c in said.get("containerOverrides", []) for key, value in c.items() if key != "name"))
    codes = [c.get("exitCode") for c in task.get("containers", []) if c.get("name") == PROGRAM]
    return (task.get("lastStatus") == "STOPPED" and task.get("stopCode") == "EssentialContainerExited" and not changed
            and task.get("taskDefinitionArn") == definition and codes == [0])


def report(name, value, at, family):
    """CloudWatch reads the metric from the printed line (embedded metric format)."""
    print(json.dumps({
        "_aws": {"Timestamp": int(at.timestamp() * 1000), "CloudWatchMetrics": [{
            "Namespace": NAMESPACE, "Dimensions": [["Task"]], "Metrics": [{"Name": name}]}]},
        "Task": family, name: value}))


def hours_since(cloudwatch, now, family):
    points = cloudwatch.get_metric_statistics(
        Namespace=NAMESPACE, MetricName=PASSED, Dimensions=[{"Name": "Task", "Value": family}],
        StartTime=now - BACK, EndTime=now, Period=3600, Statistics=["Sum"])["Datapoints"]
    last = max((p["Timestamp"] for p in points if p["Sum"] > 0), default=None)
    return None if last is None else round((now - last).total_seconds() / 3600, 1)


def differ(line):
    """Whether the copy was made by another commit's program than the one that tested it, by the program's own line (weekly.ts)."""
    return bool(line.get("by") and line.get("dumpBy") and line["by"] != line["dumpBy"])


def differ_twice(logs, now, group):
    """The last run of each day counts, so that one started again by hand is not a second one."""
    days, asked = {}, {"logGroupName": group, "filterPattern": '{ $.family = "weekly-restore" }', "startTime": int((now - 2 * BACK).timestamp() * 1000)}
    while True:
        page = logs.filter_log_events(**asked)
        for event in page.get("events", []):
            day = datetime.fromtimestamp(event["timestamp"] / 1000, timezone.utc).date()
            days[day] = max(days.get(day, (0, False)), (event["timestamp"], differ(json.loads(event["message"]))))
        if not page.get("nextToken"):
            break
        asked["nextToken"] = page["nextToken"]
    last = [differ for _, (_, differ) in sorted(days.items())][-2:]
    return last == [True, True]


def handler(event, context, cloudwatch=None, logs=None, now=None):
    family = os.environ["TASK"]
    now = now or datetime.now(timezone.utc)
    if event.get("source") == "aws.ecs":
        good = passed(event["detail"], os.environ["TASK_DEFINITION"])
        if good:
            report(PASSED, 1, datetime.fromisoformat(event["time"].replace("Z", "+00:00")), family)
        return {"passed": good}
    if cloudwatch is None:
        import boto3

        cloudwatch, logs = boto3.client("cloudwatch"), boto3.client("logs")
    # First, so that a fault here also leaves out the hours, whose silence has an alarm.
    twice = differ_twice(logs, now, os.environ["LOG_GROUP"])
    report(DIFFER, int(twice), now, family)
    hours = hours_since(cloudwatch, now, family)
    if hours is not None:
        report(HOURS, hours, now, family)
    return {"hours": hours, "differ_twice": twice}
