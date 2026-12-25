"""Sends to the owner's phone what the topic of Family's restores is told (dolphin-labs docs/family/RESTORE-RUNNER.md, "The recovery
key"): the messages of the two functions, an approval's code among them, as they are, and fixed words for what AWS records of a restore's task.

If the owner has no device of their own for a restore, a program on their computer could read Telegram along. Then the code goes to one mailbox alone, which is opened on their own phone and nowhere else (SHOWS_CODE), and here the
message comes without it. Unless that setting says "yes" in so many words, no code is shown.

It is a function of its own, with a secret of its own, so that the rules on the recovery key hold it for everybody and Family's other
alarms stay easy to change. Nobody but the topic calls it. It logs no message and no error's text. The mail is the topic's own
subscription and shares nothing with this.
"""

import datetime
import json
import os
import re
import urllib.request

TOKEN, CHAT = re.compile(r"[0-9]{1,20}:[A-Za-z0-9_-]{1,128}"), re.compile(r"[1-9][0-9]{0,23}")  # a chat with one person, never a group
LASTS = 15 * 60  # seconds in which an approval has to be used (approver.py)
MADE_UP = ("", ", PRACTICE with made-up copies", ", REHEARSAL with made-up households")
CALLS = {
    "RunTask": "started a restore", "StartTask": "started a restore", "ExecuteCommand": "attached to a restore",
    "RegisterTaskDefinition": "registered what a restore runs", "AssumeRole": "took the role that starts a restore",
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def telegram(message, bot, opener):
    """As modules/family-alerts does it. A copy, so that a change of Family's other alarms never changes this function."""
    token, chat = bot.get("bot_token"), str(bot.get("chat_id"))
    if not isinstance(token, str) or not TOKEN.fullmatch(token) or not CHAT.fullmatch(chat):
        raise ValueError("the bot or the chat does not read")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", method="POST", headers={"Content-Type": "application/json"},
        data=json.dumps({"chat_id": chat, "text": message, "link_preview_options": {"is_disabled": True}}).encode())
    with opener.open(request, timeout=8) as response:
        if response.status != 200 or json.loads(response.read(16_384)).get("ok") is not True:
            raise ValueError("Telegram did not take the message")


def without(raw):
    """The message without its code, and nothing of it if the code stands anywhere else as well."""
    codes = re.findall(r"CODE: (\S*)", raw)
    said = re.sub(r"(?m)^CODE: .*$", "The code is in the mail that only your own phone opens.", raw)
    return said if len(codes) == 1 and codes[0] and codes[0] not in said and "CODE: " not in said else None


def text(event, topic, environment, now, shows=False):
    """What to send, or None for an event that isn't the topic's."""
    records = event.get("Records") if isinstance(event, dict) else None
    if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict) or records[0].get("EventSource") != "aws:sns":
        return None
    sns = records[0].get("Sns")
    raw = sns.get("Message") if isinstance(sns, dict) and sns.get("TopicArn") == topic else None
    if not isinstance(raw, str):
        return None
    # as both functions begin (approver.headline; tests/test_approver.py): what opens nothing real says so there
    begins = next((one for one in (f"Family recovery key ({environment}){made_up}: " for made_up in MADE_UP) if raw.startswith(one)), None)
    if begins and re.fullmatch(r"[^\x00-\x09\x0b-\x1f\x7f-\x9f]{1,2000}", raw[len(begins):]):
        if "\nCODE: " not in raw:
            return raw
        # A code that comes after its end, perhaps after a newer one, would spend that one's approval.
        try:
            late = now - datetime.datetime.fromisoformat(sns["Timestamp"].replace("Z", "+00:00")).timestamp() >= LASTS
        except (KeyError, ValueError, TypeError, AttributeError):
            late = True
        if late:
            return f"{begins}an approval's code came too late, and isn't shown. Approve again"
        return raw if shows else without(raw) or f"{begins}an approval was made. It can't be shown here without its code, so look at the mail"
    try:
        call = json.loads(raw)["detail"]
        words = CALLS[call["eventName"]]
        when = datetime.datetime.fromisoformat(call["eventTime"].replace("Z", "+00:00")).astimezone(datetime.timezone.utc)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        return f"Family's restores ({environment}): something came that can't be read here. The mail has it"
    refused = ", and AWS refused it or it failed" if call.get("errorCode") else ""
    return f"Family's restores ({environment}): somebody {words}{refused}, {when:%Y-%m-%d %H:%M} UTC"


def pass_on(event, topic, environment, now, send, log=print, shows=False):
    message = text(event, topic, environment, now, shows)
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
        bot = json.loads(boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["SECRET"])["SecretString"])
        telegram(message, bot, urllib.request.build_opener(NoRedirect))

    pass_on(event, os.environ["TOPIC"], os.environ["ENVIRONMENT"], time.time(), send, shows=os.environ.get("SHOWS_CODE") == "yes")
