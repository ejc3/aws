"""End the copies of Family's keys on time (dolphin-labs docs/family/KEY-COPIES.md, "Ending the copies").

Family promises that a deleted household's key opens nothing 37 days after the asking. The last copy that could hold it is
written on day 7. Each copy is locked for 10 days, and this deletes it by its version on day 11, four times a day. S3's
lifecycle rules give no deadline, so they are the second line. watch.py looks from outside, with its own code.

Two sets are kept longer, each with its parts and the entries that go on from it, until it is 20 days old and never longer. One is the last whole one, when no
new daily set arrives: it is what a restore needs. The other is the last one that somebody has opened, until a newer one was: whether a set can be opened shows only then.
How old each is, S3's own dates say. The record of the opening can only name a set (scripts/family-recovery-key-say.py). With none, or one that is wrong, all ends
as if nobody had opened one.
"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
import re

COPIES, RECORDS = "copies/", "deletions/"
COPY_ENDS = timedelta(days=11)
RECORD_ENDS = timedelta(days=45)
SETS_HAVE_STOPPED = timedelta(days=2)
KEPT_ENDS = timedelta(days=20)
# Nothing outlasts this by its own date either. A part is a little older than its set's manifest, never days.
NOTHING_AFTER = timedelta(days=21)
CLOCKS = timedelta(minutes=1)  # that two of AWS's clocks may be apart
AT_ONCE = 16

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


def opened_sets(ssm, record, now):
    """The names of the sets that were opened, by the record: at most one for each generation. None if the record can't be read just now, which is not the same as none."""
    try:
        said = json.loads(ssm.get_parameter(Name=record)["Parameter"]["Value"])
        at = datetime.strptime(said["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        if said["v"] != 1 or at > now + CLOCKS:
            return set()
        return {name for generation, name in said["sets"].items() if (found := SET.fullmatch(name)) and found[1] == generation}
    except (ValueError, KeyError, TypeError, AttributeError):
        return set()
    except Exception as error:
        if getattr(error, "response", {}).get("Error", {}).get("Code") == "ParameterNotFound":
            return set()
        return None


def sets_to_keep(copies, now, opened):
    """For each generation, the first number and the own random part of what is kept: its newest whole set if that is more than 2 days old, and the
    one that was opened. None that is more than 20 days old. A set is whole when its manifest is there, which is written last."""
    newest, kept = {}, {}
    for name, _, date, marker in copies:
        found = SET.fullmatch(name)
        if found and not marker:
            generation, first, own = found.groups()
            newest[generation] = max(newest.get(generation, (date, first, own)), (date, first, own))
            if name in opened and now - date <= KEPT_ENDS:
                kept.setdefault(generation, set()).add((first, own))
    for generation, (date, first, own) in newest.items():
        if SETS_HAVE_STOPPED < now - date <= KEPT_ENDS:
            kept.setdefault(generation, set()).add((first, own))
    return kept


def is_kept(name, kept):
    if found := ENTRY.fullmatch(name):
        return any(found[2] > first for first, _ in kept.get(found[1], ()))  # numbers of one length compare as text
    if found := PART.fullmatch(name):
        return any(found[2] == own for _, own in kept.get(found[1], ()))
    if found := SET.fullmatch(name):
        return any(found[3] == own for _, own in kept.get(found[1], ()))
    if found := SERVES.fullmatch(name):
        return found[1] in kept
    return False


def newest_serves(copies, staying):
    """The newest object that says a generation serves, for each that keeps a whole set after this run. It holds no key, and
    without it no restore takes the generation, so it goes with the last set, in the same run."""
    whole = {found[1] for copy in copies if not copy[3] and staying(copy) and (found := SET.fullmatch(copy[0]))}
    newest = {}
    for name, version, date, marker in copies:
        found = SERVES.fullmatch(name)
        if found and not marker and found[1] in whole:
            newest[found[1]] = max(newest.get(found[1], (date, version)), (date, version))
    return {version for _, version in newest.values()}


def due(s3, bucket, now, opened):
    copies = list(listed(s3, bucket, COPIES))
    kept = sets_to_keep(copies, now, opened or set())
    # Which set was opened can't be told just now: it may be any of them. So this once each stays for the 20 days, and the run says that it failed.
    ends = KEPT_ENDS if opened is None else COPY_ENDS

    def staying(copy):
        # A marker hides a copy and holds none. A name this doesn't know ends like any other copy.
        name, _, date, marker = copy
        return now - date <= (COPY_ENDS if marker else ends) or not marker and now - date <= NOTHING_AFTER and is_kept(name, kept)

    serving = newest_serves(copies, staying)
    ending = [c for c in copies if not staying(c) and c[1] not in serving]
    ending += [r for r in listed(s3, bucket, RECORDS) if now - r[2] > RECORD_ENDS]
    return ending, kept


def delete(s3, bucket, copy):
    """One version by its id. Not S3's call for many at once: its documentation asks for the right to delete without a version
    too, which nobody has here."""
    name, version, _, _ = copy
    try:
        s3.delete_object(Bucket=bucket, Key=name, VersionId=version)
    except Exception as error:  # one that is refused holds up no other
        return getattr(error, "response", {}).get("Error", {}).get("Code") or type(error).__name__
    return None


def purge(s3, bucket, now, opened=frozenset()):
    ending, kept = due(s3, bucket, now, opened)
    with ThreadPoolExecutor(AT_ONCE) as pool:
        refused = Counter(code for code in pool.map(lambda copy: delete(s3, bucket, copy), ending) if code)
    # An answer is not proof: S3 is asked again what is there.
    asked = {version for _, version, _, _ in ending}
    left = sum(version in asked for prefix in (COPIES, RECORDS) for _, version, _, _ in listed(s3, bucket, prefix)) if ending else 0
    print(json.dumps({"ended": len(ending) - left, "left": left, "refused": refused, "keptGenerations": sorted(kept)}))
    if left or refused:
        raise RuntimeError(f"{left} copies or records past their day are still there; refused: {dict(refused)}")
    if opened is None:
        raise RuntimeError("which set was opened last could not be read, so none younger than 20 days was ended")
    return {"ended": len(ending)}


def handler(event, context):
    import boto3

    now = datetime.now(timezone.utc)
    return purge(boto3.client("s3"), os.environ["BUCKET"], now, opened_sets(boto3.client("ssm"), os.environ["OPENED"], now))
