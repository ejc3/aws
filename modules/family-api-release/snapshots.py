"""Keep Family's manual database snapshots inside the deletion promise.

A release that changes the database script takes a manual snapshot first. RDS never expires one, and
each holds everything people have since deleted, which Family promises is unreadable within 37 days.
So this deletes a pre-deploy snapshot once it is past the rollback window, and fails, which raises the
alarm, for any other manual snapshot kept too long: a person made that one, so a person decides.
"""

from datetime import datetime, timedelta, timezone

INSTANCE = "family-prod"
PREFIX = "family-prod-predeploy-"
# The rollback window, and as far back as the database's own point-in-time recovery goes.
ROLLBACK_WINDOW = timedelta(days=7)
# A deletion runs up to 7 days after it was asked for, so a copy may live 30 days more. Two in hand.
LONGEST = timedelta(days=28)


def clean(rds, now):
    pages = rds.get_paginator("describe_db_snapshots").paginate(DBInstanceIdentifier=INSTANCE, SnapshotType="manual")
    deleted, overdue = [], []
    for snapshot in [snapshot for page in pages for snapshot in page["DBSnapshots"]]:
        name = snapshot["DBSnapshotIdentifier"]
        made = snapshot.get("SnapshotCreateTime")
        if made is None:  # Still being taken.
            continue
        if name.startswith(PREFIX) and now - made > ROLLBACK_WINDOW:
            try:
                rds.delete_db_snapshot(DBSnapshotIdentifier=name)
                deleted.append(name)
                continue
            except Exception as error:  # Try the others; the age check below decides whether this one matters yet.
                print(f"{name} was not deleted: {type(error).__name__}")
        if now - made > LONGEST:
            overdue.append(name)
    print(f"Deleted {len(deleted)} pre-deploy snapshots")
    if overdue:
        raise RuntimeError(f"Manual snapshots older than {LONGEST.days} days: {', '.join(sorted(overdue))}")
    return {"deleted": deleted}


def handler(event, context):
    import boto3

    return clean(boto3.client("rds"), datetime.now(timezone.utc))
