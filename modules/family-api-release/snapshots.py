"""End Family's manual database snapshots inside the deletion promises.

A release that changes the database script takes a manual snapshot first, and a person may take one for a
change in progress. RDS never expires either, and each holds everything people have since deleted. Family
promises that is unreadable within 37 days, and a connected calendar's events within 14. So every one is
deleted at 7 days. A late copy inherits the original deadline, even with less notice.

RDS has no deletion protection for a snapshot. The way to hold one, for a real incident, is the tag HOLD on
it with the reason as its value. An alarm says so in every run. A snapshot of production with a known original
date may be held for 28 days. Other snapshots can contain older restored rows. Holding one beyond normal expiry,
or holding a known production snapshot past day 28, needs the owner's explicit end date in OWNER_UNTIL.
"""

from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import re

# Family's database, or after a restore the instance made from it (family-prod-r<YYYYMMDD>-<HHMM>); never a practice copy.
INSTANCE = re.compile(r"family-prod(-r[0-9]{8}-[0-9]{4})?")
# The release workflow's own names: its run and attempt. Anything else that starts the same is a person's.
PREDEPLOY = re.compile(r"family-prod-predeploy-[0-9]+-[0-9]+")
# The rollback window, and as far back as the database's own point-in-time recovery goes. A deletion runs up to
# 7 days after it was asked for, so a snapshot taken just before it is gone on day 14.
LONGEST = timedelta(days=7)
# How often this runs (snapshots.tf). It acts in the last run before a limit and not in the first after it.
EACH_RUN = timedelta(hours=12)
# How far a run may be from its time, early or late. So two runs may be twice this nearer or further apart, and every
# limit below is met that much sooner.
UNEVEN = timedelta(hours=1)
# As its fifth day begins: a full run more than two days before the end.
NOTICE_AT = timedelta(days=4) - 2 * UNEVEN
# Each notice is given again in the next run. Two in one minute (a run that failed and was tried again) are one message
# to the alarm, so the second would go unheard.
REPEAT_AFTER = EACH_RUN - 2 * UNEVEN
# The least notice anyone has, when this comes late.
LEAST_NOTICE = timedelta(days=2)
# A held one taken just before a deletion is gone on day 35 of the 37.
HOLD_ENDS = timedelta(days=28)
NOTICE, HOLD, OWNER_UNTIL = "family-snapshot-notice", "family-snapshot-hold", "family-snapshot-owner-until"
CHECKED_HOLD, CHECKED_UNTIL = "family-snapshot-checked-hold", "family-snapshot-checked-until"


def held(tags, age, now, known_origin):
    """Whether a hold keeps it now. A hold gives its reason. Raises ValueError for an owner's date that is none."""
    if not tags.get(HOLD, "").strip():
        return False
    if OWNER_UNTIL in tags:
        # the whole of the day the owner named
        return now.date() <= date.fromisoformat(tags[OWNER_UNTIL].strip())
    return known_origin and age < HOLD_ENDS


def mark(name, now):
    """The notice's tag. A name can be 255 characters and a tag's value 256, so it has the name's hash."""
    return {"Key": NOTICE, "Value": f"{now.isoformat()} {sha256(name.encode()).hexdigest()}"}


def checked_tag(key, value):
    # RDS accepts a key-only tag for an absent value; a supplied value must have at least one character.
    return {"Key": key, "Value": value} if value else {"Key": key}


def noticed(tags, name, taken, now):
    """When this gave notice of this very snapshot, or None. Copying one can copy its tags, and a time that
    cannot be is no notice either."""
    when, _, whose = tags.get(NOTICE, "").removesuffix(" repeated").partition(" ")
    try:
        at = datetime.fromisoformat(when)
    except ValueError:
        return None
    return at if whose == sha256(name.encode()).hexdigest() and at.tzinfo and taken <= at <= now else None


def clean(rds, now, report=lambda *_: None):
    # Every manual snapshot in this account and Region: a restored copy of the database goes by another
    # name and holds the same rows.
    pages = rds.get_paginator("describe_db_snapshots").paginate(SnapshotType="manual")
    deleted, problems, count = [], [], {"SnapshotsHeld": 0, "SnapshotsUnknown": 0}
    for snapshot in [snapshot for page in pages for snapshot in page["DBSnapshots"]]:
        name = snapshot["DBSnapshotIdentifier"]
        # Copying a snapshot gives it a new date. The rows in it are as old as the first one.
        created = snapshot.get("SnapshotCreateTime")
        original = snapshot.get("OriginalSnapshotCreateTime")
        if created is None:
            if snapshot.get("Status") == "available":
                count["SnapshotsUnknown"] += 1
                problems.append(f"{name} has no creation time; inspect its source before deciding its deadline")
            continue
        if original is None and snapshot.get("SourceDBSnapshotIdentifier"):
            count["SnapshotsUnknown"] += 1
            problems.append(f"{name} is a copy with no original time; verify its source deadline immediately")
            continue
        if original is not None and original > created:
            count["SnapshotsUnknown"] += 1
            problems.append(f"{name} has an original time later than its creation; verify its source deadline immediately")
            continue
        ours = INSTANCE.fullmatch(snapshot["DBInstanceIdentifier"]) is not None and original is not None
        if not ours:
            print(f"{name} is of {snapshot['DBInstanceIdentifier']}, first taken {original}: nothing says how old its rows are")
            count["SnapshotsUnknown"] += 1
        age = now - (original or created)
        # RDS exposes the source ARN on cross-account/region copies. A local copy
        # gets a new creation time but retains its original snapshot's time.
        direct = not snapshot.get("SourceDBSnapshotIdentifier") and created == original
        copy_with_deadline = original is not None and not direct
        try:
            tag_list = snapshot.get("TagList")
            if tag_list is None:
                tag_list = rds.list_tags_for_resource(ResourceName=snapshot["DBSnapshotArn"])["TagList"]
            tags = {tag["Key"]: tag.get("Value") or "" for tag in tag_list}
            notice = noticed(tags, name, created, now)
            release = ours and direct and PREDEPLOY.fullmatch(name)
            if notice and not tags[NOTICE].endswith(" repeated"):
                report("SnapshotsGivenNotice", 1)
                if now - notice >= REPEAT_AFTER:
                    rds.add_tags_to_resource(ResourceName=snapshot["DBSnapshotArn"],
                                             Tags=[{"Key": NOTICE, "Value": tags[NOTICE] + " repeated"}])
            if not release and notice is None and age >= NOTICE_AT:
                # a held one too, so that the end of its hold is no surprise and needs no more days
                # Said first, and marked as said after: a run that ends between the two says it again.
                required = f"{HOLD} with a reason" if ours else f"{HOLD} with a reason and {OWNER_UNTIL} with the owner's end date"
                print(f"{name} will be deleted when it is {LONGEST.days} days old unless it has {required}")
                report("SnapshotsGivenNotice", 1)
                rds.add_tags_to_resource(ResourceName=snapshot["DBSnapshotArn"], Tags=[mark(name, now)])
                notice = now
            if held(tags, age, now, ours):
                count["SnapshotsHeld"] += 1
                continue
            end = age >= LONGEST - EACH_RUN - 2 * UNEVEN and (release or copy_with_deadline or now - notice >= LEAST_NOTICE)
            if end:
                # RDS checks the live hold tags against this decision when authorizing the deletion.
                rds.add_tags_to_resource(ResourceName=snapshot["DBSnapshotArn"], Tags=[
                    checked_tag(CHECKED_HOLD, tags.get(HOLD)),
                    checked_tag(CHECKED_UNTIL, tags.get(OWNER_UNTIL, "absent")),
                ])
                rds.delete_db_snapshot(DBSnapshotIdentifier=name)
                deleted.append(name)
        except Exception as error:  # The others still go. Said now, with days left to put it right.
            problems.append(f"{name} was not deleted, held or given notice ({type(error).__name__})")
    print(f"Deleted {len(deleted)} snapshots")
    # in both of the day's runs, so that one that keeps failing hides nothing that the other sees
    for name, number in count.items():
        report(name, number)
    if problems:
        raise RuntimeError("; ".join(sorted(problems)))
    return {"deleted": deleted}


def handler(event, context):
    import boto3

    now = datetime.now(timezone.utc)

    def report(name, value):
        # CloudWatch reads the metric from the printed line (embedded metric format)
        print(json.dumps({
            "_aws": {"Timestamp": int(now.timestamp() * 1000), "CloudWatchMetrics": [{
                "Namespace": "Family/Snapshots", "Dimensions": [[]], "Metrics": [{"Name": name}]}]},
            name: value}), flush=True)

    return clean(boto3.client("rds"), now, report)
