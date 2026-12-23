"""End the copies of Family's keys on time (dolphin-labs docs/family/KEY-COPIES.md, "Ending the copies").

Family promises that a deleted household's key opens nothing 37 days after the asking. The last copy that could hold it is
written on day 7. Each copy is locked for 10 days, and this deletes it by its version on day 11, four times a day. S3's
lifecycle rules give no deadline, so they are the second line. watch.py looks from outside, with its own code.

One exception: when no new daily set arrives, the last whole one is what a restore needs. It is kept, with its parts and
the entries that go on from it, until it is 20 days old. That is read from names and S3's own dates alone.
"""

from datetime import datetime, timedelta, timezone
import json
import os
import re

COPIES, RECORDS = "copies/", "deletions/"
COPY_ENDS = timedelta(days=11)
RECORD_ENDS = timedelta(days=45)
SETS_HAVE_STOPPED = timedelta(days=2)
KEPT_ENDS = timedelta(days=20)
BATCH = 1000  # the most that one request deletes

HEX, NUMBER = "[0-9a-f]{32}", "[0-9]{12}"
ENTRY = re.compile(rf"copies/(g[0-9]{{6}})/entry/{NUMBER}-({NUMBER})-{HEX}")
PART = re.compile(rf"copies/(g[0-9]{{6}})/part/{NUMBER}-({HEX})/[0-9]{{4}}-{HEX}")
SET = re.compile(rf"copies/(g[0-9]{{6}})/set/({NUMBER})-{NUMBER}-({HEX})")
SERVES = re.compile(rf"copies/(g[0-9]{{6}})/serves/{HEX}")


def listed(s3, bucket, prefix):
    """Every version and every delete marker under a prefix, as (name, version, date, whether it is a marker)."""
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=prefix):
        for kind in ("Versions", "DeleteMarkers"):
            for v in page.get(kind, []):
                yield v["Key"], v["VersionId"], v["LastModified"], kind == "DeleteMarkers"


def sets_to_keep(copies, now):
    """For each generation whose newest whole set is more than 2 and at most 20 days old: that set's first number and its
    own random part. A set is whole when its manifest is there, which is written last. The drill will be able to name a set
    here too, by its manifest, once there is a drill."""
    newest = {}
    for name, _, date, marker in copies:
        found = SET.fullmatch(name)
        if found and not marker:
            generation, first, own = found.groups()
            newest[generation] = max(newest.get(generation, (date, first, own)), (date, first, own))
    return {g: (first, own) for g, (date, first, own) in newest.items() if SETS_HAVE_STOPPED < now - date <= KEPT_ENDS}


def is_kept(name, kept):
    if found := ENTRY.fullmatch(name):
        return found[1] in kept and found[2] > kept[found[1]][0]  # numbers of one length compare as text
    if found := PART.fullmatch(name):
        return found[1] in kept and found[2] == kept[found[1]][1]
    if found := SET.fullmatch(name):
        return found[1] in kept and found[3] == kept[found[1]][1]
    if found := SERVES.fullmatch(name):
        return found[1] in kept
    return False


def due(s3, bucket, now):
    copies = list(listed(s3, bucket, COPIES))
    kept = sets_to_keep(copies, now)
    # A marker hides a copy and holds none. A name this doesn't know ends like any other copy.
    ending = [c for c in copies if now - c[2] > COPY_ENDS and (c[3] or not is_kept(c[0], kept))]
    ending += [r for r in listed(s3, bucket, RECORDS) if now - r[2] > RECORD_ENDS]
    return ending, kept


def purge(s3, bucket, now):
    ending, kept = due(s3, bucket, now)
    refused = {}
    for start in range(0, len(ending), BATCH):
        answer = s3.delete_objects(Bucket=bucket, Delete={
            "Quiet": True, "Objects": [{"Key": name, "VersionId": version} for name, version, _, _ in ending[start:start + BATCH]]})
        for error in answer.get("Errors", []):
            refused[error.get("Code", "unknown")] = refused.get(error.get("Code", "unknown"), 0) + 1
    # An answer is not proof: S3 is asked again what is there.
    left = len(due(s3, bucket, now)[0]) if ending else 0
    print(json.dumps({"ended": len(ending) - left, "left": left, "refused": refused, "keptGenerations": sorted(kept)}))
    if left or refused:
        raise RuntimeError(f"{left} copies or records past their day are still there; refused: {refused}")
    return {"ended": len(ending)}


def handler(event, context):
    import boto3

    return purge(boto3.client("s3"), os.environ["BUCKET"], datetime.now(timezone.utc))
