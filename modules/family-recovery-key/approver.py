"""Approve a restore of Family's keys, and hand its session out once (dolphin-labs docs/family/KEY-COPIES.md, "The recovery
key"). The restore's role trusts this function's role and nothing else, and two organization rules keep it so.

A person calls it from the management account's administration machine, through the operator's role:
  {"op": "approve", "minutes": 60}   writes an approval, and answers with its id and its end
  {"op": "take", "id": "<id>"}       marks it used, takes the restore's role and answers with the session

What is taken is never printed, stored or sent anywhere else. The answer goes to the caller alone, so this function never has
a destination or a queue for its results: Lambda would put the session in it.
"""

from datetime import datetime, timedelta, timezone
import json
import os
import re
import uuid

PURPOSE = "restore"  # the weekly drill gets a way of its own, with its task (step 5)
SHORTEST, LONGEST = 15, 240  # minutes until an approval ends
SESSION = 3600  # the longest AWS allows a role that another role takes
ID = re.compile(r"[0-9a-f]{32}")


class Refused(Exception):
    """Said to the caller as it is: no session was made."""


def approve(table, minutes, now):
    if type(minutes) is not int or not SHORTEST <= minutes <= LONGEST:
        raise Refused(f"an approval lasts from {SHORTEST} to {LONGEST} whole minutes")
    approval, end = uuid.uuid4().hex, now + timedelta(minutes=minutes)
    table.put_item(Item={"id": approval, "purpose": PURPOSE, "made": int(now.timestamp()), "ends": int(end.timestamp())},
                   ConditionExpression="attribute_not_exists(id)")
    return {"id": approval, "purpose": PURPOSE, "ends": end.isoformat(timespec="seconds")}


def until(end):
    """Added to the session: it may do what the role may, and nothing at all from the approval's end on."""
    return json.dumps({"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": "*", "Resource": "*"},
        {"Effect": "Deny", "Action": "*", "Resource": "*",
         "Condition": {"DateGreaterThanEquals": {"aws:CurrentTime": datetime.fromtimestamp(end, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}}}]})


def take(table, sts, role, approval, now):
    if not isinstance(approval, str) or not ID.fullmatch(approval):
        raise Refused("that is no approval's id")
    try:
        # Marked used before the role is taken, in one step: of two calls at once, one gets it. If AWS then fails, it is spent.
        record = table.update_item(
            Key={"id": approval}, UpdateExpression="SET used = :now", ReturnValues="ALL_NEW",
            ConditionExpression="attribute_exists(id) AND attribute_not_exists(used) AND purpose = :purpose AND ends > :now",
            ExpressionAttributeValues={":now": int(now.timestamp()), ":purpose": PURPOSE})["Attributes"]
    except Exception as error:
        if getattr(error, "response", {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise Refused("there is no such approval, or it was used, or it has ended") from None
        raise
    name = f"approval-{approval}"
    session = sts.assume_role(RoleArn=role, RoleSessionName=name, SourceIdentity=name, DurationSeconds=SESSION,
                              Policy=until(int(record["ends"])))["Credentials"]
    return {"AccessKeyId": session["AccessKeyId"], "SecretAccessKey": session["SecretAccessKey"],
            "SessionToken": session["SessionToken"], "Expiration": session["Expiration"].isoformat()}


def answer(event, table, sts, role, now, log=print):
    op = event.get("op") if isinstance(event, dict) else None
    try:
        if op == "approve":
            result = approve(table, event.get("minutes", 60), now)
            log(json.dumps({"approved": result["id"], "purpose": PURPOSE, "ends": result["ends"]}))
        elif op == "take":
            result = take(table, sts, role, event.get("id"), now)
            log(json.dumps({"taken": event["id"], "purpose": PURPOSE}))
        else:
            raise Refused("op is approve or take")
    except Refused as no:
        log(json.dumps({"refused": str(no)}))
        raise
    return result


def handler(event, context):
    import boto3

    return answer(event, boto3.resource("dynamodb").Table(os.environ["TABLE"]), boto3.client("sts"), os.environ["RESTORE_ROLE"],
                  datetime.now(timezone.utc))
