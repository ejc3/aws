"""Starts and stops the machines of the fcvm moves demo (fcvm-moves.tf).

A page that cannot reach the demo's director POSTs here: machines that are stopped are started. An hourly schedule stops
them once two days have passed in which no page was connected, which the router reports every minute (FCVM/Moves, Seen),
and in which nobody started them. Anyone may call the URL. All it can do is what a visit does.
"""
import datetime
import json
import os

import boto3

QUIET = datetime.timedelta(hours=48)
# EC2 calls a machine running long before its programs do.
BOOT = datetime.timedelta(minutes=3)


def machines(ec2, demo):
    filters = [{"Name": "tag:Moves", "Values": [demo]},
               {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]}]
    pages = ec2.get_paginator("describe_instances").paginate(Filters=filters)
    return [machine for page in pages for group in page["Reservations"] for machine in group["Instances"]]


def seen(cloudwatch, demo, now):
    """Whether a page was connected within the last two days."""
    data = cloudwatch.get_metric_statistics(
        Namespace="FCVM/Moves", MetricName="Seen", Dimensions=[{"Name": "Demo", "Value": demo}],
        StartTime=now - QUIET, EndTime=now, Period=3600, Statistics=["Maximum"])
    return any(point["Maximum"] > 0 for point in data["Datapoints"])


def wake(ec2, demo, now):
    found = machines(ec2, demo)
    stopped = [machine["InstanceId"] for machine in found if machine["State"]["Name"] == "stopped"]
    if stopped:
        ec2.start_instances(InstanceIds=stopped)
    # Those that are still stopping are started by a later call: the page asks again.
    up = all(machine["State"]["Name"] == "running" and now - machine["LaunchTime"] >= BOOT for machine in found)
    return "running" if found and up else "starting"


def sleep(ec2, cloudwatch, demo, now):
    found = machines(ec2, demo)
    running = [machine for machine in found if machine["State"]["Name"] == "running"]
    active = [machine for machine in found if machine["State"]["Name"] in ("pending", "running")]
    # Started, or deployed, within the two days (include pending machines so a wake in flight isn't undercut).
    if not running or any(now - machine["LaunchTime"] < QUIET for machine in active) or seen(cloudwatch, demo, now):
        return []
    ids = [machine["InstanceId"] for machine in running]
    ec2.stop_instances(InstanceIds=ids)
    return ids


def handler(event, _context):
    demo = os.environ["DEMO"]
    ec2 = boto3.client("ec2")
    now = datetime.datetime.now(datetime.timezone.utc)
    if "requestContext" not in event and event.get("check") == "quiet":
        stopped = sleep(ec2, boto3.client("cloudwatch"), demo, now)
        print(json.dumps({"stopped": stopped}))
        return {"stopped": len(stopped)}
    if event.get("requestContext", {}).get("http", {}).get("method") != "POST":
        return {"statusCode": 405}
    return {"statusCode": 200, "headers": {"content-type": "application/json", "cache-control": "no-store"},
            "body": json.dumps({"v": 1, "state": wake(ec2, demo, now)})}
