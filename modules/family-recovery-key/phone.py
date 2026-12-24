"""Sends to the owner's phone what the topic of Family's restores is told (dolphin-labs docs/family/RESTORE-RUNNER.md, "The recovery
key"): the messages of the two functions, an approval's code among them, as they are, and fixed words for what AWS records of a restore's task.

It is a function of its own, with a secret of its own, so that the rules on the recovery key hold it for everybody and Family's other
alarms stay easy to change. Nobody but the topic calls it. It logs no message and no error's text. The mail is the topic's own
subscription and shares nothing with this.
"""

import datetime
import json
import os
import re
import urllib.request

import delivery  # modules/family-alerts: how a message goes to Telegram

LASTS = 15 * 60  # seconds in which an approval has to be used (approver.py)
CALLS = {
    "RunTask": "started a restore", "StartTask": "started a restore", "ExecuteCommand": "attached to a restore",
    "RegisterTaskDefinition": "registered what a restore runs", "AssumeRole": "took the role that starts a restore",
}


def text(event, topic, environment, now):
    """What to send, or None for an event that isn't the topic's."""
    records = event.get("Records") if isinstance(event, dict) else None
    if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict) or records[0].get("EventSource") != "aws:sns":
        return None
    sns = records[0].get("Sns")
    raw = sns.get("Message") if isinstance(sns, dict) and sns.get("TopicArn") == topic else None
    if not isinstance(raw, str):
        return None
    begins = f"Family recovery key ({environment}): "  # as both functions do (tests/test_approver.py)
    if re.fullmatch(re.escape(begins) + r"[^\x00-\x09\x0b-\x1f\x7f-\x9f]{1,2000}", raw):
        if "\nCODE: " not in raw:
            return raw
        # A code that comes after its end, perhaps after a newer one, would spend that one's approval.
        try:
            late = now - datetime.datetime.fromisoformat(sns["Timestamp"].replace("Z", "+00:00")).timestamp() >= LASTS
        except (KeyError, ValueError, TypeError, AttributeError):
            late = True
        return f"{begins}an approval's code came too late, and isn't shown. Approve again" if late else raw
    try:
        call = json.loads(raw)["detail"]
        words = CALLS[call["eventName"]]
        when = datetime.datetime.fromisoformat(call["eventTime"].replace("Z", "+00:00")).astimezone(datetime.timezone.utc)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        return f"Family's restores ({environment}): something came that can't be read here. The mail has it"
    refused = ", and AWS refused it or it failed" if call.get("errorCode") else ""
    return f"Family's restores ({environment}): somebody {words}{refused}, {when:%Y-%m-%d %H:%M} UTC"


def pass_on(event, topic, environment, now, send, log=print):
    message = text(event, topic, environment, now)
    if message is None:
        log(json.dumps({"phone": "not the topic's"}))
        return
    try:
        send(message)
    except Exception:
        log(json.dumps({"phone": "failed"}))
        raise RuntimeError("the message did not reach the phone") from None  # Lambda tries again, and an alarm tells of it by mail
    log(json.dumps({"phone": "sent"}))


def handler(event, context):
    import time

    import boto3

    def send(message):
        def target():
            return json.loads(boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["SECRET"])["SecretString"])
        delivery.telegram(message, target, urllib.request.build_opener(delivery.RefuseRedirect()))

    pass_on(event, os.environ["TOPIC"], os.environ["ENVIRONMENT"], time.time(), send)
