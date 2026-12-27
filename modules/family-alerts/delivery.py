"""Produce a fixed operational alert from a CloudWatch SNS event of one of Family's accounts."""

import datetime
import json
import os
import re
import urllib.request

# What ends the copies of Family's encryption keys on time (modules/family-key-copies). Late means days, not minutes.
KEY_COPIES = {
    "quiet": "The key service has gone quiet. While it is silent, its other alarms can't tell",
    "deletion-late": "A household's or person's deletion is more than an hour late",
    "deletion-late-seen": "A household's or person's deletion is more than an hour late, by the records of the copies",
    "wipe-owed": "The lock of a deleted key has not been wiped everywhere",
    "lock-faults": "A lock on an encryption key is missing or doesn't fit. It has to be repaired within 11 days",
    "key-waits": "Somebody has been waiting for a new encryption key for more than 10 minutes",
    "not-copied": "Changes to the encryption keys have not been copied for more than 10 minutes",
    "overdue": "A copy of the encryption keys is still there after the day it had to be gone. Deleted data may be readable past 37 days",
    "no-daily-set": "No daily copy of the encryption keys for 26 hours. If the keys are lost, the last copy lasts 20 days",
    "lifecycle": "The second way of ending old key copies is not working. The first still is, unless another alarm says so",
    "purge-silent": "Old copies of the encryption keys are not being deleted",
    "watch-silent": "Nobody can tell whether old copies of the encryption keys are being deleted",
}
# What a person approves before the copies can be opened, and whether the rules around it hold (modules/family-recovery-key).
RECOVERY_KEY = {
    "approver-refused": "A request to approve the use of the recovery key was refused, or failed",
    "handout-refused": "A request to use the recovery key was refused, or failed",
    "phone-failed": "A message about a restore did not reach the owner's phone. The mail has it",
    "phone-held-back": "A message about a restore is held back on its way to the owner's phone. The mail has it",
    "check-off": "The rules around the recovery key are off",
    "check-found": "Something around the recovery key is wrong or can't be told, or no copy was opened for 8 days or more",
    "check-silent": "Nobody has checked the rules around the recovery key for 3 hours",
}
CATEGORIES = {
    **{f"family-{environment}-recovery-{name}": words for environment in ("stage", "prod") for name, words in RECOVERY_KEY.items()},
    **{f"family-{environment}-key-copies-{name}": words for environment in ("stage", "prod") for name, words in KEY_COPIES.items()},
    "family-prod-ses-bounce-rate": "Email bounce rate",
    "family-prod-ses-complaint-rate": "Email complaint rate",
    "family-staging-backup-stale": "The database's backup is old, or nothing is checking it",
    "family-staging-mail-bounced": "Sign-in codes are bouncing",
    "family-staging-identity-mail-bounced": "Identity service sign-in codes are bouncing",
    "family-staging-identity-mail-complained": "An identity service mail was marked as unwanted",
    # The app's own alarms (dolphin-labs apps/family/infra/modules/app/alarms.tf).
    **{f"family-{env}-{name}": words for env in ("staging", "prod") for name, words in (
        ("task-stopped", "A server task stopped"),
        ("memory", "A server is over 60 percent of its memory"),
        ("memory-sync", "The sync server is over 60 percent of its memory"),
        ("sync-connections", "The sync server is near the point for the next size: about 30 households are connected at once"),
        ("cpu", "The database has been over 80 percent busy for 15 minutes"),
        ("storage", "The database has under 4 GB of disk left. When the disk is full, nothing can be saved"),
        ("connections", "The database has nearly as many connections open as it allows"),
        ("deployment-failed", "A release failed"),
        ("slot-lag", "The database's replication slot is far behind"),
        ("wal-disk", "The database's log is filling its disk"),
        ("code-not-sent", "A sign-in code could not be sent"),
        ("push-refused", "Apple is refusing notifications to people's phones"),
        ("directory-wrong", "The sign-in service can't be used. Nobody may be able to sign in or to see their household"),
        ("keys-missing", "An encrypted household gets no answer for one of its keys, so some or all of it can't be used. The server's log says why"),
        ("household-closed", "An encrypted household is closed, and nobody in it can use it"),
        ("several-closed", "More than one encrypted household is closed, and nobody in them can use it"),
    )},
    **{f"family-backup-dump-overdue-{region}": f"Database dump past its deletion date ({region})"
       for region in ("us-west-1", "us-west-2")},
    **{f"family-backup-dump-unwatched-{region}": f"Nobody is checking old database dumps ({region})"
       for region in ("us-west-1", "us-west-2")},
    **{f"family-backup-dump-missing-{region}": f"No database dump for more than 30 hours ({region})"
       for region in ("us-west-1", "us-west-2")},
    "family-backup-dump-hollow": "The newest copy of the database looks emptied, or is of another one. The good copies end 21 days after they were made",
    "family-prod-snapshot-notice": "Database snapshot due for deletion. Late copies can expire now. Set the incident reason in family-snapshot-hold. If the original date is unknown or the database is not family-prod, also set family-snapshot-owner-until to the approved end date",
    "family-prod-snapshot-held": "Database snapshot on incident hold. A known-age family-prod snapshot's ordinary hold ends at 28 days. For other snapshots or longer holds, check the owner's approved end date",
    "family-prod-snapshot-unknown": "A database snapshot of unknown age",
    "family-prod-snapshot-expiry": "Old database snapshots are not being ended",
    **{f"family-scratch-left-{region}": f"A copy of the database needs a decision, and may be production ({region})"
       for region in ("us-west-1", "us-west-2")},
    **{f"family-scratch-ending-{region}": f"A test copy of the database will be deleted within 12 hours ({region})"
       for region in ("us-west-1", "us-west-2")},
    **{f"family-scratch-unwatched-{region}": f"Nobody is checking for old test copies of the database ({region})"
       for region in ("us-west-1", "us-west-2")},
    "family-scratch-expiry-failing": "The check for old test copies of the database is failing",
    "family-backup-dump-purge-failed": "Old database dumps are not being deleted",
    "family-backup-weekly-restore-overdue": "No database dump has passed its weekly test restore for 8 days",
    "family-backup-weekly-restore-programs": "The weekly test restore uses another program than the dump, twice running",
    "family-prod-dump-strayed": "The nightly database dump is not as it was last set up, or nobody is checking that",
    "family-alerts-telegram-errors": "Telegram delivery failures",
    "family-alerts-telegram-dropped": "Telegram delivery expired",
    "family-alerts-ingress-notifications-failed": "Alarm routing failures",
}
STATES = {"ALARM": "ALARM", "OK": "OK", "INSUFFICIENT_DATA": "INSUFFICIENT DATA"}
TOKEN = re.compile(r"[0-9]{1,20}:[A-Za-z0-9_-]{1,128}")
CHAT = re.compile(r"-?[0-9]{1,24}")
ALARM = re.compile(r"family-[a-z0-9-]{1,200}")
# The state timestamp bounds the earlier SNS retry queue as well as Lambda's.
DELIVERY_WINDOW = datetime.timedelta(hours=1)


class DeliveryFailed(Exception):
    """A retryable notification failure with no upstream detail."""


class RefuseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def alarm_text(event, topics, alarm_prefix, account="production"):
    records = event.get("Records") if isinstance(event, dict) else None
    if not isinstance(records, list) or len(records) != 1:
        return None
    record = records[0]
    if not isinstance(record, dict) or record.get("EventSource") != "aws:sns":
        return None
    sns = record.get("Sns")
    if not isinstance(sns, dict) or sns.get("TopicArn") not in topics:
        return None
    raw = sns.get("Message")
    if not isinstance(raw, str) or len(raw) > 256 * 1024:
        return None
    try:
        alarm = json.loads(raw)
        if not isinstance(alarm, dict):
            return None
        name = alarm.get("AlarmName")
        state = alarm.get("NewStateValue")
        stamp = alarm.get("StateChangeTime")
        if not isinstance(name, str) or not ALARM.fullmatch(name) or alarm.get("AlarmArn") != alarm_prefix + name:
            return None
        if not isinstance(state, str) or state not in STATES or not isinstance(stamp, str) or len(stamp) > 40:
            return None
        when = datetime.datetime.fromisoformat(stamp)
        if when.tzinfo is None:
            return None
        if datetime.datetime.now(datetime.timezone.utc) - when > DELIVERY_WINDOW:
            return None
        utc = when.astimezone(datetime.timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OverflowError, RecursionError):
        return None
    return f"Family {account} · {CATEGORIES.get(name, 'Service alarm')} · {STATES[state]} · {utc}"


def deliver(event, *, channel, topics, alarm_prefix, send, account="production", log=print):
    message = alarm_text(event, topics, alarm_prefix, account)
    if message is None:
        log(json.dumps({"channel": channel, "delivery": "discarded"}))
        return
    try:
        send(message)
    except Exception:
        log(json.dumps({"channel": channel, "delivery": "failed"}))
        raise DeliveryFailed("Family alarm delivery failed") from None
    log(json.dumps({"channel": channel, "delivery": "sent"}))


def telegram(message, get_target, opener):
    target = get_target()
    if not isinstance(target, dict):
        raise ValueError("Telegram target unavailable")
    token = target.get("bot_token")
    chat = target.get("chat_id")
    chat = str(chat) if type(chat) is int else chat
    if not isinstance(token, str) or not TOKEN.fullmatch(token) or not isinstance(chat, str) or not CHAT.fullmatch(chat):
        raise ValueError("Telegram target unavailable")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=json.dumps({"chat_id": chat, "text": message, "link_preview_options": {"is_disabled": True}}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with opener.open(request, timeout=8) as response:
        body = response.read(16_385)
        if response.status != 200 or len(body) > 16_384:
            raise ValueError("Telegram did not accept the message")
        result = json.loads(body)
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise ValueError("Telegram did not accept the message")


def publish_email(message, client, topic):
    client.publish(TopicArn=topic, Subject="Family operational alert", Message=message)


def handler(event, context):
    import boto3

    channel = os.environ["CHANNEL"]
    if channel == "email":
        def send(message):
            publish_email(message, boto3.client("sns"), os.environ["EMAIL_TOPIC_ARN"])
    elif channel == "telegram":
        def send(message):
            def get_target():
                result = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["TELEGRAM_SECRET_ARN"])
                return json.loads(result["SecretString"])
            telegram(message, get_target, urllib.request.build_opener(RefuseRedirect()))
    else:
        raise DeliveryFailed("Family alarm delivery configuration is invalid")
    deliver(
        event,
        channel=channel,
        topics=json.loads(os.environ["INPUT_TOPICS"]),
        alarm_prefix=os.environ["ALARM_ARN_PREFIX"],
        account=os.environ["ACCOUNT_NAME"],
        send=send,
    )
