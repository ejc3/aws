#!/usr/bin/env python3
"""Whether the copies of Family's keys are whole and have the last change. It opens nothing: it goes by the names in the bucket and by the service's line of the last minute.

  python3 scripts/family-copies-look.py family-prod
      Prints how old the newest whole set is, and the number of the last change that is in the copies. NOTE THAT NUMBER, then change something in a made-up household.
  python3 scripts/family-copies-look.py family-prod --after <that number>
      Some minutes later: the same, and that a later change has arrived.

GOOD: the newest whole set is less than a day old, its generation serves, the service's line is at most 5 minutes old and says that nothing waits, and the entry with the last number is in the bucket.
Anything else is NOT GOOD and ends with 1. That a copy can be opened as well is shown by opening one (README.md, "Family recovery key").

On an administration machine. It takes the role this repository applies with in the account of the copies, given with --role, and only lists and reads the line.
"""
import argparse
from datetime import datetime, timedelta, timezone
import json
import re
import sys

REGION = "us-west-1"
NAME = re.compile(r"copies/(g\d{6})/(?:(entry|set)/(\d{12})-(\d{12})-[0-9a-f]{32}|serves/[0-9a-f]{32})", re.ASCII)
DAY, LATE = timedelta(days=1), timedelta(minutes=5)


class NotGood(Exception):
    pass


def listed(s3, bucket):
    more = {}
    while True:
        page = s3.list_object_versions(Bucket=bucket, Prefix="copies/", **more)
        for one in page.get("Versions") or []:
            found = NAME.fullmatch(one["Key"])
            if found:
                yield found, one["LastModified"]
        if not page.get("IsTruncated"):
            return
        more = {"KeyMarker": page["NextKeyMarker"], "VersionIdMarker": page["NextVersionIdMarker"]}


def last_line(logs, group, now):
    """The newest line of the last minutes, by the time at which CloudWatch took it in."""
    lines, more = [], {}
    while True:
        page = logs.filter_log_events(logGroupName=group, startTime=int((now - 6 * LATE).timestamp() * 1000), **more)
        lines += page["events"]
        if not page.get("nextToken"):
            break
        more = {"nextToken": page["nextToken"]}
    if not lines:
        raise NotGood("the service has written no line in the last 30 minutes")
    newest = max(lines, key=lambda one: one["ingestionTime"])
    if now - datetime.fromtimestamp(newest["ingestionTime"] / 1000, timezone.utc) > LATE:
        raise NotGood("the service's last line is older than 5 minutes")
    try:
        said = json.loads(newest["message"])
        return f"g{int(said['g']):06}", int(said["n"]), int(said["confirmed"]), int(said["waiting"])
    except (ValueError, KeyError, TypeError):
        raise NotGood("the service's last line doesn't say how far the copies are") from None


def look(s3, logs, name, account, now, after=None):
    sets, entries, serves = [], set(), set()
    for found, made in listed(s3, f"{name}-key-copies-{account}"):
        generation, kind, _, to = found.groups()
        if kind == "set":
            sets.append((generation, made, int(to)))
        elif kind == "entry":
            entries.add((generation, int(to)))
        else:
            serves.add(generation)
    sets = [one for one in sets if one[0] in serves]
    if not sets:
        raise NotGood("there is no whole set of a generation that serves")
    generation, made, reaches = max(sets)
    serving, n, confirmed, waiting = last_line(logs, f"/family/{name}-key-copies", now)
    says = [f"the newest whole set is {(now - made).total_seconds() / 3600:.1f} hours old ({made:%Y-%m-%d %H:%M} UTC)", f"the last change in the copies has number {confirmed}"]
    if serving != generation:
        raise NotGood(f"the service is at {serving}, and the newest whole set is of {generation}")
    if now - made >= DAY:
        raise NotGood(f"{says[0]}: it has to be less than a day old")
    if waiting or n != confirmed:
        raise NotGood(f"{waiting} changes still wait, the last one has number {n} and the copies reach {confirmed}. Look again in some minutes")
    if confirmed > reaches and (generation, confirmed) not in entries:
        raise NotGood(f"the entry that reaches number {confirmed} isn't in the bucket")
    if after is not None and confirmed <= after:
        raise NotGood(f"no change after number {after} has arrived")
    return says + ([f"a change after number {after} is in them"] if after is not None else [])


def main(arguments, clients=None, now=None):
    asks = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    asks.add_argument("name", choices=("family-stage", "family-prod"))
    asks.add_argument("--role", required=True, help="the role this repository applies with in that account: terraform output -json family_recovery_key, admin_role")
    asks.add_argument("--after", type=int)
    given = asks.parse_args(arguments)
    if not re.fullmatch(r"arn:aws:iam::\d{12}:role/[\w+=,.@-]+", given.role):
        asks.error("--role is a role's ARN")
    if clients is None:
        import boto3

        session = boto3.client("sts").assume_role(RoleArn=given.role, RoleSessionName="family-copies-look")["Credentials"]
        there = dict(region_name=REGION, aws_access_key_id=session["AccessKeyId"], aws_secret_access_key=session["SecretAccessKey"], aws_session_token=session["SessionToken"])
        clients = boto3.client("s3", **there), boto3.client("logs", **there)
    try:
        for line in look(*clients, given.name, given.role.split(":")[4], now or datetime.now(timezone.utc), given.after):
            print(line)
    except NotGood as no:
        print(f"NOT GOOD: {no}.")
        return 1
    except Exception as error:  # what couldn't be looked at is no all-clear
        print(f"NOT GOOD: this could not be looked at ({type(error).__name__}).")
        return 1
    print("GOOD.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
