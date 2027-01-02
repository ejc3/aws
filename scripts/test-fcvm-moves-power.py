#!/usr/bin/env python3
"""The moves demo's start and stop (scripts/fcvm-moves-power.py), against an EC2 and a CloudWatch of its own."""
import datetime
import importlib.util
import pathlib
import sys
import types
import unittest

sys.modules.setdefault("boto3", types.ModuleType("boto3"))
SPEC = importlib.util.spec_from_file_location("power", pathlib.Path(__file__).with_name("fcvm-moves-power.py"))
power = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(power)

NOW = datetime.datetime(2027, 1, 10, 12, tzinfo=datetime.timezone.utc)


def ago(**span):
    return NOW - datetime.timedelta(**span)


class Ec2:
    def __init__(self, *machines):
        self.machines = {f"i-{n}": [state, launched] for n, (state, launched) in enumerate(machines)}

    def get_paginator(self, _call):
        return self

    def paginate(self, Filters):
        assert {"Name": "tag:Moves", "Values": ["stage"]} in Filters
        found = [{"InstanceId": i, "State": {"Name": s}, "LaunchTime": t} for i, (s, t) in self.machines.items()]
        # One machine to a page: nothing may rest on the first page alone.
        return [{"Reservations": [{"Instances": [machine]}]} for machine in found]

    def start_instances(self, InstanceIds):
        for i in InstanceIds:
            assert self.machines[i][0] == "stopped"
            self.machines[i] = ["pending", NOW]

    def stop_instances(self, InstanceIds):
        for i in InstanceIds:
            self.machines[i][0] = "stopping"

    def states(self):
        return [state for state, _ in self.machines.values()]


class CloudWatch:
    """Points as (time, value), and only those that are asked for."""

    def __init__(self, *points):
        self.points = points

    def get_metric_statistics(self, StartTime, EndTime, Dimensions, **_):
        assert Dimensions == [{"Name": "Demo", "Value": "stage"}]
        return {"Datapoints": [{"Maximum": value} for at, value in self.points if StartTime <= at <= EndTime]}


class Sleep(unittest.TestCase):
    def quiet(self, ec2, *points):
        power.sleep(ec2, CloudWatch(*points), "stage", NOW)
        return ec2.states()

    def old(self):
        return Ec2(("running", ago(days=9)), ("running", ago(days=9)))

    def test_two_days_without_a_page_stop_all(self):
        self.assertEqual(self.quiet(self.old(), (ago(hours=49), 1), (ago(hours=2), 0)), ["stopping"] * 2)

    def test_a_page_within_two_days_keeps_them(self):
        self.assertEqual(self.quiet(self.old(), (ago(hours=47), 1), (ago(hours=2), 0)), ["running"] * 2)

    def test_machines_started_within_two_days_stay(self):
        self.assertEqual(self.quiet(Ec2(("running", ago(days=9)), ("running", ago(hours=47)))), ["running"] * 2)

    def test_a_router_that_reports_nothing_does_not_keep_them(self):
        self.assertEqual(self.quiet(self.old()), ["stopping"] * 2)

    def test_what_is_stopped_is_left(self):
        self.assertEqual(self.quiet(Ec2(("stopped", ago(days=9)))), ["stopped"])


class Wake(unittest.TestCase):
    def test_stopped_machines_start_and_are_starting_until_they_had_time_to_boot(self):
        ec2 = Ec2(("stopped", ago(days=9)), ("stopping", ago(days=9)), ("running", ago(days=9)))
        self.assertEqual(power.wake(ec2, "stage", NOW), "starting")
        self.assertEqual(ec2.states(), ["pending", "stopping", "running"])
        ec2.machines = {"i-0": ["running", NOW], "i-1": ["stopped", ago(days=9)]}
        self.assertEqual(power.wake(ec2, "stage", NOW), "starting")
        ec2.machines = {"i-0": ["running", NOW], "i-1": ["running", NOW]}
        self.assertEqual(power.wake(ec2, "stage", NOW + datetime.timedelta(minutes=1)), "starting")
        self.assertEqual(power.wake(ec2, "stage", NOW + datetime.timedelta(minutes=4)), "running")

    def test_no_machine_is_not_called_running(self):
        self.assertEqual(power.wake(Ec2(), "stage", NOW), "starting")


if __name__ == "__main__":
    unittest.main()
