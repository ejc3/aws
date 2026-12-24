"""family-waiting: does something in Family's key directory wait for a person, and until when? (family-outside-waiting.tf)

CloudWatch's alarms speak once when they begin. A case that waits for a person needs more than that, so this looks every hour and tells the owner,
by the way of Family's other outside alarms (mail and Telegram):
  - once a day, as long as anything is on: how many cases wait, by which day somebody has to decide, and which alarms are still on;
  - within the hour, when a number that has to be there stops coming.
If all is well it sends nothing. An alarm of its own tells when this stops looking.

It reads the state of the alarms in this account, and in the account of the key copies the numbers that the directory sends each minute, with a role
that can read numbers and nothing else. What can't be read is said, and never counts as none. No message names a household, a person or an id.

  {"test": true}  sends one message whatever it finds, marked as a test.
"""

import datetime
import json
import os

UTC = datetime.timezone.utc
NAMESPACE = "Family/Copies"
WAITING, DAYS, RAN = "EndingWaiting", "EndingDecideDays", "EndingRunSeconds"
# What else calls for a person: from which value on, and what is said then.
OTHERS = {
    "EndingBroken": (1, "Something that was promised to be deleted wasn't deleted in time. A person has to look why."),
    "EndingUnreachedGone": (1, "An account was deleted although no mail had reached its owner and nobody had decided."),
    "MailsNoContact": (1, "Mails are being held back because the address that a person reads is missing."),
}
ALWAYS = (WAITING, RAN)  # sent as long as the job is on, so one that is missing is a fault. EndingDecideDays is missing if no case has a day
STILL = 24 * 3600  # seconds without a run of the job to its end
RECENT = datetime.timedelta(minutes=15)
HOUR = datetime.timedelta(hours=1)


def numbers(cloudwatch, now):
    """The newest value of each number in the last two hours, with its time."""
    names = [WAITING, DAYS, RAN, *OTHERS]
    asked = [{"Id": f"n{i}", "MetricStat": {"Metric": {"Namespace": NAMESPACE, "MetricName": name}, "Period": 60, "Stat": "Maximum"}} for i, name in enumerate(names)]
    found, more = {}, {}
    while True:
        page = cloudwatch.get_metric_data(MetricDataQueries=asked, StartTime=now - 2 * HOUR, EndTime=now, ScanBy="TimestampDescending", **more)
        for one in page["MetricDataResults"]:
            if one["StatusCode"] not in ("Complete", "PartialData"):
                raise RuntimeError("CloudWatch didn't give every number")
            for at, value in zip(one["Timestamps"], one["Values"]):
                name = names[int(one["Id"][1:])]
                if name not in found or at > found[name][0]:
                    found[name] = (at, value)
        if not page.get("NextToken"):
            return found
        more = {"NextToken": page["NextToken"]}


def by_when(found):
    """Until when somebody has to decide, in words."""
    if DAYS not in found:
        return "By which day isn't known, so please look today."
    at, left = found[DAYS]
    day = at.astimezone(UTC).date() + datetime.timedelta(days=int(left))  # the directory counts whole UTC days
    said = f"{day.day} {day:%B %Y}"
    if left < 0:
        return f"The day by which somebody had to decide was {said}: please look now."
    return f"Somebody has to decide {'today, on' if left == 0 else 'by'} {said} (UTC), for the most urgent one."


def of_the_numbers(found, now):
    """What the directory's numbers say: lines for the owner, and which of those that have to be there aren't."""
    fresh = {name: one for name, one in found.items() if now - one[0] <= RECENT}
    gone = [name for name in ALWAYS if name not in fresh]
    lines = []
    if WAITING not in fresh:
        lines.append("How many cases wait for a person isn't known: the directory has sent no number for 15 minutes. That doesn't mean none.")
    elif fresh[WAITING][1] > 0:
        cases = int(fresh[WAITING][1])
        lines.append(f"{cases} {'case waits' if cases == 1 else 'cases wait'} for a person. {by_when(fresh)}")
    if RAN not in fresh:
        lines.append("Whether the job that carries out deletions still runs isn't known.")
    elif fresh[RAN][1] > STILL:
        lines.append("The job that carries out deletions hasn't run to its end for more than a day.")
    lines += [says for name, (from_, says) in OTHERS.items() if name in fresh and fresh[name][1] >= from_]
    return lines, gone


def of_the_alarms(cloudwatch, names):
    """The alarms that are on, and those of which nothing can be told."""
    states, more = {}, {}
    while names:
        page = cloudwatch.describe_alarms(AlarmNames=names, AlarmTypes=["MetricAlarm", "CompositeAlarm"], **more)
        states.update({one["AlarmName"]: one["StateValue"] for kind in ("MetricAlarms", "CompositeAlarms") for one in page.get(kind, [])})
        if not page.get("NextToken"):
            break
        more = {"NextToken": page["NextToken"]}
    on = [name for name in names if states.get(name) == "ALARM"]
    unknown = [name for name in names if states.get(name) not in ("ALARM", "OK")]
    return ([f"Still on: {', '.join(on)}."] if on else []) + ([f"Can't be told: {', '.join(unknown)}."] if unknown else [])


def look(site, here, there, now):
    """The lines for one environment, whether a number stopped coming within the last hour, and whether everything could be read."""
    lines, stopped, read = [], False, True
    if site["numbers"]:
        try:
            found = numbers(there(site), now)
            lines, gone = of_the_numbers(found, now)
            # Told once: it was there in the hour before the last look, and isn't now.
            stopped = any(name in found and now - found[name][0] <= HOUR + RECENT for name in gone)
        except Exception as error:  # the message says so, and the daily one again
            print(json.dumps({"waiting": "the numbers can't be read", "site": site["name"], "error": type(error).__name__}))
            read = False
            lines = ["The directory's numbers can't be read, so whether a case waits for a person isn't known."]
    try:
        lines += of_the_alarms(here, site["alarms"])
    except Exception as error:
        print(json.dumps({"waiting": "the alarms can't be read", "site": site["name"], "error": type(error).__name__}))
        read = False
        lines.append("Which alarms are on can't be read.")
    return lines, stopped, read


def run(event, sites, daily_at, now, here, there, send):
    test = isinstance(event, dict) and event.get("test") is True
    daily, unread = now.hour == daily_at, []
    for site in sites:
        lines, stopped, read = look(site, here, there, now)
        unread += [] if read else [site["name"]]
        print(json.dumps({"waiting": "looked", "site": site["name"], "lines": len(lines), "stopped": stopped}))
        if not test and not (lines and (daily or stopped)):
            continue
        subject = f"{'TEST: ' if test else ''}Family {site['name']}: {'something needs a person' if lines else 'nothing needs a person'}"
        send(subject, "\n".join([*(["This is a test of the daily message. What follows is what is there now."] if test else []),
                                 *(lines or ["Nothing waits for a person."]),
                                 *(["This comes every day until it's settled."] if lines else [])]))
    if unread:  # after everything was sent: a run like this isn't a clean one, and the alarm goes by that
        raise RuntimeError(f"not everything could be read: {', '.join(unread)}")


def handler(event, context=None):
    import boto3

    def there(site):
        given = boto3.client("sts").assume_role(RoleArn=site["role"], RoleSessionName="family-waiting", DurationSeconds=900)["Credentials"]
        return boto3.client("cloudwatch", aws_access_key_id=given["AccessKeyId"], aws_secret_access_key=given["SecretAccessKey"], aws_session_token=given["SessionToken"])

    def send(subject, message):
        boto3.client("sns").publish(TopicArn=os.environ["TOPIC"], Subject=subject, Message=message)

    run(event, json.loads(os.environ["SITES"]), int(os.environ["DAILY_AT"]), datetime.datetime.now(UTC), boto3.client("cloudwatch"), there, send)
