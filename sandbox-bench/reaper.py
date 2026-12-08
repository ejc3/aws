"""sandbox-bench-reaper: terminates stale Project=sandbox-bench EC2 instances across regions."""
from __future__ import annotations

import datetime as dt
import json
import os

REGIONS = [r.strip() for r in os.environ.get("REGIONS", "us-east-2,us-west-1").split(",") if r.strip()]
MAX_AGE_MINUTES = int(os.environ.get("MAX_AGE_MINUTES", "45"))


def find_stale_ids(reservations: list[dict], now: dt.datetime, max_age_minutes: int) -> list[str]:
    cutoff = now - dt.timedelta(minutes=max_age_minutes)
    stale: list[str] = []
    for res in reservations:
        for inst in res.get("Instances", []):
            launch = inst.get("LaunchTime")
            if launch is None:
                continue
            if launch.tzinfo is None:
                launch = launch.replace(tzinfo=dt.timezone.utc)
            if launch < cutoff:
                stale.append(inst["InstanceId"])
    return stale


def lambda_handler(event, context, ec2_factory=None):
    if ec2_factory is None:
        import boto3

        ec2_factory = lambda region: boto3.client("ec2", region_name=region)
    now = dt.datetime.now(dt.timezone.utc)
    reaped: dict[str, list[str]] = {}
    for region in REGIONS:
        ec2 = ec2_factory(region)
        resp = ec2.describe_instances(
            Filters=[
                {"Name": "tag:Project", "Values": ["sandbox-bench"]},
                {"Name": "instance-state-name", "Values": ["pending", "running"]},
            ]
        )
        ids = find_stale_ids(resp.get("Reservations", []), now, MAX_AGE_MINUTES)
        if ids:
            ec2.terminate_instances(InstanceIds=ids)
        reaped[region] = ids
    summary = {"event": "sandbox_bench_reaper", "max_age_minutes": MAX_AGE_MINUTES, "terminated": reaped}
    print(json.dumps(summary))
    return summary
