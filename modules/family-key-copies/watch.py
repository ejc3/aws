"""Look whether the copies of Family's keys end on time, apart from purge.py: other code, another role that can delete
nothing, and beside its own listing S3's inventory, which S3 makes by itself (dolphin-labs docs/family/KEY-COPIES.md).

Every hour it reports to CloudWatch how many copies are past their day, how many deletions are late, how old the newest whole
set is, and how many of its own small objects S3's lifecycle rules should have ended. When it can't be sure of what it sees
it fails, and its silence is an alarm of its own.
"""

import csv
from datetime import datetime, timedelta, timezone
import gzip
import io
import json
import os
from urllib.parse import unquote_plus

DAY = timedelta(days=1)
COPY_OVERDUE = 13 * DAY
RECORD_OVERDUE = 47 * DAY
STOPPED = 2 * DAY
# how long the purge keeps a last set. overdue() gives it a day more, since it comes four times a day.
KEPT_UNTIL = 20 * DAY
DELETION_LATE = timedelta(hours=1)
# S3 counts lifecycle days from the next midnight, twice here (the object, then the version behind its marker): a rule of 21 days
# that works ends a version between day 22 and day 24.
LIFECYCLE_LATE = 26 * DAY
LOCKED = 10 * DAY
INVENTORY_OLD = 3 * DAY


class CannotTell(Exception):
    """What is seen doesn't fit together, so nothing is reported as well."""


def when(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def listing(s3, bucket):
    """The whole bucket: a copy put anywhere else in it is one that nothing ends."""
    found, more = [], {}
    while more is not None:
        page = s3.list_object_versions(Bucket=bucket, **more)
        found += [(v["Key"], v["VersionId"], v["LastModified"], False) for v in page.get("Versions", [])]
        found += [(v["Key"], v["VersionId"], v["LastModified"], True) for v in page.get("DeleteMarkers", [])]
        more = {"KeyMarker": page["NextKeyMarker"], "VersionIdMarker": page["NextVersionIdMarker"]} if page.get("IsTruncated") else None
    return found


def newest_sets(objects, at):
    """Each generation's newest manifest at a moment: its date, its set's first number, its set's own part."""
    sets = {}
    for name, _, date, marker in objects:
        parts = name.split("/")
        if not marker and date <= at and len(parts) == 4 and parts[0] == "copies" and parts[2] == "set":
            first, _, own = parts[3].split("-")
            if parts[1] not in sets or date > sets[parts[1]][0]:
                sets[parts[1]] = (date, first, own)
    return sets


def kept_on_purpose(name, sets, at):
    parts = name.split("/")
    if parts[0] != "copies" or len(parts) < 4 or parts[1] not in sets:
        return False
    date, first, own = sets[parts[1]]
    if not STOPPED < at - date <= KEPT_UNTIL:
        return False
    if parts[2] == "entry":
        return parts[3].split("-")[1] > first
    return parts[2] == "serves" or (parts[2] == "part" and parts[3].endswith("-" + own)) or (parts[2] == "set" and parts[3].endswith("-" + own))


def overdue(objects, now):
    """How many versions and markers should be gone. A new set lets go of an old one, and the purge then has a day for it."""
    reasons = [(newest_sets(objects, at), at) for at in (now, now - DAY)]
    count = 0
    for name, _, date, marker in objects:
        if name.startswith("canary/"):
            continue
        age = now - date
        if name.startswith("deletions/"):
            count += age >= RECORD_OVERDUE
        elif age >= COPY_OVERDUE:
            count += marker or not any(kept_on_purpose(name, sets, at) for sets, at in reasons)
    return count


def late_deletions(objects, now):
    """Deletions asked for that are more than an hour past due and neither cancelled nor done, from the records' names."""
    asked, ended = set(), set()
    for name, _, _, marker in objects:
        if marker or not name.startswith("deletions/"):
            continue
        try:
            _, due, state, target, _ = name.split("/")
            moment = datetime.strptime(due, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            raise CannotTell("a deletion record has a name this doesn't know") from None
        if state not in ("asked", "cancelled", "done"):
            raise CannotTell("a deletion record has a state this doesn't know")
        (asked if state == "asked" else ended).add((moment, target))
    return sum(now - moment > DELETION_LATE for moment, _ in asked - ended)


def inventory(s3, bucket, source, now):
    """The newest list that S3 made of the copies' bucket, and when."""
    prefix, tokens, newest = f"{source}/all/", {}, None
    while tokens is not None:
        page = s3.list_objects_v2(Bucket=bucket, Prefix=prefix, **tokens)
        for item in page.get("Contents", []):
            if item["Key"].endswith("/manifest.json") and (newest is None or item["Key"] > newest):
                newest = item["Key"]
        tokens = {"ContinuationToken": page["NextContinuationToken"]} if page.get("IsTruncated") else None
    if newest is None:
        raise CannotTell("S3 has made no inventory of the copies yet")
    manifest = json.loads(s3.get_object(Bucket=bucket, Key=newest)["Body"].read())
    made = datetime.fromtimestamp(int(manifest["creationTimestamp"]) / 1000, timezone.utc)
    if now - made > INVENTORY_OLD:
        raise CannotTell("S3's newest inventory of the copies is more than 3 days old")
    columns = [c.strip() for c in manifest["fileSchema"].split(",")]
    objects = []
    for part in manifest["files"]:
        body = gzip.decompress(s3.get_object(Bucket=bucket, Key=part["key"])["Body"].read()).decode()
        for row in csv.reader(io.StringIO(body)):
            r = dict(zip(columns, row, strict=True))
            objects.append((unquote_plus(r["Key"]), r["VersionId"], when(r["LastModifiedDate"]), r["IsDeleteMarker"] == "true"))
    return objects, made


def watch(s3, bucket, inventory_bucket, now):
    seen = listing(s3, bucket)
    counted, made = inventory(s3, inventory_bucket, bucket, now)
    # Nobody can delete a locked version. One that S3 counted and this didn't see means that this doesn't see everything.
    ids = {version for _, version, _, _ in seen}
    if any(not marker and now - date < LOCKED and version not in ids for _, version, date, marker in counted):
        raise CannotTell("S3's inventory has a locked copy that this listing lacks")
    sets = [date for date, _, _ in newest_sets(seen, now).values()]
    return {
        # either listing is enough, each judged at its own moment
        "OverdueCopies": max(overdue(seen, now), overdue(counted, made)),
        "LateDeletions": late_deletions(seen, now),
        "LifecycleLate": sum(name.startswith("canary/") and now - date >= LIFECYCLE_LATE for name, _, date, _ in seen),
        # no set at all is as bad as an old one
        "NewestSetHours": min(((now - date) / timedelta(hours=1) for date in sets), default=9999),
    }


def leave_todays_object(s3, bucket, now):
    """A small object a day that the purge leaves, so that it can be seen whether S3's own rules end one."""
    try:
        s3.put_object(Bucket=bucket, Key=f"canary/{now:%Y%m%d}", Body=b"", IfNoneMatch="*", ChecksumAlgorithm="SHA256")
    except Exception as error:
        if getattr(error, "response", {}).get("Error", {}).get("Code") != "PreconditionFailed":  # today's is there
            raise


def report(name, now, numbers):
    """CloudWatch reads the metrics from the printed line (embedded metric format)."""
    print(json.dumps({
        "_aws": {"Timestamp": int(now.timestamp() * 1000), "CloudWatchMetrics": [{
            "Namespace": "Family/CopiesWatch", "Dimensions": [["Environment"]], "Metrics": [{"Name": n} for n in numbers]}]},
        "Environment": name, **numbers}))


def handler(event, context):
    import boto3

    s3, now, bucket = boto3.client("s3"), datetime.now(timezone.utc), os.environ["BUCKET"]
    leave_todays_object(s3, bucket, now)
    report(os.environ["ENVIRONMENT"], now, watch(s3, bucket, os.environ["INVENTORY_BUCKET"], now))
