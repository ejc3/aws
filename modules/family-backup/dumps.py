"""End Family's nightly database dumps on time, in both Regions.

Each dump holds everything people have since deleted, which Family promises is unreadable within 37 days
of their asking. S3's lifecycle rules give no deadline, so they are the second line. `purge` deletes each
version by its id once its 21-day lock is over. `watch` is another function, with a role that can only
list, and read the manifests: it counts those past their date. An alarm fires on one overdue dump, whichever of the two saw it, and
another on the watcher's silence. It also says how old the newest finished dump is, so that a night without one is
noticed here, where nothing that is wrong in the production account can hide it. And it compares the newest manifest with
every one that is still kept, so that a second bad night doesn't make the first one normal: a whole copy of an emptied database, or of another one, is a good copy of nothing. A manifest has counts and
no row of anybody's; the dumps themselves are closed to it.
"""

from datetime import datetime, timedelta, timezone
import json
import os

PREFIX = "dumps/"
# The lock's length (modules/dump-bucket), counted from the upload. S3 refuses an earlier deletion.
LOCKED = timedelta(days=21)
# Past its date, with the purge's four runs a day behind it.
OVERDUE = timedelta(days=22)
# An upload that never finished is no version. Lifecycle ends one after a day (modules/dump-bucket), with no deadline.
UNFINISHED = timedelta(days=3)
# From one night to the next a database keeps at least this much of its rows. What it ends by itself is far less than the rest.
KEPT = 0.7
# No household is without these. Others may well be empty one day: a list that was the only one, an undo that has ended.
# An alarm sends a message only when its state changes. So the finding is reported in one look of the four a day and withdrawn in the next: the alarm
# rings every day for as long as it's true. The look is the first one after the nightly dump, which is made at half past three in Los Angeles.
TOLD_AT = range(12, 18)
NEVER_EMPTY = ("households", "members", "logins", "household_people", "household_fences", "household_epochs", "boards")


def versions(s3, bucket, prefix):
    """Every version, current or not. A delete marker holds a name and a time only: lifecycle removes it."""
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=prefix):
        yield from page.get("Versions", [])


def unfinished(s3, bucket):
    """Every upload that was begun and not finished: its parts are kept, though nobody can read them as they are."""
    for page in s3.get_paginator("list_multipart_uploads").paginate(Bucket=bucket):
        yield from page.get("Uploads", [])


def newest(found):
    """When the last finished dump was made, or None. Its manifest is sent last: a dump without one was never finished."""
    current = {v["Key"]: v["LastModified"] for v in found if v["IsLatest"]}
    return max((made for key, made in current.items()
                if key.startswith(PREFIX) and key.endswith(".dump") and f"{key[:-5]}.json" in current), default=None)


def finished(found):
    """The manifests of the finished dumps, the newest upload first."""
    current = {v["Key"]: v["LastModified"] for v in found if v["IsLatest"]}
    names = [key for key in current if key.startswith(PREFIX) and key.endswith(".json") and f"{key[:-5]}.dump" in current]
    return sorted(names, key=lambda key: current[key], reverse=True)


def hollow(new, old):
    """What makes a dump look like one of an emptied database, or of another one, next to an earlier one. Kinds, never values.

    The ledger's number may stay the same, as nothing may have been deleted since, but it never goes back."""
    why = []
    rows, before = new["rows"], old["rows"]
    if sum(rows.values()) < KEPT * sum(before.values()):
        why.append("many rows fewer")
    if rows.get("households", 0) < before.get("households", 0):
        why.append("a household fewer")
    if any(before.get(table) and not rows.get(table) for table in NEVER_EMPTY):
        why.append("a table emptied")
    if set(before) - set(rows):
        why.append("a table fewer")
    now, then = new.get("ledger") or {}, old.get("ledger") or {}
    if now.get("lineage") != then.get("lineage"):
        why.append("another ledger")
    elif now.get("last", 0) < then.get("last", 0):
        why.append("the ledger went back")
    return why


def purge(buckets, now, report=lambda *_: None):
    """`buckets`: (S3 client of its Region, name). One that fails does not keep the others."""
    deleted, problems = 0, []
    for s3, bucket in buckets:
        try:
            due = [v for v in versions(s3, bucket, PREFIX) if now - v["LastModified"] > LOCKED]
        except Exception as error:
            problems.append(f"{bucket} was not listed ({type(error).__name__})")
            continue
        # said before they go: a late purge must not remove the evidence between two of the watcher's looks
        overdue = sum(now - v["LastModified"] >= OVERDUE for v in due)
        if overdue:
            report(bucket, "OverdueDumps", overdue)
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


def watch(buckets, now, report, accepted=None):
    """Reports of each bucket what is past its date, the age of the newest finished dump, and that it looked. Of the first bucket, which
    the other is a copy of, also whether the newest dump looks like one of an emptied database, next to each that was uploaded
    since `accepted`: until a person says that the new level is right, or the last good dump has ended."""
    problems = []
    for place, (s3, bucket) in enumerate(buckets):
        try:
            # the whole bucket: a copy put anywhere else in it is one that nothing deletes
            found = list(versions(s3, bucket, ""))
            overdue = sum(now - v["LastModified"] >= OVERDUE for v in found)
            overdue += sum(now - upload["Initiated"] >= UNFINISHED for upload in unfinished(s3, bucket))
        except Exception as error:  # the other bucket is still reported
            problems.append(f"{bucket} was not listed ({type(error).__name__})")
            continue
        report(bucket, "OverdueDumps", overdue)
        made = newest(found)
        if made:  # with none there is nothing to say, and the alarm takes silence for a missing dump
            report(bucket, "NewestDumpHours", round((now - made).total_seconds() / 3600, 1))
        names = finished([v for v in found if accepted is None or v["LastModified"] >= accepted])
        if place == 0 and (len(names) > 1 or accepted is not None and accepted > now):
            try:
                if accepted is not None and accepted > now:  # it would leave nothing to compare, and nobody would know
                    raise ValueError("the accepted time is in the future")
                new, *old = (json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read()) for key in names)
                why = sorted({kind for one in old for kind in hollow(new, one)})
            except Exception as error:  # what can't be compared is no good copy either
                why = [f"not compared ({type(error).__name__})"]
            if why:
                print(f"The newest dump: {', '.join(why)}")
            report(bucket, "HollowDump", len(why) if now.hour in TOLD_AT else 0)
        report(bucket, "Looked", 1)
    if problems:
        raise RuntimeError("; ".join(sorted(problems)))


def _buckets():
    import boto3

    named = json.loads(os.environ["BUCKETS"])
    return [(boto3.client("s3", region_name=region), bucket) for region, bucket in named]


def _report(now):
    """CloudWatch reads the metric from the printed line (embedded metric format)."""
    def report(bucket, name, value):
        print(json.dumps({
            "_aws": {"Timestamp": int(now.timestamp() * 1000), "CloudWatchMetrics": [{
                "Namespace": "Family/Backup", "Dimensions": [["Bucket"]], "Metrics": [{"Name": name}]}]},
            "Bucket": bucket, name: value}))
    return report


def purge_handler(event, context):
    now = datetime.now(timezone.utc)
    return purge(_buckets(), now, _report(now))


def watch_handler(event, context):
    now = datetime.now(timezone.utc)
    accepted = os.environ.get("ACCEPTED_FROM")
    watch(_buckets(), now, _report(now), datetime.fromisoformat(accepted.replace("Z", "+00:00")) if accepted else None)
