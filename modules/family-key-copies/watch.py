"""Look whether the copies of Family's keys end on time, apart from purge.py: other code, another role that can delete
nothing, and beside its own listing S3's inventory, which S3 makes by itself (dolphin-labs docs/family/KEY-COPIES.md).

Every hour it reports to CloudWatch how many copies are past their day, how many deletions are late, how old the newest whole
set is, and how many of its own small objects S3's lifecycle rules should have ended. It says what it can tell first. If anything
didn't fit together, it then fails, which is an alarm of its own, so one odd name hides nothing else.
"""

import csv
from datetime import datetime, timedelta, timezone
import gzip
import io
import json
import os
import re
from urllib.parse import unquote_plus

DAY = timedelta(days=1)
COPY_OVERDUE = 13 * DAY
RECORD_OVERDUE = 47 * DAY
STOPPED = 2 * DAY
# how long the purge keeps a last set. overdue() gives it a day more, since it comes four times a day.
KEPT_UNTIL = 20 * DAY
# and nothing, by its own date, for longer than this
AT_MOST = 21 * DAY
DELETION_LATE = timedelta(hours=1)
# S3 counts lifecycle days to the next midnight, twice here (the object, then the version behind its marker), and comes some
# time after: a rule of 21 days that works ends a version when it is 23 to 24 days old, or somewhat older.
LIFECYCLE_LATE = 28 * DAY
# the purge comes four times a day, so one that a newer opening let go of may stay that long
LET_GO = DAY
LOCKED = 10 * DAY
INVENTORY_OLD = 3 * DAY


KNOWN = re.compile(r"copies/g\d{6}/(entry/\d{12}-\d{12}-|part/\d{12}-[0-9a-f]{32}/\d{4}-|set/\d{12}-\d{12}-|serves/)[0-9a-f]{32}"
                   r"|deletions/(?P<due>\d{8}T\d{6}Z)/(asked|cancelled|done)/[^/]+/[0-9a-f]{32}|canary/\d{8}", re.ASCII)


class CannotTell(Exception):
    """What is seen doesn't fit together."""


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


def due_time(text):
    return datetime.strptime(text, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)


def is_known(name):
    found = KNOWN.fullmatch(name)
    try:
        return bool(found) and (not found["due"] or bool(due_time(found["due"])))
    except ValueError:  # the thirteenth month
        return False


def known(objects):
    return [o for o in objects if is_known(o[0])]


def newest_sets(objects, at):
    """Each generation's newest manifest at a moment: its date, its set's first number, its set's own part."""
    sets = {}
    for name, _, date, marker in objects:
        parts = name.split("/")
        if not marker and date <= at and parts[0] == "copies" and parts[2] == "set":
            first, _, own = parts[3].split("-")
            if parts[1] not in sets or date > sets[parts[1]][0]:
                sets[parts[1]] = (date, first, own)
    return sets


def named_sets(ssm, record, now):
    """The sets that somebody opened, by the record of it, each with when a newer one took its place, or None: at most one of each generation that
    still stands. And those that were let go of since: S3's list may be some days old, and then it's judged by what stood when it was made."""
    try:
        said = json.loads(ssm.get_parameter(Name=record)["Parameter"]["Value"])
        if said["v"] != 1 or due_time(re.sub("[-:]", "", said["at"])) > now + timedelta(minutes=1):
            return []
        named = [(name, None) for generation, name in said["sets"].items() if is_known(name) and name.split("/")[1:3] == [generation, "set"]]
        gone = [(name, due_time(re.sub("[-:]", "", at))) for name, at in said["before"] if is_known(name)]
        return named + [(name, at) for name, at in gone if timedelta(0) <= now - at <= LET_GO + INVENTORY_OLD]
    except (ValueError, KeyError, TypeError, AttributeError):
        return []
    except Exception as error:
        if getattr(error, "response", {}).get("Error", {}).get("Code") == "ParameterNotFound":
            return []
        raise CannotTell(f"which set was opened last could not be read ({type(error).__name__})")


def in_force(names, at):
    """The opened sets that the purge still kept at a moment: for a day longer than they stood, which is its time to end them."""
    return {name for name, gone in names if gone is None or at - gone <= LET_GO}


def opened_ones(objects, names):
    """Of those the ones that are there: generation, date, first number, own part."""
    return [(name.split("/")[1], date, *(name.split("/")[3].split("-")[i] for i in (0, 2))) for name, _, date, marker in objects
            if not marker and name in names and name.startswith("copies/") and name.split("/")[2] == "set" and is_known(name)]


def still_serving(objects):
    """The purge leaves the newest `serves` of a generation as long as that has a whole set: it holds no key."""
    sets, newest = newest_sets(objects, max((o[2] for o in objects), default=None)), {}
    for name, version, date, marker in objects:
        parts = name.split("/")
        if not marker and parts[0] == "copies" and parts[2] == "serves" and parts[1] in sets and date >= newest.get(parts[1], (date,))[0]:
            newest[parts[1]] = (date, version)
    return {version for _, version in newest.values()}


def kept_on_purpose(name, own_date, sets, at, opened=()):
    parts = name.split("/")
    if not is_known(name) or parts[0] != "copies" or at - own_date > AT_MOST:
        return False
    reasons = [(first, own) for generation, date, first, own in opened if generation == parts[1] and at - date <= KEPT_UNTIL]
    if parts[1] in sets and STOPPED < at - sets[parts[1]][0] <= KEPT_UNTIL:
        reasons.append(sets[parts[1]][1:])
    return any(goes_on_from(parts, first, own) for first, own in reasons)


def goes_on_from(parts, first, own):
    if parts[2] == "entry":
        return parts[3].split("-")[1] > first
    return parts[2] == "serves" or (parts[2] == "part" and parts[3].endswith("-" + own)) or (parts[2] == "set" and parts[3].endswith("-" + own))


def overdue(objects, now, names=()):
    """How many versions and markers should be gone. A new set lets go of an old one, and the purge then has a day for it."""
    reasons = [(newest_sets(known(objects), at), at) for at in (now, now - DAY)]
    serving, opened, count = still_serving(known(objects)), opened_ones(objects, in_force(names, now)), 0
    for name, version, date, marker in objects:
        if name.startswith("canary/") or version in serving:
            continue
        age = now - date
        if name.startswith("deletions/"):
            count += age >= RECORD_OVERDUE
        elif age >= COPY_OVERDUE:
            count += marker or not any(kept_on_purpose(name, date, sets, at, opened) for sets, at in reasons)
    return count


def late_deletions(objects, now):
    """Deletions asked for that are more than an hour past due and neither cancelled nor done, from the records' names."""
    asked, ended = set(), set()
    for name, _, _, marker in objects:
        if name.startswith("deletions/") and not marker:
            _, due, state, target, _ = name.split("/")
            (asked if state == "asked" else ended).add((due, target))
    return sum(now - due_time(due) > DELETION_LATE for due, _ in asked - ended)


def restorable_hours(objects, now):
    """How long ago a generation last had both: a whole set, and the object that says it serves, which the service writes again
    after every set. A restore that was given up leaves a set and no such object, and that quiets nothing. None is as bad as old."""
    newest = {}
    for name, _, date, marker in objects:
        parts = name.split("/")
        if not marker and parts[0] == "copies" and parts[2] in ("set", "serves"):
            kinds = newest.setdefault(parts[1], {})
            kinds[parts[2]] = max(kinds.get(parts[2], date), date)
    return min(((now - min(kinds.values())) / timedelta(hours=1) for kinds in newest.values() if len(kinds) == 2), default=9999)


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
            objects.append((unquote_plus(r["Key"]), r["VersionId"], when(r["LastModifiedDate"]), r["IsDeleteMarker"].lower() == "true"))
    return objects, made


def compare(seen, s3, bucket, inventory_bucket, now, names=()):
    """How many copies are overdue by S3's own list, once it is sure that this listing lacks nothing."""
    counted, made = inventory(s3, inventory_bucket, bucket, now)
    # Nobody can delete a locked version. One that S3 counted and this didn't see means that this doesn't see everything.
    ids = {version for _, version, _, _ in seen}
    if any(not marker and now - date < LOCKED and version not in ids for _, version, date, marker in counted):
        raise CannotTell("S3's inventory has a locked copy that this listing lacks")
    return overdue(counted, made, names)


def watch(s3, bucket, inventory_bucket, now, read=lambda: ()):
    """What it can tell, and what it can't. read: gives the names of the sets that were opened."""
    seen, problems, counted, names = listing(s3, bucket), [], 0, ()
    try:
        names = read()
    except CannotTell as error:
        problems.append(str(error))
    clear = known(seen)
    if len(clear) < len(seen):
        problems.append(f"{len(seen) - len(clear)} objects have a name this doesn't know")
    try:
        counted = compare(seen, s3, bucket, inventory_bucket, now, names)
    except Exception as error:
        problems.append(str(error) if isinstance(error, CannotTell) else f"S3's inventory could not be read ({type(error).__name__})")
    return {
        "OverdueCopies": max(overdue(seen, now, names), counted),  # either list is enough, each judged at its own moment
        "LateDeletions": late_deletions(clear, now),
        "LifecycleLate": sum(name.startswith("canary/") and now - date >= LIFECYCLE_LATE for name, _, date, _ in seen),
        "NewestSetHours": restorable_hours(clear, now),
    }, problems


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
    numbers, problems = watch(s3, bucket, os.environ["INVENTORY_BUCKET"], now, lambda: named_sets(boto3.client("ssm"), os.environ["OPENED"], now))
    report(os.environ["ENVIRONMENT"], now, numbers)
    leave_todays_object(s3, bucket, now)
    if problems:
        raise CannotTell("; ".join(problems))
