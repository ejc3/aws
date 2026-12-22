"""Keep Family's manual database snapshots inside the deletion promise.

A release that changes the database script takes a manual snapshot first. RDS never expires one, and
each holds everything people have since deleted, which Family promises is unreadable within 37 days.
So this deletes a pre-deploy snapshot once it is past the rollback window, and fails, which raises the
alarm, for any other manual snapshot kept too long: a person made that one, so a person decides.
"""

from datetime import datetime, timedelta, timezone
import re

INSTANCE = "family-prod"
# The release workflow's own names: its run and attempt. Anything else that starts the same is a person's.
PREDEPLOY = re.compile(r"family-prod-predeploy-[0-9]+-[0-9]+")
# The rollback window, and as far back as the database's own point-in-time recovery goes.
ROLLBACK_WINDOW = timedelta(days=7)
# As long as a nightly dump (modules/family-backup). A deletion runs up to 7 days after it was asked for, so a
# copy this old may hold a row until day 28 of the 37, and a person has nine days to delete it.
LONGEST = timedelta(days=21)


def clean(rds, now):
    # Every manual snapshot in this account, which holds only Family's production: a restored copy of the
    # database goes by another name and holds the same rows.
    pages = rds.get_paginator("describe_db_snapshots").paginate(SnapshotType="manual")
    deleted, problems = [], []
    for snapshot in [snapshot for page in pages for snapshot in page["DBSnapshots"]]:
        name = snapshot["DBSnapshotIdentifier"]
        # Copying a snapshot gives it a new date. The rows in it are as old as the first one.
        created = snapshot.get("SnapshotCreateTime")
        original = snapshot.get("OriginalSnapshotCreateTime")
        if created is None:  # Still being taken.
            continue
        if snapshot["DBInstanceIdentifier"] != INSTANCE:
            problems.append(f"{name} is of {snapshot['DBInstanceIdentifier']}, so nothing says how old its rows are")
            continue
        if original is None:
            problems.append(f"{name} has no original snapshot creation time")
            continue
        # RDS exposes the source ARN on cross-account/region copies. A local copy
        # gets a new creation time but retains its original snapshot's time.
        direct = not snapshot.get("SourceDBSnapshotIdentifier") and created == original
        if PREDEPLOY.fullmatch(name) and now - original > ROLLBACK_WINDOW:
            if not direct:
                problems.append(f"{name} passed the rollback window but RDS metadata cannot verify a direct snapshot")
                continue
            try:
                rds.delete_db_snapshot(DBSnapshotIdentifier=name)
                deleted.append(name)
            except Exception as error:  # The others still go. Said now, with weeks left to put it right.
                problems.append(f"{name} was not deleted ({type(error).__name__})")
        elif now - original > LONGEST:
            problems.append(f"{name} is older than {LONGEST.days} days")
    print(f"Deleted {len(deleted)} pre-deploy snapshots")
    if problems:
        raise RuntimeError("; ".join(sorted(problems)))
    return {"deleted": deleted}


def handler(event, context):
    import boto3

    return clean(boto3.client("rds"), datetime.now(timezone.utc))
