"""End Family's nightly database dumps on time, in both Regions.

Each dump holds everything people have since deleted, which Family promises is unreadable within 37 days
of their asking. S3's lifecycle rules give no deadline, so they are the second line. `purge` deletes each
version by its id once its 21-day lock is over. `watch` is another function, with a role that can only
list: it reports the age of the oldest version left, and an alarm fires on that age or on its silence.
"""

from datetime import datetime, timedelta, timezone
import json
import os

PREFIX = "dumps/"
# The lock's length (modules/dump-bucket), counted from the upload. S3 refuses an earlier deletion.
LOCKED = timedelta(days=21)


def versions(s3, bucket):
    """Every version, current or not. A delete marker holds a name and a time only: lifecycle removes it."""
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=PREFIX):
        yield from page.get("Versions", [])


def purge(buckets, now):
    """`buckets`: (S3 client of its Region, name). One that fails does not keep the others."""
    deleted, problems = 0, []
    for s3, bucket in buckets:
        try:
            due = [v for v in versions(s3, bucket) if now - v["LastModified"] > LOCKED]
        except Exception as error:
            problems.append(f"{bucket} was not listed ({type(error).__name__})")
            continue
        for version in due:
            try:
                s3.delete_object(Bucket=bucket, Key=version["Key"], VersionId=version["VersionId"])
                deleted += 1
            except Exception as error:
                problems.append(f"{version['Key']} in {bucket} was not deleted ({type(error).__name__})")
    print(f"Deleted {deleted} dump versions")
    if problems:
        raise RuntimeError("; ".join(sorted(problems)))
    return {"deleted": deleted}


def watch(buckets, now):
    """The age in days of the oldest version in each bucket, 0 for an empty one."""
    ages = {}
    for s3, bucket in buckets:
        oldest = min((v["LastModified"] for v in versions(s3, bucket)), default=now)
        ages[bucket] = (now - oldest) / timedelta(days=1)
    return ages


def _buckets():
    import boto3

    named = json.loads(os.environ["BUCKETS"])
    return [(boto3.client("s3", region_name=region), bucket) for region, bucket in named.items()]


def purge_handler(event, context):
    return purge(_buckets(), datetime.now(timezone.utc))


def watch_handler(event, context):
    now = datetime.now(timezone.utc)
    for bucket, age in watch(_buckets(), now).items():
        # CloudWatch reads the metric from this line (embedded metric format)
        print(json.dumps({
            "_aws": {"Timestamp": int(now.timestamp() * 1000), "CloudWatchMetrics": [{
                "Namespace": "Family/Backup", "Dimensions": [["Bucket"]],
                "Metrics": [{"Name": "OldestDumpDays"}]}]},
            "Bucket": bucket, "OldestDumpDays": age}))
